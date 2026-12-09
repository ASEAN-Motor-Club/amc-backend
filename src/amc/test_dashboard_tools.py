"""Tests for Wave 2 Track B dashboard tools: Power Calculator & Travel/Teleport.

Covers:
- Power Calculator: GET /power/vehicles, /power/parts (EP-43), /power/setup (EP-44),
  /power/recommend (EP-45), /power/version (EP-46), and snapshot-missing degradation.
- Travel / Teleport: GET /travel/points and POST /teleport (EP-75), including auth,
  character ownership, online verification, RP mode, no_teleport/wanted/jail/police
  guards, cooldown enforcement, mod-server invocation, and audit logging.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
from typing import Any, Self, cast
from unittest.mock import patch

import pytest
from aiohttp import web
from django.conf import settings
from django.contrib.gis.geos import Point
from django.core.cache import cache
from django.utils import timezone
from ninja.testing import TestAsyncClient

from amc.api import dashboard_power_routes, dashboard_travel_routes
from amc.models import (
    DashboardAuditLog,
    PendingWanted,
    Player,
    PoliceSession,
    TTClass,
    TeleportPoint,
    Wanted,
)
from amc.test_dashboard_helpers import DashboardFixtures, signed_token


@contextmanager
def _power_client():
    router = dashboard_power_routes.dashboard_power_router
    prev_api = getattr(router, "api", None)
    try:
        yield TestAsyncClient(router)
    finally:
        router.api = prev_api


@contextmanager
def _travel_client():
    router = dashboard_travel_routes.dashboard_travel_router
    prev_api = getattr(router, "api", None)
    try:
        yield TestAsyncClient(router)
    finally:
        router.api = prev_api


def _headers(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


class FakeModServer:
    """Minimal loopback mod server implementing /players and /players/{id}/teleport."""

    def __init__(
        self,
        *,
        roster: list[dict[str, Any]] | None = None,
        teleport_status: int = 200,
    ) -> None:
        self.roster = list(roster) if roster is not None else []
        self.teleport_status = teleport_status
        self.teleport_calls: list[tuple[str, dict[str, Any]]] = []
        self.base_url: str | None = None
        self._runner: web.AppRunner | None = None

    async def __aenter__(self) -> Self:
        app = web.Application()
        app.router.add_get("/players", self._players)
        app.router.add_post("/players/{player_id}/teleport", self._teleport)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *exc_info) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    async def _players(self, request: web.Request) -> web.Response:
        return web.json_response({"data": self.roster})

    async def _teleport(self, request: web.Request) -> web.Response:
        player_id = request.match_info["player_id"]
        payload = await request.json()
        self.teleport_calls.append((player_id, payload))
        if self.teleport_status != 200:
            return web.json_response({"error": "mod_failed"}, status=self.teleport_status)
        return web.json_response({"status": "ok"})


async def _cleanup(
    fixtures: DashboardFixtures,
    *,
    point_ids: list[int] | None = None,
    tt_class_ids: list[int] | None = None,
) -> None:
    player_ids = list(fixtures.tracked_players)
    char_ids = list(fixtures.tracked_characters)
    if char_ids:
        await PoliceSession.objects.filter(character_id__in=char_ids).adelete()
        await PendingWanted.objects.filter(character_id__in=char_ids).adelete()
        await Wanted.objects.filter(character_id__in=char_ids).adelete()
        await TeleportPoint.objects.filter(character_id__in=char_ids).adelete()
    if point_ids:
        await TeleportPoint.objects.filter(pk__in=point_ids).adelete()
    if tt_class_ids:
        await TTClass.objects.filter(pk__in=tt_class_ids).adelete()
    if player_ids:
        await DashboardAuditLog.objects.filter(actor_player_id__in=player_ids).adelete()
    await fixtures.cleanup()


@pytest.fixture(autouse=True)
def _reset_cache():
    cache.clear()
    yield
    cache.clear()


# ---------------------------------------------------------------------------
# Power Calculator tests (EP-43..EP-46 + /power/vehicles)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/power/vehicles",
        "/power/parts",
        "/power/setup?engine=SmallBlock_240HP",
        "/power/recommend?target_hp=300",
        "/power/version",
    ],
)
@pytest.mark.asyncio
@pytest.mark.django_db
async def test_power_endpoints_enforce_member_gate(path):
    fixtures = DashboardFixtures()
    try:
        member = await fixtures.make_member()
        with _power_client() as client:
            unauth = await cast(Any, client.get(path))
            assert unauth.status_code == 401

            non_member = await cast(
                Any,
                client.get(path, headers=_headers(signed_token(member, member=False))),
            )
            assert non_member.status_code == 403
            assert non_member.json() == {"error": "not_member"}
    finally:
        await _cleanup(fixtures)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_power_vehicles_and_parts_and_ev_handling():
    fixtures = DashboardFixtures()
    tt_ids: list[int] = []
    try:
        member = await fixtures.make_member()
        tt_cls = await TTClass.objects.acreate(name="W2B-Test-315", max_hp=315)
        tt_ids.append(tt_cls.pk)
        headers = _headers(signed_token(member, member=True))

        with _power_client() as client:
            veh_resp = await cast(Any, client.get("/power/vehicles?q=tuscan", headers=headers))
            assert veh_resp.status_code == 200
            veh_data = veh_resp.json()
            assert any(v["id"] == "Tuscan" for v in veh_data["vehicles"])
            assert any(c["name"] == "W2B-Test-315" and c["max_hp"] == 315 for c in veh_data["classes"])

            parts_resp = await cast(
                Any, client.get("/power/parts?vehicle=tuscan&category=car", headers=headers)
            )
            assert parts_resp.status_code == 200
            pdata = parts_resp.json()
            assert pdata["vehicle"] == "Tuscan"
            assert pdata["default_engine"]
            assert len(pdata["engines"]) > 0
            assert len(pdata["intakes"]) > 0
            assert len(pdata["turbochargers"]) > 0
            assert all(e["category"] == "car" for e in pdata["engines"])
            assert pdata["provenance"]["model_version"] == "1.1.0"

            ev_parts = await cast(Any, client.get("/power/parts?vehicle=EVan", headers=headers))
            assert ev_parts.status_code == 200
            ev_data = ev_parts.json()
            assert ev_data["default_engine"] == "Electric_130HP"
            assert ev_data["intakes"] == []
            assert ev_data["turbochargers"] == []

            bad_veh = await cast(Any, client.get("/power/parts?vehicle=NoSuchCar", headers=headers))
            assert bad_veh.status_code == 404
            assert bad_veh.json() == {"error": "unknown_vehicle"}

            bad_cat = await cast(Any, client.get("/power/parts?category=spaceship", headers=headers))
            assert bad_cat.status_code == 422
            assert bad_cat.json() == {"error": "invalid_category"}
    finally:
        await _cleanup(fixtures, tt_class_ids=tt_ids)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_power_setup_computes_golden_dyno_ev_and_validation():
    fixtures = DashboardFixtures()
    try:
        member = await fixtures.make_member()
        headers = _headers(signed_token(member, member=True))

        with _power_client() as client:
            dyno = await cast(
                Any,
                client.get(
                    "/power/setup?engine=SmallBlock_240HP&intake=201&turbo=Turbocharger_Stage1&include_curve=true",
                    headers=headers,
                ),
            )
            assert dyno.status_code == 200
            body = dyno.json()
            assert body["engine_part"] == "SmallBlock_240HP"
            assert body["hp"] == pytest.approx(293.2, abs=0.5)
            assert body["peak_torque_nm"] == pytest.approx(413.0, abs=1.0)
            assert body["peak_power_rpm"] == pytest.approx(6216, abs=20)
            assert len(body["curve_points"]) > 10

            # Vehicle default engine + EV resolution
            ev_setup = await cast(Any, client.get("/power/setup?vehicle=EVan", headers=headers))
            assert ev_setup.status_code == 200
            ev_body = ev_setup.json()
            assert ev_body["vehicle"] == "EVan"
            assert ev_body["is_ev"] is True
            assert ev_body["hp"] > 100

            # EV with induction rejected
            ev_bad = await cast(
                Any,
                client.get("/power/setup?vehicle=EVan&turbo=Turbocharger_Stage1", headers=headers),
            )
            assert ev_bad.status_code == 422
            assert ev_bad.json() == {"error": "ev_no_induction"}

            # Missing vehicle & engine
            missing = await cast(Any, client.get("/power/setup", headers=headers))
            assert missing.status_code == 422
            assert missing.json() == {"error": "vehicle_or_engine_required"}

            # Unknown part
            unknown_part = await cast(
                Any,
                client.get("/power/setup?engine=SmallBlock_240HP&intake=bogus", headers=headers),
            )
            assert unknown_part.status_code == 404
            assert unknown_part.json() == {"error": "unknown_part"}
    finally:
        await _cleanup(fixtures)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_power_recommend_and_version_and_missing_snapshot():
    fixtures = DashboardFixtures()
    tt_ids: list[int] = []
    try:
        member = await fixtures.make_member()
        tt_cls = await TTClass.objects.acreate(name="W2B-270", max_hp=270)
        tt_ids.append(tt_cls.pk)
        headers = _headers(signed_token(member, member=True))

        with _power_client() as client:
            rec_cls = await cast(
                Any,
                client.get(
                    "/power/recommend?target_class=W2B-270&branch=na&category=car&limit=5",
                    headers=headers,
                ),
            )
            assert rec_cls.status_code == 200
            rdata = rec_cls.json()
            assert rdata["target_class"] == "W2B-270"
            assert rdata["target_hp"] == 270.0
            assert len(rdata["results"]) <= 5
            assert all(abs(r["peak_power_hp"] - 270.0) <= 4.0 for r in rdata["results"])

            # Validation errors
            assert (
                await cast(Any, client.get("/power/recommend", headers=headers))
            ).status_code == 422
            assert (
                await cast(Any, client.get("/power/recommend?target_hp=2", headers=headers))
            ).status_code == 422
            assert (
                await cast(
                    Any,
                    client.get(
                        "/power/recommend?target_hp=300&min_mass=500&max_mass=100",
                        headers=headers,
                    ),
                )
            ).status_code == 422
            assert (
                await cast(
                    Any, client.get("/power/recommend?target_class=NoSuchClass", headers=headers)
                )
            ).status_code == 404

            ver = await cast(Any, client.get("/power/version", headers=headers))
            assert ver.status_code == 200
            vdata = ver.json()
            assert vdata["model_version"] == "1.1.0"
            assert vdata["data_version"] == "2026.12.1"
            assert "in_game" in vdata["validation"]

            # Graceful 503 if snapshot missing
            with patch(
                "amc.api.dashboard_power_routes.pdata._snapshot",
                side_effect=FileNotFoundError("missing snapshot"),
            ):
                degraded = await cast(Any, client.get("/power/parts", headers=headers))
                assert degraded.status_code == 503
                assert degraded.json() == {"error": "powercalc_unavailable"}
    finally:
        await _cleanup(fixtures, tt_class_ids=tt_ids)


# ---------------------------------------------------------------------------
# Travel / Teleport tests (GET /travel/points + EP-75 POST /teleport)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_travel_auth_and_points_directory():
    fixtures = DashboardFixtures()
    point_ids: list[int] = []
    try:
        member = await fixtures.make_member(character_names=["DriverOne"])
        other = await fixtures.make_other_player(character_names=["ForeignChar"])
        char = await member.characters.afirst()
        foreign_char = await other.characters.afirst()
        assert char is not None and foreign_char is not None

        pub = await TeleportPoint.objects.acreate(
            name="W2B_Plaza",
            character=None,
            location=Point(100_000.0, 0.0, 500.0, srid=0),
        )
        priv = await TeleportPoint.objects.acreate(
            name="W2B_Private",
            character=char,
            location=Point(200_000.0, 0.0, 500.0, srid=0),
        )
        point_ids.extend([pub.pk, priv.pk])

        with _travel_client() as client:
            assert (await cast(Any, client.get("/travel/points"))).status_code == 401
            assert (await cast(Any, client.post("/teleport", json={"point_name": "W2B_Plaza"}))).status_code == 401

            non_member_headers = _headers(signed_token(member, member=False))
            assert (
                await cast(Any, client.get("/travel/points", headers=non_member_headers))
            ).status_code == 403
            assert (
                await cast(
                    Any,
                    client.post(
                        "/teleport",
                        json={"point_name": "W2B_Plaza"},
                        headers=non_member_headers,
                    ),
                )
            ).status_code == 403

            member_headers = _headers(signed_token(member, member=True))
            # Foreign character GUID rejected
            idor = await cast(
                Any,
                client.get(
                    f"/travel/points?character_guid={foreign_char.guid}",
                    headers=member_headers,
                ),
            )
            assert idor.status_code == 403
            assert idor.json() == {"error": "invalid_character"}

            roster = [
                {
                    "CharacterGuid": char.guid,
                    "Location": {"X": 0.0, "Y": 0.0, "Z": 0.0},
                }
            ]
            async with FakeModServer(roster=roster) as fake_mod:
                with patch.object(settings, "MOD_SERVER_API_URL", fake_mod.base_url):
                    resp = await cast(
                        Any,
                        client.get(
                            f"/travel/points?character_guid={char.guid}",
                            headers=member_headers,
                        ),
                    )
            assert resp.status_code == 200
            data = resp.json()
            assert data["online"] is True
            assert data["can_teleport"] is True
            names = [p["name"] for p in data["points"]]
            assert "W2B_Plaza" in names
            assert "W2B_Private" not in names
            plaza = next(p for p in data["points"] if p["name"] == "W2B_Plaza")
            assert plaza["distance_km"] == pytest.approx(1.0, abs=0.01)
    finally:
        await _cleanup(fixtures, point_ids=point_ids)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_teleport_guards_and_execution_and_cooldown():
    fixtures = DashboardFixtures()
    point_ids: list[int] = []
    try:
        member = await fixtures.make_member(character_names=["Runner"])
        other = await fixtures.make_other_player(character_names=["Stranger"])
        char = await member.characters.afirst()
        foreign_char = await other.characters.afirst()
        assert char is not None and foreign_char is not None

        pub = await TeleportPoint.objects.acreate(
            name="W2B_Hub",
            character=None,
            location=Point(1234.0, 5678.0, 910.0, srid=0),
        )
        priv = await TeleportPoint.objects.acreate(
            name="W2B_SecretHome",
            character=char,
            location=Point(10.0, 20.0, 30.0, srid=0),
        )
        point_ids.extend([pub.pk, priv.pk])

        headers = _headers(signed_token(member, member=True))

        async with FakeModServer(roster=[]) as fake_mod:
            with (
                patch.object(settings, "MOD_SERVER_API_URL", fake_mod.base_url),
                _travel_client() as client,
            ):
                # 1. Offline -> 409 offline
                offline_resp = await cast(
                    Any,
                    client.post(
                        "/teleport",
                        json={"character_guid": char.guid, "point_name": "W2B_Hub"},
                        headers=headers,
                    ),
                )
                assert offline_resp.status_code == 409
                assert offline_resp.json() == {"error": "offline"}

                # Bring character online in mod roster
                fake_mod.roster = [
                    {"CharacterGuid": char.guid, "Location": {"X": 0.0, "Y": 0.0, "Z": 0.0}}
                ]

                # 2. Foreign character -> 403 invalid_character
                idor = await cast(
                    Any,
                    client.post(
                        "/teleport",
                        json={"character_guid": foreign_char.guid, "point_name": "W2B_Hub"},
                        headers=headers,
                    ),
                )
                assert idor.status_code == 403
                assert idor.json() == {"error": "invalid_character"}

                # 3. Empty point_name -> 422
                empty_pt = await cast(
                    Any,
                    client.post(
                        "/teleport",
                        json={"character_guid": char.guid, "point_name": "   "},
                        headers=headers,
                    ),
                )
                assert empty_pt.status_code == 422

                # 4. Unknown or personal point -> 404 point_not_found
                personal_pt = await cast(
                    Any,
                    client.post(
                        "/teleport",
                        json={"character_guid": char.guid, "point_name": "W2B_SecretHome"},
                        headers=headers,
                    ),
                )
                assert personal_pt.status_code == 404
                assert personal_pt.json() == {"error": "point_not_found"}

                # 5. RP mode blocked -> 403 rp_mode_blocked
                char.rp_mode = True
                await char.asave(update_fields=["rp_mode"])
                rp_resp = await cast(
                    Any,
                    client.post(
                        "/teleport",
                        json={"character_guid": char.guid, "point_name": "W2B_Hub"},
                        headers=headers,
                    ),
                )
                assert rp_resp.status_code == 403
                assert rp_resp.json() == {"error": "rp_mode_blocked"}
                char.rp_mode = False
                await char.asave(update_fields=["rp_mode"])

                # 6. Manual no_teleport blocked -> 403 teleport_blocked
                char.no_teleport = True
                await char.asave(update_fields=["no_teleport"])
                nt_resp = await cast(
                    Any,
                    client.post(
                        "/teleport",
                        json={"character_guid": char.guid, "point_name": "W2B_Hub"},
                        headers=headers,
                    ),
                )
                assert nt_resp.status_code == 403
                assert nt_resp.json() == {"error": "teleport_blocked"}
                char.no_teleport = False
                await char.asave(update_fields=["no_teleport"])

                # 7. Active Wanted blocked -> 403 teleport_blocked
                wanted = await Wanted.objects.acreate(
                    character=char, wanted_remaining=Wanted.INITIAL_WANTED_LEVEL
                )
                wanted_resp = await cast(
                    Any,
                    client.post(
                        "/teleport",
                        json={"character_guid": char.guid, "point_name": "W2B_Hub"},
                        headers=headers,
                    ),
                )
                assert wanted_resp.status_code == 403
                assert wanted_resp.json() == {"error": "teleport_blocked"}
                await wanted.adelete()

                # 8. On-duty police blocked -> 403 police_duty_blocked
                session = await PoliceSession.objects.acreate(character=char)
                pol_resp = await cast(
                    Any,
                    client.post(
                        "/teleport",
                        json={"character_guid": char.guid, "point_name": "W2B_Hub"},
                        headers=headers,
                    ),
                )
                assert pol_resp.status_code == 403
                assert pol_resp.json() == {"error": "police_duty_blocked"}
                await session.adelete()

                # 9. Jailed blocked -> 403 jailed
                char.jailed_until = timezone.now() + timedelta(minutes=5)
                await char.asave(update_fields=["jailed_until"])
                jail_resp = await cast(
                    Any,
                    client.post(
                        "/teleport",
                        json={"character_guid": char.guid, "point_name": "W2B_Hub"},
                        headers=headers,
                    ),
                )
                assert jail_resp.status_code == 403
                assert jail_resp.json() == {"error": "jailed"}
                char.jailed_until = None
                await char.asave(update_fields=["jailed_until"])

                # 10. Happy path (case-insensitive point name) -> 200 + mod call + audit
                ok_resp = await cast(
                    Any,
                    client.post(
                        "/teleport",
                        json={"character_guid": char.guid, "point_name": "w2b_hub"},
                        headers=headers,
                    ),
                )
                assert ok_resp.status_code == 200
                ok_body = ok_resp.json()
                assert ok_body["status"] == "teleported"
                assert ok_body["point_name"] == "W2B_Hub"
                assert ok_body["cooldown_remaining_seconds"] > 0

                assert len(fake_mod.teleport_calls) == 1
                pid_called, tp_payload = fake_mod.teleport_calls[0]
                assert pid_called == str(member.unique_id)
                assert tp_payload["Location"] == {"X": 1234.0, "Y": 5678.0, "Z": 910.0}
                assert tp_payload["Force"] is True
                assert tp_payload["NoVehicles"] is True
                assert tp_payload["bRemoveCargo"] is True

                audit_ok = await DashboardAuditLog.objects.filter(
                    actor_player=member,
                    actor_character=char,
                    action="travel.teleport",
                    outcome="ok",
                ).aexists()
                assert audit_ok is True

                # 11. Immediate second call hits cooldown -> 429 teleport_cooldown
                cd_resp = await cast(
                    Any,
                    client.post(
                        "/teleport",
                        json={"character_guid": char.guid, "point_name": "W2B_Hub"},
                        headers=headers,
                    ),
                )
                assert cd_resp.status_code == 429
                assert cd_resp.json()["error"] == "teleport_cooldown"
                assert cd_resp.json()["cooldown_remaining_seconds"] > 0

                pts_cd = await cast(
                    Any,
                    client.get(
                        f"/travel/points?character_guid={char.guid}",
                        headers=headers,
                    ),
                )
                assert pts_cd.status_code == 200
                assert pts_cd.json()["can_teleport"] is False
                assert pts_cd.json()["cooldown_remaining_seconds"] > 0
    finally:
        await _cleanup(fixtures, point_ids=point_ids)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_teleport_mod_failure_returns_502_and_audits():
    fixtures = DashboardFixtures()
    point_ids: list[int] = []
    try:
        member = await fixtures.make_member(character_names=["AdminRunner"])
        await Player.objects.filter(pk=member.pk).aupdate(adminstrator=True)
        char = await member.characters.afirst()
        assert char is not None

        pub = await TeleportPoint.objects.acreate(
            name="W2B_Airfield",
            character=None,
            location=Point(500.0, 600.0, 700.0, srid=0),
        )
        point_ids.append(pub.pk)

        headers = _headers(signed_token(member, member=True))
        roster = [{"CharacterGuid": char.guid, "Location": {"X": 0.0, "Y": 0.0, "Z": 0.0}}]

        async with FakeModServer(roster=roster, teleport_status=500) as fake_mod:
            with (
                patch.object(settings, "MOD_SERVER_API_URL", fake_mod.base_url),
                _travel_client() as client,
            ):
                resp = await cast(
                    Any,
                    client.post(
                        "/teleport",
                        json={"character_guid": char.guid, "point_name": "W2B_Airfield"},
                        headers=headers,
                    ),
                )
        assert resp.status_code == 502
        assert resp.json() == {"error": "teleport_failed"}
        # Admin call still attempted without NoVehicles
        assert len(fake_mod.teleport_calls) == 1
        assert "NoVehicles" not in fake_mod.teleport_calls[0][1]

        assert await DashboardAuditLog.objects.filter(
            actor_player=member,
            action="travel.teleport",
            outcome="mod_error",
        ).aexists()
    finally:
        await _cleanup(fixtures, point_ids=point_ids)
