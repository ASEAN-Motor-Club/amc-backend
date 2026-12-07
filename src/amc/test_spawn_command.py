"""Tests for the road-snapped ``/spawn`` command wiring."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import sync_to_async

from amc.command_framework import CommandContext
from amc.commands.admin import cmd_spawn
from amc.factories import CharacterFactory, PlayerFactory
from amc.vehicle_placement import SpawnPlacement

PLAYER_LOC = {"X": -286981.0, "Y": 188839.0, "Z": -21812.0}

ON_ROAD = SpawnPlacement(
    x=-286_000.0,
    y=188_000.0,
    z=-21_700.0,
    yaw=123.0,
    road_label="Ae-Wol_OffRoad",
    road_distance=800.0,
)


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


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_non_admin_is_noop():
    player, character = await _make_pair()
    ctx = make_ctx(player, character, {"bIsAdmin": False, "Location": dict(PLAYER_LOC)})

    with patch("amc.commands.admin.spawn_vehicle", new_callable=AsyncMock) as m_spawn, patch(
        "amc.mod_server.show_popup", new_callable=AsyncMock
    ):
        await cmd_spawn(ctx, "Kart")

    m_spawn.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_spawn_on_a_road_sends_the_explicit_road_transform():
    player, character = await _make_pair()
    ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})

    with patch(
        "amc.commands.admin.get_player",
        new_callable=AsyncMock,
        return_value={"Rotation": {"Yaw": 90.0}},
    ), patch("amc.commands.admin.load_roads", return_value=()), patch(
        "amc.commands.admin.snap_to_road", return_value=ON_ROAD
    ) as m_snap, patch(
        "amc.commands.admin.vehicle_type_for", return_value="Truck"
    ), patch(
        "amc.commands.admin.vehicle_bounds_for", return_value=MagicMock()
    ), patch("amc.commands.admin.spawn_vehicle", new_callable=AsyncMock) as m_spawn:
        await cmd_spawn(ctx, "Kart")

    m_spawn.assert_awaited_once()
    sent = m_spawn.await_args
    assert sent.args[2] == {"X": ON_ROAD.x, "Y": ON_ROAD.y, "Z": ON_ROAD.z}
    assert sent.kwargs["rotation"] == {"Roll": 0.0, "Pitch": 0.0, "Yaw": ON_ROAD.yaw}
    assert sent.kwargs["placement"] == "explicit"
    # the player's own facing is what picks the direction along the road
    assert m_snap.call_args.args[1] == 90.0


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_spawn_off_road_keeps_the_player_transform_and_does_not_mutate_it():
    player, character = await _make_pair()
    player_info = {"bIsAdmin": True, "Location": dict(PLAYER_LOC)}
    ctx = make_ctx(player, character, player_info)

    with patch(
        "amc.commands.admin.get_player",
        new_callable=AsyncMock,
        return_value={"Rotation": {"Yaw": 0.0}},
    ), patch("amc.commands.admin.load_roads", return_value=()), patch(
        "amc.commands.admin.snap_to_road", return_value=None
    ), patch(
        "amc.commands.admin.vehicle_type_for", return_value=None
    ), patch(
        "amc.commands.admin.vehicle_bounds_for", return_value=MagicMock()
    ), patch("amc.commands.admin.spawn_vehicle", new_callable=AsyncMock) as m_spawn:
        await cmd_spawn(ctx, "Kart")

    m_spawn.assert_awaited_once()
    sent = m_spawn.await_args
    assert sent.args[2] == PLAYER_LOC
    assert sent.kwargs["rotation"] == {}
    assert sent.kwargs["placement"] is None
    # player_info is a cached dict shared with the rest of the request
    assert player_info["Location"] == PLAYER_LOC


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_registered_vehicle_uses_the_road_rotation_not_the_stored_one():
    player, character = await _make_pair()
    ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})
    vehicle = MagicMock()
    vehicle.config = {
        "AssetPath": "/Game/Cars/Models/Maity/Maity.Maity_C",
        "Rotation": {"Roll": 0.0, "Pitch": 0.0, "Yaw": 45.0},
    }

    with patch(
        "amc.commands.admin.CharacterVehicle.objects.aget",
        new_callable=AsyncMock,
        return_value=vehicle,
    ), patch(
        "amc.commands.admin.get_player",
        new_callable=AsyncMock,
        return_value={"Rotation": {"Yaw": 90.0}},
    ), patch("amc.commands.admin.load_roads", return_value=()), patch(
        "amc.commands.admin.snap_to_road", return_value=ON_ROAD
    ), patch(
        "amc.commands.admin.vehicle_type_for", return_value="Truck"
    ), patch(
        "amc.commands.admin.vehicle_bounds_for", return_value=MagicMock()
    ), patch(
        "amc.commands.admin.spawn_registered_vehicle", new_callable=AsyncMock
    ) as m_spawn:
        await cmd_spawn(ctx, "17")

    m_spawn.assert_awaited_once()
    sent = m_spawn.await_args
    assert sent.kwargs["rotation"]["Yaw"] == ON_ROAD.yaw
    assert sent.kwargs["placement"] == "explicit"


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_registered_vehicle_off_road_keeps_the_z_offset():
    player, character = await _make_pair()
    ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})
    vehicle = MagicMock()
    vehicle.config = {"AssetPath": "/Game/Cars/Models/Maity/Maity.Maity_C"}

    with patch(
        "amc.commands.admin.CharacterVehicle.objects.aget",
        new_callable=AsyncMock,
        return_value=vehicle,
    ), patch(
        "amc.commands.admin.get_player",
        new_callable=AsyncMock,
        return_value={"Rotation": {"Yaw": 0.0}},
    ), patch("amc.commands.admin.load_roads", return_value=()), patch(
        "amc.commands.admin.snap_to_road", return_value=None
    ), patch(
        "amc.commands.admin.vehicle_type_for", return_value=None
    ), patch(
        "amc.commands.admin.vehicle_bounds_for", return_value=MagicMock()
    ), patch(
        "amc.commands.admin.spawn_registered_vehicle", new_callable=AsyncMock
    ) as m_spawn:
        await cmd_spawn(ctx, "17")

    sent = m_spawn.await_args
    assert sent.args[2]["Z"] == PLAYER_LOC["Z"] - 5
    assert sent.kwargs["rotation"] == {}
    assert sent.kwargs["placement"] is None


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_placement_failure_still_spawns_at_the_player():
    player, character = await _make_pair()
    ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})

    with patch(
        "amc.commands.admin.get_player",
        new_callable=AsyncMock,
        side_effect=Exception("mod API down"),
    ), patch("amc.commands.admin.load_roads", return_value=()), patch(
        "amc.commands.admin.snap_to_road", return_value=None
    ) as m_snap, patch(
        "amc.commands.admin.vehicle_type_for", return_value=None
    ), patch(
        "amc.commands.admin.vehicle_bounds_for", return_value=MagicMock()
    ), patch("amc.commands.admin.spawn_vehicle", new_callable=AsyncMock) as m_spawn:
        await cmd_spawn(ctx, "Kart")

    m_spawn.assert_awaited_once()
    assert m_spawn.await_args.args[2] == PLAYER_LOC
    assert m_snap.call_args.args[1] == 0.0


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_snap_exception_still_spawns_at_the_player():
    player, character = await _make_pair()
    ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})

    with patch(
        "amc.commands.admin.get_player",
        new_callable=AsyncMock,
        return_value={"Rotation": {"Yaw": 10.0}},
    ), patch("amc.commands.admin.load_roads", return_value=()), patch(
        "amc.commands.admin.snap_to_road", side_effect=RuntimeError("bad data")
    ), patch(
        "amc.commands.admin.vehicle_type_for", return_value="Truck"
    ), patch(
        "amc.commands.admin.vehicle_bounds_for", return_value=MagicMock()
    ), patch("amc.commands.admin.spawn_vehicle", new_callable=AsyncMock) as m_spawn:
        await cmd_spawn(ctx, "Kart")

    m_spawn.assert_awaited_once()
    assert m_spawn.await_args.args[2] == PLAYER_LOC
    assert m_spawn.await_args.kwargs["placement"] is None
