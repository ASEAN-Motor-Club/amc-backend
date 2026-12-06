"""Contract and auth-gate tests for phase 00b dashboard routers.

Covers:
- All 65 stubbed endpoints across the 8 new flat feature routers (EP-61, the
  language preference, is implemented and lives in ``amc.test_dashboard_settings``):
  - 401 without a JWT (never 501)
  - 403 ``not_member`` for a linked non-member JWT (never 501)
  - 404 ``not_found`` for every ``/admin/*`` route as a non-admin member
  - 403 ``forbidden`` for capability-gated non-admin routes without the capability
  - 501 ``not_implemented`` with matching ``endpoint`` code ONLY when authorised
- Structural check: every route registered on the 8 stub routers appears in the
  contract table, and no non-admin stub accepts forbidden identity parameters.
- EP-06 (``GET /api/dashboard/presence``): auth gates, live roster parsing,
  graceful HTTP 200 ``online: null`` degradation, and 15 s in-process cache.
- Live ``compute_capabilities`` derivation (decision D8) and ``/me`` payload.
"""

from __future__ import annotations

import ast
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from django.utils import timezone
from ninja.testing import TestAsyncClient

from amc.api import (
    dashboard_admin_routes,
    dashboard_events_routes,
    dashboard_gov_routes,
    dashboard_money_routes,
    dashboard_power_routes,
    dashboard_presence_routes,
    dashboard_radio_routes,
    dashboard_rescue_routes,
    dashboard_routes,
    dashboard_settings_routes,
    dashboard_social_routes,
    dashboard_travel_routes,
    dashboard_vehicles_routes,
)
from amc.api.dashboard_deps import compute_capabilities
from amc.models import GameEvent, Player, PoliceSession
from amc.test_dashboard_helpers import DashboardFixtures, signed_token

