"""Static props: `/spawn_object <alias> <x> <y> <z>`, `/transform_object`,
`/delete_object`, and the read route the overlay panel matches against.

The panel in the game client spawns at a point, then moves/scales/deletes the
object under the crosshair by id. That id is the `WorldObject` pk, and the
actor carries `amcobj_<pk>` so the mod can find it again — these tests pin all
three halves of that contract.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import sync_to_async

from amc.command_framework import CommandContext, registry
from amc.commands.admin import (
    cmd_delete_object,
    cmd_spawn_object,
    cmd_spawn_object_at,
    cmd_transform_object,
)
from amc.factories import CharacterFactory, PlayerFactory
from amc.models import Player, WorldObject
from amc.spawnable_objects import SPAWNABLE_OBJECTS
from amc.static_props import TAG_PREFIX, clamp_scale, row_document, tag_for

CRANE = SPAWNABLE_OBJECTS["engine_crane"]
CRANE_ALIAS = "engine_crane"
CRANE_PATH = CRANE.asset_path

PLAYER_LOC = {"X": -286981.0, "Y": 188839.0, "Z": -21812.0}
POINT = (152340, -81200, 2120)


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


async def _cleanup(player, character):
    # async acreate rows leak past pytest-django transactions — remove our own,
    # children first (CharacterVehicle.character is SET_NULL) and the props too.
    await WorldObject.objects.filter(asset_path=CRANE_PATH).adelete()
    await Player.objects.filter(unique_id=player.unique_id).adelete()


async def _make_prop(**overrides):
    fields = {
        "asset_path": CRANE_PATH,
        "location_x": float(POINT[0]),
        "location_y": float(POINT[1]),
        "location_z": float(POINT[2]),
        "yaw": 30.0,
        "pitch": 0.0,
        "roll": 0.0,
        "scale": 1.0,
        "scale_x": 1.0,
        "scale_y": 1.0,
        "scale_z": 1.0,
    }
    fields.update(overrides)
    row = await WorldObject.objects.acreate(**fields)
    row.tag = tag_for(row.pk)
    await row.asave(update_fields=["tag"])
    return row


def _patched_mod():
    """The three mod-facing calls the commands make, patched where they are used."""
    return (
        patch("amc.commands.admin.spawn_assets", new_callable=AsyncMock),
        patch("amc.commands.admin.set_asset_transform", new_callable=AsyncMock),
        patch("amc.commands.admin.despawn_by_tag", new_callable=AsyncMock),
        patch("amc.mod_server.show_popup", new_callable=AsyncMock),
    )


# ---------------------------------------------------------------- spawning


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_spawns_at_the_given_point_and_tags_the_row():
    player, character = await _make_pair()
    try:
        ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})
        m_spawn, _t, _d, m_popup = _patched_mod()
        with m_spawn as spawn, _t, _d, m_popup as popup, patch(
            "amc.commands.admin.get_player", new_callable=AsyncMock
        ) as m_gp:
            m_gp.return_value = None
            await cmd_spawn_object_at(ctx, CRANE_ALIAS, *POINT)

        payload = spawn.await_args.args[1][0]
        # The point is where the crosshair hit, so the actor's origin goes
        # there unchanged: the object's base sits on the surface.
        assert payload["Location"] == {"X": float(POINT[0]), "Y": float(POINT[1]), "Z": float(POINT[2])}
        assert payload["AssetPath"] == CRANE_PATH

        row = await WorldObject.objects.filter(asset_path=CRANE_PATH).afirst()
        assert row is not None
        assert row.tag == tag_for(row.pk)
        assert payload["tag"] == row.tag
        assert row.location_x == pytest.approx(POINT[0])

        message = popup.await_args.args[1]
        assert "Object Spawned" in message
        assert CRANE_ALIAS in message
        # The id and the point are what the operator needs to edit it next.
        assert f"#{row.pk}" in message
        assert str(POINT[0]) in message
    finally:
        await _cleanup(player, character)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_unknown_alias_with_a_point_spawns_nothing():
    player, character = await _make_pair()
    try:
        ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})
        m_spawn, _t, _d, m_popup = _patched_mod()
        with m_spawn as spawn, _t, _d, m_popup as popup:
            await cmd_spawn_object_at(ctx, "not_a_thing", *POINT)

        spawn.assert_not_awaited()
        assert "Unknown Alias" in popup.await_args.args[1]
        assert not await WorldObject.objects.filter(asset_path=CRANE_PATH).aexists()
    finally:
        await _cleanup(player, character)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_non_admin_cannot_spawn_at_a_point():
    player, character = await _make_pair()
    try:
        ctx = make_ctx(player, character, {"bIsAdmin": False, "Location": dict(PLAYER_LOC)})
        m_spawn, _t, _d, m_popup = _patched_mod()
        with m_spawn as spawn, _t, _d, m_popup as popup:
            await cmd_spawn_object_at(ctx, CRANE_ALIAS, *POINT)

        spawn.assert_not_awaited()
        assert "Admin-only" in popup.await_args.args[1]
        assert not await WorldObject.objects.filter(asset_path=CRANE_PATH).aexists()
    finally:
        await _cleanup(player, character)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_bare_object_command_still_works():
    """The typed one-argument form is unchanged — the panel just adds a point."""
    player, character = await _make_pair()
    try:
        ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})
        m_spawn, _t, _d, m_popup = _patched_mod()
        with m_spawn as spawn, _t, _d, m_popup, patch(
            "amc.commands.admin.get_player", new_callable=AsyncMock
        ) as m_gp:
            m_gp.return_value = None
            await cmd_spawn_object(ctx, CRANE_ALIAS)

        assert spawn.await_count == 1
        row = await WorldObject.objects.filter(asset_path=CRANE_PATH).afirst()
        assert row is not None and row.tag == tag_for(row.pk)
    finally:
        await _cleanup(player, character)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_two_numbers_gets_the_usage_line_and_spawns_nothing():
    """`/spawn_object <alias> <x> <y>` matches no registration: the shell must
    answer with the coordinate usage, not silently spawn or stay silent."""
    player, character = await _make_pair()
    try:
        ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})
        m_spawn, _t, _d, m_popup = _patched_mod()
        with m_spawn as spawn, _t, _d, m_popup as popup:
            routed = await registry.execute(f"/spawn_object {CRANE_ALIAS} 1 2", ctx)

        assert routed is True
        spawn.assert_not_awaited()
        message = popup.await_args.args[1]
        assert "Usage" in message
        assert "<alias>" in message
        assert not await WorldObject.objects.filter(asset_path=CRANE_PATH).aexists()
    finally:
        await _cleanup(player, character)


# ---------------------------------------------------------------- transforming


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_transform_pos_moves_actor_and_row():
    player, character = await _make_pair()
    try:
        row = await _make_prop()
        ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})
        m_spawn, m_transform, _d, m_popup = _patched_mod()
        with m_spawn, m_transform as transform, _d, m_popup as popup:
            await cmd_transform_object(ctx, row.pk, "pos", 152440.0, -81200.0, 2120.0)

        transform.assert_awaited_once_with(
            ctx.http_client_mod,
            row.tag,
            location={"X": 152440.0, "Y": -81200.0, "Z": 2120.0},
        )
        fresh = await WorldObject.objects.aget(pk=row.pk)
        assert fresh.location_x == pytest.approx(152440.0)
        assert "Object Moved" in popup.await_args.args[1]
    finally:
        await _cleanup(player, character)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_transform_rot_sets_all_three_angles():
    player, character = await _make_pair()
    try:
        row = await _make_prop()
        ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})
        m_spawn, m_transform, _d, m_popup = _patched_mod()
        with m_spawn, m_transform as transform, _d, m_popup:
            await cmd_transform_object(ctx, row.pk, "rot", 45.0, 10.0, -5.0)

        transform.assert_awaited_once_with(
            ctx.http_client_mod,
            row.tag,
            rotation={"Yaw": 45.0, "Pitch": 10.0, "Roll": -5.0},
        )
        fresh = await WorldObject.objects.aget(pk=row.pk)
        assert (fresh.yaw, fresh.pitch, fresh.roll) == (45.0, 10.0, -5.0)
    finally:
        await _cleanup(player, character)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_transform_scale_is_clamped():
    player, character = await _make_pair()
    try:
        row = await _make_prop()
        ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})
        m_spawn, m_transform, _d, m_popup = _patched_mod()
        with m_spawn, m_transform as transform, _d, m_popup:
            # 0 would collapse the object, 50 would swallow the map.
            await cmd_transform_object(ctx, row.pk, "scale", 0.0, 50.0, 2.5)

        transform.assert_awaited_once_with(
            ctx.http_client_mod,
            row.tag,
            scale={"X": clamp_scale(0.0), "Y": clamp_scale(50.0), "Z": 2.5},
        )
        assert clamp_scale(0.0) == 0.05
        assert clamp_scale(50.0) == 10.0
        fresh = await WorldObject.objects.aget(pk=row.pk)
        assert (fresh.scale_x, fresh.scale_y, fresh.scale_z) == (0.05, 10.0, 2.5)
    finally:
        await _cleanup(player, character)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_transform_saves_the_row_when_the_actor_is_gone():
    """A restart despawns the actors but keeps the rows; the transform must
    still be recorded so the restore brings the object back in its new place."""
    player, character = await _make_pair()
    try:
        row = await _make_prop()
        ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})
        m_spawn, m_transform, _d, m_popup = _patched_mod()
        with m_spawn, m_transform as transform, _d, m_popup as popup:
            transform.return_value = False
            await cmd_transform_object(ctx, row.pk, "pos", 1.0, 2.0, 3.0)

        fresh = await WorldObject.objects.aget(pk=row.pk)
        assert fresh.location_x == pytest.approx(1.0)
        assert "not spawned right now" in popup.await_args.args[1]
    finally:
        await _cleanup(player, character)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_transform_unknown_id_changes_nothing():
    player, character = await _make_pair()
    try:
        ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})
        m_spawn, m_transform, _d, m_popup = _patched_mod()
        with m_spawn, m_transform as transform, _d, m_popup as popup:
            await cmd_transform_object(ctx, 987654, "pos", 1.0, 2.0, 3.0)

        transform.assert_not_awaited()
        assert "No object #987654" in popup.await_args.args[1]
    finally:
        await _cleanup(player, character)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_transform_refuses_a_row_that_is_not_a_static_prop():
    """Houses, garages and world text share WorldObject; their pks must not be
    addressable as objects."""
    player, character = await _make_pair()
    try:
        row = await WorldObject.objects.acreate(
            asset_path="/Game/SomeHouse.SomeHouse",
            location_x=0.0,
            location_y=0.0,
            location_z=0.0,
            yaw=0.0,
            tag="garage_7",
        )
        try:
            ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})
            m_spawn, m_transform, _d, m_popup = _patched_mod()
            with m_spawn, m_transform as transform, _d, m_popup as popup:
                await cmd_transform_object(ctx, row.pk, "pos", 1.0, 2.0, 3.0)

            transform.assert_not_awaited()
            assert f"No object #{row.pk}" in popup.await_args.args[1]
        finally:
            await WorldObject.objects.filter(pk=row.pk).adelete()
    finally:
        await _cleanup(player, character)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_transform_unknown_mode_replies_usage():
    player, character = await _make_pair()
    try:
        row = await _make_prop()
        ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})
        m_spawn, m_transform, _d, m_popup = _patched_mod()
        with m_spawn, m_transform as transform, _d, m_popup as popup:
            await cmd_transform_object(ctx, row.pk, "teleport", 1.0, 2.0, 3.0)

        transform.assert_not_awaited()
        assert "Usage" in popup.await_args.args[1]
        fresh = await WorldObject.objects.aget(pk=row.pk)
        assert fresh.location_x == pytest.approx(POINT[0])
    finally:
        await _cleanup(player, character)


# ---------------------------------------------------------------- deleting


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_delete_removes_the_row_and_despawns_the_actor():
    player, character = await _make_pair()
    try:
        row = await _make_prop()
        tag = row.tag
        ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})
        m_spawn, _t, m_despawn, m_popup = _patched_mod()
        with m_spawn, _t, m_despawn as despawn, m_popup as popup:
            await cmd_delete_object(ctx, row.pk)

        despawn.assert_awaited_once_with(ctx.http_client_mod, tag)
        assert not await WorldObject.objects.filter(pk=row.pk).aexists()
        assert "Object Removed" in popup.await_args.args[1]
    finally:
        await _cleanup(player, character)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_delete_unknown_id_changes_nothing():
    player, character = await _make_pair()
    try:
        ctx = make_ctx(player, character, {"bIsAdmin": True, "Location": dict(PLAYER_LOC)})
        m_spawn, _t, m_despawn, m_popup = _patched_mod()
        with m_spawn, _t, m_despawn as despawn, m_popup as popup:
            await cmd_delete_object(ctx, 987654)

        despawn.assert_not_awaited()
        assert "No object #987654" in popup.await_args.args[1]
    finally:
        await _cleanup(player, character)


# ---------------------------------------------------------------- read side


def test_row_document_is_what_the_panel_reads():
    """The panel matches an object by position and converts cm to metres
    itself, so the document carries the row's own game coordinates."""
    row = WorldObject(
        pk=4412,
        asset_path=CRANE_PATH,
        location_x=152340.0,
        location_y=-81200.0,
        location_z=2120.0,
        yaw=30.0,
        scale=1.0,
    )
    doc = row_document(row)
    assert doc == {
        "id": 4412,
        "alias": CRANE_ALIAS,
        "asset_path": CRANE_PATH,
        "x": 152340.0,
        "y": -81200.0,
        "z": 2120.0,
        "yaw": 30.0,
        # NULL per-axis fields fall back to the uniform scale.
        "pitch": 0.0,
        "roll": 0.0,
        "sx": 1.0,
        "sy": 1.0,
        "sz": 1.0,
    }


def test_tag_prefix_is_what_the_mod_and_the_panel_assume():
    assert tag_for(4412) == f"{TAG_PREFIX}4412"


def test_every_alias_has_a_unique_asset_path():
    """The read route resolves an alias from the asset path, so two aliases
    sharing one path would report the wrong prop to the panel."""
    paths = [o.asset_path for o in SPAWNABLE_OBJECTS.values()]
    assert len(paths) == len(set(paths))


@pytest.mark.django_db
def test_route_is_mounted_on_the_public_v1_api():
    """The overlay fetches https://server.aseanmotorclub.com/api/v1/... — every
    endpoint it uses is on `api_v1`, mounted at `api/v1/` in urls.py.

    Registering this router on the internal `api` instead (mounted at `api/`)
    builds, passes every unit test, deploys green, and leaves the panel dead:
    the client's URL 404s. Only a request through urls.py catches that, so this
    test goes through the real URLconf rather than the router.
    """
    from django.test import Client

    resp = Client().get("/api/v1/world_objects/spawned/")
    assert resp.status_code == 200
    assert resp.json() == {"objects": []}
