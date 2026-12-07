"""/display + /undisplay: per-character display cap and row marking.

Rows are created for real (async ORM writes bypass the pytest-django
transaction, so every test cleans up its own Player/Character/Vehicle rows);
only the mod HTTP calls are mocked.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import sync_to_async
from django.contrib.gis.geos import Point

from amc.command_framework import CommandContext, registry
from amc.factories import CharacterFactory, PlayerFactory
from amc.models import Character, CharacterVehicle, Player

DISPLAY_CONFIG = {
    "VehicleName": "Hana Pickup",
    "AssetPath": "/Game/Vehicles/HanaPickup.HanaPickup_C",
    "Parts": [],
    "Location": {"X": 1.0, "Y": 2.0, "Z": 3.0},
    "Rotation": {},
}


def make_ctx(player, character, player_info=None):
    return CommandContext(
        timestamp=None,
        character=character,
        player=player,
        http_client=MagicMock(),
        http_client_mod=MagicMock(),
        player_info=player_info if player_info is not None else {"bIsAdmin": False},
    )


async def _make_player(displayer=False):
    player = await sync_to_async(PlayerFactory)(characters=[])
    if displayer:
        player.displayer = True
        await player.asave(update_fields=["displayer"])
    character = await sync_to_async(CharacterFactory)(player=player)
    return player, character


async def _make_vehicle(character, vehicle_id=1, **overrides):
    return await CharacterVehicle.objects.acreate(
        character=character,
        vehicle_id=vehicle_id,
        config=dict(DISPLAY_CONFIG),
        location=Point(
            DISPLAY_CONFIG["Location"]["X"],
            DISPLAY_CONFIG["Location"]["Y"],
            DISPLAY_CONFIG["Location"]["Z"],
            srid=0,
        ),
        **overrides,
    )


async def _cleanup(player):
    await CharacterVehicle.objects.filter(
        character__player_id=player.unique_id
    ).adelete()
    await Character.objects.filter(player_id=player.unique_id).adelete()
    await Player.objects.filter(unique_id=player.unique_id).adelete()


def _popups(m_popup):
    return [call.args[1] for call in m_popup.await_args_list]


def _patched_mod():
    return (
        patch("amc.commands.display.register_player_vehicles", new_callable=AsyncMock),
        patch("amc.commands.display.despawn_player_vehicle", new_callable=AsyncMock),
        patch("amc.commands.display.despawn_by_tag", new_callable=AsyncMock),
        patch("amc.commands.display.spawn_registered_vehicle", new_callable=AsyncMock),
        patch("amc.mod_server.show_popup", new_callable=AsyncMock),
    )


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_requires_admin_or_displayer():
    from amc.commands.display import cmd_display

    player, character = await _make_player()
    try:
        ctx = make_ctx(player, character)
        p_reg, p_dp, p_tag, p_spawn, p_popup = _patched_mod()
        with p_reg as m_reg, p_dp as m_dp, p_tag, p_spawn as m_spawn, p_popup as m_popup:
            await cmd_display(ctx)

        m_reg.assert_not_awaited()
        m_dp.assert_not_awaited()
        m_spawn.assert_not_awaited()
        assert "display artists" in _popups(m_popup)[0]
    finally:
        await _cleanup(player)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_displayer_flag_grants_access():
    from amc.commands.display import cmd_display

    player, character = await _make_player(displayer=True)
    try:
        ctx = make_ctx(player, character)
        p_reg, p_dp, p_tag, p_spawn, p_popup = _patched_mod()
        with p_reg as m_reg, p_dp, p_tag, p_spawn, p_popup as m_popup:
            m_reg.return_value = []
            await cmd_display(ctx)

        m_reg.assert_awaited_once()
        assert "Sit in the vehicle" in _popups(m_popup)[0]
    finally:
        await _cleanup(player)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_marks_one_display_and_spawns_non_drivable_copy():
    from amc.commands.display import cmd_display

    player, character = await _make_player(displayer=True)
    vehicle = await _make_vehicle(character)
    try:
        ctx = make_ctx(player, character)
        p_reg, p_dp, p_tag, p_spawn, p_popup = _patched_mod()
        with p_reg as m_reg, p_dp as m_dp, p_tag as m_tag, p_spawn as m_spawn, p_popup as m_popup:
            m_reg.return_value = [vehicle]
            await cmd_display(ctx)

        marked = await CharacterVehicle.objects.aget(pk=vehicle.pk)
        assert marked.spawn_on_restart is True
        assert marked.rental is False

        m_dp.assert_awaited_once()
        m_tag.assert_awaited_once()
        assert m_tag.await_args.args[1] == f"display-{vehicle.id}"

        m_spawn.assert_awaited_once()
        kwargs = m_spawn.await_args.kwargs
        assert kwargs["tag"] == "display_vehicles"
        assert kwargs["extra_data"]["drivable"] is False
        assert kwargs["extra_data"]["companyGuid"] == "1" * 32
        assert kwargs["extra_data"]["companyName"] == f"{character.name}'s Display"
        assert f"display-{vehicle.id}" in kwargs["tags"]

        message = _popups(m_popup)[0]
        assert "Marked as display" in message
        assert "1/1" in message
    finally:
        await _cleanup(player)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_second_vehicle_refused_at_default_cap():
    from amc.commands.display import cmd_display

    player, character = await _make_player(displayer=True)
    first = await _make_vehicle(character, vehicle_id=1, spawn_on_restart=True)
    second = await _make_vehicle(character, vehicle_id=2)
    try:
        ctx = make_ctx(player, character)
        p_reg, p_dp, p_tag, p_spawn, p_popup = _patched_mod()
        with p_reg as m_reg, p_dp as m_dp, p_tag as m_tag, p_spawn as m_spawn, p_popup as m_popup:
            m_reg.return_value = [second]
            await cmd_display(ctx)

        assert (
            await CharacterVehicle.objects.aget(pk=second.pk)
        ).spawn_on_restart is False
        m_dp.assert_not_awaited()
        m_tag.assert_not_awaited()
        m_spawn.assert_not_awaited()

        message = _popups(m_popup)[0]
        assert "Display limit reached" in message
        assert "1 vehicle(s)" in message
        assert f"#{first.id}" in message
    finally:
        await _cleanup(player)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_max_display_vehicles_override_allows_more():
    from amc.commands.display import cmd_display

    player, character = await _make_player(displayer=True)
    character.max_display_vehicles = 3
    await character.asave(update_fields=["max_display_vehicles"])
    await _make_vehicle(character, vehicle_id=1, spawn_on_restart=True)
    second = await _make_vehicle(character, vehicle_id=2)
    try:
        ctx = make_ctx(player, character)
        p_reg, p_dp, p_tag, p_spawn, p_popup = _patched_mod()
        with p_reg as m_reg, p_dp, p_tag, p_spawn as m_spawn, p_popup as m_popup:
            m_reg.return_value = [second]
            await cmd_display(ctx)

        assert (
            await CharacterVehicle.objects.aget(pk=second.pk)
        ).spawn_on_restart is True
        m_spawn.assert_awaited_once()
        assert "2/3" in _popups(m_popup)[0]
    finally:
        await _cleanup(player)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_zero_cap_blocks_display():
    from amc.commands.display import cmd_display

    player, character = await _make_player()
    character.max_display_vehicles = 0
    await character.asave(update_fields=["max_display_vehicles"])
    vehicle = await _make_vehicle(character)
    try:
        ctx = make_ctx(player, character, {"bIsAdmin": True})
        p_reg, p_dp, p_tag, p_spawn, p_popup = _patched_mod()
        with p_reg as m_reg, p_dp as m_dp, p_tag, p_spawn as m_spawn, p_popup as m_popup:
            m_reg.return_value = [vehicle]
            await cmd_display(ctx)

        assert (
            await CharacterVehicle.objects.aget(pk=vehicle.pk)
        ).spawn_on_restart is False
        m_dp.assert_not_awaited()
        m_spawn.assert_not_awaited()
        assert "Display limit reached" in _popups(m_popup)[0]
    finally:
        await _cleanup(player)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_redisplay_of_same_vehicle_is_allowed_at_cap():
    from amc.commands.display import cmd_display

    player, character = await _make_player(displayer=True)
    vehicle = await _make_vehicle(character, spawn_on_restart=True)
    try:
        ctx = make_ctx(player, character)
        p_reg, p_dp, p_tag, p_spawn, p_popup = _patched_mod()
        with p_reg as m_reg, p_dp as m_dp, p_tag as m_tag, p_spawn as m_spawn, p_popup as m_popup:
            m_reg.return_value = [vehicle]
            await cmd_display(ctx)

        m_dp.assert_awaited_once()
        m_tag.assert_awaited_once()
        m_spawn.assert_awaited_once()
        assert "1/1" in _popups(m_popup)[0]
    finally:
        await _cleanup(player)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_company_vehicle_refused():
    from amc.commands.display import cmd_display

    player, character = await _make_player(displayer=True)
    company_vehicle = await CharacterVehicle.objects.acreate(
        character=None,
        company_guid="c" * 32,
        vehicle_id=7,
        config=dict(DISPLAY_CONFIG, CompanyName="Acme", CompanyGuid="c" * 32),
    )
    try:
        ctx = make_ctx(player, character)
        p_reg, p_dp, p_tag, p_spawn, p_popup = _patched_mod()
        with p_reg as m_reg, p_dp as m_dp, p_tag, p_spawn as m_spawn, p_popup as m_popup:
            m_reg.return_value = [company_vehicle]
            await cmd_display(ctx)

        assert "own vehicles" in _popups(m_popup)[0]
        m_dp.assert_not_awaited()
        m_spawn.assert_not_awaited()
        assert (
            await CharacterVehicle.objects.aget(pk=company_vehicle.pk)
        ).spawn_on_restart is False
    finally:
        await CharacterVehicle.objects.filter(pk=company_vehicle.pk).adelete()
        await _cleanup(player)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_rental_row_refused():
    from amc.commands.display import cmd_display

    player, character = await _make_player(displayer=True)
    rental = await _make_vehicle(character, spawn_on_restart=True, rental=True)
    try:
        ctx = make_ctx(player, character)
        p_reg, p_dp, p_tag, p_spawn, p_popup = _patched_mod()
        with p_reg as m_reg, p_dp as m_dp, p_tag, p_spawn as m_spawn, p_popup as m_popup:
            m_reg.return_value = [rental]
            await cmd_display(ctx)

        assert "/unrental" in _popups(m_popup)[0]
        m_dp.assert_not_awaited()
        m_spawn.assert_not_awaited()
        row = await CharacterVehicle.objects.aget(pk=rental.pk)
        assert row.rental is True
        assert row.spawn_on_restart is True
    finally:
        await _cleanup(player)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_undisplay_clears_every_display_row():
    from amc.commands.display import cmd_undisplay

    player, character = await _make_player(displayer=True)
    character.max_display_vehicles = 2
    await character.asave(update_fields=["max_display_vehicles"])
    first = await _make_vehicle(character, vehicle_id=1, spawn_on_restart=True)
    second = await _make_vehicle(character, vehicle_id=2, spawn_on_restart=True)
    rental = await _make_vehicle(character, vehicle_id=3, spawn_on_restart=True, rental=True)
    try:
        ctx = make_ctx(player, character)
        p_reg, p_dp, p_tag, p_spawn, p_popup = _patched_mod()
        with p_reg, p_dp, p_tag as m_tag, p_spawn, p_popup as m_popup:
            await cmd_undisplay(ctx)

        assert (
            await CharacterVehicle.objects.aget(pk=first.pk)
        ).spawn_on_restart is False
        assert (
            await CharacterVehicle.objects.aget(pk=second.pk)
        ).spawn_on_restart is False
        # Rental rows belong to the rental system, never to /undisplay.
        rental_row = await CharacterVehicle.objects.aget(pk=rental.pk)
        assert rental_row.spawn_on_restart is True

        tags = [call.args[1] for call in m_tag.await_args_list]
        assert tags == [f"display-{first.id}", f"display-{second.id}"]
        assert "Displays removed" in _popups(m_popup)[0]
    finally:
        await _cleanup(player)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_undisplay_with_id_only_clears_that_row():
    from amc.commands.display import cmd_undisplay

    player, character = await _make_player(displayer=True)
    character.max_display_vehicles = 2
    await character.asave(update_fields=["max_display_vehicles"])
    keep = await _make_vehicle(character, vehicle_id=1, spawn_on_restart=True)
    drop = await _make_vehicle(character, vehicle_id=2, spawn_on_restart=True)
    try:
        ctx = make_ctx(player, character)
        p_reg, p_dp, p_tag, p_spawn, p_popup = _patched_mod()
        with p_reg, p_dp, p_tag as m_tag, p_spawn, p_popup:
            await cmd_undisplay(ctx, str(drop.id))

        assert (
            await CharacterVehicle.objects.aget(pk=drop.pk)
        ).spawn_on_restart is False
        assert (
            await CharacterVehicle.objects.aget(pk=keep.pk)
        ).spawn_on_restart is True
        assert [call.args[1] for call in m_tag.await_args_list] == [
            f"display-{drop.id}"
        ]
    finally:
        await _cleanup(player)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_undisplay_without_displays_says_so():
    from amc.commands.display import cmd_undisplay

    player, character = await _make_player(displayer=True)
    try:
        ctx = make_ctx(player, character)
        p_reg, p_dp, p_tag, p_spawn, p_popup = _patched_mod()
        with p_reg, p_dp, p_tag as m_tag, p_spawn, p_popup as m_popup:
            await cmd_undisplay(ctx)

        m_tag.assert_not_awaited()
        assert "No displays to remove" in _popups(m_popup)[0]
    finally:
        await _cleanup(player)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_registry_routes_display_and_undisplay():
    player, character = await _make_player(displayer=True)
    vehicle = await _make_vehicle(character)
    try:
        ctx = make_ctx(player, character)
        p_reg, p_dp, p_tag, p_spawn, p_popup = _patched_mod()
        with p_reg as m_reg, p_dp, p_tag as m_tag, p_spawn, p_popup as m_popup:
            m_reg.return_value = [vehicle]
            assert await registry.execute("/display", ctx) is True
            assert "Marked as display" in _popups(m_popup)[0]

            assert await registry.execute(f"/undisplay {vehicle.id}", ctx) is True
            assert m_tag.await_args.args[1] == f"display-{vehicle.id}"
    finally:
        await _cleanup(player)
