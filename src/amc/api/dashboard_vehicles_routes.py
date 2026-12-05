"""Dashboard vehicles, rentals, and decals endpoints (stubbed in phase 00b).

Endpoints: EP-15..EP-18, EP-47, EP-64..EP-68.
"""

from __future__ import annotations

from datetime import datetime

from ninja import Query, Router, Schema

from amc.api.dashboard_deps import (
    ErrorResponse,
    NotImplementedResponse,
    require_member,
)
from amc_backend.dashboard_auth import DashboardJWTBearer

dashboard_vehicles_router = Router(tags=["dashboard-vehicles"])

_STUB_RESPONSES = {
    403: ErrorResponse,
    404: ErrorResponse,
    501: NotImplementedResponse,
}


class VehicleSummaryOut(Schema):
    id: int
    vehicle_key: str | None = None
    alias: str | None = None
    rental: bool = False
    is_company: bool = False


class VehicleListResponse(Schema):
    character_guid: str | None = None
    items: list[VehicleSummaryOut] = []


class VehicleDetailResponse(Schema):
    id: int
    vehicle_key: str | None = None
    alias: str | None = None
    rental: bool = False


class VehiclePartsResponse(Schema):
    vehicle_id: int
    parts: list[dict] = []
    modded: bool = False


class DecalSummaryOut(Schema):
    id: int
    name: str
    created_at: datetime | None = None
    can_apply: bool = False


class DecalListResponse(Schema):
    items: list[DecalSummaryOut] = []


class RentalListResponse(Schema):
    own: list[VehicleSummaryOut] = []
    market: list[VehicleSummaryOut] = []


class VehicleRentalToggleRequest(Schema):
    rental: bool
    character_guid: str | None = None


class VehicleRentRequest(Schema):
    character_guid: str | None = None


class VehicleDespawnRequest(Schema):
    character_guid: str | None = None


class VehicleAliasPatchRequest(Schema):
    alias: str | None = None


class ActionStatusResponse(Schema):
    status: str


@dashboard_vehicles_router.get(
    "/vehicles",
    response={200: VehicleListResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Owned and managed company vehicles (EP-15, stub)",
)
async def list_vehicles(request, character_guid: str | None = Query(None)):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-15"}


@dashboard_vehicles_router.get(
    "/vehicles/{vehicle_id}",
    response={200: VehicleDetailResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Vehicle detail (EP-16, stub)",
)
async def get_vehicle(
    request, vehicle_id: int, character_guid: str | None = Query(None)
):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-16"}


@dashboard_vehicles_router.get(
    "/vehicles/{vehicle_id}/parts",
    response={200: VehiclePartsResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Vehicle parts, power/weight, and mod detection (EP-17, stub)",
)
async def get_vehicle_parts(
    request, vehicle_id: int, character_guid: str | None = Query(None)
):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-17"}


@dashboard_vehicles_router.get(
    "/decals",
    response={200: DecalListResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Player saved decals (EP-18, stub)",
)
async def list_decals(request):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-18"}


@dashboard_vehicles_router.get(
    "/rentals",
    response={200: RentalListResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Own and market rental vehicles (EP-47, stub)",
)
async def list_rentals(request, character_guid: str | None = Query(None)):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-47"}


@dashboard_vehicles_router.post(
    "/vehicles/{vehicle_id}/rental",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Mark or unmark a vehicle as rental (EP-64, stub)",
)
async def toggle_vehicle_rental(
    request, vehicle_id: int, payload: VehicleRentalToggleRequest | None = None
):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-64"}


@dashboard_vehicles_router.post(
    "/vehicles/{vehicle_id}/rent",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Spawn a rented vehicle online (EP-65, stub)",
)
async def rent_vehicle(
    request, vehicle_id: int, payload: VehicleRentRequest | None = None
):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-65"}


@dashboard_vehicles_router.post(
    "/vehicles/{vehicle_id}/despawn",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Despawn an owned vehicle online (EP-66, stub)",
)
async def despawn_vehicle(
    request, vehicle_id: int, payload: VehicleDespawnRequest | None = None
):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-66"}


@dashboard_vehicles_router.patch(
    "/vehicles/{vehicle_id}",
    response={200: VehicleDetailResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Update vehicle alias (EP-67, stub)",
)
async def patch_vehicle(
    request, vehicle_id: int, payload: VehicleAliasPatchRequest | None = None
):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-67"}


@dashboard_vehicles_router.delete(
    "/decals/{decal_id}",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Delete a saved decal (EP-68, stub)",
)
async def delete_decal(request, decal_id: int):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-68"}
