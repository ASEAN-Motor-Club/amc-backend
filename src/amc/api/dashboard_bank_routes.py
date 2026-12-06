"""Online-only bank withdrawal for the authenticated dashboard.

Kept in a SEPARATE router from ``dashboard_routes`` so the existing dashboard
router stays read-only. The endpoint mirrors the in-game ``/withdraw`` command
(register_player_withdrawal -> transfer_money) but refuses offline characters
and adds idempotency, a daily cap and an audit row for every attempt.

Two-phase safety reuses ``PendingWalletPayout``: the balance-guarded ledger leg
is booked first (``booked_at``), then the in-game wallet transfer runs
(``paid_at``). A transfer failure after booking leaves a row the login hook can
retry WITHOUT withdrawing from the bank a second time.
"""

import logging

import aiohttp
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F, Sum
from django.utils import timezone
from ninja import Router, Schema

from amc.api.dashboard_deps import require_member
from amc.api.dashboard_routes import BANGKOK
from amc.api.player_positions_common import get_players_mod
from amc.mod_server import transfer_money
from amc.models import PendingWalletPayout, Player
from amc.utils import with_verification_code
from amc_backend.dashboard_auth import DashboardJWTBearer
from amc_finance.loans import get_player_bank_balance
from amc_finance.models import DashboardWithdrawal
from amc_finance.services import register_player_withdrawal

logger = logging.getLogger(__name__)

dashboard_bank_router = Router(tags=["dashboard"])

# A character counts as live when it appears in the mod roster; if the roster
# read fails we fall back to the same 60 s last_online window used by the
# police / criminal online helpers.
ONLINE_WINDOW_SECONDS = 60
CONFIRMATION_THRESHOLD = 1_000_000
# Chosen default for the per-character Bangkok-day cap; operator-tunable policy
# would belong on a singleton, but no such knob exists yet.
DAILY_WITHDRAWAL_CAP = 5_000_000
MAX_WITHDRAWAL_AMOUNT = DAILY_WITHDRAWAL_CAP
MAX_CHARACTER_GUID_LENGTH = 64
MAX_IDEMPOTENCY_KEY_LENGTH = 200


def _storage_key(player, key: str) -> str:
    """Namespace the client key by player so one account cannot replay another's.

    ``DashboardWithdrawal.idempotency_key`` is globally unique, so the stored
    value carries the player prefix. Legacy unprefixed rows are still matched
    below, but only when their ``player`` matches the authenticated caller.
    """
    return f"{player.unique_id}:{key}"[:255]


async def _pending_replay(player, key: str):
    """Return a row for either the scoped key or a legacy unprefixed key."""
    return await DashboardWithdrawal.objects.filter(
        player=player, idempotency_key__in=[_storage_key(player, key), key]
    ).afirst()


class WithdrawRequest(Schema):
    character_guid: str
    amount: str | int
    confirmation_code: str | None = None


class ErrorResponse(Schema):
    error: str
    confirmation_code: str | None = None


class WithdrawalResponse(Schema):
    character_id: int
    character_name: str
    character_guid: str
    amount: int
    balance_after: int
    journal_id: int | None = None
    status: str


