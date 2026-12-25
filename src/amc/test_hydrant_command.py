"""`/spawn_hydrant` and `/remove_hydrant` — the admin pair that places the
vanilla water pump (the only refill point a fire engine's water tank accepts).

Mirrors the fuel-pump commands: a persisted WorldObject row tagged
`hydrant_<pk>`, so `/spawn_assets` re-creates it after a restart and
`/remove_hydrant` can despawn it by tag.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import sync_to_async

from amc.command_framework import CommandContext
from amc.commands.admin import (
    cmd_remove_hydrant,
    cmd_spawn_hydrant,
)
from amc.factories import CharacterFactory, PlayerFactory
from amc.models import Player, WorldObject
from amc.spawnable_objects import PAWN_GROUND_OFFSET_UNITS, WATER_PUMP_ASSET_PATH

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


async def _cleanup(player):
    await WorldObject.objects.filter(asset_path=WATER_PUMP_ASSET_PATH).adelete()
    await Player.objects.filter(unique_id=player.unique_id).adelete()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_non_admin_cannot_spawn():
    player, character = await _make_pair()
    try:
        ctx = make_ctx(player, character, {"bIsAdmin": False, "Location": dict(PLAYER_LOC)})

        with patch(
            "amc.commands.admin.spawn_assets", new_callable=AsyncMock
        ) as m_spawn, patch("amc.mod_server.show_popup", new_callable=AsyncMock):
            await cmd_spawn_hydrant(ctx, "test hydrant")

        m_spawn.assert_not_awaited()
        assert not await WorldObject.objects.filter(
            asset_path=WATER_PUMP_ASSET_PATH
        ).aexists()
    finally:
        await _cleanup(player)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_spawn_persists_tagged_row_on_the_ground():
    player, character = await _make_pair()
    try:
        ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})

        with patch(
            "amc.commands.admin.spawn_assets", new_callable=AsyncMock
        ) as m_spawn, patch(
            "amc.commands.admin.get_player", new_callable=AsyncMock
        ) as m_gp, patch("amc.mod_server.show_popup", new_callable=AsyncMock):
            m_gp.return_value = {"Rotation": {"Roll": 0.0, "Pitch": 0.0, "Yaw": 170.0}}
            await cmd_spawn_hydrant(ctx, "  firepost north  ")

        m_spawn.assert_awaited_once()
        payload = m_spawn.await_args.args[1][0]
        assert payload["AssetPath"] == WATER_PUMP_ASSET_PATH
        assert payload["Location"]["Z"] == pytest.approx(
            PLAYER_LOC["Z"] - PAWN_GROUND_OFFSET_UNITS
        )

        row = await WorldObject.objects.filter(asset_path=WATER_PUMP_ASSET_PATH).afirst()
        assert row is not None
        assert row.tag == f"hydrant_{row.pk}"
        assert row.notes == "firepost north"
        assert row.yaw == pytest.approx(170.0)
        assert row.location_z == pytest.approx(
            PLAYER_LOC["Z"] - PAWN_GROUND_OFFSET_UNITS
        )
    finally:
        await _cleanup(player)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_spawn_without_a_name_still_works():
    """The name is a label, not an id — bare `/spawn_hydrant` must not be an error."""
    player, character = await _make_pair()
    try:
        ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})

        with patch(
            "amc.commands.admin.spawn_assets", new_callable=AsyncMock
        ), patch(
            "amc.commands.admin.get_player", new_callable=AsyncMock
        ) as m_gp, patch("amc.mod_server.show_popup", new_callable=AsyncMock):
            m_gp.return_value = {"Rotation": {"Roll": 0.0, "Pitch": 0.0, "Yaw": 0.0}}
            await cmd_spawn_hydrant(ctx)

        row = await WorldObject.objects.filter(asset_path=WATER_PUMP_ASSET_PATH).afirst()
        assert row is not None
        assert row.notes == f"Hydrant {character.name}"
        assert row.tag == f"hydrant_{row.pk}"
    finally:
        await _cleanup(player)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_remove_despawns_nearby_and_keeps_distant_hydrants():
    player, character = await _make_pair()
    try:
        near = await WorldObject.objects.acreate(
            asset_path=WATER_PUMP_ASSET_PATH,
            location_x=PLAYER_LOC["X"] + 100,  # 1 m away
            location_y=PLAYER_LOC["Y"],
            location_z=PLAYER_LOC["Z"],
            yaw=0.0,
            notes="near",
            tag="hydrant_near",
        )
        far = await WorldObject.objects.acreate(
            asset_path=WATER_PUMP_ASSET_PATH,
            location_x=PLAYER_LOC["X"] + 50_000,  # 500 m away
            location_y=PLAYER_LOC["Y"],
            location_z=PLAYER_LOC["Z"],
            yaw=0.0,
            notes="far",
            tag="hydrant_far",
        )

        ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})
        with patch(
            "amc.commands.admin.despawn_by_tag", new_callable=AsyncMock
        ) as m_despawn, patch(
            "amc.mod_server.show_popup", new_callable=AsyncMock
        ) as m_popup:
            await cmd_remove_hydrant(ctx)

        m_despawn.assert_awaited_once_with(ctx.http_client_mod, "hydrant_near")
        assert not await WorldObject.objects.filter(pk=near.pk).aexists()
        assert await WorldObject.objects.filter(pk=far.pk).aexists()
        message = m_popup.await_args.args[1]
        assert "Hydrant Removed" in message
    finally:
        await _cleanup(player)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_non_admin_cannot_remove():
    player, character = await _make_pair()
    try:
        row = await WorldObject.objects.acreate(
            asset_path=WATER_PUMP_ASSET_PATH,
            location_x=PLAYER_LOC["X"],
            location_y=PLAYER_LOC["Y"],
            location_z=PLAYER_LOC["Z"],
            yaw=0.0,
            tag="hydrant_keep",
        )
        ctx = make_ctx(player, character, {"bIsAdmin": False, "Location": dict(PLAYER_LOC)})

        with patch(
            "amc.commands.admin.despawn_by_tag", new_callable=AsyncMock
        ) as m_despawn:
            await cmd_remove_hydrant(ctx)

        m_despawn.assert_not_awaited()
        assert await WorldObject.objects.filter(pk=row.pk).aexists()
    finally:
        await _cleanup(player)