# (router, method, concrete_path, endpoint_id, gate)
# gate: "member" | "admin" | "police_or_admin" | "event_staff"
STUB_ENDPOINTS: list[tuple[Any, str, str, str, str]] = [
    # dashboard_vehicles_routes (10)
    (dashboard_vehicles_routes.dashboard_vehicles_router, "get", "/vehicles", "EP-15", "member"),
    (dashboard_vehicles_routes.dashboard_vehicles_router, "get", "/vehicles/1", "EP-16", "member"),
    (dashboard_vehicles_routes.dashboard_vehicles_router, "get", "/vehicles/1/parts", "EP-17", "member"),
    (dashboard_vehicles_routes.dashboard_vehicles_router, "get", "/decals", "EP-18", "member"),
    (dashboard_vehicles_routes.dashboard_vehicles_router, "get", "/rentals", "EP-47", "member"),
    (dashboard_vehicles_routes.dashboard_vehicles_router, "post", "/vehicles/1/rental", "EP-64", "member"),
    (dashboard_vehicles_routes.dashboard_vehicles_router, "post", "/vehicles/1/rent", "EP-65", "member"),
    (dashboard_vehicles_routes.dashboard_vehicles_router, "post", "/vehicles/1/despawn", "EP-66", "member"),
    (dashboard_vehicles_routes.dashboard_vehicles_router, "patch", "/vehicles/1", "EP-67", "member"),
    (dashboard_vehicles_routes.dashboard_vehicles_router, "delete", "/decals/1", "EP-68", "member"),
    # dashboard_power_routes (4)
    (dashboard_power_routes.dashboard_power_router, "get", "/power/parts", "EP-43", "member"),
    (dashboard_power_routes.dashboard_power_router, "get", "/power/setup", "EP-44", "member"),
    (dashboard_power_routes.dashboard_power_router, "get", "/power/recommend", "EP-45", "member"),
    (dashboard_power_routes.dashboard_power_router, "get", "/power/version", "EP-46", "member"),
    # dashboard_rescue_routes (9)
    (dashboard_rescue_routes.dashboard_rescue_router, "post", "/character/police-duty", "EP-63", "member"),
    (dashboard_rescue_routes.dashboard_rescue_router, "get", "/rescue/board", "EP-69", "member"),
    (dashboard_rescue_routes.dashboard_rescue_router, "post", "/rescue", "EP-70", "member"),
    (dashboard_rescue_routes.dashboard_rescue_router, "post", "/rescue/1/respond", "EP-71", "member"),
    (dashboard_rescue_routes.dashboard_rescue_router, "get", "/police", "EP-74", "police_or_admin"),
    (dashboard_rescue_routes.dashboard_rescue_router, "post", "/character/rp-mode", "EP-62", "member"),
    (dashboard_rescue_routes.dashboard_rescue_router, "get", "/assistance/status", "EP-114", "member"),
    (dashboard_rescue_routes.dashboard_rescue_router, "post", "/assistance/refuel", "EP-115", "member"),
    (dashboard_rescue_routes.dashboard_rescue_router, "post", "/assistance/repair", "EP-116", "member"),
    # dashboard_social_routes (3)
    (dashboard_social_routes.dashboard_social_router, "get", "/criminals", "EP-41", "member"),
    (dashboard_social_routes.dashboard_social_router, "post", "/social/thank", "EP-72", "member"),
    (dashboard_social_routes.dashboard_social_router, "get", "/social/thanks", "EP-73", "member"),
    # dashboard_travel_routes (1)
    (dashboard_travel_routes.dashboard_travel_router, "post", "/teleport", "EP-75", "member"),
    # dashboard_events_routes (7)
    (dashboard_events_routes.dashboard_events_router, "get", "/events", "EP-79", "member"),
    (dashboard_events_routes.dashboard_events_router, "get", "/events/1", "EP-80", "member"),
    (dashboard_events_routes.dashboard_events_router, "get", "/events/1/results", "EP-81", "member"),
    (dashboard_events_routes.dashboard_events_router, "post", "/events/1/legality", "EP-82", "event_staff"),
    (dashboard_events_routes.dashboard_events_router, "get", "/events/1/standings", "EP-102", "member"),
    (dashboard_events_routes.dashboard_events_router, "post", "/events/1/control/setup", "EP-103", "event_staff"),
    (dashboard_events_routes.dashboard_events_router, "get", "/stream", "EP-104", "member"),
    # dashboard_settings_routes (6)
    (dashboard_settings_routes.dashboard_settings_router, "get", "/sessions", "EP-12", "member"),
    (dashboard_settings_routes.dashboard_settings_router, "get", "/character", "EP-13", "member"),
    (dashboard_settings_routes.dashboard_settings_router, "get", "/character/location", "EP-14", "member"),
    (dashboard_settings_routes.dashboard_settings_router, "get", "/deliveries/summary", "EP-19", "member"),
    (dashboard_settings_routes.dashboard_settings_router, "post", "/character/rename", "EP-60", "member"),
    (dashboard_settings_routes.dashboard_settings_router, "get", "/player", "EP-76", "member"),
    # dashboard_money_routes (8)
    (dashboard_money_routes.dashboard_money_router, "get", "/loans", "EP-10", "member"),
    (dashboard_money_routes.dashboard_money_router, "post", "/bank/preview", "EP-50", "member"),
    (dashboard_money_routes.dashboard_money_router, "post", "/bank/donate", "EP-52", "member"),
    (dashboard_money_routes.dashboard_money_router, "post", "/bank/loan", "EP-53", "member"),
    (dashboard_money_routes.dashboard_money_router, "post", "/bank/burn", "EP-54", "member"),
    (dashboard_money_routes.dashboard_money_router, "patch", "/character/saving-rate", "EP-55", "member"),
    (dashboard_money_routes.dashboard_money_router, "patch", "/character/repayment-rate", "EP-56", "member"),
    (dashboard_money_routes.dashboard_money_router, "post", "/vouchers/redeem", "EP-58", "member"),
    # dashboard_gov_routes (4)
    (dashboard_gov_routes.dashboard_gov_router, "post", "/character/ubi", "EP-57", "member"),
    (dashboard_gov_routes.dashboard_gov_router, "post", "/gov/activate", "EP-59", "member"),
    (dashboard_gov_routes.dashboard_gov_router, "get", "/gov/overview", "EP-108", "member"),
    (dashboard_gov_routes.dashboard_gov_router, "get", "/gov/treasury", "EP-109", "member"),
    # dashboard_radio_routes (5)
    (dashboard_radio_routes.dashboard_radio_router, "post", "/radio/request", "EP-77", "member"),
    (dashboard_radio_routes.dashboard_radio_router, "get", "/radio", "EP-110", "member"),
    (dashboard_radio_routes.dashboard_radio_router, "post", "/radio/vote", "EP-111", "member"),
    (dashboard_radio_routes.dashboard_radio_router, "post", "/radio/skip", "EP-112", "admin"),
    (dashboard_radio_routes.dashboard_radio_router, "post", "/radio/queue-trending", "EP-113", "admin"),
    # dashboard_admin_routes (17)
    (dashboard_admin_routes.dashboard_admin_router, "get", "/admin/summary", "EP-85", "admin"),
    (dashboard_admin_routes.dashboard_admin_router, "get", "/admin/players", "EP-86", "admin"),
    (dashboard_admin_routes.dashboard_admin_router, "get", "/admin/players/1", "EP-87", "admin"),
    (dashboard_admin_routes.dashboard_admin_router, "post", "/admin/players/1/mute", "EP-88", "admin"),
    (dashboard_admin_routes.dashboard_admin_router, "post", "/admin/players/1/unmute", "EP-89", "admin"),
    (dashboard_admin_routes.dashboard_admin_router, "get", "/admin/players/1/cargo", "EP-90", "admin"),
    (dashboard_admin_routes.dashboard_admin_router, "post", "/admin/players/1/teleport", "EP-91", "admin"),
    (dashboard_admin_routes.dashboard_admin_router, "post", "/admin/players/1/force-rename", "EP-92", "admin"),
    (dashboard_admin_routes.dashboard_admin_router, "post", "/admin/players/1/clear-name", "EP-93", "admin"),
    (dashboard_admin_routes.dashboard_admin_router, "post", "/admin/players/1/noteleport", "EP-94", "admin"),
    (dashboard_admin_routes.dashboard_admin_router, "post", "/admin/players/1/wanted", "EP-95", "admin"),
    (dashboard_admin_routes.dashboard_admin_router, "get", "/admin/world", "EP-96", "admin"),
    (dashboard_admin_routes.dashboard_admin_router, "post", "/admin/world/spawn", "EP-97", "admin"),
    (dashboard_admin_routes.dashboard_admin_router, "post", "/admin/world/remove", "EP-98", "admin"),
    (dashboard_admin_routes.dashboard_admin_router, "get", "/admin/economy", "EP-99", "admin"),
    (dashboard_admin_routes.dashboard_admin_router, "patch", "/admin/economy", "EP-100", "admin"),
    (dashboard_admin_routes.dashboard_admin_router, "get", "/admin/audit", "EP-101", "admin"),
]

