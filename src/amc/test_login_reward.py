"""Tests for the account-wide daily login reward (amc.login_reward).

The streak is keyed by SteamID64 (Player), not by character — one Steam
account owns several characters and a login resolving to a different one must
not restart the streak.

Async-ORM writes run outside pytest-django's per-test transaction in this
suite, so every DB test deletes its own players (cascade removes characters).
"""

from datetime import date, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from django.utils import timezone

from amc.login_reward import (
    BASE_REWARD,
    MAX_REWARD,
    claim_daily_login_reward,
    format_streak_clause,
    next_streak,
    next_streak_state,
    reward_amount_for_streak,
    shields_available,
)
from amc.models import Character, Player
from amc.tasks import get_welcome_message

DAY_ONE = date(2026, 11, 10)


async def _cleanup_players(*unique_ids: int) -> None:
    await Player.objects.filter(unique_id__in=list(unique_ids)).adelete()


async def _make_character(
    unique_id: int, **player_fields
) -> tuple[Player, Character]:
    # These tests exercise the reward, not the verification gate: give the
    # account a linked Discord id by default. The gate has its own test below.
    player_fields.setdefault("discord_user_id", unique_id)
    player = await Player.objects.acreate(unique_id=unique_id, **player_fields)
    character = await Character.objects.acreate(
        name=f"Login{unique_id}", player=player, guid=f"guid{unique_id}"
    )
    return player, character


@pytest.fixture(autouse=True)
def _neutral_activity():
    """Existing tests pin the unscaled ramp; default the activity term to 1."""
    with patch(
        "amc.login_reward.get_activity_multiplier",
        new_callable=AsyncMock,
        return_value=1.0,
    ):
        yield


# ---------------------------------------------------------------------------
# Pure math
# ---------------------------------------------------------------------------


def test_reward_amount_ramp():
    assert reward_amount_for_streak(0) == 0
    assert reward_amount_for_streak(1) == BASE_REWARD == 50_000
    assert reward_amount_for_streak(2) == 58_333
    assert reward_amount_for_streak(3) == 66_666
    assert reward_amount_for_streak(4) == 75_000
    assert reward_amount_for_streak(5) == 83_333
    assert reward_amount_for_streak(6) == 91_666
    assert reward_amount_for_streak(7) == MAX_REWARD == 100_000
    # Capped past the 7-day mark.
    assert reward_amount_for_streak(30) == MAX_REWARD


def test_next_streak_transitions():
    assert next_streak(0, None, DAY_ONE) == 1
    # Same day: unchanged (claim is refused separately).
    assert next_streak(4, DAY_ONE, DAY_ONE) == 4
    # Consecutive day: +1.
    assert next_streak(4, DAY_ONE, DAY_ONE + timedelta(days=1)) == 5
    # Missed a day: reset.
    assert next_streak(4, DAY_ONE, DAY_ONE + timedelta(days=2)) == 1
    # Clock skew (claim dated in the future): unchanged, not resettable.
    assert next_streak(4, DAY_ONE, DAY_ONE - timedelta(days=1)) == 4


def test_streak_clause_singular_and_plural():
    assert "1 day" in format_streak_clause(1, 50_000)
    assert "3 days" in format_streak_clause(3, 66_666)
    assert "$66,666" in format_streak_clause(3, 66_666)


# ---------------------------------------------------------------------------
# Shield days
# ---------------------------------------------------------------------------


def test_shield_earned_every_seven_streak_days():
    assert shields_available(0, 0) == 0
    assert shields_available(6, 0) == 0
    assert shields_available(7, 0) == 1
    assert shields_available(13, 0) == 1
    assert shields_available(14, 0) == 2
    # Spent shields are deducted from the earned total.
    assert shields_available(14, 1) == 1
    assert shields_available(14, 5) == 0


def test_shield_day_covers_one_missed_day():
    day_two = DAY_ONE + timedelta(days=2)
    assert next_streak_state(7, DAY_ONE, day_two, 0) == (8, 1)
    # The streak keeps growing from the covered gap, not restarting.
    assert next_streak(7, DAY_ONE, day_two) == 8


