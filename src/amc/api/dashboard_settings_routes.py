"""Dashboard player/character profile, settings, and money/account writes (stubbed in 00b).

Endpoints: EP-10, EP-12..EP-14, EP-19, EP-50, EP-52..EP-62, EP-76.
"""

from __future__ import annotations

from ninja import Query, Router, Schema

from amc.api.dashboard_deps import (
    ErrorResponse,
    NotImplementedResponse,
    require_member,
)
from amc_backend.dashboard_auth import DashboardJWTBearer

dashboard_settings_router = Router(tags=["dashboard-settings"])

_STUB_RESPONSES = {
    403: ErrorResponse,
    404: ErrorResponse,
    501: NotImplementedResponse,
}


class LoansResponse(Schema):
    character_guid: str | None = None
    loan_balance: int = 0
    history: list[dict] = []


class SessionsResponse(Schema):
    character_guid: str | None = None
    sessions: list[dict] = []


class CharacterSheetResponse(Schema):
    character_guid: str | None = None
    name: str | None = None
    levels: dict = {}
    flags: dict = {}


class CharacterLocationResponse(Schema):
    character_guid: str | None = None
    x: float | None = None
    y: float | None = None
    z: float | None = None


class DeliveriesSummaryResponse(Schema):
    character_guid: str | None = None
    by_cargo: list[dict] = []
    by_day: list[dict] = []


class PlayerAccountResponse(Schema):
    language: str = "en-gb"
    characters: list[dict] = []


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


class UbiToggleRequest(Schema):
    character_guid: str | None = None
    reject_ubi: bool | None = None


class VoucherRedeemRequest(Schema):
    character_guid: str | None = None
    code: str = ""


class GovActivateRequest(Schema):
    character_guid: str | None = None


class CharacterRenameRequest(Schema):
    character_guid: str | None = None
    name: str = ""


class LanguagePatchRequest(Schema):
    language: str = "en-gb"


class RpModeRequest(Schema):
    character_guid: str | None = None
    enabled: bool | None = None


class ActionStatusResponse(Schema):
    status: str


@dashboard_settings_router.get(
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


@dashboard_settings_router.get(
    "/sessions",
    response={200: SessionsResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="PlayerStatusLog sessions for the selected character (EP-12, stub)",
)
async def get_sessions(request, character_guid: str | None = Query(None)):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-12"}


@dashboard_settings_router.get(
    "/character",
    response={200: CharacterSheetResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Full character sheet: levels, flags, and totals (EP-13, stub)",
)
async def get_character(request, character_guid: str | None = Query(None)):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-13"}


@dashboard_settings_router.get(
    "/character/location",
    response={200: CharacterLocationResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Last known character coordinates and timestamp (EP-14, stub)",
)
async def get_character_location(request, character_guid: str | None = Query(None)):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-14"}


@dashboard_settings_router.get(
    "/deliveries/summary",
    response={200: DeliveriesSummaryResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Delivery SQL aggregates by cargo and day (EP-19, stub)",
)
async def get_deliveries_summary(request, character_guid: str | None = Query(None)):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-19"}


@dashboard_settings_router.post(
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


@dashboard_settings_router.post(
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


@dashboard_settings_router.post(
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


@dashboard_settings_router.post(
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


@dashboard_settings_router.patch(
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


@dashboard_settings_router.patch(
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


@dashboard_settings_router.post(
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


@dashboard_settings_router.post(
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


@dashboard_settings_router.post(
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


@dashboard_settings_router.post(
    "/character/rename",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Rename character (EP-60, stub)",
)
async def rename_character(request, payload: CharacterRenameRequest | None = None):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-60"}


@dashboard_settings_router.patch(
    "/player/language",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Update preferred language (EP-61, stub)",
)
async def patch_language(request, payload: LanguagePatchRequest | None = None):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-61"}


@dashboard_settings_router.post(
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


@dashboard_settings_router.get(
    "/player",
    response={200: PlayerAccountResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Account settings, language, and characters (EP-76, stub)",
)
async def get_player_account(request):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-76"}
