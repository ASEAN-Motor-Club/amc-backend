"""Dashboard AMC Radio endpoints (stubbed in Wave 0).

Endpoints: EP-77, EP-110..EP-113.
"""

from __future__ import annotations

from ninja import Router, Schema

from amc.api.dashboard_deps import (
    ErrorResponse,
    NotImplementedResponse,
    require_admin,
    require_member,
)
from amc_backend.dashboard_auth import DashboardJWTBearer

dashboard_radio_router = Router(tags=["dashboard-radio"])

_STUB_RESPONSES = {
    403: ErrorResponse,
    404: ErrorResponse,
    501: NotImplementedResponse,
}


class RadioRequestIn(Schema):
    character_guid: str | None = None
    query: str = ""


class RadioVoteRequest(Schema):
    character_guid: str | None = None
    vote: str = "up"


class RadioStateResponse(Schema):
    now_playing: dict | None = None
    queue: list[dict] = []


class ActionStatusResponse(Schema):
    status: str


@dashboard_radio_router.post(
    "/radio/request",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Submit an AMC Radio song request (EP-77, stub)",
)
async def radio_request(request, payload: RadioRequestIn | None = None):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-77"}


@dashboard_radio_router.get(
    "/radio",
    response={200: RadioStateResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Current AMC Radio track, queue, and listener state (EP-110, stub)",
)
async def get_radio(request):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-110"}


@dashboard_radio_router.post(
    "/radio/vote",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Vote on the current AMC Radio track (EP-111, stub)",
)
async def radio_vote(request, payload: RadioVoteRequest | None = None):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-111"}


@dashboard_radio_router.post(
    "/radio/skip",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin skip current AMC Radio track (EP-112, stub)",
)
async def radio_skip(request):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    return 501, {"error": "not_implemented", "endpoint": "EP-112"}


@dashboard_radio_router.post(
    "/radio/queue-trending",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin queue trending tracks on AMC Radio (EP-113, stub)",
)
async def radio_queue_trending(request):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    return 501, {"error": "not_implemented", "endpoint": "EP-113"}
