"""Comprehensive async tests for ``dashboard_admin_routes`` (EP-85..EP-101).

Covers:
- Decision D4 auth & hiding gates across all 17 routes:
  401 unauthenticated, 403 not_member, 404 not_found for non-admin members
- EP-85 summary counts & alerts (live mod & degraded offline mod)
- EP-86..EP-87 player search & detail drawer
- EP-88..EP-89 persisted mute / unmute
- EP-90 online cargo inspection
- EP-91 player teleport (point_name & finite coords validation, offline 409, 503)
- EP-92..EP-93 force-rename & clear-name
- EP-94 no-teleport toggle
- EP-95 wanted stars (0..5)
- EP-96..EP-98 world asset list, allow-listed spawn & row-scoped remove
- EP-99..EP-100 economy read & bounded patch (under ``isolated_finance_state``)
- EP-101 audit log query with filters & ordering
"""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from datetime import timedelta
from decimal import Decimal
import math
from typing import Any, cast
import uuid

from aiohttp import web
from asgiref.sync import sync_to_async
from django.contrib.gis.geos import Point
from django.test import override_settings
from django.utils import timezone
from ninja.testing import TestAsyncClient
import pytest

from amc.api import dashboard_admin_routes
from amc.commands.admin import FUEL_PUMP_ASSET_PATH
from amc.models import (
    DashboardAuditLog,
    ForcedNameLog,
    GameEvent,
    Garage,
    JobPostingConfig,
    Player,
    PoliceSession,
    RescueRequest,
    TeleportPoint,
    VehicleDealership,
    Wanted,
    WantedSystemConfig,
    WorldObject,
)
from amc.mute import is_muted
from amc.test_dashboard_helpers import (
    DashboardFixtures,
    isolated_finance_state,
    signed_token,
)
from amc_finance.models import BankPolicy

ADMIN_ENDPOINTS: list[tuple[str, str]] = [
    ("get", "/admin/summary"),
    ("get", "/admin/players"),
    ("get", "/admin/players/1"),
    ("post", "/admin/players/1/mute"),
    ("post", "/admin/players/1/unmute"),
    ("get", "/admin/players/1/cargo"),
    ("post", "/admin/players/1/teleport"),
    ("post", "/admin/players/1/force-rename"),
    ("post", "/admin/players/1/clear-name"),
    ("post", "/admin/players/1/noteleport"),
    ("post", "/admin/players/1/wanted"),
    ("get", "/admin/world"),
    ("post", "/admin/world/spawn"),
    ("post", "/admin/world/remove"),
    ("get", "/admin/economy"),
    ("patch", "/admin/economy"),
    ("get", "/admin/audit"),
]


@contextmanager
def _client():
    """Restore ``router.api`` after TestAsyncClient attaches a throwaway API."""
    router = dashboard_admin_routes.dashboard_admin_router
    prev_api = getattr(router, "api", None)
    try:
        yield TestAsyncClient(router)
    finally:
        router.api = prev_api