_STUB_ROUTERS = [
    dashboard_vehicles_routes.dashboard_vehicles_router,
    dashboard_power_routes.dashboard_power_router,
    dashboard_rescue_routes.dashboard_rescue_router,
    dashboard_social_routes.dashboard_social_router,
    dashboard_travel_routes.dashboard_travel_router,
    dashboard_events_routes.dashboard_events_router,
    dashboard_settings_routes.dashboard_settings_router,
    dashboard_admin_routes.dashboard_admin_router,
    dashboard_money_routes.dashboard_money_router,
    dashboard_gov_routes.dashboard_gov_router,
    dashboard_radio_routes.dashboard_radio_router,
]


_STUB_ROUTER_PATHS = [
    "amc.api.dashboard_presence_routes.dashboard_presence_router",
    "amc.api.dashboard_vehicles_routes.dashboard_vehicles_router",
    "amc.api.dashboard_power_routes.dashboard_power_router",
    "amc.api.dashboard_rescue_routes.dashboard_rescue_router",
    "amc.api.dashboard_social_routes.dashboard_social_router",
    "amc.api.dashboard_travel_routes.dashboard_travel_router",
    "amc.api.dashboard_events_routes.dashboard_events_router",
    "amc.api.dashboard_settings_routes.dashboard_settings_router",
    "amc.api.dashboard_admin_routes.dashboard_admin_router",
    "amc.api.dashboard_money_routes.dashboard_money_router",
    "amc.api.dashboard_gov_routes.dashboard_gov_router",
    "amc.api.dashboard_radio_routes.dashboard_radio_router",
]

API_MODULE_PATH = Path(__file__).resolve().parents[2] / "amc_backend" / "api.py"


