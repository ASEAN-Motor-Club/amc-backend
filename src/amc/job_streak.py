"""Account-level 'one delivery job a day' streak.

Recorded at the authoritative fulfilment hook only; partial/expired-job
payouts do not count. One calendar day (Asia/Bangkok) per player via a
conditional UPDATE, so a second job the same day cannot advance the streak.
"""

import asyncio
import logging
from datetime import date

from django.utils import timezone

from amc.game_server import announce
from amc.models import Character, Player

logger = logging.getLogger("amc.job_streak")

MILESTONE_DAYS = {3, 7, 14, 30}
ANNOUNCE_COLOR = "90EE90"  # matches the existing job-completion announcement


def next_job_streak(
    previous_streak: int, last_completion_date: date | None, today: date
) -> int:
    if last_completion_date is None:
        return 1
    gap = (today - last_completion_date).days
    if gap <= 0:
        return previous_streak
    return previous_streak + 1 if gap == 1 else 1


def is_milestone(streak: int) -> bool:
    return streak in MILESTONE_DAYS or (streak >= 30 and streak % 30 == 0)


async def record_job_completions(
    character_ids: list[int], http_client, today: date | None = None
) -> dict[int, int]:
    """Advance streaks for the players behind *character_ids*.

    Returns {character_id: new_streak} for contributors who advanced today,
    so the caller can append a clause to its existing completion message.
    """
    today = today or timezone.localdate()
    characters = [
        c
        async for c in Character.objects.filter(id__in=character_ids).only(
            "id", "name", "player_id"
        )
    ]
    # One entry per account; keep a display name from its contributing char.
    by_player: dict[int, tuple[int, str]] = {}
    for c in characters:
        if c.player_id:
            by_player.setdefault(c.player_id, (c.id, c.name))

    advanced: dict[int, int] = {}
    for steam_id, (char_id, display_name) in by_player.items():
        player = await Player.objects.filter(unique_id=steam_id).afirst()
        if player is None:
            continue
        streak = next_job_streak(
            player.job_streak or 0, player.last_job_streak_date, today
        )
        updated = (
            await Player.objects.filter(unique_id=steam_id)
            .exclude(last_job_streak_date=today)
            .aupdate(
                job_streak=streak,
                last_job_streak_date=today,
                longest_job_streak=max(player.longest_job_streak or 0, streak),
            )
        )
        if not updated:
            continue  # already counted today (or a racing update won)
        advanced[char_id] = streak
        if is_milestone(streak):
            asyncio.create_task(
                announce(
                    f"{display_name} has completed a delivery job "
                    f"{streak} days in a row!",
                    http_client,
                    color=ANNOUNCE_COLOR,
                )
            )
    return advanced
