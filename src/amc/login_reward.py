"""Daily login rewards — one claim per Steam account per calendar day.

The reward is BASE_REWARD (10,000) on the first claim and grows linearly with
the consecutive-day login streak, reaching MAX_REWARD (20,000) at a 7-day
streak and staying capped there. A missed calendar day resets the streak to 1 —
unless the player spends a shield day.

Shield days: one shield is earned per SHIELD_EARN_DAYS consecutive login days
(so a 7-day streak banks its first shield, 14 days the second, …). A shield is
spent automatically when a single missed calendar day would otherwise break the
streak; a longer absence than the shields on hand still resets it.

Streak state lives on ``amc_player`` (SteamID64), not on a character: one
account owns several characters and a login that resolves to a different
character row must not restart their streak.

Payout follows the canonical treasury-funded shape used by UBI/subsidies:
``check_treasury_floor`` -> ``send_fund_to_player_wallet`` (the ledger leg) ->
``transfer_money`` (the real in-game wallet). Nothing is paid when the floor
check fails or the transfer errors.
"""

import logging
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from django.utils import timezone

from amc.economy_homeostasis import get_activity_multiplier
from amc.mod_server import transfer_money
from amc.models import Character, Player
from amc_finance.services import check_treasury_floor, send_fund_to_player_wallet

logger = logging.getLogger("amc.login_reward")

BASE_REWARD = 10_000
MAX_REWARD = 20_000
# Streak length at which the reward reaches MAX_REWARD; longer streaks stay
# capped (a 30-day streak is not 3.4x a 7-day one).
MAX_STREAK_DAYS = 7
# One shield day is banked per this many consecutive login days.
SHIELD_EARN_DAYS = 7
REWARD_DESCRIPTION = "Daily Login Reward"


@dataclass(frozen=True)
class LoginReward:
    streak: int
    amount: int
    shields_spent: int = 0


def reward_amount_for_streak(streak: int) -> int:
    """Linear ramp from BASE_REWARD (streak 1) to MAX_REWARD (streak 7+)."""
    if streak <= 0:
        return 0
    day = min(streak, MAX_STREAK_DAYS)
    span = MAX_REWARD - BASE_REWARD
    return BASE_REWARD + span * (day - 1) // (MAX_STREAK_DAYS - 1)


def shields_available(streak: int, shields_used: int) -> int:
    """Shield days on hand: one earned per SHIELD_EARN_DAYS streak days, minus spent."""
    earned = max(0, streak) // SHIELD_EARN_DAYS
    return max(0, earned - max(0, shields_used))


def next_streak_state(
    previous_streak: int,
    last_reward_date: date | None,
    today: date,
    shields_used: int = 0,
) -> tuple[int, int]:
    """Streak and spent-shield count for a claim on *today*.

    Same day -> unchanged (the caller should already have refused the claim);
    yesterday -> +1; a short gap covered by banked shield days -> +1 with the
    skipped days' shields spent; any other earlier day (or no history) -> back
    to 1 with the shield ledger cleared.
    """
    if last_reward_date is None:
        return 1, 0
    gap = (today - last_reward_date).days
    if gap <= 0:
        return previous_streak, shields_used
    skipped = gap - 1
    if skipped == 0:
        return previous_streak + 1, shields_used
    if skipped <= shields_available(previous_streak, shields_used):
        return previous_streak + 1, shields_used + skipped
    return 1, 0


def next_streak(
    previous_streak: int, last_reward_date: date | None, today: date
) -> int:
    """Streak value for a claim on *today* (shield-aware).

    Same day -> unchanged; yesterday -> +1; a gap covered by banked shields ->
    +1; any earlier day (or no history) -> back to 1.
    """
    return next_streak_state(previous_streak, last_reward_date, today)[0]


async def claim_daily_login_reward(
    character: Character,
    player: Player,
    http_client_mod,
    today: date | None = None,
) -> LoginReward | None:
    """Claim today's reward for *player*; None when already claimed.

    ``character`` is only used for the wallet payout and the log/announcement
    name — the streak itself is account-wide. The claim is marked in the DB
    *before* paying so a concurrent login (or a retried log line) cannot pay
    twice: the conditional UPDATE only matches a row whose
    ``last_login_reward_date`` is not already today.

    Unverified players (no linked ``discord_user_id``) get nothing: no payout
    and no streak advance, so the streak only starts counting once the account
    is verified. Returning early also keeps the claim date unset, meaning a
    still-unverified player re-checks on every login rather than burning the
    day.
    """
    if not player.verified:
        return None

    today = today or timezone.localdate()
    shields_used_before = player.login_shields_used or 0
    streak, shields_used = next_streak_state(
        player.login_streak or 0,
        player.last_login_reward_date,
        today,
        shields_used_before,
    )
    shields_spent = max(0, shields_used - shields_used_before)
    base_amount = reward_amount_for_streak(streak)
    amount = int(
        Decimal(base_amount) * Decimal(str(await get_activity_multiplier()))
    )

    claimed = (
        await Player.objects.filter(unique_id=player.unique_id)
        .exclude(last_login_reward_date=today)
        .aupdate(
            login_streak=streak,
            last_login_reward_date=today,
            login_shields_used=shields_used,
        )
    )
    if not claimed:
        return None

    player.login_streak = streak
    player.last_login_reward_date = today
    player.login_shields_used = shields_used

    if amount <= 0:
        return None

    try:
        if not await check_treasury_floor(Decimal(amount)):
            logger.warning(
                "Daily login reward skipped for %s (%s): treasury below floor",
                character.name,
                player.unique_id,
            )
            return None
        await send_fund_to_player_wallet(Decimal(amount), character, REWARD_DESCRIPTION)
        await transfer_money(http_client_mod, amount, REWARD_DESCRIPTION, player.unique_id)
    except Exception:
        logger.exception(
            "Daily login reward payment failed for %s (%s)",
            character.name,
            player.unique_id,
        )
        return None

    logger.info(
        "Daily login reward: %s (%s) day %d streak, $%s%s",
        character.name,
        player.unique_id,
        streak,
        f"{amount:,}",
        f", {shields_spent} shield day(s) spent" if shields_spent else "",
    )
    return LoginReward(streak=streak, amount=amount, shields_spent=shields_spent)


def format_streak_clause(streak: int, amount: int) -> str:
    """Short chat-safe clause appended to the welcome announcement."""
    days = "day" if streak == 1 else "days"
    return f"Login streak: {streak} {days}. Daily reward: ${amount:,}."