def _headers(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


@asynccontextmanager
async def _fake_mod_server(roster: list[dict[str, Any]], cargos: list[dict[str, Any]] | None = None):
    calls: list[tuple[str, str, Any]] = []

    async def handle_players(request: web.Request) -> web.Response:
        calls.append(("GET", "/players", None))
        return web.json_response({"data": roster})

    async def handle_mute(request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else None
        calls.append(("POST", request.path, body))
        return web.json_response({"status": "ok"})

    async def handle_unmute(request: web.Request) -> web.Response:
        calls.append(("DELETE", request.path, None))
        return web.json_response({"status": "ok"})

    async def handle_name(request: web.Request) -> web.Response:
        body = await request.json()
        calls.append(("PUT", request.path, body))
        return web.json_response({"status": "ok"})

    async def handle_teleport(request: web.Request) -> web.Response:
        body = await request.json()
        calls.append(("POST", request.path, body))
        return web.json_response({"status": "ok"})

    async def handle_no_teleport_post(request: web.Request) -> web.Response:
        body = await request.json()
        calls.append(("POST", request.path, body))
        return web.json_response({"status": "ok"})

    async def handle_no_teleport_del(request: web.Request) -> web.Response:
        calls.append(("DELETE", request.path, None))
        return web.json_response({"status": "ok"})

    async def handle_cargos(request: web.Request) -> web.Response:
        calls.append(("GET", request.path, None))
        if cargos is None:
            return web.json_response({"error": "no_vehicle"}, status=404)
        return web.json_response({"data": cargos})

    async def handle_suspect(request: web.Request) -> web.Response:
        calls.append((request.method, request.path, None))
        return web.Response(status=204)

    async def handle_last_vehicle(request: web.Request) -> web.Response:
        return web.json_response({"vehicle": None}, status=404)

    async def handle_last_parts(request: web.Request) -> web.Response:
        return web.json_response({"parts": []})

    async def handle_system_msg(request: web.Request) -> web.Response:
        body = await request.json()
        calls.append(("POST", "/messages/system", body))
        return web.json_response({"status": "ok"})

    async def handle_garages_spawn(request: web.Request) -> web.Response:
        body = await request.json()
        calls.append(("POST", "/garages/spawn", body))
        return web.json_response({"data": {"tag": "garage_test_tag"}}, status=201)

    async def handle_assets_spawn(request: web.Request) -> web.Response:
        body = await request.json()
        calls.append(("POST", "/assets/spawn", body))
        return web.json_response({"status": "ok"})

    async def handle_assets_despawn(request: web.Request) -> web.Response:
        body = await request.json()
        calls.append(("POST", "/assets/despawn", body))
        return web.Response(status=204)

    async def handle_dealers_spawn(request: web.Request) -> web.Response:
        body = await request.json()
        calls.append(("POST", "/dealers/spawn", body))
        return web.json_response({"status": "ok"})

    app = web.Application()
    app.router.add_get("/players", handle_players)
    app.router.add_post("/players/{pid}/mute", handle_mute)
    app.router.add_delete("/players/{pid}/mute", handle_unmute)
    app.router.add_put("/players/{guid}/name", handle_name)
    app.router.add_post("/players/{pid}/teleport", handle_teleport)
    app.router.add_post("/players/{guid}/no_teleport", handle_no_teleport_post)
    app.router.add_delete("/players/{guid}/no_teleport", handle_no_teleport_del)
    app.router.add_get("/players/{guid}/vehicle_cargos", handle_cargos)
    app.router.add_post("/players/{guid}/suspect", handle_suspect)
    app.router.add_delete("/players/{guid}/suspect", handle_suspect)
    app.router.add_get("/player_vehicles/{guid}/last", handle_last_vehicle)
    app.router.add_get("/player_vehicles/{guid}/last/parts", handle_last_parts)
    app.router.add_post("/messages/system", handle_system_msg)
    app.router.add_post("/garages/spawn", handle_garages_spawn)
    app.router.add_post("/assets/spawn", handle_assets_spawn)
    app.router.add_post("/assets/despawn", handle_assets_despawn)
    app.router.add_post("/dealers/spawn", handle_dealers_spawn)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"
    try:
        with override_settings(MOD_SERVER_API_URL=base_url):
            yield base_url, calls
    finally:
        await runner.cleanup()


@pytest.mark.parametrize(
    "method,path",
    ADMIN_ENDPOINTS,
    ids=[f"{m.upper()}:{p}" for m, p in ADMIN_ENDPOINTS],
)
@pytest.mark.asyncio
@pytest.mark.django_db
async def test_admin_routes_strict_401_403_and_404_hiding(method, path):
    """Decision D4: 401 unauth, 403 not_member, 404 not_found for non-admin member."""
    fixtures = DashboardFixtures()
    with _client() as client:
        try:
            fn = getattr(client, method)
            resp_401 = await cast(Any, fn(path))
            assert resp_401.status_code == 401

            player = await fixtures.make_member(character_names=["RegularMember"])
            non_member_token = signed_token(player, member=False)
            resp_403 = await cast(
                Any, fn(path, headers=_headers(non_member_token))
            )
            assert resp_403.status_code == 403
            assert resp_403.json() == {"error": "not_member"}

            member_token = signed_token(player, member=True)
            resp_404 = await cast(Any, fn(path, headers=_headers(member_token)))
            assert resp_404.status_code == 404
            assert resp_404.json() == {"error": "not_found"}
        finally:
            await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_admin_summary_live_and_degraded():
    fixtures = DashboardFixtures()
    rescue_id = None
    wanted_id = None
    event_id = None
    try:
        admin = await fixtures.make_member(character_names=["AdminOne"])
        await Player.objects.filter(pk=admin.pk).aupdate(adminstrator=True)
        target = await fixtures.make_other_player(character_names=["TargetChar"])
        target_char = await target.characters.afirst()
        assert target_char is not None

        await Player.objects.filter(pk=target.pk).aupdate(
            forced_name="LockedName",
            muted_until=timezone.now() + timedelta(hours=1),
        )
        rescue = await RescueRequest.objects.acreate(
            character=target_char, message="Need tow"
        )
        rescue_id = rescue.pk
        wanted = await Wanted.objects.acreate(
            character=target_char, wanted_remaining=300, amount=1000
        )
        wanted_id = wanted.pk
        event = await GameEvent.objects.acreate(
            name="Admin Summary Test Race",
            guid=uuid.uuid4().hex[:16].upper(),
            state=1,
            owner=target_char,
        )
        event_id = event.pk

        headers = _headers(signed_token(admin, member=True))

        roster = [
            {
                "UniqueID": str(target.unique_id),
                "CharacterGuid": target_char.guid,
                "PlayerName": target_char.name,
            }
        ]
        async with _fake_mod_server(roster):
            with _client() as client:
                resp = await cast(Any, client.get("/admin/summary", headers=headers))
            assert resp.status_code == 200
            data = resp.json()
            counts = data["counts"]
            assert counts["online_count"] == 1
            assert counts["players_total"] >= 2
            assert counts["characters_total"] >= 2
            assert counts["active_rescues"] >= 1
            assert counts["active_bounties"] >= 1
            assert counts["active_events"] >= 1
            assert counts["muted_characters"] >= 1
            assert counts["forced_names"] >= 1
            alert_ids = {a["id"] for a in data["alerts"]}
            assert "active_rescues" in alert_ids
            assert "active_bounties" in alert_ids

        # Degraded when mod URL unset
        with override_settings(MOD_SERVER_API_URL=""):
            with _client() as client:
                resp_deg = await cast(
                    Any, client.get("/admin/summary", headers=headers)
                )
            assert resp_deg.status_code == 200
            deg = resp_deg.json()
            assert deg["counts"]["online_count"] is None
            assert any(a["id"] == "mod_unavailable" for a in deg["alerts"])
    finally:
        if event_id is not None:
            await GameEvent.objects.filter(pk=event_id).adelete()
        if wanted_id is not None:
            await Wanted.objects.filter(pk=wanted_id).adelete()
        if rescue_id is not None:
            await RescueRequest.objects.filter(pk=rescue_id).adelete()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_admin_players_search_and_detail():
    fixtures = DashboardFixtures()
    wanted_id = None
    police_id = None
    try:
        admin = await fixtures.make_member(character_names=["AdminSearch"])
        await Player.objects.filter(pk=admin.pk).aupdate(adminstrator=True)

        unique_tag = uuid.uuid4().hex[:6]
        target = await fixtures.make_player(
            discord_user_id=None,
            discord_name=f"Searchable_{unique_tag}",
            character_names=[f"Driver_{unique_tag}", f"Alt_{unique_tag}"],
        )
        chars = [c async for c in target.characters.order_by("id")]
        primary_char = chars[0]
        primary_char.rp_mode = True
        primary_char.no_teleport = True
        primary_char.gov_employee_until = timezone.now() + timedelta(hours=2)
        primary_char.jailed_until = timezone.now() + timedelta(minutes=5)
        await primary_char.asave()

        wanted = await Wanted.objects.acreate(
            character=primary_char, wanted_remaining=360, amount=5000
        )
        wanted_id = wanted.pk
        police = await PoliceSession.objects.acreate(character=chars[1])
        police_id = police.pk

        headers = _headers(signed_token(admin, member=True))
        roster = [
            {
                "UniqueID": str(target.unique_id),
                "CharacterGuid": primary_char.guid,
                "PlayerName": primary_char.name,
            }
        ]
        async with _fake_mod_server(roster):
            with _client() as client:
                resp = await cast(
                    Any,
                    client.get(f"/admin/players?q={unique_tag}", headers=headers),
                )
                assert resp.status_code == 200
                items = resp.json()["items"]
                assert len(items) == 1
                assert items[0]["target_id"] == target.unique_id
                assert items[0]["online"] is True

                detail_resp = await cast(
                    Any,
                    client.get(
                        f"/admin/players/{target.unique_id}", headers=headers
                    ),
                )
                assert detail_resp.status_code == 200
                detail = detail_resp.json()
                assert detail["target_id"] == target.unique_id
                assert detail["online"] is True
                assert len(detail["characters"]) == 2
                c0, c1 = detail["characters"]
                assert c0["guid"] == primary_char.guid
                assert c0["no_teleport"] is True
                assert c0["rp_mode"] is True
                assert c0["gov_employee"] is True
                assert c0["jailed"] is True
                assert c0["online"] is True
                assert c0["wanted"]["stars"] == 3
                assert c0["muted"] is False
                assert c0["banned"] is False
                assert c1["police_on_duty"] is True
                assert c1["online"] is False

                missing_resp = await cast(
                    Any, client.get("/admin/players/999999999999", headers=headers)
                )
                assert missing_resp.status_code == 404
                assert missing_resp.json() == {"error": "player_not_found"}

        # Graceful null online flag when mod is unreachable
        with override_settings(MOD_SERVER_API_URL=""):
            with _client() as client:
                resp_deg = await cast(
                    Any,
                    client.get(f"/admin/players?q={unique_tag}", headers=headers),
                )
                assert resp_deg.status_code == 200
                assert resp_deg.json()["items"][0]["online"] is None
    finally:
        if police_id is not None:
            await PoliceSession.objects.filter(pk=police_id).adelete()
        if wanted_id is not None:
            await Wanted.objects.filter(pk=wanted_id).adelete()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_admin_mute_unmute_and_audit():
    fixtures = DashboardFixtures()
    try:
        admin = await fixtures.make_member(character_names=["AdminMod"])
        await Player.objects.filter(pk=admin.pk).aupdate(adminstrator=True)
        target = await fixtures.make_other_player(character_names=["LoudMouth"])
        target_char = await target.characters.afirst()
        assert target_char is not None

        headers = _headers(signed_token(admin, member=True))
        roster = [
            {
                "UniqueID": str(target.unique_id),
                "CharacterGuid": target_char.guid,
                "PlayerName": target_char.name,
            }
        ]
        async with _fake_mod_server(roster) as (_, calls):
            with _client() as client:
                bad_dur = await cast(
                    Any,
                    client.post(
                        f"/admin/players/{target.unique_id}/mute",
                        json={"duration_minutes": 0},
                        headers=headers,
                    ),
                )
                assert bad_dur.status_code == 422

                mute_resp = await cast(
                    Any,
                    client.post(
                        f"/admin/players/{target.unique_id}/mute",
                        json={"duration_minutes": 30, "reason": "Spamming"},
                        headers=headers,
                    ),
                )
                assert mute_resp.status_code == 200
                assert mute_resp.json()["status"] == "muted"

                await target.arefresh_from_db()
                assert is_muted(target)
                assert any(c[1] == f"/players/{target.unique_id}/mute" for c in calls)

                unmute_resp = await cast(
                    Any,
                    client.post(
                        f"/admin/players/{target.unique_id}/unmute",
                        headers=headers,
                    ),
                )
                assert unmute_resp.status_code == 200
                assert unmute_resp.json()["status"] == "unmuted"

                await target.arefresh_from_db()
                assert not is_muted(target)
                assert any(
                    c[0] == "DELETE" and c[1] == f"/players/{target.unique_id}/mute"
                    for c in calls
                )

        assert await DashboardAuditLog.objects.filter(
            actor_player=admin,
            action="admin_mute_player",
            target_id=str(target.unique_id),
        ).aexists()
        assert await DashboardAuditLog.objects.filter(
            actor_player=admin,
            action="admin_unmute_player",
            target_id=str(target.unique_id),
        ).aexists()
    finally:
        await DashboardAuditLog.objects.filter(actor_player_id__in=fixtures.tracked_players).adelete()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_admin_cargo_and_teleport():
    fixtures = DashboardFixtures()
    tp_id = None
    try:
        admin = await fixtures.make_member(character_names=["AdminTp"])
        await Player.objects.filter(pk=admin.pk).aupdate(adminstrator=True)
        target = await fixtures.make_other_player(character_names=["Hauler"])
        target_char = await target.characters.afirst()
        assert target_char is not None

        tp_name = f"AdmPt_{uuid.uuid4().hex[:6]}"
        tp = await TeleportPoint.objects.acreate(
            name=tp_name, character=None, location=Point(1000.0, 2000.0, 300.0)
        )
        tp_id = tp.pk

        headers = _headers(signed_token(admin, member=True))

        # Mod unconfigured -> 503
        with override_settings(MOD_SERVER_API_URL=""):
            with _client() as client:
                c_503 = await cast(
                    Any,
                    client.get(
                        f"/admin/players/{target.unique_id}/cargo", headers=headers
                    ),
                )
                assert c_503.status_code == 503
                t_503 = await cast(
                    Any,
                    client.post(
                        f"/admin/players/{target.unique_id}/teleport",
                        json={"x": 10.0, "y": 20.0, "z": 30.0},
                        headers=headers,
                    ),
                )
                assert t_503.status_code == 503

        # Offline -> 409
        async with _fake_mod_server(roster=[]):
            with _client() as client:
                c_409 = await cast(
                    Any,
                    client.get(
                        f"/admin/players/{target.unique_id}/cargo", headers=headers
                    ),
                )
                assert c_409.status_code == 409
                assert c_409.json() == {"error": "offline"}

                t_409 = await cast(
                    Any,
                    client.post(
                        f"/admin/players/{target.unique_id}/teleport",
                        json={"point_name": tp_name},
                        headers=headers,
                    ),
                )
                assert t_409.status_code == 409
                assert t_409.json() == {"error": "offline"}

        # Online -> cargo parsed + teleport validation + success
        roster = [
            {
                "UniqueID": str(target.unique_id),
                "CharacterGuid": target_char.guid,
                "PlayerName": target_char.name,
            }
        ]
        cargos = [
            {
                "fullName": "SemiTruck_C /Game/...",
                "cargoSpaces": [
                    {
                        "cargos": [
                            {
                                "Net_CargoKey": "Coal",
                                "Net_Weight": 4500,
                                "Net_DeliveryId": 77,
                                "Net_Damage": 0.05,
                                "Net_Payment": {"BaseValue": 12000},
                                "Net_bIsEmptyContainer": False,
                            }
                        ]
                    }
                ],
            }
        ]
        async with _fake_mod_server(roster=roster, cargos=cargos) as (_, calls):
            with _client() as client:
                cargo_resp = await cast(
                    Any,
                    client.get(
                        f"/admin/players/{target.unique_id}/cargo", headers=headers
                    ),
                )
                assert cargo_resp.status_code == 200
                cargo_data = cargo_resp.json()
                assert cargo_data["target_id"] == target.unique_id
                assert len(cargo_data["cargo"]) == 1
                assert cargo_data["cargo"][0]["cargo_key"] == "Coal"
                assert cargo_data["cargo"][0]["payment"] == 12000

                # NaN / missing coords -> 422
                bad_nan = await cast(
                    Any,
                    client.post(
                        f"/admin/players/{target.unique_id}/teleport",
                        data='{"x": 1, "y": "nan", "z": 3}',
                        content_type="application/json",
                        headers=headers,
                    ),
                )
                assert bad_nan.status_code == 422

                bad_missing = await cast(
                    Any,
                    client.post(
                        f"/admin/players/{target.unique_id}/teleport",
                        json={"x": 1.0, "y": 2.0},
                        headers=headers,
                    ),
                )
                assert bad_missing.status_code == 422

                unknown_pt = await cast(
                    Any,
                    client.post(
                        f"/admin/players/{target.unique_id}/teleport",
                        json={"point_name": "NoSuchPointXYZ"},
                        headers=headers,
                    ),
                )
                assert unknown_pt.status_code == 404

                ok_pt = await cast(
                    Any,
                    client.post(
                        f"/admin/players/{target.unique_id}/teleport",
                        json={"point_name": tp_name},
                        headers=headers,
                    ),
                )
                assert ok_pt.status_code == 200
                assert ok_pt.json()["status"] == "teleported"

                ok_coords = await cast(
                    Any,
                    client.post(
                        f"/admin/players/{target.unique_id}/teleport",
                        json={"x": 10.5, "y": 20.5, "z": 30.5},
                        headers=headers,
                    ),
                )
                assert ok_coords.status_code == 200
                tp_calls = [
                    c for c in calls if c[1] == f"/players/{target.unique_id}/teleport"
                ]
                assert len(tp_calls) == 2
                assert tp_calls[0][2]["Location"] == {"X": 1000.0, "Y": 2000.0, "Z": 300.0}
                assert tp_calls[1][2]["Location"] == {"X": 10.5, "Y": 20.5, "Z": 30.5}
    finally:
        if tp_id is not None:
            await TeleportPoint.objects.filter(pk=tp_id).adelete()
        await DashboardAuditLog.objects.filter(actor_player_id__in=fixtures.tracked_players).adelete()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_admin_force_rename_clear_noteleport_and_wanted():
    fixtures = DashboardFixtures()
    try:
        admin = await fixtures.make_member(character_names=["AdminMod2"])
        await Player.objects.filter(pk=admin.pk).aupdate(adminstrator=True)
        target = await fixtures.make_other_player(character_names=["OriginalName"])
        target_char = await target.characters.afirst()
        assert target_char is not None

        headers = _headers(signed_token(admin, member=True))
        roster = [
            {
                "UniqueID": str(target.unique_id),
                "CharacterGuid": target_char.guid,
                "PlayerName": target_char.name,
            }
        ]
        async with _fake_mod_server(roster=roster) as (_, calls):
            with _client() as client:
                # Force rename validation
                empty_r = await cast(
                    Any,
                    client.post(
                        f"/admin/players/{target.unique_id}/force-rename",
                        json={"name": "   "},
                        headers=headers,
                    ),
                )
                assert empty_r.status_code == 422

                long_r = await cast(
                    Any,
                    client.post(
                        f"/admin/players/{target.unique_id}/force-rename",
                        json={"name": "A" * 33},
                        headers=headers,
                    ),
                )
                assert long_r.status_code == 422

                ok_r = await cast(
                    Any,
                    client.post(
                        f"/admin/players/{target.unique_id}/force-rename",
                        json={"name": "CleanDriver"},
                        headers=headers,
                    ),
                )
                assert ok_r.status_code == 200
                await target.arefresh_from_db()
                assert target.forced_name == "CleanDriver"
                assert any(
                    c[0] == "PUT" and c[1] == f"/players/{target_char.guid}/name"
                    for c in calls
                )
                assert await ForcedNameLog.objects.filter(
                    player=target, action="set", new_name="CleanDriver"
                ).aexists()

                clear_r = await cast(
                    Any,
                    client.post(
                        f"/admin/players/{target.unique_id}/clear-name",
                        headers=headers,
                    ),
                )
                assert clear_r.status_code == 200
                await target.arefresh_from_db()
                assert target.forced_name is None

                # No-teleport toggle
                nt_on = await cast(
                    Any,
                    client.post(
                        f"/admin/players/{target.unique_id}/noteleport",
                        json={"enabled": True},
                        headers=headers,
                    ),
                )
                assert nt_on.status_code == 200
                await target_char.arefresh_from_db()
                assert target_char.no_teleport is True

                nt_off = await cast(
                    Any,
                    client.post(
                        f"/admin/players/{target.unique_id}/noteleport",
                        json={"enabled": False},
                        headers=headers,
                    ),
                )
                assert nt_off.status_code == 200
                await target_char.arefresh_from_db()
                assert target_char.no_teleport is False

                # Wanted validation + 1..5 + 0 clear
                w_bad = await cast(
                    Any,
                    client.post(
                        f"/admin/players/{target.unique_id}/wanted",
                        json={"stars": 6},
                        headers=headers,
                    ),
                )
                assert w_bad.status_code == 422

                w_neg = await cast(
                    Any,
                    client.post(
                        f"/admin/players/{target.unique_id}/wanted",
                        json={"stars": -1},
                        headers=headers,
                    ),
                )
                assert w_neg.status_code == 422

                w_set = await cast(
                    Any,
                    client.post(
                        f"/admin/players/{target.unique_id}/wanted",
                        json={"stars": 4},
                        headers=headers,
                    ),
                )
                assert w_set.status_code == 200
                active_wanted = await Wanted.objects.filter(
                    character=target_char, expired_at__isnull=True
                ).afirst()
                assert active_wanted is not None
                assert active_wanted.wanted_remaining > 0

                w_clr = await cast(
                    Any,
                    client.post(
                        f"/admin/players/{target.unique_id}/wanted",
                        json={"stars": 0},
                        headers=headers,
                    ),
                )
                assert w_clr.status_code == 200
                assert not await Wanted.objects.filter(
                    character=target_char, expired_at__isnull=True
                ).aexists()
    finally:
        await Wanted.objects.filter(character__player_id__in=fixtures.tracked_players).adelete()
        await ForcedNameLog.objects.filter(player_id__in=fixtures.tracked_players).adelete()
        await DashboardAuditLog.objects.filter(actor_player_id__in=fixtures.tracked_players).adelete()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_admin_world_list_allowlisted_spawn_and_remove():
    fixtures = DashboardFixtures()
    created_tp_ids: list[int] = []
    created_garage_ids: list[int] = []
    created_pump_ids: list[int] = []
    created_dealer_ids: list[int] = []
    try:
        admin = await fixtures.make_member(character_names=["AdminWorld"])
        await Player.objects.filter(pk=admin.pk).aupdate(adminstrator=True)
        headers = _headers(signed_token(admin, member=True))

        async with _fake_mod_server(roster=[]):
            with _client() as client:
                # Reject arbitrary kind
                bad_kind = await cast(
                    Any,
                    client.post(
                        "/admin/world/spawn",
                        json={
                            "kind": "amc.models.Player",
                            "params": {"x": 1, "y": 2, "z": 3},
                        },
                        headers=headers,
                    ),
                )
                assert bad_kind.status_code == 422

                bad_coords = await cast(
                    Any,
                    client.post(
                        "/admin/world/spawn",
                        json={"kind": "garage", "params": {"x": math.nan, "y": 2, "z": 3}},
                        headers=headers,
                    ),
                )
                # json encoding nan fails or backend validates
                assert bad_coords.status_code in (400, 422)

                # 1. Spawn teleport_point
                tp_name = f"WTP_{uuid.uuid4().hex[:6]}"
                sp_tp = await cast(
                    Any,
                    client.post(
                        "/admin/world/spawn",
                        json={
                            "kind": "teleport_point",
                            "params": {"name": tp_name, "x": 10, "y": 20, "z": 30},
                        },
                        headers=headers,
                    ),
                )
                assert sp_tp.status_code == 200
                tp_id = sp_tp.json()["detail"]["asset_id"]
                created_tp_ids.append(tp_id)

                # 2. Spawn garage
                sp_g = await cast(
                    Any,
                    client.post(
                        "/admin/world/spawn",
                        json={
                            "kind": "garage",
                            "params": {"x": 50, "y": 60, "z": 70, "yaw": 90, "notes": "Test Garage"},
                        },
                        headers=headers,
                    ),
                )
                assert sp_g.status_code == 200
                g_id = sp_g.json()["detail"]["asset_id"]
                created_garage_ids.append(g_id)

                # 3. Spawn fuel_pump
                sp_fp = await cast(
                    Any,
                    client.post(
                        "/admin/world/spawn",
                        json={
                            "kind": "fuel_pump",
                            "params": {"x": 80, "y": 90, "z": 100, "notes": "Pump A"},
                        },
                        headers=headers,
                    ),
                )
                assert sp_fp.status_code == 200
                fp_id = sp_fp.json()["detail"]["asset_id"]
                created_pump_ids.append(fp_id)

                # 4. Spawn dealership (reject invalid key, accept valid key)
                bad_dl = await cast(
                    Any,
                    client.post(
                        "/admin/world/spawn",
                        json={
                            "kind": "dealership",
                            "params": {"vehicle_key": "NoSuchCar", "x": 1, "y": 2, "z": 3},
                        },
                        headers=headers,
                    ),
                )
                assert bad_dl.status_code == 422

                sp_dl = await cast(
                    Any,
                    client.post(
                        "/admin/world/spawn",
                        json={
                            "kind": "dealership",
                            "params": {"vehicle_key": "Tuscan", "x": 100, "y": 200, "z": 300},
                        },
                        headers=headers,
                    ),
                )
                assert sp_dl.status_code == 200
                dl_id = sp_dl.json()["detail"]["asset_id"]
                created_dealer_ids.append(dl_id)

                # List world assets
                world_resp = await cast(Any, client.get("/admin/world", headers=headers))
                assert world_resp.status_code == 200
                assets = world_resp.json()["assets"]
                assert any(row["id"] == tp_id for row in assets["teleport_points"])
                assert any(row["id"] == g_id for row in assets["garages"])
                assert any(row["id"] == fp_id for row in assets["fuel_pumps"])
                assert any(row["id"] == dl_id for row in assets["dealerships"])

                # Remove each + check 404 on repeat
                for kind, aid in [
                    ("teleport_point", tp_id),
                    ("garage", g_id),
                    ("fuel_pump", fp_id),
                    ("dealership", dl_id),
                ]:
                    rm = await cast(
                        Any,
                        client.post(
                            "/admin/world/remove",
                            json={"kind": kind, "asset_id": aid},
                            headers=headers,
                        ),
                    )
                    assert rm.status_code == 200
                    rm_missing = await cast(
                        Any,
                        client.post(
                            "/admin/world/remove",
                            json={"kind": kind, "asset_id": aid},
                            headers=headers,
                        ),
                    )
                    assert rm_missing.status_code == 404
    finally:
        if created_tp_ids:
            await TeleportPoint.objects.filter(pk__in=created_tp_ids).adelete()
        if created_garage_ids:
            await Garage.objects.filter(pk__in=created_garage_ids).adelete()
        if created_pump_ids:
            await WorldObject.objects.filter(
                pk__in=created_pump_ids, asset_path=FUEL_PUMP_ASSET_PATH
            ).adelete()
        if created_dealer_ids:
            await VehicleDealership.objects.filter(pk__in=created_dealer_ids).adelete()
        await DashboardAuditLog.objects.filter(actor_player_id__in=fixtures.tracked_players).adelete()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_admin_economy_read_and_bounded_patch():
    fixtures = DashboardFixtures()
    async with isolated_finance_state():
        orig_wanted = await WantedSystemConfig.objects.filter(pk=1).afirst()
        orig_wanted_vals = (
            {
                "police_required": orig_wanted.police_required,
                "markwanted_ttl_minutes": orig_wanted.markwanted_ttl_minutes,
            }
            if orig_wanted is not None
            else None
        )
        orig_job = await JobPostingConfig.objects.filter(pk=1).afirst()
        orig_job_vals = (
            {
                "posting_rate_multiplier": orig_job.posting_rate_multiplier,
                "max_posts_per_tick": orig_job.max_posts_per_tick,
                "min_multiplier": orig_job.min_multiplier,
                "max_multiplier": orig_job.max_multiplier,
            }
            if orig_job is not None
            else None
        )
        try:
            admin = await fixtures.make_member(character_names=["AdminEcon"])
            await Player.objects.filter(pk=admin.pk).aupdate(adminstrator=True)
            headers = _headers(signed_token(admin, member=True))

            with _client() as client:
                get_resp = await cast(
                    Any, client.get("/admin/economy", headers=headers)
                )
                assert get_resp.status_code == 200
                body = get_resp.json()
                assert "posting_rate_multiplier" in body["job_posting"]
                assert "daily_interest_rate" in body["bank_policy"]
                assert "police_required" in body["wanted"]

                # Reject negative / out-of-bounds / unknown / NaN / inverted range
                for bad_payload in [
                    {"updates": {}},
                    {"updates": {"unknown_knob": 1}},
                    {"updates": {"posting_rate_multiplier": -0.5}},
                    {"updates": {"posting_rate_multiplier": 999.0}},
                    {"updates": {"daily_interest_rate": 0.9}},
                    {"updates": {"min_multiplier": 3.0, "max_multiplier": 1.0}},
                    {"updates": {"max_posts_per_tick": True}},
                ]:
                    bad = await cast(
                        Any,
                        client.patch(
                            "/admin/economy", json=bad_payload, headers=headers
                        ),
                    )
                    assert bad.status_code == 422

                nan_resp = await cast(
                    Any,
                    client.patch(
                        "/admin/economy",
                        data='{"updates": {"posting_rate_multiplier": "nan"}}',
                        content_type="application/json",
                        headers=headers,
                    ),
                )
                assert nan_resp.status_code == 422

                # Valid bounded update
                ok = await cast(
                    Any,
                    client.patch(
                        "/admin/economy",
                        json={
                            "updates": {
                                "posting_rate_multiplier": 1.75,
                                "max_posts_per_tick": 5,
                                "daily_interest_rate": 0.035,
                                "police_required": False,
                            }
                        },
                        headers=headers,
                    ),
                )
                assert ok.status_code == 200
                assert ok.json()["status"] == "updated"

                job_cfg = await JobPostingConfig.aget_config()
                bank_policy = await sync_to_async(BankPolicy.load)()
                wanted_cfg = await WantedSystemConfig.aget_config()
                assert job_cfg.posting_rate_multiplier == pytest.approx(1.75)
                assert job_cfg.max_posts_per_tick == 5
                assert bank_policy.daily_interest_rate == Decimal("0.035000")
                assert wanted_cfg.police_required is False

                assert await DashboardAuditLog.objects.filter(
                    actor_player=admin, action="admin_economy_patch"
                ).aexists()
        finally:
            if orig_wanted_vals is None:
                await WantedSystemConfig.objects.filter(pk=1).adelete()
            else:
                await WantedSystemConfig.objects.filter(pk=1).aupdate(**orig_wanted_vals)
            if orig_job_vals is not None:
                await JobPostingConfig.objects.filter(pk=1).aupdate(**orig_job_vals)
            await DashboardAuditLog.objects.filter(actor_player_id__in=fixtures.tracked_players).adelete()
            await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_admin_audit_query_filtering_and_ordering():
    fixtures = DashboardFixtures()
    try:
        admin = await fixtures.make_member(character_names=["AdminAudit"])
        await Player.objects.filter(pk=admin.pk).aupdate(adminstrator=True)
        headers = _headers(signed_token(admin, member=True))

        unique_action = f"test_audit_{uuid.uuid4().hex[:6]}"
        await DashboardAuditLog.objects.acreate(
            actor_player=admin,
            action=unique_action,
            target_kind="player",
            target_id="100",
            outcome="ok",
            detail={"seq": 1},
        )
        await DashboardAuditLog.objects.acreate(
            actor_player=admin,
            action=unique_action,
            target_kind="player",
            target_id="200",
            outcome="error",
            detail={"seq": 2},
        )

        with _client() as client:
            resp = await cast(
                Any,
                client.get(
                    f"/admin/audit?limit=10&action={unique_action}",
                    headers=headers,
                ),
            )
            assert resp.status_code == 200
            items = resp.json()["items"]
            assert [i["target_id"] for i in items] == ["200", "100"]
            assert items[0]["actor_name"] is not None

            resp_err = await cast(
                Any,
                client.get(
                    f"/admin/audit?action={unique_action}&outcome=error",
                    headers=headers,
                ),
            )
            assert resp_err.status_code == 200
            err_items = resp_err.json()["items"]
            assert len(err_items) == 1
            assert err_items[0]["target_id"] == "200"

            bad_limit = await cast(
                Any, client.get("/admin/audit?limit=500", headers=headers)
            )
            assert bad_limit.status_code == 422
    finally:
        await DashboardAuditLog.objects.filter(actor_player_id__in=fixtures.tracked_players).adelete()
        await fixtures.cleanup()