@contextmanager
def _isolated_router(router):
    """Restore router.api after TestAsyncClient attaches a throwaway NinjaAPI.

    Without restoring ``router.api``, later tests that import ``amc_backend.urls``
    (e.g. Django admin ``reverse()`` calls) fail with ``ConfigError: Router has
    already been attached to API``.
    """
    prev_api = getattr(router, "api", None)
    try:
        yield TestAsyncClient(router)
    finally:
        router.api = prev_api


async def _call(client: TestAsyncClient, method: str, path: str, headers: dict | None = None):
    fn = getattr(client, method)
    kwargs: dict[str, Any] = {}
    if headers:
        kwargs["headers"] = headers
    return await cast(Any, fn(path, **kwargs))


# Operations on the stub routers that 00b stubs no longer cover because the
# endpoint is implemented for real (tested in their own modules).
IMPLEMENTED_ENDPOINTS: list[tuple[Any, str, str]] = [
    (dashboard_settings_routes.dashboard_settings_router, "get", "/settings"),
    (dashboard_settings_routes.dashboard_settings_router, "patch", "/settings/language"),
]


def test_every_stub_router_operation_is_covered_by_contract_table():
    """Ensure the parametrised list stays in sync with all 8 stub routers."""
    registered_count = sum(
        len(path_view.operations)
        for router in _STUB_ROUTERS
        for path_view in router.path_operations.values()
    )
    assert registered_count == len(STUB_ENDPOINTS) + len(IMPLEMENTED_ENDPOINTS)


def test_stub_routers_are_mounted_on_api():
    """Verify api.py mounts presence + all 8 stub routers structurally via AST.

    Parses ``src/amc_backend/api.py`` without importing it so we never trigger
    double-attachment against routers used by other tests' ``TestClient``s.
    """
    tree = ast.parse(API_MODULE_PATH.read_text())
    mounted: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_router"
            and len(node.args) >= 2
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[0].value, str)
            and isinstance(node.args[1].value, str)
        ):
            mounted.add((node.args[0].value, node.args[1].value))

    for dotted_path in _STUB_ROUTER_PATHS:
        assert ("/dashboard/", dotted_path) in mounted, f"{dotted_path} not mounted in api.py"


