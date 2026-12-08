"""Regression: restock chat lines carry the tagged display name.

The game prints a restock line with the character's DISPLAY name, which the
backend decorates via ``amc.player_tags.build_display_name`` — e.g.
``[CHAT] [G37L17] yuyou has restocked depot Ryza Motorworks`` (G37 = gov
level, L17 = login streak). Before this fix the handler compared that string
verbatim against the roster's bare name and raised "Player not found", so
every restock by a tagged player was dropped along with its subsidy
(live symptom 2026-12-08: zero PlayerRestockDepotLog rows for four days while
the game log carried 44 restock lines).
"""

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.utils import timezone

from amc.models import (
    Character,
    Player,
    PlayerRestockDepotLog,
    PlayerStatusLog,
    ServerLog,
)
from amc.server_logs import PlayerRestockedDepotLogEvent
from amc.tasks import _resolve_restock_player, process_log_event

# Bare account names, as the player roster reports them.
ROSTER = [
    ("76561198039953945", {"name": "yuyou"}),
    ("76561198000000001", {"name": "Jexpor"}),
]


@pytest.mark.parametrize(
    "chat_name, expected_id",
    [
        ("yuyou", "76561198039953945"),
        ("[G37L17] yuyou", "76561198039953945"),
        ("[G36L13] yuyou", "76561198039953945"),
        ("[M] Jexpor", "76561198000000001"),
        ("Jexpor", "76561198000000001"),
        ("[L11] Squish", None),
        ("", None),
    ],
)
def test_resolve_restock_player_strips_display_tags(chat_name, expected_id):
    assert _resolve_restock_player(chat_name, ROSTER) == expected_id


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_tagged_restock_line_records_log_row():
    """A tagged chat name must still produce a PlayerRestockDepotLog row."""
    unique_id = 76561190000123456
    try:
        player = await Player.objects.acreate(unique_id=unique_id)
        character = await Character.objects.acreate(
            name="yuyou", player=player, guid="tag-test-guid"
        )
        await PlayerStatusLog.objects.acreate(
            character=character,
            host="test",
            timespan=(
                timezone.now() - timedelta(hours=1),
                timezone.now() + timedelta(hours=1),
            ),
        )
        server_log = await ServerLog.objects.acreate(
            timestamp=timezone.now(), log_path="path", text="test"
        )

        event = PlayerRestockedDepotLogEvent(
            timestamp=server_log.timestamp,
            player_name="[G37L17] yuyou",
            depot_name="depot Ryza Motorworks",
        )
        roster = AsyncMock(return_value=[(str(unique_id), {"name": "yuyou"})])
        with patch("amc.tasks.get_players", roster):
            # No startup_time in ctx => is_current_event False, so this test
            # never touches the treasury / wallet transfer path.
            await process_log_event(event, http_client=MagicMock(), ctx={})

        assert await PlayerRestockDepotLog.objects.filter(
            character=character, depot_name="depot Ryza Motorworks"
        ).aexists()
    finally:
        await Player.objects.filter(unique_id=unique_id).adelete()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_untagged_name_still_resolves():
    """The bare-name path must keep working (non-tagged players unchanged)."""
    unique_id = 76561190000654321
    try:
        player = await Player.objects.acreate(unique_id=unique_id)
        character = await Character.objects.acreate(
            name="plainplayer", player=player, guid="plain-test-guid"
        )
        await PlayerStatusLog.objects.acreate(
            character=character,
            host="test",
            timespan=(
                timezone.now() - timedelta(hours=1),
                timezone.now() + timedelta(hours=1),
            ),
        )
        server_log = await ServerLog.objects.acreate(
            timestamp=timezone.now(), log_path="path", text="test"
        )

        event = PlayerRestockedDepotLogEvent(
            timestamp=server_log.timestamp,
            player_name="plainplayer",
            depot_name="depot Depot",
        )
        roster = AsyncMock(return_value=[(str(unique_id), {"name": "plainplayer"})])
        with patch("amc.tasks.get_players", roster):
            await process_log_event(event, http_client=MagicMock(), ctx={})

        assert await PlayerRestockDepotLog.objects.filter(
            character=character, depot_name="depot Depot"
        ).aexists()
    finally:
        await Player.objects.filter(unique_id=unique_id).adelete()