def _parse_amount(value) -> int | None:
    """Mirrors the in-game ``_parse_amount`` guard: positive integer within cap."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        amount = value
    elif isinstance(value, str):
        try:
            amount = int(value.replace(",", "").strip())
        except ValueError:
            return None
    else:
        return None
    return amount if 0 < amount <= MAX_WITHDRAWAL_AMOUNT else None


async def _bump_replay(pk: int) -> None:
    await DashboardWithdrawal.objects.filter(pk=pk).aupdate(
        replay_count=F("replay_count") + 1
    )


async def _start_attempt(
    key: str, player, character_guid: str, amount: int
) -> tuple[DashboardWithdrawal | None, tuple[int, dict] | None]:
    """Open the audit row, or return the original result for a replayed key."""
    storage_key = _storage_key(player, key)
    try:
        row = await DashboardWithdrawal.objects.acreate(
            idempotency_key=storage_key,
            player=player,
            character_guid=character_guid,
            amount=amount,
        )
        return row, None
    except IntegrityError:
        # Concurrent duplicate: the UNIQUE key decides the winner. Never
        # echo an unfinished row — that would be HTTP 200 with an empty body.
        existing = await _pending_replay(player, key)
        if existing is None:
            return None, (409, {"error": "withdrawal_in_progress"})
        await _bump_replay(existing.pk)
        if (
            existing.status == DashboardWithdrawal.Status.PENDING
            or not existing.response
        ):
            return None, (409, {"error": "withdrawal_in_progress"})
        return None, (existing.http_status, existing.response)


async def _finish(
    audit: DashboardWithdrawal,
    *,
    http_status: int,
    error_code: str,
    response: dict,
    status: str = DashboardWithdrawal.Status.FAILED,
    character=None,
    journal_pk: int | None = None,
    balance_after: int | None = None,
    confirmation_code: str = "",
) -> tuple[int, dict]:
    fields = {
        "status": status,
        "http_status": http_status,
        "error_code": error_code,
        "response": response,
    }
    if character is not None:
        fields["character"] = character
    if journal_pk is not None:
        fields["journal_id"] = journal_pk
    if balance_after is not None:
        fields["balance_after"] = balance_after
    if confirmation_code:
        fields["confirmation_code"] = confirmation_code
    await DashboardWithdrawal.objects.filter(pk=audit.pk).aupdate(**fields)
    return http_status, response


def _queue_payout(
    player_id: int, character_id: int, amount: int, reason: str
) -> tuple[PendingWalletPayout | None, str | None]:
    """Atomically check unpaid payouts and the Bangkok-day cap, then queue.

    The Player row lock serializes concurrent withdrawal requests for the same
    account, so two different Idempotency-Keys cannot both pass the gate and
    book a second bank debit or exceed the daily cap. Returns ``(payout, None)``
    when queued, or ``(None, error_code)`` when blocked.
    """
    today_start = (
        timezone.now()
        .astimezone(BANGKOK)
        .replace(hour=0, minute=0, second=0, microsecond=0)
    )
    with transaction.atomic():
        player = Player.objects.select_for_update().get(pk=player_id)
        if PendingWalletPayout.objects.filter(
            player=player, paid_at__isnull=True
        ).exists():
            return None, "pending_payout"
        used_today = (
            DashboardWithdrawal.objects.filter(
                character_id=character_id,
                status=DashboardWithdrawal.Status.COMPLETED,
                created_at__gte=today_start,
            ).aggregate(total=Sum("amount"))["total"]
            or 0
        )
        if used_today + amount > DAILY_WITHDRAWAL_CAP:
            return None, "rate_limited"
        return (
            PendingWalletPayout.objects.create(
                player=player, amount=amount, reason=reason
            ),
            None,
        )


async def _is_character_online(session, character, player) -> bool:
    """Live roster first; 60 s last_online fallback only when roster is down."""
    try:
        roster = await get_players_mod(session, use_cache=False)
    except Exception:
        logger.warning(
            "Mod roster unavailable for withdrawal online check", exc_info=True
        )
        roster = None

    if roster is not None:
        guid = (character.guid or "").upper()
        for entry in roster:
            if not isinstance(entry, dict):
                continue
            # Only the CHARACTER counts as online. A UniqueID is the player
            # account and is shared by every character on it; matching it
            # would let an offline character withdraw because a sibling is on.
            if str(entry.get("CharacterGuid") or "").upper() == guid:
                return True
        # The roster is authoritative when it is healthy: this character is
        # not on it, so it is offline even if last_online is recent.
        return False

    # Character-level fallback only when the roster read itself failed.
    last_online = character.last_online
    return bool(
        last_online
        and (timezone.now() - last_online).total_seconds() <= ONLINE_WINDOW_SECONDS
    )


def _is_challenge(audit: DashboardWithdrawal) -> bool:
    """The stored result is a confirmation challenge awaiting a code."""
    return (
        audit.error_code == "confirmation_required"
        and audit.status != DashboardWithdrawal.Status.PENDING
        and bool(audit.response)
    )


async def _complete_withdrawal(
    audit: DashboardWithdrawal, *, key: str, player, amount: int, guid: str
) -> tuple[int, dict]:
    """Finish an already-open audit row; never creates a second attempt."""
    character = await player.characters.filter(guid=guid).afirst()
    if character is None:
        return await _finish(
            audit,
            http_status=403,
            error_code="invalid_character",
            response={"error": "invalid_character"},
        )

    async with aiohttp.ClientSession(
        base_url=settings.MOD_SERVER_API_URL,
        timeout=aiohttp.ClientTimeout(total=10),
    ) as session:
        if not await _is_character_online(session, character, player):
            return await _finish(
                audit,
                http_status=409,
                error_code="offline",
                response={"error": "offline"},
                character=character,
            )

        # A queued payout means money is already moving. The sync helper
        # locks the Player row, so concurrent requests with different keys
        # cannot both observe no payout and both book a bank debit.
        payout, queue_error = await sync_to_async(_queue_payout, thread_sensitive=True)(
            player.pk, character.pk, amount, f"{key[:12]} Dashboard withdrawal"
        )
        if queue_error == "rate_limited":
            return await _finish(
                audit,
                http_status=429,
                error_code="rate_limited",
                response={"error": "rate_limited"},
                character=character,
            )
        if payout is None:
            return await _finish(
                audit,
                http_status=409,
                error_code="pending_payout",
                response={"error": "pending_payout"},
                character=character,
            )
        try:
            # Phase 1 — balance-guarded ledger leg, booked exactly once.
            journal = await register_player_withdrawal(
                amount,
                character,
                player,
                description="Dashboard Withdrawal",
            )
            payout.booked_at = timezone.now()
            await payout.asave(update_fields=["booked_at"])

            # Phase 2 — the actual in-game wallet credit.
            await transfer_money(
                session, amount, "Bank Withdrawal", str(player.unique_id)
            )
            payout.paid_at = timezone.now()
            await payout.asave(update_fields=["paid_at"])
        except ValueError:
            # Insufficient balance: nothing was booked, drop the queued row.
            if payout.booked_at is None:
                await payout.adelete()
            return await _finish(
                audit,
                http_status=409,
                error_code="insufficient_funds",
                response={"error": "insufficient_funds"},
                character=character,
            )
        except Exception:
            # Booked but not paid: leave the row for the login hook to retry.
            logger.exception("Dashboard withdrawal wallet transfer failed for %s", guid)
            return await _finish(
                audit,
                http_status=409,
                error_code="transfer_failed",
                response={"error": "transfer_failed"},
                character=character,
            )

        balance_after = int(await get_player_bank_balance(character))
        journal_pk = getattr(journal, "pk", None) or getattr(journal, "id", None)
        result = {
            "character_id": character.pk,
            "character_name": character.name,
            "character_guid": character.guid,
            "amount": amount,
            "balance_after": balance_after,
            "journal_id": journal_pk,
            "status": DashboardWithdrawal.Status.COMPLETED,
        }
        return await _finish(
            audit,
            http_status=200,
            error_code="",
            response=result,
            status=DashboardWithdrawal.Status.COMPLETED,
            character=character,
            journal_pk=journal_pk,
            balance_after=balance_after,
        )


async def _resume_challenge(
    audit: DashboardWithdrawal,
    *,
    key: str,
    player,
    amount: int,
    guid: str,
    code: str | None,
) -> tuple[int, dict]:
    """Replay a stored challenge only if its body matches and the code fits.

    The challenge was stored as a failed attempt, so a plain replay would be
    stuck at HTTP 400 forever. Verify against the STORED amount/GUID (not the
    replay body), atomically claim the resumable row once, and finish the same
    audit row on success: one attempt, one bank debit. A missing, wrong or
    mismatched replay returns the challenge; a losing concurrent resume gets
    409 withdrawal_in_progress.
    """
    if not code or amount != audit.amount or guid != audit.character_guid:
        return audit.http_status, audit.response
    _code, verified = with_verification_code((audit.amount, audit.character_guid), code)
    if not verified:
        return audit.http_status, audit.response
    claimed = await DashboardWithdrawal.objects.filter(
        pk=audit.pk,
        status=DashboardWithdrawal.Status.FAILED,
        error_code="confirmation_required",
    ).aupdate(
        status=DashboardWithdrawal.Status.PENDING,
        error_code="",
        response={},
    )
    if claimed == 0:
        return 409, {"error": "withdrawal_in_progress"}
    return await _complete_withdrawal(
        audit, key=key, player=player, amount=audit.amount, guid=guid
    )


@dashboard_bank_router.post(
    "/bank/withdraw",
    response={
        200: WithdrawalResponse,
        400: ErrorResponse,
        403: ErrorResponse,
        409: ErrorResponse,
        422: ErrorResponse,
        429: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    exclude_none=True,
    summary="Withdraw bank funds to the wallet (online characters only)",
)
async def withdraw(request, payload: WithdrawRequest):
    """Withdraw from the signed-in member's own character, once per key."""
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_linked"}
    player = user.player
    assert player is not None

    key = (request.headers.get("Idempotency-Key") or "").strip()
    if not key:
        return 400, {"error": "idempotency_key_required"}
    if len(key) > MAX_IDEMPOTENCY_KEY_LENGTH:
        return 400, {"error": "invalid_idempotency_key"}

    guid = (payload.character_guid or "").strip()
    amount = _parse_amount(payload.amount)

    # Duplicate keys return the stored result before ANY side effect, even if
    # the replay carries a different body.
    existing = await _pending_replay(player, key)
    if existing is not None:
        await _bump_replay(existing.pk)
        if (
            existing.status == DashboardWithdrawal.Status.PENDING
            or not existing.response
        ):
            return 409, {"error": "withdrawal_in_progress"}
        if _is_challenge(existing):
            # A stored challenge is resumable with its own code; any other
            # replay keeps returning the original stored result verbatim.
            return await _resume_challenge(
                existing,
                key=key,
                player=player,
                amount=amount or 0,
                guid=guid,
                code=payload.confirmation_code,
            )
        return existing.http_status, existing.response

    if not guid or len(guid) > MAX_CHARACTER_GUID_LENGTH:
        return 422, {"error": "invalid_character"}

    audit, replay = await _start_attempt(key, player, guid, amount or 0)
    if replay is not None:
        return replay
    assert audit is not None

    if amount is None:
        return await _finish(
            audit,
            http_status=422,
            error_code="invalid_amount",
            response={"error": "invalid_amount"},
        )

    character = await player.characters.filter(guid=guid).afirst()
    if character is None:
        return await _finish(
            audit,
            http_status=403,
            error_code="invalid_character",
            response={"error": "invalid_character"},
        )

    code, verified = with_verification_code(
        (amount, character.guid), payload.confirmation_code or ""
    )
    if amount >= CONFIRMATION_THRESHOLD and not verified:
        return await _finish(
            audit,
            http_status=400,
            error_code="confirmation_required",
            response={"error": "confirmation_required", "confirmation_code": code},
            character=character,
            confirmation_code=code,
        )

    return await _complete_withdrawal(
        audit, key=key, player=player, amount=amount, guid=character.guid
    )
