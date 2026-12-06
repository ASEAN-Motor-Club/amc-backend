"""Dashboard rescue, police duty, RP mode, and roadside assistance endpoints (stubbed in Wave 0).

Endpoints: EP-62, EP-63, EP-69..EP-71, EP-74, EP-114..EP-116.
"""

from __future__ import annotations

from ninja import Query, Router, Schema

from amc.api.dashboard_deps import (
    ErrorResponse,
    NotImplementedResponse,
    compute_capabilities,
    require_member,
)
from amc_backend.dashboard_auth import DashboardJWTBearer

dashboard_rescue_router = Router(tags=["dashboard-rescue"])

_STUB_RESPONSES = {
    403: ErrorResponse,
    404: ErrorResponse,
    501: NotImplementedResponse,
}


class PoliceDutyRequest(Schema):
    character_guid: str | None = None
    on_duty: bool | None = None


class RescueBoardResponse(Schema):
    open_rescues: list[dict] = []
    cooldown_remaining_seconds: int = 0


class RescueCreateRequest(Schema):
    character_guid: str | None = None
    message: str = ""


class RescueRespondRequest(Schema):
    character_guid: str | None = None


class PoliceBoardResponse(Schema):
    wanted: list[dict] = []
    stats: dict = {}
    shifts: list[dict] = []


class ActionStatusResponse(Schema):
    status: str


class RpModeRequest(Schema):
    character_guid: str | None = None
    enabled: bool | None = None


class AssistanceStatusResponse(Schema):
    character_guid: str | None = None
    cooldown_remaining_seconds: int = 0


class AssistanceActionRequest(Schema):
    character_guid: str | None = None


@dashboard_rescue_router.post(
    "/character/police-duty",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Toggle police duty status (EP-63, stub)",
)
async def toggle_police_duty(request, payload: PoliceDutyRequest | None = None):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-63"}


@dashboard_rescue_router.get(
    "/rescue/board",
    response={200: RescueBoardResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Open rescue requests and caller cooldown (EP-69, stub)",
)
async def rescue_board(request, character_guid: str | None = Query(None)):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-69"}


@dashboard_rescue_router.post(
    "/rescue",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Create an online rescue request (EP-70, stub)",
)
async def create_rescue(request, payload: RescueCreateRequest | None = None):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-70"}


@dashboard_rescue_router.post(
    "/rescue/{rescue_id}/respond",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Respond to an open rescue request (EP-71, stub)",
)
async def respond_rescue(
    request, rescue_id: int, payload: RescueRespondRequest | None = None
):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-71"}


@dashboard_rescue_router.get(
    "/police",
    response={200: PoliceBoardResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Police duty board: wanted list, stats, shifts (EP-74, stub)",
)
async def police_board(request, character_guid: str | None = Query(None)):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    caps = await compute_capabilities(user.player)
    if not (caps["police_on_duty"] or caps["admin"]):
        return 403, {"error": "forbidden"}
    return 501, {"error": "not_implemented", "endpoint": "EP-74"}


@dashboard_rescue_router.post(
    "/character/rp-mode",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Toggle RP mode (EP-62, stub)",
)
async def toggle_rp_mode(request, payload: RpModeRequest | None = None):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-62"}


@dashboard_rescue_router.get(
    "/assistance/status",
    response={200: AssistanceStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Roadside refuel/repair eligibility and cooldown (EP-114, stub)",
)
async def assistance_status(request, character_guid: str | None = Query(None)):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-114"}


@dashboard_rescue_router.post(
    "/assistance/refuel",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Request roadside refuel (EP-115, stub)",
)
async def assistance_refuel(request, payload: AssistanceActionRequest | None = None):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-115"}


@dashboard_rescue_router.post(
    "/assistance/repair",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Request roadside repair (EP-116, stub)",
)
async def assistance_repair(request, payload: AssistanceActionRequest | None = None):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-116"}