def test_shield_does_not_cover_two_missed_days():
    day_three = DAY_ONE + timedelta(days=3)
    assert next_streak_state(7, DAY_ONE, day_three, 0) == (1, 0)


def test_two_shields_cover_two_missed_days():
    day_three = DAY_ONE + timedelta(days=3)
    assert next_streak_state(14, DAY_ONE, day_three, 0) == (15, 2)


def test_no_shield_below_seven_days_resets():
    assert next_streak_state(6, DAY_ONE, DAY_ONE + timedelta(days=2), 0) == (1, 0)


# ---------------------------------------------------------------------------
# Claim flow
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_first_claim_pays_base_and_sets_day_one():
    try:
        player, character = await _make_character(910001)
        transfer = AsyncMock()
        with (
            patch("amc.login_reward.check_treasury_floor", AsyncMock(return_value=True)),
            patch("amc.login_reward.send_fund_to_player_wallet", AsyncMock()),
            patch("amc.login_reward.transfer_money", transfer),
        ):
            reward = await claim_daily_login_reward(
                character, player, MagicMockSession(), today=DAY_ONE
            )

        assert reward is not None
        assert (reward.streak, reward.amount) == (1, 50_000)
        transfer.assert_awaited_once()
        assert transfer.await_args.args[1] == 50_000
        assert transfer.await_args.args[2] == "Daily Login Reward"

        stored = await Player.objects.aget(unique_id=910001)
        assert stored.login_streak == 1
        assert stored.last_login_reward_date == DAY_ONE
    finally:
        await _cleanup_players(910001)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_unverified_player_gets_no_reward_or_streak():
    """No linked discord_user_id -> no payout, no streak, date stays unset."""
    try:
        player, character = await _make_character(910020, discord_user_id=None)
        transfer = AsyncMock()
        with (
            patch("amc.login_reward.check_treasury_floor", AsyncMock(return_value=True)),
            patch("amc.login_reward.send_fund_to_player_wallet", AsyncMock()),
            patch("amc.login_reward.transfer_money", transfer),
        ):
            reward = await claim_daily_login_reward(
                character, player, MagicMockSession(), today=DAY_ONE
            )

        assert reward is None
        assert transfer.await_count == 0
        stored = await Player.objects.aget(unique_id=910020)
        assert stored.login_streak == 0
        assert stored.last_login_reward_date is None
    finally:
        await _cleanup_players(910020)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_login_reward_scales_with_activity():
    try:
        player, character = await _make_character(910010)
        transfer = AsyncMock()
        with (
            patch("amc.login_reward.check_treasury_floor", AsyncMock(return_value=True)),
            patch("amc.login_reward.send_fund_to_player_wallet", AsyncMock()),
            patch("amc.login_reward.transfer_money", transfer),
            patch(
                "amc.login_reward.get_activity_multiplier",
                new_callable=AsyncMock,
                return_value=0.5,
            ),
        ):
            reward = await claim_daily_login_reward(
                character, player, MagicMockSession(), today=DAY_ONE
            )

        assert reward is not None
        assert (reward.streak, reward.amount) == (1, 25_000)
        assert transfer.await_args.args[1] == 25_000
    finally:
        await _cleanup_players(910010)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_second_login_same_day_pays_nothing():
    try:
        player, character = await _make_character(910002)
        transfer = AsyncMock()
        with (
            patch("amc.login_reward.check_treasury_floor", AsyncMock(return_value=True)),
            patch("amc.login_reward.send_fund_to_player_wallet", AsyncMock()),
            patch("amc.login_reward.transfer_money", transfer),
        ):
            first = await claim_daily_login_reward(
                character, player, MagicMockSession(), today=DAY_ONE
            )
            second = await claim_daily_login_reward(
                character, player, MagicMockSession(), today=DAY_ONE
            )

        assert first is not None
        assert second is None
        assert transfer.await_count == 1
    finally:
        await _cleanup_players(910002)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_consecutive_day_increments_payout():
    try:
        player, character = await _make_character(
            910003, login_streak=1, last_login_reward_date=DAY_ONE
        )
        transfer = AsyncMock()
        with (
            patch("amc.login_reward.check_treasury_floor", AsyncMock(return_value=True)),
            patch("amc.login_reward.send_fund_to_player_wallet", AsyncMock()),
            patch("amc.login_reward.transfer_money", transfer),
        ):
            reward = await claim_daily_login_reward(
                character, player, MagicMockSession(), today=DAY_ONE + timedelta(days=1)
            )

        assert reward is not None
        assert (reward.streak, reward.amount) == (2, 58_333)
        assert transfer.await_args.args[1] == 58_333
    finally:
        await _cleanup_players(910003)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_missed_day_resets_streak():
    try:
        player, character = await _make_character(
            910004, login_streak=6, last_login_reward_date=DAY_ONE
        )
        with (
            patch("amc.login_reward.check_treasury_floor", AsyncMock(return_value=True)),
            patch("amc.login_reward.send_fund_to_player_wallet", AsyncMock()),
            patch("amc.login_reward.transfer_money", AsyncMock()),
        ):
            reward = await claim_daily_login_reward(
                character, player, MagicMockSession(), today=DAY_ONE + timedelta(days=2)
            )

        assert reward is not None
        assert (reward.streak, reward.amount) == (1, 50_000)
        stored = await Player.objects.aget(unique_id=910004)
        assert stored.login_streak == 1
    finally:
        await _cleanup_players(910004)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_shield_day_keeps_streak_alive():
    """One missed day with a banked shield continues the streak and spends it."""
    try:
        player, character = await _make_character(
            910020,
            login_streak=7,
            last_login_reward_date=DAY_ONE,
            login_shields_used=0,
        )
        transfer = AsyncMock()
        with (
            patch("amc.login_reward.check_treasury_floor", AsyncMock(return_value=True)),
            patch("amc.login_reward.send_fund_to_player_wallet", AsyncMock()),
            patch("amc.login_reward.transfer_money", transfer),
        ):
            reward = await claim_daily_login_reward(
                character, player, MagicMockSession(), today=DAY_ONE + timedelta(days=2)
            )

        assert reward is not None
        assert (reward.streak, reward.shields_spent) == (8, 1)
        stored = await Player.objects.aget(unique_id=910020)
        assert stored.login_streak == 8
        assert stored.login_shields_used == 1
        # The shield is gone: 8 // 7 - 1 = 0 left.
        assert shields_available(stored.login_streak, stored.login_shields_used) == 0
    finally:
        await _cleanup_players(910020)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_shield_cannot_cover_a_longer_absence():
    """A gap wider than the shields on hand still resets the streak."""
    try:
        player, character = await _make_character(
            910021,
            login_streak=7,
            last_login_reward_date=DAY_ONE,
            login_shields_used=0,
        )
        transfer = AsyncMock()
        with (
            patch("amc.login_reward.check_treasury_floor", AsyncMock(return_value=True)),
            patch("amc.login_reward.send_fund_to_player_wallet", AsyncMock()),
            patch("amc.login_reward.transfer_money", transfer),
        ):
            reward = await claim_daily_login_reward(
                character, player, MagicMockSession(), today=DAY_ONE + timedelta(days=3)
            )

        assert reward is not None
        assert (reward.streak, reward.shields_spent) == (1, 0)
        stored = await Player.objects.aget(unique_id=910021)
        assert (stored.login_streak, stored.login_shields_used) == (1, 0)
    finally:
        await _cleanup_players(910021)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_streak_follows_account_across_characters():
    """A login on a second character of the same SteamID64 continues the streak.

    This is the regression behind a player being told "Login streak: 1 day"
    after their login was resolved to an old duplicate character row.
    """
    try:
        player = await Player.objects.acreate(
            unique_id=910007, discord_user_id=910007
        )
        first = await Character.objects.acreate(
            name="First", player=player, guid="guid910007a"
        )
        second = await Character.objects.acreate(
            name="Second", player=player, guid="guid910007b"
        )
        transfer = AsyncMock()
        with (
            patch("amc.login_reward.check_treasury_floor", AsyncMock(return_value=True)),
            patch("amc.login_reward.send_fund_to_player_wallet", AsyncMock()),
            patch("amc.login_reward.transfer_money", transfer),
        ):
            day_one = await claim_daily_login_reward(
                first, player, MagicMockSession(), today=DAY_ONE
            )
            day_two = await claim_daily_login_reward(
                second, player, MagicMockSession(), today=DAY_ONE + timedelta(days=1)
            )
            # A same-day retry on a THIRD character still cannot double-pay.
            retry = await claim_daily_login_reward(
                first, player, MagicMockSession(), today=DAY_ONE + timedelta(days=1)
            )

        assert (day_one.streak, day_one.amount) == (1, 50_000)
        assert (day_two.streak, day_two.amount) == (2, 58_333)
        assert retry is None
        assert transfer.await_count == 2
        stored = await Player.objects.aget(unique_id=910007)
        assert stored.login_streak == 2
        assert stored.last_login_reward_date == DAY_ONE + timedelta(days=1)
    finally:
        await _cleanup_players(910007)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_treasury_floor_blocks_payment():
    try:
        player, character = await _make_character(910005)
        transfer = AsyncMock()
        ledger = AsyncMock()
        with (
            patch("amc.login_reward.check_treasury_floor", AsyncMock(return_value=False)),
            patch("amc.login_reward.send_fund_to_player_wallet", ledger),
            patch("amc.login_reward.transfer_money", transfer),
        ):
            reward = await claim_daily_login_reward(
                character, player, MagicMockSession(), today=DAY_ONE
            )

        assert reward is None
        transfer.assert_not_awaited()
        ledger.assert_not_awaited()
        # The day still counts as claimed: no retry storm, no double pay.
        stored = await Player.objects.aget(unique_id=910005)
        assert stored.last_login_reward_date == DAY_ONE
    finally:
        await _cleanup_players(910005)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_transfer_failure_does_not_raise():
    try:
        player, character = await _make_character(910006)
        with (
            patch("amc.login_reward.check_treasury_floor", AsyncMock(return_value=True)),
            patch("amc.login_reward.send_fund_to_player_wallet", AsyncMock()),
            patch(
                "amc.login_reward.transfer_money",
                AsyncMock(side_effect=Exception("Failed to transfer money")),
            ),
        ):
            reward = await claim_daily_login_reward(
                character, player, MagicMockSession(), today=DAY_ONE
            )

        assert reward is None
    finally:
        await _cleanup_players(910006)


