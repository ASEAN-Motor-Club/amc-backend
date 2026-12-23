"""Tests for the BeamMP status board cog.

No DB needed: the cog only queries the BeamMP server and edits one Discord
message in place.
"""

from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from amc_cogs.beammp_status import BOARD_FOOTER, BeamMPStatusCog


class _History:
    def __init__(self, messages):
        self.messages = messages

    def __aiter__(self):
        return self._iter()

    async def _iter(self):
        for message in self.messages:
            yield message


def _cog():
    bot = MagicMock()
    bot.user = object()
    return BeamMPStatusCog(bot, beammp_channel_id=123)


def _info(**overrides):
    info = {
        "players": 2,
        "max_players": 20,
        "player_names": ["Alice", "Bob"],
        "name": "AMC BeamNG",
        "map": "west_coast_usa",
        "description": "",
        "version": "3.9.3",
        "mods": ["/BeamComp"],
        "mods_total": 1,
    }
    info.update(overrides)
    return info


def _bot_message(footer, user, title="AMC BeamNG"):
    message = MagicMock()
    message.id = 900
    message.author = user
    embed = MagicMock()
    embed.title = title
    embed.footer.text = footer
    message.embeds = [embed]
    message.edit = AsyncMock()
    message.delete = AsyncMock()
    return message


def test_build_embed_matches_board_layout():
    embed = _cog()._build_embed(_info())
    fields = {field.name: field.value for field in embed.fields}
    assert embed.title == "AMC BeamNG"
    assert embed.footer.text == BOARD_FOOTER
    assert fields["Player Count"] == "2/20"
    assert fields["Players"].split("\n") == ["Alice", "Bob"]
    assert fields["Map"] == "west_coast_usa"
    assert fields["Version"] == "3.9.3"
    assert fields["Mods"] == "1"


def test_build_embed_no_players():
    embed = _cog()._build_embed(_info(players=0, player_names=[]))
    fields = {field.name: field.value for field in embed.fields}
    assert fields["Player Count"] == "0/20"
    assert fields["Players"] == "No players online"


@pytest.mark.asyncio
async def test_upsert_edits_only_own_board_message():
    cog = _cog()
    other_board = _bot_message("Updated every 30 seconds", "someone-else")
    own_board = _bot_message(BOARD_FOOTER, cog.bot.user)
    channel = MagicMock()
    channel.history.return_value = _History([other_board, own_board])
    embed = cog._build_embed(_info())

    await cog._upsert_message(channel, embed)

    assert cog.last_embed_message is own_board
    own_board.edit.assert_awaited_once_with(embed=embed)
    other_board.edit.assert_not_called()
    channel.send.assert_not_called()


@pytest.mark.asyncio
async def test_upsert_prunes_duplicate_boards_on_adopt():
    cog = _cog()
    newest = _bot_message(BOARD_FOOTER, cog.bot.user)
    older = _bot_message(BOARD_FOOTER, cog.bot.user)
    channel = MagicMock()
    channel.history.return_value = _History([newest, older])
    embed = cog._build_embed(_info())

    await cog._upsert_message(channel, embed)

    assert cog.last_embed_message is newest
    newest.edit.assert_awaited_once()
    newest.delete.assert_not_called()
    older.delete.assert_awaited_once()
    channel.send.assert_not_called()


@pytest.mark.asyncio
async def test_upsert_does_not_repost_on_transient_http_error():
    cog = _cog()
    board = _bot_message(BOARD_FOOTER, cog.bot.user)
    board.edit = AsyncMock(
        side_effect=discord.DiscordServerError(MagicMock(), "upstream")
    )
    cog.last_embed_message = board
    channel = MagicMock()
    embed = cog._build_embed(_info())

    await cog._upsert_message(channel, embed)

    assert cog.last_embed_message is board
    channel.send.assert_not_called()


@pytest.mark.asyncio
async def test_upsert_reposts_when_board_was_deleted():
    cog = _cog()
    board = _bot_message(BOARD_FOOTER, cog.bot.user)
    board.edit = AsyncMock(
        side_effect=discord.NotFound(MagicMock(status=404, reason="Not Found"), "")
    )
    cog.last_embed_message = board
    channel = MagicMock()
    sent = MagicMock()
    channel.send = AsyncMock(return_value=sent)
    embed = cog._build_embed(_info())

    await cog._upsert_message(channel, embed)

    assert cog.last_embed_message is sent
    channel.send.assert_awaited_once_with(embed=embed)


@pytest.mark.asyncio
async def test_upsert_sends_new_message_when_none_exists():
    cog = _cog()
    channel = MagicMock()
    channel.history.return_value = _History([])
    sent = MagicMock()
    channel.send = AsyncMock(return_value=sent)
    embed = cog._build_embed(_info())

    await cog._upsert_message(channel, embed)

    assert cog.last_embed_message is sent
    channel.send.assert_awaited_once_with(embed=embed)