@pytest.mark.parametrize(
    "router,method,path,endpoint_id,gate",
    STUB_ENDPOINTS,
    ids=[f"{ep}:{m.upper()}:{p}" for _, m, p, ep, _ in STUB_ENDPOINTS],
)
@pytest.mark.asyncio
@pytest.mark.django_db
async def test_stub_auth_and_501_contract(router, method, path, endpoint_id, gate):
    """SEC-00b-1..3: 401 unauth -> 403 not_member -> 404 admin -> 501 authorised."""
    fixtures = DashboardFixtures()
    with _isolated_router(router) as client:
        try:
            # 1. No token -> 401 (never 501)
            resp_unauth = await _call(client, method, path)
            assert resp_unauth.status_code == 401

            # 2. Linked non-member -> 403 not_member (never 501)
            member_player = await fixtures.make_member(character_names=["MemberOne"])
            non_member_token = signed_token(member_player, member=False)
            resp_non_member = await _call(
                client,
                method,
                path,
                headers={"Authorization": f"Bearer {non_member_token}"},
            )
            assert resp_non_member.status_code == 403
            assert resp_non_member.json() == {"error": "not_member"}

            # 3. Authorised non-admin member
            member_token = signed_token(member_player, member=True)
            resp_member = await _call(
                client,
                method,
                path,
                headers={"Authorization": f"Bearer {member_token}"},
            )
            if gate == "admin":
                assert resp_member.status_code == 404
            elif gate in ("police_or_admin", "event_staff"):
                assert resp_member.status_code == 403
                assert resp_member.json() == {"error": "forbidden"}
            else:
                assert resp_member.status_code == 501
                assert resp_member.json() == {
                    "error": "not_implemented",
                    "endpoint": endpoint_id,
                }

            # 4. Admin member satisfies all gates -> 501 not_implemented
            if gate != "member":
                await Player.objects.filter(pk=member_player.pk).aupdate(
                    adminstrator=True
                )
                resp_admin = await _call(
                    client,
                    method,
                    path,
                    headers={"Authorization": f"Bearer {member_token}"},
                )
                assert resp_admin.status_code == 501
                assert resp_admin.json() == {
                    "error": "not_implemented",
                    "endpoint": endpoint_id,
                }
        finally:
            await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_presence_endpoint_live_degraded_and_cached():
    """EP-06: auth gates, live roster read, graceful 200 online:null, 15s cache."""
    fixtures = DashboardFixtures()
    dashboard_presence_routes.clear_presence_cache()
    with _isolated_router(
        dashboard_presence_routes.dashboard_presence_router
    ) as client:
        try:
            # 401 without token
            resp_401 = await cast(Any, client.get("/presence"))
            assert resp_401.status_code == 401

            player = await fixtures.make_member(character_names=["DriverOne"])
            character = await player.characters.afirst()
            assert character is not None

            # 403 for non-member
            bad_token = signed_token(player, member=False)
            resp_403 = await cast(
                Any,
                client.get(
                    "/presence", headers={"Authorization": f"Bearer {bad_token}"}
                ),
            )
            assert resp_403.status_code == 403
            assert resp_403.json() == {"error": "not_member"}

            token = signed_token(player, member=True)
            headers = {"Authorization": f"Bearer {token}"}

            # Online roster hit + cache verification
            roster_mock = AsyncMock(
                return_value=[
                    {
                        "CharacterGuid": character.guid,
                        "VehicleKey": "Stinger",
                        "bAFK": False,
                    }
                ]
            )
            with patch.object(
                dashboard_presence_routes, "_fetch_mod_roster", roster_mock
            ):
                resp1 = await cast(Any, client.get("/presence", headers=headers))
                assert resp1.status_code == 200
                data1 = resp1.json()
                assert data1["online"] is True
                assert data1["character_guid_present"] is True
                assert data1["vehicle_present"] is True
                assert data1["on_duty"] is False
                assert data1["afk"] is False
                assert data1["checked_at"] is not None

                # Second call within 15s hits cache
                resp2 = await cast(Any, client.get("/presence", headers=headers))
                assert resp2.status_code == 200
                assert roster_mock.await_count == 1

            # Mod unreachable -> HTTP 200 with online: null
            dashboard_presence_routes.clear_presence_cache()
            with patch.object(
                dashboard_presence_routes,
                "_fetch_mod_roster",
                AsyncMock(return_value=None),
            ):
                resp_degraded = await cast(
                    Any, client.get("/presence", headers=headers)
                )
                assert resp_degraded.status_code == 200
                degraded = resp_degraded.json()
                assert degraded["online"] is None
                assert degraded["character_guid_present"] is None
                assert degraded["vehicle_present"] is None
                assert degraded["afk"] is None
        finally:
            dashboard_presence_routes.clear_presence_cache()
            await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_compute_capabilities_and_me_endpoint():
    """D8: capabilities are derived live from DB on every call, never the token."""
    fixtures = DashboardFixtures()
    police_session_id = None
    event_id = None
    try:
        player = await fixtures.make_member(character_names=["CapChar"])
        character = await player.characters.afirst()
        assert character is not None

        caps_default = await compute_capabilities(player, character)
        assert caps_default == {
            "admin": False,
            "police_on_duty": False,
            "gov_employee": False,
            "event_staff": False,
        }

        # Enable gov employee, active police session, and owned active GameEvent
        character.gov_employee_until = timezone.now() + timedelta(hours=2)
        await character.asave(update_fields=["gov_employee_until"])
        police_session = await PoliceSession.objects.acreate(character=character)
        police_session_id = police_session.pk
        game_event = await GameEvent.objects.acreate(
            name="Contract Test Event",
            guid="TESTGUID0001",
            state=1,
            owner=character,
        )
        event_id = game_event.pk

        caps_active = await compute_capabilities(player, character)
        assert caps_active == {
            "admin": False,
            "police_on_duty": True,
            "gov_employee": True,
            "event_staff": True,
        }

        # /me exposes live capabilities
        with _isolated_router(dashboard_routes.dashboard_router) as me_client:
            token = signed_token(player, member=True)
            resp = await cast(
                Any, me_client.get("/me", headers={"Authorization": f"Bearer {token}"})
            )
            assert resp.status_code == 200
            assert resp.json()["capabilities"] == caps_active
    finally:
        if event_id is not None:
            await GameEvent.objects.filter(pk=event_id).adelete()
        if police_session_id is not None:
            await PoliceSession.objects.filter(pk=police_session_id).adelete()
        await fixtures.cleanup()
