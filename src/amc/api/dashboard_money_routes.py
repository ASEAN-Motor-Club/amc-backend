"""Dashboard bank, loan, rate, and voucher endpoints.

Endpoints: EP-10, EP-50, EP-52..EP-56, EP-58.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import aiohttp
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from ninja import Query, Router, Schema

from amc.api.dashboard_deps import (
    ErrorResponse,
    require_member,
    resolve_character,
)
from amc.api.dashboard_write_support import (
    MAX_CHARACTER_GUID_LENGTH,
    MAX_IDEMPOTENCY_KEY_LENGTH,
    check_rate_limit,
    claim_idempotency,
    complete_idempotency,
    consume_confirm_token,
    hash_payload,
    is_character_online,
    record_audit,
    release_idempotency,
    require_online_character,
    sign_confirm_token,
)
from amc.mod_server import transfer_money
from amc.models import Delivery, PendingWalletPayout, Player, Voucher
from amc.subsidies import DEFAULT_SAVING_RATE
from amc_backend.dashboard_auth import DashboardJWTBearer
from amc_finance.loans import (
    calc_loan_fee,
    get_character_max_loan,
    get_character_npl_status,
    get_credit_score_label,
    get_player_bank_balance,
    get_player_loan_balance,
)
from amc_finance.models import Account, LedgerEntry
from amc_finance.services import (
    _register_player_withdrawal_sync,
    check_treasury_floor,
    create_journal_entry,
    send_fund_to_player,
)

logger = logging.getLogger(__name__)

dashboard_money_router = Router(tags=["dashboard-money"])

VOUCHER_RATE_LIMIT = 5
VOUCHER_RATE_WINDOW_S = 60
LOAN_HISTORY_LIMIT = 25


class LoanNplOut(Schema):
    period_days: int
    is_npl: bool
    repaid: int
    required: int
    min_repayment_rate: float


class LoanLedgerEntryOut(Schema):
    id: int
    journal_id: int
    date: date
    created_at: datetime
    description: str
    debit: int
    credit: int
    amount: int
    kind: str


class LoansResponse(Schema):
    character_guid: str | None = None
    character_name: str | None = None
    credit_score: int = 100
    credit_label: str = "Neutral"
    loan_balance: int = 0
    max_loan: int = 0
    max_loan_reason: str | None = None
    repayment_rate: float = 0.0
    saving_rate: float = 0.0
    npl: LoanNplOut | None = None
    has_delivery_history: bool = False
    history: list[LoanLedgerEntryOut] = []


class BankPreviewRequest(Schema):
    character_guid: str | None = None
    action: str = ""
    amount: int = 0


class BankPreviewResponse(Schema):
    confirm_token: str = ""
    action: str = ""
    amount: int = 0
    fee: int = 0
    net_amount: int = 0
    balance_before: int = 0
    balance_after: int = 0
    loan_balance_before: int | None = None
    loan_balance_after: int | None = None
    warnings: list[str] = []
    requires_online: bool = False


class BankMoneyActionRequest(Schema):
    character_guid: str | None = None
    amount: int = 0
    confirm_token: str | None = None


class BankMoneyActionResponse(Schema):
    status: str = "ok"
    character_guid: str
    amount: int
    balance_after: int | None = None
    loan_balance_after: int | None = None
    fee: int | None = None
    principal: int | None = None
    total_donations: int | None = None


class RatePatchRequest(Schema):
    character_guid: str | None = None
    rate_percent: int = 0


class RateUpdateResponse(Schema):
    status: str = "ok"
    character_guid: str
    rate_percent: int
    rate: float


class VoucherRedeemRequest(Schema):
    character_guid: str | None = None
    code: str = ""


class VoucherRedeemResponse(Schema):
    status: str = "ok"
    character_guid: str
    code: str
    amount: int
    reason: str
    balance_after: int


async def _resolve_owned_character(
    player, guid: str | None
) -> tuple[Any | None, tuple[int, dict[str, str]] | None]:
    """Resolve an owned character by GUID or default, returning 403 on mismatch."""
    if guid is not None:
        stripped = guid.strip()
        if not stripped or len(stripped) > MAX_CHARACTER_GUID_LENGTH:
            return None, (403, {"error": "invalid_character"})
        character = await resolve_character(player, stripped)
    else:
        character = await resolve_character(player, None)
    if character is None:
        return None, (403, {"error": "invalid_character"})
    return character, None


def _extract_idempotency_key(
    request,
) -> tuple[str | None, tuple[int, dict[str, str]] | None]:
    """Read and validate the ``Idempotency-Key`` request header."""
    headers = getattr(request, "headers", None)
    raw = ""
    if headers is not None and hasattr(headers, "get"):
        raw = str(headers.get("Idempotency-Key") or "").strip()
    if not raw:
        meta = getattr(request, "META", None) or {}
        if isinstance(meta, dict):
            raw = str(meta.get("HTTP_IDEMPOTENCY_KEY") or "").strip()
    if not raw:
        return None, (400, {"error": "idempotency_key_required"})
    if len(raw) > MAX_IDEMPOTENCY_KEY_LENGTH:
        return None, (400, {"error": "invalid_idempotency_key"})
    return raw, None


def _is_valid_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


async def _complete_and_audit_failure(
    idem_row,
    *,
    status_code: int,
    error_code: str,
    player,
    character,
    audit_action: str,
    idem_key: str,
    request,
    detail: dict[str, Any] | None = None,
) -> tuple[int, dict[str, str]]:
    err_body = {"error": error_code}
    await complete_idempotency(idem_row, status_code, err_body)
    await record_audit(
        player,
        character,
        audit_action,
        target_kind="character",
        target_id=str(character.guid),
        outcome=error_code,
        detail=detail,
        idempotency_key=idem_key,
        request=request,
    )
    return status_code, err_body


def _donate_atomic_sync(amount: int, character_id: int) -> None:
    """Atomically debit bank checking, credit treasury fund/revenue, and bump total_donations."""
    from django.db.models import F as DbF
    from amc.models import Character as CharModel

    with transaction.atomic():
        character = CharModel.objects.select_for_update().get(pk=character_id)
        _register_player_withdrawal_sync(amount, character, "Dashboard Donation")
        treasury_fund, _ = Account.objects.get_or_create(
            account_type=Account.AccountType.ASSET,
            book=Account.Book.GOVERNMENT,
            character=None,
            name="Treasury Fund",
        )
        treasury_revenue, _ = Account.objects.get_or_create(
            account_type=Account.AccountType.REVENUE,
            book=Account.Book.GOVERNMENT,
            character=None,
            name="Treasury Revenue",
        )
        create_journal_entry(
            timezone.now(),
            "Dashboard Donation",
            character,
            [
                {"account": treasury_revenue, "debit": 0, "credit": amount},
                {"account": treasury_fund, "debit": amount, "credit": 0},
            ],
        )
        CharModel.objects.filter(pk=character_id).update(
            total_donations=DbF("total_donations") + amount
        )


def _originate_loan_atomic_sync(
    player_id: int, character_id: int, amount: int
) -> tuple[PendingWalletPayout | None, Decimal | None, Decimal | None, str | None, dict]:
    """Serialize loan origination per Player row and queue PendingWalletPayout atomically."""
    from amc.models import Character as CharModel
    from amc_finance.loans import calc_loan_fee as _calc_fee

    with transaction.atomic():
        player = Player.objects.select_for_update().get(pk=player_id)
        character = CharModel.objects.select_for_update().get(pk=character_id)
        if PendingWalletPayout.objects.filter(
            player=player, paid_at__isnull=True
        ).exists():
            return None, None, None, "pending_payout", {}

        loan_account, _ = Account.objects.select_for_update().get_or_create(
            account_type=Account.AccountType.ASSET,
            book=Account.Book.BANK,
            character=character,
            defaults={"name": f"Loan #{character.id} - {character.name}"},
        )
        loan_balance = int(loan_account.balance)

        # Derive max_loan inside the lock from the same rules as get_character_max_loan
        if player.discord_user_id is None:
            max_loan = 0
        else:
            deliveries_agg = Delivery.objects.filter(character__player=player).aggregate(
                total_payment=Sum("payment", default=0) + Sum("subsidy", default=0)
            )
            base_loan = 10_000
            if character.driver_level:
                base_loan += character.driver_level * 3_000
            if character.truck_level:
                base_loan += character.truck_level * 3_000
            computed = float(base_loan)
            if hasattr(player, "social_score"):
                computed *= 1 + player.social_score * 0.05
            if computed <= 0:
                max_loan = 0
            else:
                computed = min(computed, 6_000_000.0)
                earnings_cap = float((deliveries_agg["total_payment"] or 0) * 5)
                max_loan = int(min(computed, earnings_cap))

        if max_loan <= 0 or loan_balance + amount > max_loan:
            return (
                None,
                None,
                None,
                "max_loan_exceeded",
                {"loan_balance": loan_balance, "max_loan": int(max_loan)},
            )

        fee = _calc_fee(amount, character, max_loan, credit_score=character.credit_score)
        principal = Decimal(amount) + Decimal(fee)
        bank_vault, _ = Account.objects.get_or_create(
            account_type=Account.AccountType.ASSET,
            book=Account.Book.BANK,
            character=None,
            defaults={"name": "Bank Vault"},
        )
        bank_revenue, _ = Account.objects.get_or_create(
            account_type=Account.AccountType.REVENUE,
            book=Account.Book.BANK,
            character=None,
            defaults={"name": "Bank Revenue"},
        )
        create_journal_entry(
            timezone.now(),
            "Player Loan",
            character,
            [
                {"account": loan_account, "debit": principal, "credit": 0},
                {"account": bank_revenue, "debit": 0, "credit": principal - amount},
                {"account": bank_vault, "debit": 0, "credit": amount},
            ],
        )
        payout = PendingWalletPayout.objects.create(
            player=player, amount=amount, reason="ASEAN Bank Loan"
        )
        return payout, principal, Decimal(fee), None, {}


def _claim_voucher_sync(
    code: str, player_id: int, character_id: int
) -> tuple[dict[str, Any] | None, tuple[int, dict[str, str]] | None]:
    """Lock and claim an unclaimed voucher row atomically."""
    with transaction.atomic():
        try:
            voucher = Voucher.objects.select_for_update().get(code=code)
        except Voucher.DoesNotExist:
            return None, (404, {"error": "voucher_not_found"})

        if voucher.claimed_at is not None:
            return None, (409, {"error": "voucher_already_claimed"})

        if voucher.player_id is not None and voucher.player_id != player_id:
            return None, (403, {"error": "voucher_not_yours"})

        prev_player_id = voucher.player_id
        voucher.claimed_by_id = character_id
        voucher.claimed_at = timezone.now()
        if voucher.player_id is None:
            voucher.player_id = player_id
        voucher.save(update_fields=["claimed_by", "claimed_at", "player"])
        return {
            "id": voucher.pk,
            "code": voucher.code,
            "amount": int(voucher.amount),
            "reason": voucher.reason,
            "prev_player_id": prev_player_id,
        }, None


@dashboard_money_router.get(
    "/loans",
    response={200: LoansResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Loan detail, NPL status, credit band, and history (EP-10)",
)
async def get_loans(request, character_guid: str | None = Query(None)):
    """Return loan overview, credit score, NPL status, and recent loan ledger entries."""
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    if character_guid is not None:
        character, char_err = await _resolve_owned_character(player, character_guid)
        if char_err or character is None:
            return char_err or (403, {"error": "invalid_character"})
    else:
        character = await resolve_character(player, None)
        if character is None:
            return 200, {
                "character_guid": None,
                "character_name": None,
                "credit_score": 100,
                "credit_label": get_credit_score_label(100),
                "loan_balance": 0,
                "max_loan": 0,
                "max_loan_reason": None,
                "repayment_rate": 0.0,
                "saving_rate": float(DEFAULT_SAVING_RATE),
                "npl": None,
                "has_delivery_history": False,
                "history": [],
            }

    loan_balance = int(await get_player_loan_balance(character))
    max_loan, max_loan_reason = await get_character_max_loan(character)
    npl_status = await get_character_npl_status(character)
    has_delivery = await Delivery.objects.filter(character=character).aexists()

    npl_out = None
    if npl_status is not None:
        npl_out = {
            "period_days": int(npl_status["period_days"]),
            "is_npl": bool(npl_status["is_npl"]),
            "repaid": int(npl_status["total_repaid_in_period"]),
            "required": int(npl_status["min_required_repayment"]),
            "min_repayment_rate": float(npl_status["repayment_rate"]),
        }

    history = [
        {
            "id": row.pk,
            "journal_id": row.journal_entry_id,
            "date": row.journal_entry.date,
            "created_at": row.journal_entry.created_at,
            "description": row.journal_entry.description,
            "debit": int(row.debit),
            "credit": int(row.credit),
            "amount": int(row.debit - row.credit),
            "kind": "loan" if row.debit > 0 else "repayment",
        }
        async for row in LedgerEntry.objects.filter(
            account__character=character,
            account__book=Account.Book.BANK,
            account__account_type=Account.AccountType.ASSET,
        )
        .select_related("journal_entry")
        .order_by("-journal_entry__created_at", "-id")[:LOAN_HISTORY_LIMIT]
    ]

    saving_rate = (
        float(character.saving_rate)
        if character.saving_rate is not None
        else float(DEFAULT_SAVING_RATE)
    )
    repayment_rate = (
        float(character.loan_repayment_rate)
        if character.loan_repayment_rate is not None
        else 0.0
    )

    return 200, {
        "character_guid": character.guid,
        "character_name": character.name,
        "credit_score": int(character.credit_score),
        "credit_label": get_credit_score_label(character.credit_score),
        "loan_balance": loan_balance,
        "max_loan": int(max_loan),
        "max_loan_reason": str(max_loan_reason)
        if max_loan_reason is not None
        else None,
        "repayment_rate": repayment_rate,
        "saving_rate": saving_rate,
        "npl": npl_out,
        "has_delivery_history": has_delivery,
        "history": history,
    }


@dashboard_money_router.post(
    "/bank/preview",
    response={
        200: BankPreviewResponse,
        403: ErrorResponse,
        409: ErrorResponse,
        422: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    exclude_none=True,
    summary="Server-computed money action preview and confirm token (EP-50)",
)
async def bank_preview(request, payload: BankPreviewRequest | None = None):
    """Compute fee, balance impact, warnings, and HMAC confirm_token for donate/loan/burn."""
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    if payload is None:
        return 422, {"error": "invalid_payload"}

    character, char_err = await _resolve_owned_character(player, payload.character_guid)
    if char_err or character is None:
        return char_err or (403, {"error": "invalid_character"})

    action = (payload.action or "").strip().lower()
    if action not in {"donate", "loan", "burn"}:
        return 422, {"error": "invalid_action"}

    if not _is_valid_positive_int(payload.amount):
        return 422, {"error": "invalid_amount"}
    amount = int(payload.amount)

    balance = int(await get_player_bank_balance(character))
    fee = 0
    net_amount = amount
    balance_before = balance
    balance_after = balance
    loan_balance_before: int | None = None
    loan_balance_after: int | None = None
    warnings: list[str] = []
    requires_online = False

    if action == "donate":
        if amount > balance:
            return 409, {"error": "insufficient_funds"}
        balance_after = balance - amount
        if balance > 0 and amount * 2 >= balance:
            warnings.append(
                "This donation is at least 50% of your current bank balance."
            )
    elif action == "burn":
        requires_online = True
        if amount > balance:
            return 409, {"error": "insufficient_funds"}
        warnings.append("Burning funds is permanent and cannot be undone.")
        warnings.append(
            "Ensure your in-game wallet holds enough cash; burning more than your wallet balance creates a negative wallet balance."
        )
        if not await is_character_online(character):
            warnings.append(
                "This character is currently offline and must be online in-game to confirm a burn."
            )
    elif action == "loan":
        requires_online = True
        if not await Delivery.objects.filter(character=character).aexists():
            return 409, {"error": "delivery_required"}
        loan_balance = int(await get_player_loan_balance(character))
        max_loan, _ = await get_character_max_loan(character)
        if max_loan <= 0 or loan_balance + amount > max_loan:
            return 409, {"error": "max_loan_exceeded"}
        fee = int(
            calc_loan_fee(
                amount,
                character,
                max_loan,
                credit_score=character.credit_score,
            )
        )
        loan_balance_before = loan_balance
        loan_balance_after = loan_balance + amount + fee
        warnings.append(
            "Loan proceeds are credited to your in-game wallet; automatic repayment deducts from future earnings."
        )
        if not await is_character_online(character):
            warnings.append(
                "This character is currently offline and must be online in-game to take a loan."
            )

    confirm_token = sign_confirm_token(
        player_id=player.pk,
        character_guid=character.guid,
        action=action,
        amount=amount,
    )
    return 200, {
        "confirm_token": confirm_token,
        "action": action,
        "amount": amount,
        "fee": fee,
        "net_amount": net_amount,
        "balance_before": balance_before,
        "balance_after": balance_after,
        "loan_balance_before": loan_balance_before,
        "loan_balance_after": loan_balance_after,
        "warnings": warnings,
        "requires_online": requires_online,
    }


@dashboard_money_router.post(
    "/bank/donate",
    response={
        200: BankMoneyActionResponse,
        400: ErrorResponse,
        403: ErrorResponse,
        409: ErrorResponse,
        422: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    exclude_none=True,
    summary="Offline-safe treasury donation (EP-52)",
)
async def bank_donate(request, payload: BankMoneyActionRequest | None = None):
    """Donate bank funds to the treasury with confirm_token, idempotency, and audit."""
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    idem_key, key_err = _extract_idempotency_key(request)
    if key_err or idem_key is None:
        return key_err or (400, {"error": "idempotency_key_required"})

    if payload is None:
        return 422, {"error": "invalid_payload"}

    character, char_err = await _resolve_owned_character(player, payload.character_guid)
    if char_err or character is None:
        return char_err or (403, {"error": "invalid_character"})

    if not _is_valid_positive_int(payload.amount):
        return 422, {"error": "invalid_amount"}
    amount = int(payload.amount)

    payload_hash = hash_payload({"character_guid": character.guid, "amount": amount})
    idem_row, replay = await claim_idempotency(
        player, "/bank/donate", idem_key, payload_hash
    )
    if replay is not None:
        return replay
    assert idem_row is not None

    try:
        if not await consume_confirm_token(
            payload.confirm_token, player.pk, character.guid, "donate", amount
        ):
            return await _complete_and_audit_failure(
                idem_row,
                status_code=400,
                error_code="invalid_confirm_token",
                player=player,
                character=character,
                audit_action="bank_donate",
                idem_key=idem_key,
                request=request,
                detail={"amount": amount},
            )

        try:
            await sync_to_async(_donate_atomic_sync, thread_sensitive=True)(
                amount, character.pk
            )
        except ValueError:
            return await _complete_and_audit_failure(
                idem_row,
                status_code=409,
                error_code="insufficient_funds",
                player=player,
                character=character,
                audit_action="bank_donate",
                idem_key=idem_key,
                request=request,
                detail={"amount": amount},
            )

        await character.arefresh_from_db()
        balance_after = int(await get_player_bank_balance(character))

        result = {
            "status": "ok",
            "character_guid": character.guid,
            "amount": amount,
            "balance_after": balance_after,
            "total_donations": int(character.total_donations),
        }
        await complete_idempotency(idem_row, 200, result)
        await record_audit(
            player,
            character,
            "bank_donate",
            target_kind="character",
            target_id=str(character.guid),
            outcome="ok",
            detail={"amount": amount, "balance_after": balance_after},
            idempotency_key=idem_key,
            request=request,
        )
        return 200, result
    except Exception:
        await release_idempotency(idem_row)
        raise


@dashboard_money_router.post(
    "/bank/loan",
    response={
        200: BankMoneyActionResponse,
        400: ErrorResponse,
        403: ErrorResponse,
        409: ErrorResponse,
        422: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    exclude_none=True,
    summary="Online-only bank loan origination (EP-53)",
)
async def bank_loan(request, payload: BankMoneyActionRequest | None = None):
    """Originate a bank loan for an online character with confirm_token and idempotency."""
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    idem_key, key_err = _extract_idempotency_key(request)
    if key_err or idem_key is None:
        return key_err or (400, {"error": "idempotency_key_required"})

    if payload is None:
        return 422, {"error": "invalid_payload"}

    if not _is_valid_positive_int(payload.amount):
        return 422, {"error": "invalid_amount"}
    amount = int(payload.amount)

    # Online-only gate must execute BEFORE any DB writes (including idempotency claims).
    character, online_err = await require_online_character(
        player, payload.character_guid
    )
    if online_err or character is None:
        return online_err or (403, {"error": "invalid_character"})

    payload_hash = hash_payload({"character_guid": character.guid, "amount": amount})
    idem_row, replay = await claim_idempotency(
        player, "/bank/loan", idem_key, payload_hash
    )
    if replay is not None:
        return replay
    assert idem_row is not None

    try:
        if not await consume_confirm_token(
            payload.confirm_token, player.pk, character.guid, "loan", amount
        ):
            return await _complete_and_audit_failure(
                idem_row,
                status_code=400,
                error_code="invalid_confirm_token",
                player=player,
                character=character,
                audit_action="bank_loan",
                idem_key=idem_key,
                request=request,
                detail={"amount": amount},
            )

        if not await Delivery.objects.filter(character=character).aexists():
            return await _complete_and_audit_failure(
                idem_row,
                status_code=409,
                error_code="delivery_required",
                player=player,
                character=character,
                audit_action="bank_loan",
                idem_key=idem_key,
                request=request,
                detail={"amount": amount},
            )

        (
            payout,
            repay_amount,
            loan_fee,
            loan_err,
            loan_detail,
        ) = await sync_to_async(_originate_loan_atomic_sync, thread_sensitive=True)(
            player.pk, character.pk, amount
        )
        if loan_err or payout is None or repay_amount is None or loan_fee is None:
            return await _complete_and_audit_failure(
                idem_row,
                status_code=409,
                error_code=loan_err or "max_loan_exceeded",
                player=player,
                character=character,
                audit_action="bank_loan",
                idem_key=idem_key,
                request=request,
                detail={"amount": amount, **loan_detail},
            )

        transfer_status = "ok"
        try:
            mod_url = getattr(settings, "MOD_SERVER_API_URL", None) or None
            async with aiohttp.ClientSession(
                base_url=mod_url,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as session:
                await transfer_money(
                    session,
                    int(amount),
                    "ASEAN Bank Loan",
                    str(player.unique_id),
                )
            await PendingWalletPayout.objects.filter(pk=payout.pk).aupdate(
                paid_at=timezone.now()
            )
        except Exception:
            # Wallet delivery failed after loan booking; PendingWalletPayout remains queued for login retry.
            logger.exception(
                "Dashboard loan wallet transfer failed for %s; payout queued pk=%s",
                character.guid,
                payout.pk,
            )
            transfer_status = "queued"

        loan_balance_after = int(await get_player_loan_balance(character))
        result = {
            "status": transfer_status,
            "character_guid": character.guid,
            "amount": amount,
            "fee": int(loan_fee),
            "principal": int(repay_amount),
            "loan_balance_after": loan_balance_after,
        }
        await complete_idempotency(idem_row, 200, result)
        await record_audit(
            player,
            character,
            "bank_loan",
            target_kind="character",
            target_id=str(character.guid),
            outcome=transfer_status,
            detail={
                "amount": amount,
                "fee": int(loan_fee),
                "principal": int(repay_amount),
                "loan_balance_after": loan_balance_after,
                "payout_id": payout.pk,
            },
            idempotency_key=idem_key,
            request=request,
        )
        return 200, result
    except Exception:
        await release_idempotency(idem_row)
        raise


@dashboard_money_router.post(
    "/bank/burn",
    response={
        200: BankMoneyActionResponse,
        400: ErrorResponse,
        403: ErrorResponse,
        409: ErrorResponse,
        422: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    exclude_none=True,
    summary="Online-only bank burn with typed confirmation (EP-54)",
)
async def bank_burn(request, payload: BankMoneyActionRequest | None = None):
    """Burn in-game funds for an online character after balance and token checks."""
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    idem_key, key_err = _extract_idempotency_key(request)
    if key_err or idem_key is None:
        return key_err or (400, {"error": "idempotency_key_required"})

    if payload is None:
        return 422, {"error": "invalid_payload"}

    if not _is_valid_positive_int(payload.amount):
        return 422, {"error": "invalid_amount"}
    amount = int(payload.amount)

    # Online-only gate must execute BEFORE any DB writes (including idempotency claims).
    character, online_err = await require_online_character(
        player, payload.character_guid
    )
    if online_err or character is None:
        return online_err or (403, {"error": "invalid_character"})

    payload_hash = hash_payload({"character_guid": character.guid, "amount": amount})
    idem_row, replay = await claim_idempotency(
        player, "/bank/burn", idem_key, payload_hash
    )
    if replay is not None:
        return replay
    assert idem_row is not None

    try:
        if not await consume_confirm_token(
            payload.confirm_token, player.pk, character.guid, "burn", amount
        ):
            return await _complete_and_audit_failure(
                idem_row,
                status_code=400,
                error_code="invalid_confirm_token",
                player=player,
                character=character,
                audit_action="bank_burn",
                idem_key=idem_key,
                request=request,
                detail={"amount": amount},
            )

        balance = int(await get_player_bank_balance(character))
        if amount > balance:
            return await _complete_and_audit_failure(
                idem_row,
                status_code=409,
                error_code="insufficient_funds",
                player=player,
                character=character,
                audit_action="bank_burn",
                idem_key=idem_key,
                request=request,
                detail={"amount": amount, "balance": balance},
            )

        try:
            mod_url = getattr(settings, "MOD_SERVER_API_URL", None) or None
            async with aiohttp.ClientSession(
                base_url=mod_url,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as session:
                await transfer_money(
                    session,
                    int(-amount),
                    "Burn",
                    str(player.unique_id),
                )
        except Exception:
            logger.exception("Dashboard burn wallet transfer failed for %s", character.guid)
            return await _complete_and_audit_failure(
                idem_row,
                status_code=409,
                error_code="transfer_failed",
                player=player,
                character=character,
                audit_action="bank_burn",
                idem_key=idem_key,
                request=request,
                detail={"amount": amount},
            )
    except Exception:
        await release_idempotency(idem_row)
        raise

    result = {
        "status": "ok",
        "character_guid": character.guid,
        "amount": amount,
        "balance_after": balance,
    }
    await complete_idempotency(idem_row, 200, result)
    await record_audit(
        player,
        character,
        "bank_burn",
        target_kind="character",
        target_id=str(character.guid),
        outcome="ok",
        detail={"amount": amount, "balance": balance},
        idempotency_key=idem_key,
        request=request,
    )
    return 200, result


async def _update_character_rate(
    request,
    payload: RatePatchRequest | None,
    *,
    field_name: str,
    audit_action: str,
) -> tuple[int, dict[str, Any]]:
    """Shared handler for saving_rate and loan_repayment_rate updates."""
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    if payload is None:
        return 422, {"error": "invalid_payload"}

    character, char_err = await _resolve_owned_character(player, payload.character_guid)
    if char_err or character is None:
        return char_err or (403, {"error": "invalid_character"})

    rate_percent = payload.rate_percent
    if (
        isinstance(rate_percent, bool)
        or not isinstance(rate_percent, int)
        or not (0 <= rate_percent <= 100)
    ):
        return 422, {"error": "invalid_rate"}

    prev_rate = getattr(character, field_name)
    new_rate = Decimal(rate_percent) / Decimal(100)
    setattr(character, field_name, new_rate)
    await character.asave(update_fields=[field_name])

    await record_audit(
        player,
        character,
        audit_action,
        target_kind="character",
        target_id=str(character.guid),
        outcome="ok",
        detail={
            "rate_percent": rate_percent,
            "previous_rate": float(prev_rate) if prev_rate is not None else None,
        },
        request=request,
    )
    return 200, {
        "status": "ok",
        "character_guid": character.guid,
        "rate_percent": rate_percent,
        "rate": float(new_rate),
    }


@dashboard_money_router.patch(
    "/character/saving-rate",
    response={200: RateUpdateResponse, 403: ErrorResponse, 422: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Update character saving rate (EP-55)",
)
async def patch_saving_rate(request, payload: RatePatchRequest | None = None):
    """Update the character's automatic earnings saving rate (offline-safe)."""
    return await _update_character_rate(
        request,
        payload,
        field_name="saving_rate",
        audit_action="character_saving_rate",
    )


