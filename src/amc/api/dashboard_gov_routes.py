"""Dashboard government, UBI, and treasury endpoints (stubbed in Wave 0).

Endpoints: EP-57, EP-59, EP-108, EP-109.
"""

from __future__ import annotations

from ninja import Query, Router, Schema

from amc.api.dashboard_deps import (
    ErrorResponse,
    NotImplementedResponse,
    require_member,
)
from amc_backend.dashboard_auth import DashboardJWTBearer

dashboard_gov_router = Router(tags=["dashboard-gov"])

_STUB_RESPONSES = {
    403: ErrorResponse,
    404: ErrorResponse,
    501: NotImplementedResponse,
}


class UbiToggleRequest(Schema):
    character_guid: str | None = None
    reject_ubi: bool | None = None


class GovActivateRequest(Schema):
    character_guid: str | None = None


class GovOverviewResponse(Schema):
    character_guid: str | None = None
    is_gov_employee: bool = False
    gov_employee_until: str | None = None
    reject_ubi: bool = False


class GovTreasuryResponse(Schema):
    balance: int = 0
    recent_contributions: list[dict] = []


class ActionStatusResponse(Schema):
    status: str


@dashboard_gov_router.post(
    "/character/ubi",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Toggle Character.reject_ubi (EP-57, stub)",
)
async def toggle_ubi(request, payload: UbiToggleRequest | None = None):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-57"}


@dashboard_gov_router.post(
    "/gov/activate",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Activate government employee role (EP-59, stub)",
)
async def activate_gov(request, payload: GovActivateRequest | None = None):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-59"}


@dashboard_gov_router.get(
    "/gov/overview",
    response={200: GovOverviewResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Government role status, UBI state, and active cabinet summary (EP-108, stub)",
)
async def gov_overview(request, character_guid: str | None = Query(None)):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-108"}


@dashboard_gov_router.get(
    "/gov/treasury",
    response={200: GovTreasuryResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Public treasury balance and recent contributions (EP-109, stub)",
)
async def gov_treasury(request):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-109"}
