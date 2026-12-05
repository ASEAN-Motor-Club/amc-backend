"""Dashboard power calculator endpoints (stubbed in phase 00b).

Endpoints: EP-43..EP-46 (member-gated, D6).
"""

from __future__ import annotations

from ninja import Query, Router, Schema

from amc.api.dashboard_deps import (
    ErrorResponse,
    NotImplementedResponse,
    require_member,
)
from amc_backend.dashboard_auth import DashboardJWTBearer

dashboard_power_router = Router(tags=["dashboard-power"])

_STUB_RESPONSES = {
    403: ErrorResponse,
    501: NotImplementedResponse,
}


class PowerPartsResponse(Schema):
    vehicle: str | None = None
    parts: list[dict] = []
    provenance: dict = {}


class PowerSetupResponse(Schema):
    vehicle: str | None = None
    hp: float | None = None
    weight_kg: float | None = None
    power_to_weight: float | None = None


class PowerRecommendResponse(Schema):
    vehicle: str | None = None
    results: list[dict] = []


class PowerVersionResponse(Schema):
    validation: dict = {}


@dashboard_power_router.get(
    "/power/parts",
    response={200: PowerPartsResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="List powercalc parts for a vehicle (EP-43, stub)",
)
async def power_parts(request, vehicle: str | None = Query(None)):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-43"}


@dashboard_power_router.get(
    "/power/setup",
    response={200: PowerSetupResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Compute powercalc setup stats (EP-44, stub)",
)
async def power_setup(request, vehicle: str | None = Query(None)):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-44"}


@dashboard_power_router.get(
    "/power/recommend",
    response={200: PowerRecommendResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Recommend powercalc builds for a target class (EP-45, stub)",
)
async def power_recommend(request, vehicle: str | None = Query(None)):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-45"}


@dashboard_power_router.get(
    "/power/version",
    response={200: PowerVersionResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Powercalc snapshot provenance and validation metadata (EP-46, stub)",
)
async def power_version(request):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-46"}
