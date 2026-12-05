"""Dashboard admin endpoints (stubbed in phase 00b).

All routes require ``require_admin`` (returns 404 for non-admins, D4).
Endpoints: EP-85..EP-101.
"""

from __future__ import annotations

from ninja import Query, Router, Schema

from amc.api.dashboard_deps import (
    ErrorResponse,
    NotImplementedResponse,
    require_admin,
)
from amc_backend.dashboard_auth import DashboardJWTBearer

dashboard_admin_router = Router(tags=["dashboard-admin"])

_ADMIN_STUB_RESPONSES = {
    403: ErrorResponse,
    404: ErrorResponse,
    501: NotImplementedResponse,
}


class AdminSummaryResponse(Schema):
    counts: dict = {}
    alerts: list[dict] = []


class AdminPlayersResponse(Schema):
    items: list[dict] = []


class AdminPlayerDetailResponse(Schema):
    target_id: int
    characters: list[dict] = []


class AdminMuteRequest(Schema):
    duration_minutes: int | None = None
    reason: str = ""


class AdminCargoResponse(Schema):
    target_id: int
    cargo: list[dict] = []


class AdminTeleportRequest(Schema):
    point_name: str | None = None
    x: float | None = None
    y: float | None = None
    z: float | None = None


class AdminForceRenameRequest(Schema):
    name: str = ""


class AdminNoTeleportRequest(Schema):
    enabled: bool = True


class AdminWantedRequest(Schema):
    stars: int = 1


class AdminWorldResponse(Schema):
    assets: dict = {}


class AdminWorldSpawnRequest(Schema):
    kind: str = ""
    params: dict = {}


class AdminWorldRemoveRequest(Schema):
    kind: str = ""
    asset_id: int = 0


class AdminEconomyResponse(Schema):
    job_posting: dict = {}
    wanted: dict = {}


class AdminEconomyPatchRequest(Schema):
    updates: dict = {}


class AdminAuditResponse(Schema):
    items: list[dict] = []


class ActionStatusResponse(Schema):
    status: str


@dashboard_admin_router.get(
    "/admin/summary",
    response={200: AdminSummaryResponse, **_ADMIN_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin overview counts and alerts (EP-85, stub)",
)
async def admin_summary(request):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    return 501, {"error": "not_implemented", "endpoint": "EP-85"}


@dashboard_admin_router.get(
    "/admin/players",
    response={200: AdminPlayersResponse, **_ADMIN_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Merged roster and DB player search (EP-86, stub)",
)
async def admin_players(request, q: str | None = Query(None)):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    return 501, {"error": "not_implemented", "endpoint": "EP-86"}


@dashboard_admin_router.get(
    "/admin/players/{target_id}",
    response={200: AdminPlayerDetailResponse, **_ADMIN_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin player detail drawer (EP-87, stub)",
)
async def admin_player_detail(request, target_id: int):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    return 501, {"error": "not_implemented", "endpoint": "EP-87"}


@dashboard_admin_router.post(
    "/admin/players/{target_id}/mute",
    response={200: ActionStatusResponse, **_ADMIN_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin persisted mute (EP-88, stub)",
)
async def admin_mute_player(
    request, target_id: int, payload: AdminMuteRequest | None = None
):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    return 501, {"error": "not_implemented", "endpoint": "EP-88"}


@dashboard_admin_router.post(
    "/admin/players/{target_id}/unmute",
    response={200: ActionStatusResponse, **_ADMIN_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin unmute and clear persisted flag (EP-89, stub)",
)
async def admin_unmute_player(request, target_id: int):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    return 501, {"error": "not_implemented", "endpoint": "EP-89"}


@dashboard_admin_router.get(
    "/admin/players/{target_id}/cargo",
    response={200: AdminCargoResponse, **_ADMIN_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin online cargo inspect (EP-90, stub)",
)
async def admin_player_cargo(request, target_id: int):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    return 501, {"error": "not_implemented", "endpoint": "EP-90"}


@dashboard_admin_router.post(
    "/admin/players/{target_id}/teleport",
    response={200: ActionStatusResponse, **_ADMIN_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin player teleport (EP-91, stub)",
)
async def admin_teleport_player(
    request, target_id: int, payload: AdminTeleportRequest | None = None
):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    return 501, {"error": "not_implemented", "endpoint": "EP-91"}


@dashboard_admin_router.post(
    "/admin/players/{target_id}/force-rename",
    response={200: ActionStatusResponse, **_ADMIN_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin forced name lock (EP-92, stub)",
)
async def admin_force_rename(
    request, target_id: int, payload: AdminForceRenameRequest | None = None
):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    return 501, {"error": "not_implemented", "endpoint": "EP-92"}


@dashboard_admin_router.post(
    "/admin/players/{target_id}/clear-name",
    response={200: ActionStatusResponse, **_ADMIN_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin clear forced name lock (EP-93, stub)",
)
async def admin_clear_name(request, target_id: int):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    return 501, {"error": "not_implemented", "endpoint": "EP-93"}


@dashboard_admin_router.post(
    "/admin/players/{target_id}/noteleport",
    response={200: ActionStatusResponse, **_ADMIN_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin silent no-teleport flag (EP-94, stub)",
)
async def admin_noteleport(
    request, target_id: int, payload: AdminNoTeleportRequest | None = None
):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    return 501, {"error": "not_implemented", "endpoint": "EP-94"}


@dashboard_admin_router.post(
    "/admin/players/{target_id}/wanted",
    response={200: ActionStatusResponse, **_ADMIN_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin set wanted state (EP-95, stub)",
)
async def admin_set_wanted(
    request, target_id: int, payload: AdminWantedRequest | None = None
):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    return 501, {"error": "not_implemented", "endpoint": "EP-95"}


@dashboard_admin_router.get(
    "/admin/world",
    response={200: AdminWorldResponse, **_ADMIN_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin grouped world assets (EP-96, stub)",
)
async def admin_world(request):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    return 501, {"error": "not_implemented", "endpoint": "EP-96"}


@dashboard_admin_router.post(
    "/admin/world/spawn",
    response={200: ActionStatusResponse, **_ADMIN_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin allow-listed world asset spawn (EP-97, stub)",
)
async def admin_world_spawn(request, payload: AdminWorldSpawnRequest | None = None):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    return 501, {"error": "not_implemented", "endpoint": "EP-97"}


@dashboard_admin_router.post(
    "/admin/world/remove",
    response={200: ActionStatusResponse, **_ADMIN_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin row-scoped world asset remove (EP-98, stub)",
)
async def admin_world_remove(request, payload: AdminWorldRemoveRequest | None = None):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    return 501, {"error": "not_implemented", "endpoint": "EP-98"}


@dashboard_admin_router.get(
    "/admin/economy",
    response={200: AdminEconomyResponse, **_ADMIN_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin economy configs (EP-99, stub)",
)
async def admin_economy(request):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    return 501, {"error": "not_implemented", "endpoint": "EP-99"}


@dashboard_admin_router.patch(
    "/admin/economy",
    response={200: ActionStatusResponse, **_ADMIN_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin bounded economy knob update (EP-100, stub)",
)
async def admin_economy_patch(
    request, payload: AdminEconomyPatchRequest | None = None
):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    return 501, {"error": "not_implemented", "endpoint": "EP-100"}


@dashboard_admin_router.get(
    "/admin/audit",
    response={200: AdminAuditResponse, **_ADMIN_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin DashboardAuditLog query (EP-101, stub)",
)
async def admin_audit(request, limit: int = Query(50, ge=1, le=200)):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    return 501, {"error": "not_implemented", "endpoint": "EP-101"}
