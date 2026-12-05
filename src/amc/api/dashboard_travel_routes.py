"""Dashboard travel / teleport endpoints (stubbed in phase 00b).

Endpoints: EP-75.
"""

from __future__ import annotations

from ninja import Router, Schema

from amc.api.dashboard_deps import (
    ErrorResponse,
    NotImplementedResponse,
    require_member,
)
from amc_backend.dashboard_auth import DashboardJWTBearer

dashboard_travel_router = Router(tags=["dashboard-travel"])

_STUB_RESPONSES = {
    403: ErrorResponse,
    501: NotImplementedResponse,
}


class TeleportRequest(Schema):
    character_guid: str | None = None
    point_name: str = ""


class TeleportResponse(Schema):
    status: str


@dashboard_travel_router.post(
    "/teleport",
    response={200: TeleportResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Teleport online character to a named public point (EP-75, stub)",
)
async def teleport(request, payload: TeleportRequest | None = None):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-75"}
