"""Tests for the account-level job-completion streak (amc.job_streak).

The streak is keyed by SteamID64 (Player), not by character — several
characters of one account can contribute across days and keep one streak.

Async-ORM writes run outside pytest-django's per-test transaction in this
suite, so every DB test deletes its own rows in a finally block.
"""

from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from amc.job_streak import (
    ANNOUNCE_COLOR,
    is_milestone,
    next_job_streak,
    record_job_completions,
)
from amc.models import Character, Player

DAY_ONE = date(2026, 11, 10)
DAY_TWO = DAY_ONE + timedelta(days=1)
DAY_THREE = DAY_ONE + timedelta(days=2)


async def _cleanup_players(*unique_ids: int) -> None:
    await Player.objects.filter(unique_id__in=list(unique_ids)).adelete()


async def _make_character(
    unique_id: int, name: str, **player_fields
) -> tuple[Player, Character]:
    player = await Player.objects.acreate(unique_id=unique_id, **player_fields)
    character = await Character.objects.acreate(
        name=name, player=player, guid=f"guid{unique_id}-{name}"
    )
    return player, character


# ---------------------------------------------------------------------------
# Pure math
# ---------------------------------------------------------------------------


def test_next_job_streak_transitions():
    assert next_job_streak(0, None, DAY_ONE) == 1
    assert next_job_streak(5, DAY_ONE, DAY_TWO) == 6
    # Same day: a second completion cannot advance the streak.
    assert next_job_streak(5, DAY_ONE, DAY_ONE) == 5
    # Missed day: reset.
    assert next_job_streak(5, DAY_ONE, DAY_THREE) == 1
    # Clock skew: never rewind the streak.
    assert next_job_streak(5, DAY_TWO, DAY_ONE) == 5


def test_is_milestone():
    for streak in (3, 7, 14, 30, 60):
        assert is_milestone(streak)
    for streak in (4, 29, 31):
        assert not is_milestone(streak)


# ---------------------------------------------------------------------------
# Recorder
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_streak_follows_account_across_characters():
    """Different characters of one SteamID64 share a single account streak."""
    try:
        player = await Player.objects.acreate(unique_id=930001)
        first = await Character.objects.acreate(
            name="First", player=player, guid="guid930001a"
        )
        second = await Character.objects.acreate(
            name="Second", player=player, guid="guid930001b"
        )
        announce_mock = AsyncMock()
        with patch("amc.job_streak.announce", announce_mock):
            day_one = await record_job_completions(
                [first.id], MagicMock(), today=DAY_ONE
            )
            day_two = await record_job_completions(
                [second.id], MagicMock(), today=DAY_TWO
            )

        assert day_one == {first.id: 1}
        assert day_two == {second.id: 2}
        stored = await Player.objects.aget(unique_id=930001)
        assert (stored.job_streak, stored.last_job_streak_date) == (2, DAY_TWO)
        assert stored.longest_job_streak == 2
        announce_mock.assert_not_awaited()
    finally:
        await _cleanup_players(930001)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_second_job_same_day_is_noop():
    try:
        _, character = await _make_character(
            930002,
            "Twice",
            job_streak=2,
            last_job_streak_date=DAY_ONE - timedelta(days=1),
        )
        announce_mock = AsyncMock()
        spawned: list = []

        def _capture(coro):
            spawned.append(coro)

        with (
            patch("amc.job_streak.announce", announce_mock),
            patch("amc.job_streak.asyncio.create_task", new=_capture),
        ):
            first = await record_job_completions(
                [character.id], MagicMock(), today=DAY_ONE
            )
            second = await record_job_completions(
                [character.id], MagicMock(), today=DAY_ONE
            )
            for coro in spawned:
                await coro

        assert first == {character.id: 3}
        assert second == {}
        stored = await Player.objects.aget(unique_id=930002)
        assert (stored.job_streak, stored.longest_job_streak) == (3, 3)
        # Day 3 is a milestone: announced once for the first job, never again
        # for the second completion on the same day.
        announce_mock.assert_awaited_once()
    finally:
        await _cleanup_players(930002)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_missed_day_resets_but_keeps_longest():
    try:
        _, character = await _make_character(
            930003,
            "Missed",
            job_streak=5,
            last_job_streak_date=DAY_ONE,
            longest_job_streak=9,
        )
        with patch("amc.job_streak.announce", AsyncMock()):
            advanced = await record_job_completions(
                [character.id], MagicMock(), today=DAY_THREE
            )

        assert advanced == {character.id: 1}
        stored = await Player.objects.aget(unique_id=930003)
        assert stored.job_streak == 1
        assert stored.last_job_streak_date == DAY_THREE
        assert stored.longest_job_streak == 9
    finally:
        await _cleanup_players(930003)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_day_seven_announces_milestone():
    """The milestone announcement goes to the game API client with green."""
    try:
        _, character = await _make_character(
            930004,
            "Seven",
            job_streak=6,
            last_job_streak_date=DAY_ONE,
        )
        client = MagicMock()
        announce_mock = AsyncMock()
        spawned: list = []

        def _capture(coro):
            spawned.append(coro)

        with (
            patch("amc.job_streak.announce", announce_mock),
            patch("amc.job_streak.asyncio.create_task", new=_capture),
        ):
            advanced = await record_job_completions(
                [character.id], client, today=DAY_TWO
            )
            for coro in spawned:
                await coro

        assert advanced == {character.id: 7}
        announce_mock.assert_awaited_once_with(
            "Seven has completed a delivery job 7 days in a row!",
            client,
            color=ANNOUNCE_COLOR,
        )
    finally:
        await _cleanup_players(930004)
