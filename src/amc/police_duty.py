"""Police Department — vanilla-police response ledger + weekly bonus.

Phase 1 of the fire-duty-parity work: everything is driven by signals the
server already receives from the game (no mod change, no new hook):

- ``ServerArrivedAtPolicePatrolPoint`` → ``PolicePatrolLog`` (a patrol point
  arrival by a player)
- ``ServerSelectPolicePullOverPenaltyResponse`` → ``PolicePenaltyLog`` (a
  pull-over penalty response; caller == suspect is an AI pull-over, which
  never credits an officer)

A response is credited when the character held an open ``PoliceSession`` at
the event timestamp. Patrol arrivals are deduped per
``(character, patrol_point_id)`` over ``PATROL_DEDUPE_HOURS`` — a legitimate
officer tours different points (prod: 0 same-point repeats under 15 min in a
year, median repeat gap ~4.9 days), so the rule removes farming with
negligible false negatives. There is deliberately no per-day count cap: real
players hit 500+ distinct points/day.

The weekly bonus mirrors ``fire_department``: top 3 of the previous game-local
(Asia/Bangkok) Mon–Sun week plus a flat bonus for every other responder,
paid from ``BankPolicy.police_weekly_bonus_*``. The ``[P<level>]`` badge is
untouched (it still comes from ``police_confiscated_total``).
"""

from __future__ import annotations

import logging
from datetime import timedelta

from asgiref.sync import sync_to_async
from django.db.models import F, Q
from django.utils import timezone

from amc.fire_department import current_week_start
from amc.game_server import announce
from amc.models import (
    Character,
    PoliceResponse,
    PoliceSession,
    PoliceWeeklyResponse,
)
from amc.mod_server import transfer_money
from amc.pipeline.profit import on_player_profit
from amc_finance.models import BankPolicy
from amc_finance.services import send_fund_to_player_wallet

logger = logging.getLogger(__name__)

POLICE_WEEKLY_BONUS_LABEL = "Weekly Police Response Bonus"
POLICE_WEEKLY_BONUS_DEFAULTS = (80_000, 60_000, 40_000, 10_000)
POLICE_WEEKLY_PAYOUT_RANKS = 3

# A patrol point arrival only counts once per character per point in this
# window. Prod baseline: 0 same-point repeats under 15 min in a year, 4
# under 60 min, median gap 4.9 days — the dedupe costs ~nothing legitimate.
PATROL_DEDUPE_HOURS = 24


async def was_on_duty_at(character, moment) -> bool:
    """True when ``character`` had an open PoliceSession at ``moment``."""
    return (
        await PoliceSession.objects.filter(
            character=character,
            started_at__lte=moment,
        )
        .filter(Q(ended_at__isnull=True) | Q(ended_at__gte=moment))
        .aexists()
    )


async def credit_police_response(
    character,
    kind,
    *,
    patrol_point_id=None,
    source_id=None,
    moment=None,
) -> bool:
    """Credit one on-duty police response; returns True when credited.

    No-op (False) when the character was not on duty at ``moment`` or when a
    patrol point is still inside its dedupe window.
    """
    moment = moment or timezone.now()

    if not await was_on_duty_at(character, moment):
        return False

    if kind == PoliceResponse.Kind.PATROL and patrol_point_id is not None:
        duplicate = await PoliceResponse.objects.filter(
            character=character,
            kind=PoliceResponse.Kind.PATROL,
            patrol_point_id=patrol_point_id,
            credited_at__gte=moment - timedelta(hours=PATROL_DEDUPE_HOURS),
        ).aexists()
        if duplicate:
            return False

    await PoliceResponse.objects.acreate(
        character=character,
        kind=kind,
        patrol_point_id=patrol_point_id,
        source_id=source_id,
        credited_at=moment,
    )
    await Character.objects.filter(pk=character.pk).aupdate(
        police_responses=F("police_responses") + 1
    )
    # The in-memory instance should reflect the credit too (boards/tests).
    character.police_responses = (character.police_responses or 0) + 1
    await _credit_weekly_response(character, current_week_start(moment))
    return True


