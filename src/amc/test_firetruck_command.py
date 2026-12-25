"""`/firetruck` — spawn a Brutus Fire Engine at the caller.

The engine arrives with its water tank loaded from a plain spawn, so the
command only has to send the asset path. VEHICLE_DATA has no entry for the
fire engine, so spawn_vehicle's label lookup cannot resolve "Brutus Fire
Engine" — these tests pin that the asset path itself is sent.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import sync_to_async

from amc.command_framework import CommandContext
from amc.commands.admin import FIRETRUCK_ASSET_PATH, cmd_firetruck
from amc.factories import CharacterFactory, PlayerFactory
from amc.models import FireDutySession, Player

PLAYER_LOC = {"X": -286981.0, "Y": 188839.0, "Z": -21812.0}


def make_ctx(player, character, player_info):
    return CommandContext(
        timestamp=None,
        character=character,
        player=player,
        http_client=MagicMock(),
        http_client_mod=MagicMock(),
        player_info=player_info,
    )


async def _make_pair():
    player = await sync_to_async(PlayerFactory)(characters=[])
    character = await sync_to_async(CharacterFactory)(player=player)
    return player, character


async def _on_duty(character):
    await FireDutySession.objects.acreate(character=character, ended_at=None)


async def _cleanup(player):
    await Player.objects.filter(unique_id=player.unique_id).adelete()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_on_duty_player_can_spawn():
    player, character = await _make_pair()
    try:
        await _on_duty(character)
        ctx = make_ctx(player, character, {"bIsAdmin": False, "Location": dict(PLAYER_LOC)})

        with patch(
            "amc.commands.admin.spawn_vehicle", new_callable=AsyncMock
        ) as m_spawn, patch("amc.mod_server.show_popup", new_callable=AsyncMock):
            await cmd_firetruck(ctx)

        m_spawn.assert_awaited_once()
    finally:
        await _cleanup(player)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_off_duty_player_cannot_spawn():
    player, character = await _make_pair()
    try:
        ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})
        ctx.reply = AsyncMock()

        with patch(
            "amc.commands.admin.spawn_vehicle", new_callable=AsyncMock
        ) as m_spawn, patch("amc.mod_server.show_popup", new_callable=AsyncMock):
            await cmd_firetruck(ctx)

        m_spawn.assert_not_awaited()
        reply = ctx.reply.await_args.args[0]
        assert "/fireduty" in reply
    finally:
        await _cleanup(player)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_missing_location_is_refused():
    player, character = await _make_pair()
    try:
        await _on_duty(character)
        ctx = make_ctx(player, character, {})

        with patch(
            "amc.commands.admin.spawn_vehicle", new_callable=AsyncMock
        ) as m_spawn, patch("amc.mod_server.show_popup", new_callable=AsyncMock):
            await cmd_firetruck(ctx)

        m_spawn.assert_not_awaited()
    finally:
        await _cleanup(player)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_spawns_fire_engine_with_a_full_water_tank():
    player, character = await _make_pair()
    try:
        await _on_duty(character)
        ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})

        with patch(
            "amc.commands.admin.spawn_vehicle", new_callable=AsyncMock
        ) as m_spawn, patch("amc.mod_server.show_popup", new_callable=AsyncMock):
            await cmd_firetruck(ctx)

        m_spawn.assert_awaited_once()
        args, kwargs = m_spawn.await_args
        assert args[1] == FIRETRUCK_ASSET_PATH
        assert kwargs["driver_guid"] == character.guid
        assert kwargs["tag"] == "firetruck"
        loc = args[2]
        assert loc["Z"] == pytest.approx(PLAYER_LOC["Z"] - 5)
        assert "extra_data" not in kwargs
    finally:
        await _cleanup(player)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_label_becomes_the_actor_tag():
    player, character = await _make_pair()
    try:
        await _on_duty(character)
        ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})

        with patch(
            "amc.commands.admin.spawn_vehicle", new_callable=AsyncMock
        ) as m_spawn, patch("amc.mod_server.show_popup", new_callable=AsyncMock):
            await cmd_firetruck(ctx, "  engine two  ")

        assert m_spawn.await_args.kwargs["tag"] == "engine two"
    finally:
        await _cleanup(player)
