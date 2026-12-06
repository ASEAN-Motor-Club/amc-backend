"""Dashboard bank, loan, rate, and voucher write endpoints (stubbed in Wave 0).

Endpoints: EP-10, EP-50, EP-52..EP-56, EP-58.
"""

from __future__ import annotations

from ninja import Query, Router, Schema

from amc.api.dashboard_deps import (
    ErrorResponse,
    NotImplementedResponse,
    require_member,
)
from amc_backend.dashboard_auth import DashboardJWTBearer

dashboard_money_router = Router(tags=["dashboard-money"])

_STUB_RESPONSES = {
    403: ErrorResponse,
    404: ErrorResponse,
    501: NotImplementedResponse,
}


class LoansResponse(Schema):
    character_guid: str | None = None
    loan_balance: int = 0
    history: list[dict] = []


class BankPreviewRequest(Schema):
    character_guid: str | None = None
    action: str = ""
    amount: int = 0


class BankPreviewResponse(Schema):
    confirm_token: str = ""
    fee: int = 0
    net_amount: int = 0


class BankMoneyActionRequest(Schema):
    character_guid: str | None = None
    amount: int = 0
    confirm_token: str | None = None


class RatePatchRequest(Schema):
    character_guid: str | None = None
    rate_percent: int = 0


class VoucherRedeemRequest(Schema):
    character_guid: str | None = None
    code: str = ""


class ActionStatusResponse(Schema):
    status: str


@dashboard_money_router.get(
    "/loans",
    response={200: LoansResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Loan detail, NPL status, credit band, and history (EP-10, stub)",
)
async def get_loans(request, character_guid: str | None = Query(None)):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-10"}


@dashboard_money_router.post(
    "/bank/preview",
    response={200: BankPreviewResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Server-computed money action preview and confirm token (EP-50, stub)",
)
async def bank_preview(request, payload: BankPreviewRequest | None = None):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-50"}


@dashboard_money_router.post(
    "/bank/donate",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Offline-safe treasury donation (EP-52, stub)",
)
async def bank_donate(request, payload: BankMoneyActionRequest | None = None):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-52"}


@dashboard_money_router.post(
    "/bank/loan",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Online-only bank loan origination (EP-53, stub)",
)
async def bank_loan(request, payload: BankMoneyActionRequest | None = None):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-53"}


@dashboard_money_router.post(
    "/bank/burn",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Online-only bank burn with typed confirmation (EP-54, stub)",
)
async def bank_burn(request, payload: BankMoneyActionRequest | None = None):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-54"}


@dashboard_money_router.patch(
    "/character/saving-rate",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Update character saving rate (EP-55, stub)",
)
async def patch_saving_rate(request, payload: RatePatchRequest | None = None):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-55"}


@dashboard_money_router.patch(
    "/character/repayment-rate",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Update character loan repayment rate (EP-56, stub)",
)
async def patch_repayment_rate(request, payload: RatePatchRequest | None = None):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-56"}


@dashboard_money_router.post(
    "/vouchers/redeem",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Redeem a single-use voucher (EP-58, stub)",
)
async def redeem_voucher(request, payload: VoucherRedeemRequest | None = None):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-58"}