async def _credit_weekly_response(character, week_start):
    """Bump the separate 1-week counter for one credited police response."""
    row, created = await PoliceWeeklyResponse.objects.aget_or_create(
        character=character,
        week_start=week_start,
        defaults={"responses": 1},
    )
    if created:
        return row
    await PoliceWeeklyResponse.objects.filter(pk=row.pk).aupdate(
        responses=F("responses") + 1
    )
    return row


async def get_police_weekly_bonuses() -> tuple[int, int, int, int]:
    """(rank1, rank2, rank3, every-other-responder) weekly bonus amounts."""
    try:
        policy = await sync_to_async(BankPolicy.load)()
        return (
            policy.police_weekly_bonus_1,
            policy.police_weekly_bonus_2,
            policy.police_weekly_bonus_3,
            policy.police_weekly_bonus_rest,
        )
    except Exception:
        logger.warning(
            "police weekly: BankPolicy unreadable, using defaults", exc_info=True
        )
        return POLICE_WEEKLY_BONUS_DEFAULTS


async def award_weekly_police_responders(
    now=None, http_client=None, http_client_mod=None
):
    """Pay last week's police responders: top 3 by rank, flat bonus for rest.

    The week is the previous game-local Mon–Sun bucket; rows already carrying
    an awarded_rank are skipped, so a retried cron can never pay twice.
    Returns ``[(character, rank, amount), ...]`` for the calls that succeeded.
    """
    now = now or timezone.now()
    week_start = current_week_start(now) - timedelta(days=7)
    rows = [
        row
        async for row in PoliceWeeklyResponse.objects.filter(
            week_start=week_start,
            responses__gt=0,
            awarded_rank__isnull=True,
        )
        .select_related("character__player")
        .order_by("-responses", "character_id")
    ]
    if not rows:
        return []

    bonuses = await get_police_weekly_bonuses()
    paid = []
    for rank, row in enumerate(rows, start=1):
        amount = (
            bonuses[rank - 1] if rank <= POLICE_WEEKLY_PAYOUT_RANKS else bonuses[-1]
        )
        if amount <= 0:
            continue
        character = row.character
        try:
            await send_fund_to_player_wallet(
                amount, character, POLICE_WEEKLY_BONUS_LABEL
            )
            await transfer_money(
                http_client_mod,
                amount,
                POLICE_WEEKLY_BONUS_LABEL,
                str(character.player.unique_id),
            )
            await on_player_profit(
                character, 0, amount, http_client_mod, http_client=http_client
            )
        except Exception:
            logger.warning(
                "police weekly bonus failed for %s", character.name, exc_info=True
            )
            continue

        row.awarded_rank = rank
        row.awarded_amount = amount
        await row.asave(update_fields=["awarded_rank", "awarded_amount"])
        paid.append((character, rank, amount))
    return paid


async def reward_weekly_police_responders(ctx):
    """Cron entry: award the previous week's police responders.

    Runs daily just after local midnight; only the previous complete week is
    eligible and awarded rows are skipped, so the first run of a new week pays
    and the rest of the week's runs no-op (and a missed Monday self-heals).
    """
    paid = await award_weekly_police_responders(
        http_client=ctx.get("http_client"),
        http_client_mod=ctx.get("http_client_mod"),
    )
    if not paid:
        return
    logger.info(
        "police weekly: paid %s",
        ", ".join(
            f"#{rank} {character.name} ({amount})" for character, rank, amount in paid
        ),
    )
    http_client = ctx.get("http_client")
    if http_client is None:
        return
    try:
        top = [p for p in paid if p[1] <= POLICE_WEEKLY_PAYOUT_RANKS]
        others = len(paid) - len(top)
        message = "🚓 Weekly Police Response top 3: " + ", ".join(
            f"#{rank} {character.name}" for character, rank, _ in top
        )
        if others:
            message += f" (+{others} more responders)"
        await announce(
            message,
            http_client,
        )
    except Exception:
        logger.warning("police weekly: announce failed", exc_info=True)