# ---------------------------------------------------------------------------
# Welcome announcement
# ---------------------------------------------------------------------------


def test_welcome_message_includes_streak():
    message, is_new = get_welcome_message(
        "Racer",
        False,
        last_online=timezone.now() - timedelta(days=2),
        login_streak=3,
        reward_amount=66_666,
    )
    assert message is not None
    assert "Welcome back Racer!" in message
    assert "Login streak: 3 days" in message
    assert "$66,666" in message
    assert is_new is False


def test_quick_relog_still_announces_streak():
    """A second login minutes later on a NEW day still announces the streak."""
    message, _ = get_welcome_message(
        "Racer",
        False,
        last_online=timezone.now() - timedelta(minutes=20),
        login_streak=2,
        reward_amount=58_333,
    )
    assert message is not None
    assert "2 days" in message


def test_quick_relog_without_reward_stays_quiet():
    message, _ = get_welcome_message(
        "Racer", False, last_online=timezone.now() - timedelta(minutes=20)
    )
    assert message is None


def test_new_player_welcome_carries_day_one_streak():
    message, is_new = get_welcome_message(
        "Newbie", True, login_streak=1, reward_amount=50_000
    )
    assert is_new is True
    assert message is not None
    assert "Welcome Newbie!" in message
    assert "Login streak: 1 day" in message


class MagicMockSession:
    """Stand-in for the mod HTTP session; transfer_money is patched in tests."""

    def post(self, *args, **kwargs):  # pragma: no cover - never reached
        raise AssertionError("transfer_money must be patched in these tests")
