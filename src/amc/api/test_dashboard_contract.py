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
from amc.models import GameEvent, PoliceSession
from amc.test_dashboard_helpers import DashboardFixtures, signed_token

# (router, method, concrete_path, endpoint_id, gate)
# gate: "member" | "admin" | "police_or_admin" | "event_staff"
# All phase 00b stub endpoints are now implemented; keep list empty as an invariant.
STUB_ENDPOINTS: list[tuple[Any, str, str, str, str]] = []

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
    # Wave 1A Money
    (dashboard_money_routes.dashboard_money_router, "get", "/loans"),
    (dashboard_money_routes.dashboard_money_router, "post", "/bank/preview"),
    (dashboard_money_routes.dashboard_money_router, "post", "/bank/donate"),
    (dashboard_money_routes.dashboard_money_router, "post", "/bank/loan"),
    (dashboard_money_routes.dashboard_money_router, "post", "/bank/burn"),
    (dashboard_money_routes.dashboard_money_router, "patch", "/character/saving-rate"),
    (dashboard_money_routes.dashboard_money_router, "patch", "/character/repayment-rate"),
    (dashboard_money_routes.dashboard_money_router, "post", "/vouchers/redeem"),
    # Wave 1B Gov / UBI / Treasury
    (dashboard_gov_routes.dashboard_gov_router, "post", "/character/ubi"),
    (dashboard_gov_routes.dashboard_gov_router, "post", "/gov/activate"),
    (dashboard_gov_routes.dashboard_gov_router, "get", "/gov/overview"),
    (dashboard_gov_routes.dashboard_gov_router, "get", "/gov/treasury"),
    # Wave 1C Events
    (dashboard_events_routes.dashboard_events_router, "get", "/events"),
    (dashboard_events_routes.dashboard_events_router, "get", "/events/scheduled/{scheduled_event_id}"),
    (dashboard_events_routes.dashboard_events_router, "get", "/events/{event_id}"),
    (dashboard_events_routes.dashboard_events_router, "get", "/events/{event_id}/results"),
    (dashboard_events_routes.dashboard_events_router, "post", "/events/{event_id}/legality"),
    (dashboard_events_routes.dashboard_events_router, "get", "/events/{event_id}/standings"),
    # Wave 1D Radio
    (dashboard_radio_routes.dashboard_radio_router, "post", "/radio/request"),
    (dashboard_radio_routes.dashboard_radio_router, "get", "/radio"),
    (dashboard_radio_routes.dashboard_radio_router, "get", "/radio/my-requests"),
    (dashboard_radio_routes.dashboard_radio_router, "post", "/radio/vote"),
    (dashboard_radio_routes.dashboard_radio_router, "post", "/radio/skip"),
    (dashboard_radio_routes.dashboard_radio_router, "post", "/radio/queue-trending"),
    (dashboard_radio_routes.dashboard_radio_router, "get", "/radio/playlists"),
    (dashboard_radio_routes.dashboard_radio_router, "get", "/radio/playlists/{playlist_id}"),
    (dashboard_radio_routes.dashboard_radio_router, "post", "/radio/playlists"),
    (dashboard_radio_routes.dashboard_radio_router, "patch", "/radio/playlists/{playlist_id}"),
    (dashboard_radio_routes.dashboard_radio_router, "delete", "/radio/playlists/{playlist_id}"),
    (dashboard_radio_routes.dashboard_radio_router, "post", "/radio/playlists/{playlist_id}/songs"),
    (dashboard_radio_routes.dashboard_radio_router, "delete", "/radio/playlists/{playlist_id}/songs/{song_id}"),
    (dashboard_radio_routes.dashboard_radio_router, "post", "/radio/playlists/{playlist_id}/reorder"),
    (dashboard_radio_routes.dashboard_radio_router, "post", "/radio/playlists/{playlist_id}/clear"),
    (dashboard_radio_routes.dashboard_radio_router, "post", "/radio/playlists/{playlist_id}/play"),
    # Wave 1E Road Assistance & Police
    (dashboard_rescue_routes.dashboard_rescue_router, "post", "/character/police-duty"),
    (dashboard_rescue_routes.dashboard_rescue_router, "get", "/rescue/board"),
    (dashboard_rescue_routes.dashboard_rescue_router, "post", "/rescue"),
    (dashboard_rescue_routes.dashboard_rescue_router, "post", "/rescue/{rescue_id}/respond"),
    (dashboard_rescue_routes.dashboard_rescue_router, "get", "/police"),
    (dashboard_rescue_routes.dashboard_rescue_router, "post", "/character/rp-mode"),
    (dashboard_rescue_routes.dashboard_rescue_router, "get", "/assistance/status"),
    (dashboard_rescue_routes.dashboard_rescue_router, "post", "/assistance/refuel"),
    (dashboard_rescue_routes.dashboard_rescue_router, "post", "/assistance/repair"),
    # Wave 2A Garage (Vehicles, Catalog, Rentals, Decals)
    (dashboard_vehicles_routes.dashboard_vehicles_router, "get", "/vehicles"),
    (dashboard_vehicles_routes.dashboard_vehicles_router, "get", "/vehicles/catalog"),
    (dashboard_vehicles_routes.dashboard_vehicles_router, "get", "/vehicles/{vehicle_id}"),
    (dashboard_vehicles_routes.dashboard_vehicles_router, "get", "/vehicles/{vehicle_id}/parts"),
    (dashboard_vehicles_routes.dashboard_vehicles_router, "get", "/decals"),
    (dashboard_vehicles_routes.dashboard_vehicles_router, "get", "/rentals"),
    (dashboard_vehicles_routes.dashboard_vehicles_router, "post", "/vehicles/{vehicle_id}/rental"),
    (dashboard_vehicles_routes.dashboard_vehicles_router, "post", "/vehicles/{vehicle_id}/rent"),
    (dashboard_vehicles_routes.dashboard_vehicles_router, "post", "/vehicles/{vehicle_id}/despawn"),
    (dashboard_vehicles_routes.dashboard_vehicles_router, "patch", "/vehicles/{vehicle_id}"),
    (dashboard_vehicles_routes.dashboard_vehicles_router, "delete", "/decals/{decal_id}"),
    # Wave 2B Power Calculator & Travel
    (dashboard_power_routes.dashboard_power_router, "get", "/power/vehicles"),
    (dashboard_power_routes.dashboard_power_router, "get", "/power/parts"),
    (dashboard_power_routes.dashboard_power_router, "get", "/power/setup"),
    (dashboard_power_routes.dashboard_power_router, "get", "/power/recommend"),
    (dashboard_power_routes.dashboard_power_router, "get", "/power/version"),
    (dashboard_travel_routes.dashboard_travel_router, "get", "/travel/points"),
    (dashboard_travel_routes.dashboard_travel_router, "post", "/teleport"),
    # Wave 2C Account & Character Settings
    (dashboard_settings_routes.dashboard_settings_router, "get", "/sessions"),
    (dashboard_settings_routes.dashboard_settings_router, "get", "/character"),
    (dashboard_settings_routes.dashboard_settings_router, "get", "/character/location"),
    (dashboard_settings_routes.dashboard_settings_router, "get", "/deliveries/summary"),
    (dashboard_settings_routes.dashboard_settings_router, "post", "/character/rename"),
    (dashboard_settings_routes.dashboard_settings_router, "get", "/player"),
    # Wave 2D Community & Credits
    (dashboard_social_routes.dashboard_social_router, "get", "/criminals"),
    (dashboard_social_routes.dashboard_social_router, "post", "/social/thank"),
    (dashboard_social_routes.dashboard_social_router, "get", "/social/thanks"),
    (dashboard_social_routes.dashboard_social_router, "get", "/community"),
    (dashboard_social_routes.dashboard_social_router, "get", "/credits"),
    # Wave 3A Event Control & SSE Stream
    (dashboard_events_routes.dashboard_events_router, "post", "/events/{event_id}/control/{action}"),
    (dashboard_events_routes.dashboard_events_router, "get", "/stream"),
    # Wave 3B Admin Operations Console (EP-85..EP-101)
    (dashboard_admin_routes.dashboard_admin_router, "get", "/admin/summary"),
    (dashboard_admin_routes.dashboard_admin_router, "get", "/admin/players"),
    (dashboard_admin_routes.dashboard_admin_router, "get", "/admin/players/{target_id}"),
    (dashboard_admin_routes.dashboard_admin_router, "post", "/admin/players/{target_id}/mute"),
    (dashboard_admin_routes.dashboard_admin_router, "post", "/admin/players/{target_id}/unmute"),
    (dashboard_admin_routes.dashboard_admin_router, "get", "/admin/players/{target_id}/cargo"),
    (dashboard_admin_routes.dashboard_admin_router, "post", "/admin/players/{target_id}/teleport"),
    (dashboard_admin_routes.dashboard_admin_router, "post", "/admin/players/{target_id}/force-rename"),
    (dashboard_admin_routes.dashboard_admin_router, "post", "/admin/players/{target_id}/clear-name"),
    (dashboard_admin_routes.dashboard_admin_router, "post", "/admin/players/{target_id}/noteleport"),
    (dashboard_admin_routes.dashboard_admin_router, "post", "/admin/players/{target_id}/wanted"),
    (dashboard_admin_routes.dashboard_admin_router, "get", "/admin/world"),
    (dashboard_admin_routes.dashboard_admin_router, "post", "/admin/world/spawn"),
    (dashboard_admin_routes.dashboard_admin_router, "post", "/admin/world/remove"),
    (dashboard_admin_routes.dashboard_admin_router, "get", "/admin/economy"),
    (dashboard_admin_routes.dashboard_admin_router, "patch", "/admin/economy"),
    (dashboard_admin_routes.dashboard_admin_router, "get", "/admin/audit"),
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


def test_all_dashboard_endpoints_implemented():
    """Ensure all phase 00b stub endpoints have been graduated to IMPLEMENTED_ENDPOINTS."""
    assert STUB_ENDPOINTS == []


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
