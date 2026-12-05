"""Dashboard social, community criminals, and radio endpoints (stubbed in phase 00b).

Endpoints: EP-41, EP-72, EP-73, EP-77.
"""

from __future__ import annotations

from ninja import Query, Router, Schema

from amc.api.dashboard_deps import (
    ErrorResponse,
    NotImplementedResponse,
    require_member,
)
from amc_backend.dashboard_auth import DashboardJWTBearer

dashboard_social_router = Router(tags=["dashboard-social"])

_STUB_RESPONSES = {
    403: ErrorResponse,
    501: NotImplementedResponse,
}


class CriminalsBoardResponse(Schema):
    active_bounties: list[dict] = []
    risk_ladder: list[dict] = []


class ThankRequest(Schema):
    character_guid: str | None = None
    target_name: str = ""
    reason: str = ""


class ThanksListResponse(Schema):
    received_30d: int = 0
    given_30d: int = 0
    recent: list[dict] = []


class RadioRequestIn(Schema):
    character_guid: str | None = None
    query: str = ""


class ActionStatusResponse(Schema):
    status: str


@dashboard_social_router.get(
    "/criminals",
    response={200: CriminalsBoardResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Criminal board, boss cut, active bounties, and risk ladder (EP-41, stub)",
)
async def criminals_board(request, character_guid: str | None = Query(None)):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-41"}


@dashboard_social_router.post(
    "/social/thank",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Send a thank-you to an online player (EP-72, stub)",
)
async def send_thank(request, payload: ThankRequest | None = None):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-72"}


@dashboard_social_router.get(
    "/social/thanks",
    response={200: ThanksListResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="30-day thank-you counts and recent history (EP-73, stub)",
)
async def list_thanks(request, character_guid: str | None = Query(None)):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-73"}


@dashboard_social_router.post(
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
