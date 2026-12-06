"""Dashboard government, UBI, and treasury endpoints.

Endpoints: EP-57, EP-59, EP-108, EP-109.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import aiohttp
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db.models import Sum
from django.utils import timezone
from ninja import Query, Router, Schema

from amc.api.dashboard_deps import (
    ErrorResponse,
    require_member,
    resolve_character,
)
from amc.api.dashboard_write_support import (
    MAX_CHARACTER_GUID_LENGTH,
    is_character_online,
    record_audit,
)
from amc.economy_homeostasis import get_activity_multiplier
from amc.gov_employee import activate_gov_role, calculate_gov_level
from amc.jobs import calculate_treasury_multiplier
from amc.models import (
    Character,
    JobPostingConfig,
    MinistryElection,
    MinistryTerm,
)
from amc.police import is_police
from amc.ubi import (
    ACTIVE_GRANT_AMOUNT,
    AFK_GRANT_AMOUNT,
    MAX_LEVEL,
    TREASURY_UBI_FLOOR,
)
from amc_backend.dashboard_auth import DashboardJWTBearer
from amc_finance.models import Account, BankPolicy, LedgerEntry
from amc_finance.services import get_treasury_fund_balance
from amc_finance.treasury_summary import (
    get_snapshot_archive,
    get_snapshot_or_live,
    get_treasury_summary,
    get_treasury_trend,
)

logger = logging.getLogger(__name__)

dashboard_gov_router = Router(tags=["dashboard-gov"])

UBI_LEDGER_DESCRIPTIONS = (
    "Universal Basic Income",
    "Government Salary",
    "Police Salary",
)

_AUTH_RESPONSES = {
    403: ErrorResponse,
}


class UbiToggleRequest(Schema):
    character_guid: str | None = None
    reject_ubi: bool | None = None


class UbiToggleResponse(Schema):
    status: str
    character_guid: str | None = None
    reject_ubi: bool


class GovActivateRequest(Schema):
    character_guid: str | None = None


class GovActivateResponse(Schema):
    status: str
    character_guid: str | None = None
    level: int
    until: str | None = None
    tag_deferred: bool = False


class GovLeaderboardEntry(Schema):
    rank: int
    name: str
    contributions: int


class UbiPayoutEntry(Schema):
    id: int
    date: str
    created_at: str
    description: str
    amount: float


class GovOverviewResponse(Schema):
    character_guid: str | None = None
    character_name: str | None = None
    is_gov_employee: bool = False
    gov_employee_level: int = 1
    gov_employee_until: str | None = None
    gov_employee_contributions: int = 0
    rank: int | None = None
    total_ranked: int = 0
    top_10: list[GovLeaderboardEntry] = []
    reject_ubi: bool = False
    driver_level: int | None = None
    ubi_multiplier: float = 1.0
    treasury_balance: float = 0.0
    treasury_floor: int = TREASURY_UBI_FLOOR
    ubi_active: bool = False
    ubi_scale: float = 1.0
    activity_scale: float = 1.0
    salary_multiplier: float = 1.0
    gov_salary_multiplier: float = 2.0
    is_police_on_duty: bool = False
    estimated_active_payout: int = 0
    estimated_afk_payout: int = 0
    ubi_payouts: list[UbiPayoutEntry] = []
    ubi_30d_total: float = 0.0


class TreasuryBreakdownEntry(Schema):
    amount: float
    label: str
    emoji: str


class TreasuryFlowSummary(Schema):
    total: float
    breakdown: dict[str, TreasuryBreakdownEntry] = {}


class TreasuryTrendData(Schema):
    labels: list[str] = []
    income: dict[str, Any] = {}
    expenses: dict[str, Any] = {}
    surplus: list[float] = []
    treasury_balance: list[float] = []
    reserves_balance: list[float] = []


class TreasuryArchiveEntry(Schema):
    date: str
    surplus: float
    total_income: float
    total_expenses: float
    treasury_balance: float
    reserves_balance: float


class DonorEntry(Schema):
    rank: int
    name: str
    total_donations: int


class MinistryTermSummary(Schema):
    id: int
    minister_name: str
    start_date: str
    end_date: str
    initial_budget: float
    current_budget: float
    total_spent: float
    is_active: bool
    created_jobs_count: int
    expired_jobs_count: int


class MinistryCandidateSummary(Schema):
    candidate_name: str
    manifesto: str
    vote_count: int


class MinistryElectionSummary(Schema):
    id: int
    phase: str
    created_at: str
    candidacy_end_at: str
    poll_end_at: str
    winner_name: str | None = None
    candidates: list[MinistryCandidateSummary] = []


class GovTreasuryResponse(Schema):
    balance: float = 0.0
    treasury_balance: float = 0.0
    reserves_balance: float = 0.0
    surplus: float = 0.0
    total_income: float = 0.0
    total_expenses: float = 0.0
    nirc_amount: float = 0.0
    wealth_tax_collected: float = 0.0
    date_start: str
    date_end: str
    days: int = 1
    is_snapshot: bool = False
    income: TreasuryFlowSummary
    expenses: TreasuryFlowSummary
    trend: TreasuryTrendData
    archive: list[TreasuryArchiveEntry] = []
    top_donors: list[DonorEntry] = []
    ministry_term: MinistryTermSummary | None = None
    recent_elections: list[MinistryElectionSummary] = []


def _decimal_safe(obj: Any) -> Any:
    """Recursively convert Decimal values to float for JSON serialization."""
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, dict):
        return {k: _decimal_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_decimal_safe(item) for item in obj]
    return obj


def calculate_ubi_payout(
    *,
    driver_level: int | None,
    ubi_multiplier: float,
    grant_amount: float,
    ubi_scale: float,
    activity_scale: float,
    salary_multiplier: Decimal,
    ubi_active: bool,
    reject_ubi: bool,
) -> int:
    """Compute a single 20-minute UBI/salary tick payout matching ``amc.ubi``."""
    if not ubi_active or reject_ubi or not driver_level or driver_level <= 0:
        return 0
    grant = Decimal(str(grant_amount))
    amount = min(
        grant,
        Decimal(driver_level)
        * grant
        * Decimal(str(ubi_multiplier))
        / MAX_LEVEL,
    )
    amount = (
        amount
        * Decimal(str(ubi_scale))
        * Decimal(str(activity_scale))
        * salary_multiplier
    )
    return int(amount)


async def _resolve_owned_character(
    player,
    character_guid: str | None,
    *,
    require_character: bool = False,
) -> tuple[Character | None, tuple[int, dict[str, str]] | None]:
    """Validate optional character_guid length/ownership for a member player."""
    if character_guid is not None:
        stripped = character_guid.strip()
        if not stripped or len(stripped) > MAX_CHARACTER_GUID_LENGTH:
            return None, (403, {"error": "invalid_character"})
        character = await resolve_character(player, stripped)
        if character is None:
            return None, (403, {"error": "invalid_character"})
        return character, None

    character = await resolve_character(player, None)
    if require_character and character is None:
        return None, (403, {"error": "invalid_character"})
    return character, None


def _build_treasury_payload_sync(
    parsed_date: date | None,
    days: int,
) -> dict[str, Any]:
    if parsed_date and days == 1:
        summary_raw, is_snapshot = get_snapshot_or_live(target_date=parsed_date)
    else:
        summary_raw = get_treasury_summary(target_date=parsed_date, days=days)
        is_snapshot = False

    summary = _decimal_safe(summary_raw)
    trend = _decimal_safe(get_treasury_trend(days=7))
    archive = _decimal_safe(get_snapshot_archive(limit=14))

    top_donors = [
        {
            "rank": index + 1,
            "name": char.name,
            "total_donations": int(char.total_donations),
        }
        for index, char in enumerate(
            Character.objects.filter(total_donations__gt=0).order_by(
                "-total_donations", "name"
            )[:15]
        )
    ]

    term = (
        MinistryTerm.objects.select_related("minister")
        .filter(is_active=True)
        .order_by("-start_date")
        .first()
    )
    ministry_term = None
    if term is not None:
        ministry_term = {
            "id": term.id,
            "minister_name": term.minister.discord_name or str(term.minister.unique_id),
            "start_date": term.start_date.isoformat(),
            "end_date": term.end_date.isoformat(),
            "initial_budget": float(term.initial_budget),
            "current_budget": float(term.current_budget),
            "total_spent": float(term.total_spent),
            "is_active": bool(term.is_active),
            "created_jobs_count": int(term.created_jobs_count),
            "expired_jobs_count": int(term.expired_jobs_count),
        }

    elections = (
        MinistryElection.objects.prefetch_related(
            "candidates__candidate", "candidates__votes", "winner"
        )
        .order_by("-created_at")[:5]
    )
    recent_elections = []
    for election in elections:
        candidates = [
            {
                "candidate_name": (
                    candidacy.candidate.discord_name
                    or str(candidacy.candidate.unique_id)
                ),
                "manifesto": candidacy.manifesto,
                "vote_count": candidacy.votes.count(),
            }
            for candidacy in election.candidates.all()
        ]
        candidates.sort(key=lambda item: (-item["vote_count"], item["candidate_name"]))
        recent_elections.append(
            {
                "id": election.id,
                "phase": str(election.phase),
                "created_at": election.created_at.isoformat(),
                "candidacy_end_at": election.candidacy_end_at.isoformat(),
                "poll_end_at": election.poll_end_at.isoformat(),
                "winner_name": (
                    (election.winner.discord_name or str(election.winner.unique_id))
                    if election.winner
                    else None
                ),
                "candidates": candidates,
            }
        )

    treasury_balance = float(summary.get("treasury_balance", 0.0))
    income = summary.get("income") or {"total": 0.0, "breakdown": {}}
    expenses = summary.get("expenses") or {"total": 0.0, "breakdown": {}}

    return {
        "balance": treasury_balance,
        "treasury_balance": treasury_balance,
        "reserves_balance": float(summary.get("reserves_balance", 0.0)),
        "surplus": float(summary.get("surplus", 0.0)),
        "total_income": float(income.get("total", 0.0)),
        "total_expenses": float(expenses.get("total", 0.0)),
        "nirc_amount": float(summary.get("nirc_amount", 0.0)),
        "wealth_tax_collected": float(summary.get("wealth_tax_collected", 0.0)),
        "date_start": str(summary.get("date_start", "")),
        "date_end": str(summary.get("date_end", "")),
        "days": days,
        "is_snapshot": bool(is_snapshot),
        "income": income,
        "expenses": expenses,
        "trend": trend,
        "archive": archive,
        "top_donors": top_donors,
        "ministry_term": ministry_term,
        "recent_elections": recent_elections,
    }


@dashboard_gov_router.post(
    "/character/ubi",
    response={200: UbiToggleResponse, **_AUTH_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Toggle or set Character.reject_ubi (EP-57)",
)
async def toggle_ubi(request, payload: UbiToggleRequest | None = None):
    member, error = require_member(getattr(request, "auth", None))
    if error or member is None or member.player is None:
        return 403, {"error": error or "not_member"}
    player = member.player

    guid = payload.character_guid if payload else None
    character, char_err = await _resolve_owned_character(
        player, guid, require_character=True
    )
    if char_err or character is None:
        return char_err or (403, {"error": "invalid_character"})

    if payload is not None and payload.reject_ubi is not None:
        new_reject_ubi = bool(payload.reject_ubi)
    else:
        new_reject_ubi = not bool(character.reject_ubi)

    character.reject_ubi = new_reject_ubi
    await character.asave(update_fields=["reject_ubi"])

    await record_audit(
        player,
        character,
        "character.ubi",
        target_kind="character",
        target_id=character.guid or str(character.pk),
        outcome="ok",
        detail={"reject_ubi": new_reject_ubi},
        request=request,
    )

    return 200, {
        "status": "ok",
        "character_guid": character.guid,
        "reject_ubi": new_reject_ubi,
    }


@dashboard_gov_router.post(
    "/gov/activate",
    response={200: GovActivateResponse, **_AUTH_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Activate 24h government employee role (EP-59)",
)
async def activate_gov(request, payload: GovActivateRequest | None = None):
    member, error = require_member(getattr(request, "auth", None))
    if error or member is None or member.player is None:
        return 403, {"error": error or "not_member"}
    player = member.player

    guid = payload.character_guid if payload else None
    character, char_err = await _resolve_owned_character(
        player, guid, require_character=True
    )
    if char_err or character is None:
        return char_err or (403, {"error": "invalid_character"})

    if character.is_gov_employee:
        level = calculate_gov_level(character.gov_employee_contributions)
        until_iso = (
            character.gov_employee_until.isoformat()
            if character.gov_employee_until
            else None
        )
        return 200, {
            "status": "already_active",
            "character_guid": character.guid,
            "level": level,
            "until": until_iso,
            "tag_deferred": False,
        }

    online = await is_character_online(character)
    mod_url = getattr(settings, "MOD_SERVER_API_URL", None)
    tag_deferred = not (online and mod_url)

    if online and mod_url:
        try:
            async with aiohttp.ClientSession(
                base_url=mod_url,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as mod_session:
                await activate_gov_role(character, mod_session)
        except Exception:
            logger.warning(
                "Mod name refresh failed during gov activation for %s",
                character.guid,
                exc_info=True,
            )
            tag_deferred = True
            if not character.is_gov_employee:
                await activate_gov_role(character, None)
    else:
        await activate_gov_role(character, None)

    until_iso = (
        character.gov_employee_until.isoformat()
        if character.gov_employee_until
        else None
    )
    level = calculate_gov_level(character.gov_employee_contributions)

    await record_audit(
        player,
        character,
        "gov.activate",
        target_kind="character",
        target_id=character.guid or str(character.pk),
        outcome="ok",
        detail={
            "level": level,
            "until": until_iso,
            "tag_deferred": tag_deferred,
        },
        request=request,
    )

    return 200, {
        "status": "activated",
        "character_guid": character.guid,
        "level": level,
        "until": until_iso,
        "tag_deferred": tag_deferred,
    }


@dashboard_gov_router.get(
    "/gov/overview",
    response={200: GovOverviewResponse, **_AUTH_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Government role status, leaderboard, and UBI payout estimate (EP-108)",
)
async def gov_overview(request, character_guid: str | None = Query(None)):
    member, error = require_member(getattr(request, "auth", None))
    if error or member is None or member.player is None:
        return 403, {"error": error or "not_member"}
    player = member.player

    character, char_err = await _resolve_owned_character(player, character_guid)
    if char_err:
        return char_err

    total_ranked = await Character.objects.filter(
        gov_employee_contributions__gt=0
    ).acount()
    top_10 = [
        {
            "rank": index + 1,
            "name": row.name,
            "contributions": int(row.gov_employee_contributions),
        }
        for index, row in enumerate(
            [
                c
                async for c in Character.objects.filter(
                    gov_employee_contributions__gt=0
                ).order_by("-gov_employee_contributions", "name")[:10]
            ]
        )
    ]

    treasury_balance = await get_treasury_fund_balance()
    ubi_active = treasury_balance > TREASURY_UBI_FLOOR
    config = await JobPostingConfig.aget_config()
    ubi_scale = calculate_treasury_multiplier(
        float(treasury_balance),
        equilibrium=float(config.treasury_equilibrium),
        sensitivity=float(config.treasury_sensitivity),
        cap_ratio=float(config.treasury_cap_ratio),
    )
    activity_scale = await get_activity_multiplier()
    gov_salary_multiplier = await sync_to_async(
        BankPolicy.get_gov_salary_multiplier
    )()

    cutoff_date = (timezone.now() - timedelta(days=30)).date()
    ubi_qs = LedgerEntry.objects.filter(
        account__book=Account.Book.GOVERNMENT,
        account__account_type=Account.AccountType.EXPENSE,
        journal_entry__description__in=UBI_LEDGER_DESCRIPTIONS,
    )
    ubi_payouts = [
        {
            "id": row.id,
            "date": row.journal_entry.date.isoformat(),
            "created_at": row.journal_entry.created_at.isoformat(),
            "description": row.journal_entry.description,
            "amount": float(row.debit),
        }
        async for row in ubi_qs.select_related("journal_entry").order_by(
            "-journal_entry__date", "-journal_entry__created_at", "-id"
        )[:20]
    ]
    ubi_30d_agg = await ubi_qs.filter(journal_entry__date__gte=cutoff_date).aaggregate(
        total=Sum("debit", default=Decimal(0))
    )
    ubi_30d_total = float(ubi_30d_agg["total"] or 0)

    if character is None:
        return 200, {
            "character_guid": None,
            "character_name": None,
            "is_gov_employee": False,
            "gov_employee_level": calculate_gov_level(0),
            "gov_employee_until": None,
            "gov_employee_contributions": 0,
            "rank": None,
            "total_ranked": total_ranked,
            "top_10": top_10,
            "reject_ubi": False,
            "driver_level": None,
            "ubi_multiplier": 1.0,
            "treasury_balance": float(treasury_balance),
            "treasury_floor": TREASURY_UBI_FLOOR,
            "ubi_active": ubi_active,
            "ubi_scale": float(ubi_scale),
            "activity_scale": float(activity_scale),
            "salary_multiplier": 1.0,
            "gov_salary_multiplier": float(gov_salary_multiplier),
            "is_police_on_duty": False,
            "estimated_active_payout": 0,
            "estimated_afk_payout": 0,
            "ubi_payouts": ubi_payouts,
            "ubi_30d_total": ubi_30d_total,
        }

    contributions = int(character.gov_employee_contributions)
    rank = (
        await Character.objects.filter(
            gov_employee_contributions__gt=contributions
        ).acount()
        + 1
        if contributions > 0
        else None
    )
    on_duty = await is_police(character)
    is_gov = bool(character.is_gov_employee)
    effective_salary_mult = (
        gov_salary_multiplier if (on_duty or is_gov) else Decimal("1")
    )

    estimated_active = calculate_ubi_payout(
        driver_level=character.driver_level,
        ubi_multiplier=character.ubi_multiplier,
        grant_amount=ACTIVE_GRANT_AMOUNT,
        ubi_scale=ubi_scale,
        activity_scale=activity_scale,
        salary_multiplier=effective_salary_mult,
        ubi_active=ubi_active,
        reject_ubi=bool(character.reject_ubi),
    )
    estimated_afk = calculate_ubi_payout(
        driver_level=character.driver_level,
        ubi_multiplier=character.ubi_multiplier,
        grant_amount=AFK_GRANT_AMOUNT,
        ubi_scale=ubi_scale,
        activity_scale=activity_scale,
        salary_multiplier=effective_salary_mult,
        ubi_active=ubi_active,
        reject_ubi=bool(character.reject_ubi),
    )

    return 200, {
        "character_guid": character.guid,
        "character_name": character.name,
        "is_gov_employee": is_gov,
        "gov_employee_level": calculate_gov_level(contributions),
        "gov_employee_until": (
            character.gov_employee_until.isoformat()
            if character.gov_employee_until
            else None
        ),
        "gov_employee_contributions": contributions,
        "rank": rank,
        "total_ranked": total_ranked,
        "top_10": top_10,
        "reject_ubi": bool(character.reject_ubi),
        "driver_level": character.driver_level,
        "ubi_multiplier": float(character.ubi_multiplier),
        "treasury_balance": float(treasury_balance),
        "treasury_floor": TREASURY_UBI_FLOOR,
        "ubi_active": ubi_active,
        "ubi_scale": float(ubi_scale),
        "activity_scale": float(activity_scale),
        "salary_multiplier": float(effective_salary_mult),
        "gov_salary_multiplier": float(gov_salary_multiplier),
        "is_police_on_duty": on_duty,
        "estimated_active_payout": estimated_active,
        "estimated_afk_payout": estimated_afk,
        "ubi_payouts": ubi_payouts,
        "ubi_30d_total": ubi_30d_total,
    }


@dashboard_gov_router.get(
    "/gov/treasury",
    response={200: GovTreasuryResponse, 400: ErrorResponse, **_AUTH_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Public treasury summary, 7d trend, donors, and ministry state (EP-109)",
)
async def gov_treasury(
    request,
    days: int = Query(1),
    target_date: str | None = Query(None),
):
    member, error = require_member(getattr(request, "auth", None))
    if error or member is None or member.player is None:
        return 403, {"error": error or "not_member"}

    clamped_days = max(1, min(int(days), 90))
    parsed_date: date | None = None
    if target_date is not None and target_date.strip():
        try:
            parsed_date = date.fromisoformat(target_date.strip())
        except ValueError:
            return 400, {"error": "invalid_date"}

    payload = await sync_to_async(_build_treasury_payload_sync)(
        parsed_date, clamped_days
    )
    return 200, payload
