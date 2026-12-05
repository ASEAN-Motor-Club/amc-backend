"""Dashboard events read, legality, live control, and SSE stream (stubbed in 00b).

Endpoints: EP-79..EP-82, EP-102..EP-104.
"""

from __future__ import annotations

from ninja import Query, Router, Schema

from amc.api.dashboard_deps import (
    ErrorResponse,
    NotImplementedResponse,
    require_capability,
    require_member,
)
from amc_backend.dashboard_auth import DashboardJWTBearer

dashboard_events_router = Router(tags=["dashboard-events"])

_STUB_RESPONSES = {
    403: ErrorResponse,
    404: ErrorResponse,
    501: NotImplementedResponse,
}


class EventListResponse(Schema):
    live: list[dict] = []
    upcoming: list[dict] = []
    past: list[dict] = []


class EventDetailResponse(Schema):
    id: int
    name: str = ""
    participants: list[dict] = []
    can_control: bool = False


class EventResultsResponse(Schema):
    event_id: int
    results: list[dict] = []


class EventLegalityRequest(Schema):
    legality: str = "legal"


class EventStandingsResponse(Schema):
    event_id: int
    standings: list[dict] = []


class EventControlRequest(Schema):
    character_guid: str | None = None
    params: dict = {}


class ActionStatusResponse(Schema):
    status: str


@dashboard_events_router.get(
    "/events",
    response={200: EventListResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="List live, upcoming, and past events (EP-79, stub)",
)
async def list_events(request):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-79"}


@dashboard_events_router.get(
    "/events/{event_id}",
    response={200: EventDetailResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Event detail, participants, and control eligibility (EP-80, stub)",
)
async def get_event(request, event_id: int):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-80"}


@dashboard_events_router.get(
    "/events/{event_id}/results",
    response={200: EventResultsResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Event results with gaps and DNF (EP-81, stub)",
)
async def get_event_results(request, event_id: int):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-81"}


@dashboard_events_router.post(
    "/events/{event_id}/legality",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Toggle event legal/illegal status (EP-82, stub)",
)
async def toggle_event_legality(
    request, event_id: int, payload: EventLegalityRequest | None = None
):
    _, err = await require_capability(getattr(request, "auth", None), "event_staff")
    if err:
        return err
    return 501, {"error": "not_implemented", "endpoint": "EP-82"}


@dashboard_events_router.get(
    "/events/{event_id}/standings",
    response={200: EventStandingsResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Live event standings with 2 s cache (EP-102, stub)",
)
async def get_event_standings(request, event_id: int):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-102"}


@dashboard_events_router.post(
    "/events/{event_id}/control/{action}",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Live event control action: setup|countdown|grid|staggered (EP-103, stub)",
)
async def control_event(
    request,
    event_id: int,
    action: str,
    payload: EventControlRequest | None = None,
):
    _, err = await require_capability(getattr(request, "auth", None), "event_staff")
    if err:
        return err
    return 501, {"error": "not_implemented", "endpoint": "EP-103"}


@dashboard_events_router.get(
    "/stream",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="General dashboard SSE event stream (EP-104, stub)",
)
async def dashboard_stream(request, character_guid: str | None = Query(None)):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-104"}