@dashboard_money_router.patch(
    "/character/repayment-rate",
    response={200: RateUpdateResponse, 403: ErrorResponse, 422: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Update character loan repayment rate (EP-56)",
)
async def patch_repayment_rate(request, payload: RatePatchRequest | None = None):
    """Update the character's automatic loan repayment rate (offline-safe)."""
    return await _update_character_rate(
        request,
        payload,
        field_name="loan_repayment_rate",
        audit_action="character_repayment_rate",
    )


@dashboard_money_router.post(
    "/vouchers/redeem",
    response={
        200: VoucherRedeemResponse,
        403: ErrorResponse,
        404: ErrorResponse,
        409: ErrorResponse,
        422: ErrorResponse,
        429: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Redeem a single-use voucher (EP-58)",
)
async def redeem_voucher(request, payload: VoucherRedeemRequest | None = None):
    """Redeem a voucher code atomically with rate limiting and audit logging (offline-safe)."""
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    if payload is None:
        return 422, {"error": "invalid_payload"}

    character, char_err = await _resolve_owned_character(player, payload.character_guid)
    if char_err or character is None:
        return char_err or (403, {"error": "invalid_character"})

    code = (payload.code or "").upper().strip()
    if not code or len(code) > 32:
        return 422, {"error": "invalid_voucher_code"}

    if await check_rate_limit(
        "voucher", player.pk, VOUCHER_RATE_LIMIT, VOUCHER_RATE_WINDOW_S
    ):
        await record_audit(
            player,
            character,
            "voucher_redeem",
            target_kind="voucher",
            target_id=code,
            outcome="rate_limited",
            request=request,
        )
        return 429, {"error": "rate_limited"}

    claimed, claim_err = await sync_to_async(
        _claim_voucher_sync, thread_sensitive=True
    )(code, player.pk, character.pk)
    if claim_err or claimed is None:
        status_code, err_body = claim_err or (404, {"error": "voucher_not_found"})
        await record_audit(
            player,
            character,
            "voucher_redeem",
            target_kind="voucher",
            target_id=code,
            outcome=err_body["error"],
            request=request,
        )
        return status_code, err_body

    try:
        if not await check_treasury_floor(claimed["amount"]):
            await Voucher.objects.filter(pk=claimed["id"]).aupdate(
                claimed_by=None,
                claimed_at=None,
                player_id=claimed["prev_player_id"],
            )
            await record_audit(
                player,
                character,
                "voucher_redeem",
                target_kind="voucher",
                target_id=claimed["code"],
                outcome="treasury_floor_reached",
                detail={"amount": claimed["amount"]},
                request=request,
            )
            return 409, {"error": "treasury_floor_reached"}
        await send_fund_to_player(
            claimed["amount"], character, f"Voucher: {claimed['reason']}"
        )
    except Exception:
        await Voucher.objects.filter(pk=claimed["id"]).aupdate(
            claimed_by=None,
            claimed_at=None,
            player_id=claimed["prev_player_id"],
        )
        await record_audit(
            player,
            character,
            "voucher_redeem",
            target_kind="voucher",
            target_id=claimed["code"],
            outcome="error",
            detail={"amount": claimed["amount"]},
            request=request,
        )
        raise

    balance_after = int(await get_player_bank_balance(character))
    await record_audit(
        player,
        character,
        "voucher_redeem",
        target_kind="voucher",
        target_id=claimed["code"],
        outcome="ok",
        detail={
            "amount": claimed["amount"],
            "reason": claimed["reason"],
            "balance_after": balance_after,
        },
        request=request,
    )
    return 200, {
        "status": "ok",
        "character_guid": character.guid,
        "code": claimed["code"],
        "amount": claimed["amount"],
        "reason": claimed["reason"],
        "balance_after": balance_after,
    }
