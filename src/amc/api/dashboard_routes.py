"""Authenticated, read-only dashboard API.

Player identity comes only from the signed JWT; the optional character
selector is a GUID that must resolve to one of that player's characters. Every
handler shares the same membership guard. This router has no write routes;
state-changing commands stay out of v1.
"""

from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from asgiref.sync import sync_to_async
from django.db.models import Count, F, Max, Sum
from django.db.models.functions import TruncDate, TruncMonth
from django.utils import timezone
from ninja import Query, Router, Schema

from amc.api.dashboard_deps import (
    CapabilitiesOut,
    compute_capabilities,
    require_member,
    resolve_character,
)
from amc_backend.dashboard_auth import DashboardJWTBearer, DashboardUser

dashboard_router = Router(tags=["dashboard"])

BANGKOK = ZoneInfo("Asia/Bangkok")
MAX_DAYS = 365
MAX_LIMIT = 200
MAX_LEDGER_LIMIT = 100
# Commands with a corresponding web dashboard panel (values must be app paths
# starting with '/' and never in MUTATING_COMMANDS).
WEB_PANEL: dict[str, str] = {
    "/bank": "/bank",
    "/set_repayment_rate": "/bank",
    "/claim_voucher": "/bank",
    "/jobs": "/jobs",
    "/subsidies": "/jobs",
    "/workforgov": "/gov",
    "/toggle_ubi": "/gov",
    "/song_request": "/radio",
    "/events": "/events",
    "/results": "/events",
    "/racelegality": "/events",
    "/rescue": "/assistance",
    "/respond": "/assistance",
    "/refuel": "/assistance",
    "/rp_mode": "/assistance",
    "/repair": "/assistance",
    "/police": "/police",
    "/criminals": "/community/criminals",
    "/thank": "/community",
    "/news": "/community",
    "/credit": "/credits",
    "/rename": "/character",
    "/coords": "/character",
    "/tags": "/character",
    "/language": "/settings",
    "/decals": "/decals",
    "/save_decal": "/decals",
    "/apply_decal": "/decals",
    "/power": "/power",
    "/power setup": "/power",
    "/power recommend": "/power",
    "/power parts": "/power",
    "/power version": "/power",
    "/rental": "/rentals",
    "/rent": "/rentals",
    "/unrental": "/rentals",
    "/check_mods": "/vehicles",
    "/check_parts": "/vehicles",
    "/despawn": "/vehicles",
    "/tp2marker": "/travel",
}


class CharacterSummary(Schema):
    id: int
    name: str
    guid: str | None = None
    last_online: datetime | None = None


class MeResponse(Schema):
    player_id: int
    discord_name: str | None = None
    verified: bool
    member: bool
    characters: list[CharacterSummary]
    capabilities: CapabilitiesOut


class ErrorResponse(Schema):
    error: str


async def _require_member(request) -> tuple[DashboardUser | None, str | None]:
    """Return (authenticated user, error code) for every dashboard handler.

    Delegates to ``dashboard_deps.require_member`` so all dashboard routers
    share one membership guard while keeping the local symbol used by existing
    handlers and structural tests.
    """
    return require_member(getattr(request, "auth", None))


async def _resolve_character_by_guid(player, character_guid: str | None):
    """Resolve a character by GUID, or the default one when none is given."""
    return await resolve_character(player, character_guid)


class CharacterContext(Schema):
    character_id: int | None = None
    character_guid: str | None = None
    character_name: str | None = None


def _cargo_label(key: str | None) -> str:
    """Display label for a cargo key; never return the raw internal key."""
    if not key:
        return ""
    from amc.enums import CargoKey

    return dict(CargoKey.choices).get(key, "Unknown cargo")


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


@dashboard_router.get(
    "/me",
    response={200: MeResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Current dashboard identity and characters",
)
async def me(request):
    """Return only the authenticated member's own identity and characters."""
    user, error = await _require_member(request)
    if error:
        return 403, {"error": error}

    player = user.player
    assert player is not None  # narrowed by _require_member
    # .values() + async iteration: no lazy FK reads from an async handler.
    characters = [
        {
            "id": row["id"],
            "guid": row["guid"],
            "name": row["name"],
            "last_online": row["last_online"],
        }
        async for row in player.characters.order_by("id").values(
            "id", "guid", "name", "last_online"
        )
    ]
    capabilities = await compute_capabilities(player)
    return {
        "player_id": player.unique_id,
        "discord_name": player.discord_name,
        "verified": player.verified,
        "member": user.member,
        "characters": characters,
        "capabilities": capabilities,
    }


# --- Bank -----------------------------------------------------------------


class LedgerEntryOut(Schema):
    date: date
    description: str
    amount: int


class NplOut(Schema):
    period_days: int
    is_npl: bool
    repaid: int
    required: int


class BankResponse(CharacterContext):
    balance: int
    loan_balance: int
    max_loan: int
    max_loan_reason: str | None = None
    credit_score: int
    credit_label: str
    saving_rate: float
    repayment_rate: float = 0.0
    reject_ubi: bool = False
    npl: NplOut | None = None
    ledger: list[LedgerEntryOut]
    interest_rate: float


@dashboard_router.get(
    "/bank",
    response={200: BankResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Current player's bank account (read-only)",
)
async def bank(request, character_guid: str | None = Query(None)):
    """Mirror the in-game /bank view for the signed-in member's character."""
    user, error = await _require_member(request)
    if error:
        return 403, {"error": error}
    player = user.player
    assert player is not None

    character = await _resolve_character_by_guid(player, character_guid)
    if character is None and character_guid is not None:
        return 403, {"error": "invalid_character"}

    from amc.subsidies import DEFAULT_SAVING_RATE
    from amc_finance.loans import (
        NPL_MIN_BALANCE,
        get_character_max_loan,
        get_character_npl_status,
        get_credit_score_label,
        get_player_bank_balance,
        get_player_loan_balance,
    )
    from amc_finance.models import Account, BankPolicy, LedgerEntry

    if character is None:
        return {
            "character_id": None,
            "character_guid": None,
            "character_name": None,
            "balance": 0,
            "loan_balance": 0,
            "max_loan": 0,
            "max_loan_reason": None,
            "credit_score": 0,
            "credit_label": get_credit_score_label(0),
            "saving_rate": float(DEFAULT_SAVING_RATE),
            "repayment_rate": 0.0,
            "reject_ubi": False,
            "npl": None,
            "ledger": [],
            "interest_rate": float(
                await sync_to_async(BankPolicy.get_daily_interest_rate)()
            ),
        }

    balance = int(await get_player_bank_balance(character))
    loan_balance = await get_player_loan_balance(character)
    max_loan, reason = await get_character_max_loan(character)
    # get_character_npl_status re-reads the same loan account and returns None
    # below the threshold; the balance we already have proves that outcome, so
    # skip the redundant query for the common (no qualifying loan) case.
    npl_status = None
    if loan_balance >= NPL_MIN_BALANCE:
        npl_status = await get_character_npl_status(character)
    saving_rate = (
        character.saving_rate
        if character.saving_rate is not None
        else Decimal(DEFAULT_SAVING_RATE)
    )
    repayment_rate = (
        float(character.loan_repayment_rate)
        if character.loan_repayment_rate is not None
        else 0.0
    )
    reject_ubi = bool(character.reject_ubi)

    ledger = [
        {
            "date": row.journal_entry.date,
            "description": row.journal_entry.description,
            "amount": int(row.credit - row.debit),
        }
        async for row in LedgerEntry.objects.filter(
            account__character=character,
            account__book=Account.Book.BANK,
        )
        .select_related("journal_entry")
        .order_by("-journal_entry__created_at")[:10]
    ]

    npl = None
    if npl_status:
        npl = {
            "period_days": npl_status["period_days"],
            "is_npl": bool(npl_status["is_npl"]),
            "repaid": int(npl_status["total_repaid_in_period"]),
            "required": int(npl_status["min_required_repayment"]),
        }

    return {
        "character_id": character.pk,
        "character_guid": character.guid,
        "character_name": character.name,
        "balance": balance,
        "loan_balance": int(loan_balance),
        "max_loan": int(max_loan),
        "max_loan_reason": str(reason) if reason is not None else None,
        "credit_score": character.credit_score,
        "credit_label": get_credit_score_label(character.credit_score),
        "saving_rate": float(saving_rate),
        "repayment_rate": repayment_rate,
        "reject_ubi": reject_ubi,
        "npl": npl,
        "ledger": ledger,
        # Live policy value (fraction): the /bank chat string hardcodes 2.2%.
        "interest_rate": float(
            await sync_to_async(BankPolicy.get_daily_interest_rate)()
        ),
    }


class LedgerItemOut(Schema):
    id: int
    journal_id: int
    date: date
    created_at: datetime
    description: str
    debit: str
    credit: str
    amount: int
    account_name: str


class BankLedgerResponse(CharacterContext):
    items: list[LedgerItemOut]
    page: int
    limit: int
    total: int
    has_more: bool


@dashboard_router.get(
    "/bank/ledger",
    response={200: BankLedgerResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Full paginated bank ledger for the selected character",
)
async def bank_ledger(
    request,
    character_guid: str | None = Query(None),
    page: int = Query(1),
    limit: int = Query(50),
    direction: Literal["all", "debit", "credit"] = Query("all"),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
):
    """Full ledger history with stable paging, filters and a total count."""
    user, error = await _require_member(request)
    if error:
        return 403, {"error": error}
    player = user.player
    assert player is not None

    character = await _resolve_character_by_guid(player, character_guid)
    if character is None and character_guid is not None:
        return 403, {"error": "invalid_character"}

    page = max(1, page)
    limit = _clamp(limit, 1, MAX_LEDGER_LIMIT)
    if character is None:
        return {
            "character_id": None,
            "character_guid": None,
            "character_name": None,
            "items": [],
            "page": page,
            "limit": limit,
            "total": 0,
            "has_more": False,
        }

    from amc_finance.models import Account, LedgerEntry

    rows = LedgerEntry.objects.filter(
        account__character=character,
        account__book=Account.Book.BANK,
    ).select_related("journal_entry", "account")
    if direction == "debit":
        rows = rows.filter(debit__gt=0)
    elif direction == "credit":
        rows = rows.filter(credit__gt=0)
    if date_from is not None:
        rows = rows.filter(journal_entry__date__gte=date_from)
    if date_to is not None:
        rows = rows.filter(journal_entry__date__lte=date_to)

    total = await rows.acount()
    offset = (page - 1) * limit
    items = [
        {
            "id": row.pk,
            "journal_id": row.journal_entry_id,
            "date": row.journal_entry.date,
            "created_at": row.journal_entry.created_at,
            "description": row.journal_entry.description,
            "debit": str(row.debit),
            "credit": str(row.credit),
            "amount": int(row.credit - row.debit),
            "account_name": row.account.name,
        }
        async for row in rows.order_by("-journal_entry__created_at", "-id")[
            offset : offset + limit
        ]
    ]
    return {
        "character_id": character.pk,
        "character_guid": character.guid,
        "character_name": character.name,
        "items": items,
        "page": page,
        "limit": limit,
        "total": total,
        "has_more": offset + len(items) < total,
    }


# --- Graph series ---------------------------------------------------------


class SeriesPointOut(Schema):
    date: str
    value: str


class SeriesResponse(CharacterContext):
    metric: str
    days: int
    points: list[SeriesPointOut]


SeriesMetric = Literal["bank_balance", "bank_cashflow", "deliveries", "gov", "jobs"]


@dashboard_router.get(
    "/series",
    response={200: SeriesResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Daily metric series for graphs in Bangkok local dates",
)
async def series(
    request,
    metric: SeriesMetric = Query("bank_balance"),
    character_guid: str | None = Query(None),
    days: int = Query(30),
):
    """Aggregate one metric per Bangkok day using SQL, not row-by-row Python."""
    user, error = await _require_member(request)
    if error:
        return 403, {"error": error}
    player = user.player
    assert player is not None

    character = await _resolve_character_by_guid(player, character_guid)
    if character is None and character_guid is not None:
        return 403, {"error": "invalid_character"}

    days = _clamp(days, 1, MAX_DAYS)
    if character is None:
        return {
            "character_id": None,
            "character_guid": None,
            "character_name": None,
            "metric": metric,
            "days": days,
            "points": [],
        }

    now = timezone.now()
    today = now.astimezone(BANGKOK).date()
    start = today - timedelta(days=days - 1)
    start_dt = datetime(start.year, start.month, start.day, tzinfo=BANGKOK)

    if metric in ("bank_balance", "bank_cashflow"):
        # "Balance" means the SAME checking account /bank shows, not the sum of
        # all BANK-book accounts (which would mix in the loan account). Build a
        # proper daily closing balance: derive the opening balance from the
        # live account balance minus every flow inside the window, then walk
        # Bangkok calendar days so flat days are represented too. The closing
        # point therefore always equals the current /bank balance.
        from amc_finance.models import Account, LedgerEntry

        account = await Account.objects.filter(
            account_type=Account.AccountType.LIABILITY,
            book=Account.Book.BANK,
            character=character,
        ).afirst()
        flows: dict[date, Decimal] = {}
        if account is not None:
            flows = {
                row["day"]: row["value"] or Decimal(0)
                async for row in LedgerEntry.objects.filter(
                    account=account,
                    journal_entry__created_at__gte=start_dt,
                    journal_entry__created_at__lte=now,
                )
                .annotate(day=TruncDate("journal_entry__created_at", tzinfo=BANGKOK))
                .values("day")
                .annotate(value=Sum(F("credit") - F("debit")))
            }
        points = []
        if metric == "bank_balance" and account is not None:
            running = account.balance - sum(flows.values(), Decimal(0))
            for offset in range(days):
                day = start + timedelta(days=offset)
                running += flows.get(day, Decimal(0))
                points.append({"date": day.isoformat(), "value": str(running)})
        else:
            for offset in range(days):
                day = start + timedelta(days=offset)
                points.append(
                    {"date": day.isoformat(), "value": str(flows.get(day, 0))}
                )
        return {
            "character_id": character.pk,
            "character_guid": character.guid,
            "character_name": character.name,
            "metric": metric,
            "days": days,
            "points": points,
        }

    from amc.models import Delivery, GovContributionLog

    if metric == "gov":
        rows = (
            GovContributionLog.objects.filter(
                character=character, timestamp__gte=start_dt, timestamp__lte=now
            )
            .annotate(day=TruncDate("timestamp", tzinfo=BANGKOK))
            .values("day")
            .annotate(value=Sum("contribution"))
        )
    elif metric == "jobs":
        rows = (
            Delivery.objects.filter(
                character=character,
                timestamp__gte=start_dt,
                timestamp__lte=now,
                job__isnull=False,
            )
            .annotate(day=TruncDate("timestamp", tzinfo=BANGKOK))
            .values("day")
            .annotate(value=Sum(F("payment") + F("subsidy")))
        )
    else:  # deliveries
        rows = (
            Delivery.objects.filter(
                character=character, timestamp__gte=start_dt, timestamp__lte=now
            )
            .annotate(day=TruncDate("timestamp", tzinfo=BANGKOK))
            .values("day")
            .annotate(value=Sum(F("payment") + F("subsidy")))
        )

    # Bar/flow charts must show every calendar day, including zero days;
    # otherwise the x-axis is indexed by non-empty days and time is distorted.
    buckets = {row["day"]: (row["value"] or 0) async for row in rows}
    points = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        points.append({"date": day.isoformat(), "value": str(buckets.get(day, 0))})
    return {
        "character_id": character.pk,
        "character_guid": character.guid,
        "character_name": character.name,
        "metric": metric,
        "days": days,
        "points": points,
    }


# --- Deliveries -----------------------------------------------------------


class DeliveryOut(Schema):
    id: int
    timestamp: datetime
    character: str | None = None
    cargo: str
    quantity: int
    payment: int
    subsidy: int
    rp_mode: bool
    sender: str | None = None
    destination: str | None = None
    job_id: int | None = None
    job_name: str | None = None


class DeliveryTotals(Schema):
    count: int
    payment: int
    subsidy: int
    quantity: int


class DeliveriesResponse(CharacterContext):
    days: int
    limit: int
    totals: DeliveryTotals
    deliveries: list[DeliveryOut]


@dashboard_router.get(
    "/deliveries",
    response={200: DeliveriesResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Current player's delivery history and window totals",
)
async def deliveries(
    request,
    days: int = Query(30),
    limit: int = Query(50),
    character_guid: str | None = Query(None),
):
    """Return the selected character's deliveries in a bounded time window."""
    user, error = await _require_member(request)
    if error:
        return 403, {"error": error}
    player = user.player
    assert player is not None

    character = await _resolve_character_by_guid(player, character_guid)
    if character is None and character_guid is not None:
        return 403, {"error": "invalid_character"}

    from amc.models import Delivery

    days = _clamp(days, 1, MAX_DAYS)
    limit = _clamp(limit, 1, MAX_LIMIT)
    if character is None:
        return {
            "character_id": None,
            "character_guid": None,
            "character_name": None,
            "days": days,
            "limit": limit,
            "totals": {"count": 0, "payment": 0, "subsidy": 0, "quantity": 0},
            "deliveries": [],
        }
    now = timezone.now()
    today = now.astimezone(BANGKOK).date()
    start = today - timedelta(days=days - 1)
    cutoff = datetime(start.year, start.month, start.day, tzinfo=BANGKOK)
    window = Delivery.objects.filter(
        character=character, timestamp__gte=cutoff
    ).select_related("character", "job", "sender_point", "destination_point")

    totals = await window.aaggregate(
        count=Count("pk"),
        payment=Sum("payment"),
        subsidy=Sum("subsidy"),
        quantity=Sum("quantity"),
    )
    rows = [
        {
            "id": row.pk,
            "timestamp": row.timestamp,
            "character": row.character.name if row.character_id else None,
            "cargo": _cargo_label(row.cargo_key),
            "quantity": row.quantity,
            "payment": row.payment,
            "subsidy": row.subsidy,
            "rp_mode": row.rp_mode,
            "sender": row.sender_point.name if row.sender_point_id else None,
            "destination": (
                row.destination_point.name if row.destination_point_id else None
            ),
            "job_id": row.job_id,
            "job_name": row.job.name if row.job_id else None,
        }
        async for row in window.order_by("-timestamp")[:limit]
    ]
    return {
        "character_id": character.pk,
        "character_guid": character.guid,
        "character_name": character.name,
        "days": days,
        "limit": limit,
        "totals": {
            "count": totals["count"] or 0,
            "payment": totals["payment"] or 0,
            "subsidy": totals["subsidy"] or 0,
            "quantity": totals["quantity"] or 0,
        },
        "deliveries": rows,
    }


# --- Jobs -----------------------------------------------------------------


class JobContributorOut(Schema):
    character_name: str
    quantity: int


class ActiveJobOut(Schema):
    id: int
    name: str | None = None
    quantity_requested: int
    quantity_fulfilled: int
    fulfilled: bool
    expired_at: datetime | None = None
    completion_bonus: int
    bonus_multiplier: float
    cargos: list[str]
    source_points: list[str]
    destination_points: list[str]
    description: str | None = None
    rp_mode: bool = False
    template_id: int | None = None
    template_name: str | None = None
    escrowed_amount: int = 0
    active_workers: list[str] = []
    in_transit_count: int = 0
    contributors: list[JobContributorOut] = []


class HistoryJobOut(Schema):
    id: int
    name: str | None = None
    latest_timestamp: datetime
    fulfilled: int
    payment: int
    subsidy: int
    completion_bonus: int
    bonus_multiplier: float


class JobSubsidyOut(Schema):
    id: int
    name: str
    priority: int
    reward_type: str
    reward_value: float
    requires_on_time: bool
    scales_with_damage: bool
    cargos: list[str]
    sources: list[str]
    destinations: list[str]


class JobTemplateOut(Schema):
    id: int
    name: str
    default_quantity: int
    bonus_multiplier: float
    completion_bonus: int
    rp_mode: bool
    duration_hours: float
    success_score: float
    lifetime_completions: int
    lifetime_expirations: int


class JobsResponse(CharacterContext):
    active: list[ActiveJobOut]
    history: list[HistoryJobOut]
    treasury_balance: float = 0.0
    treasury_multiplier: float = 1.0
    treasury_equilibrium: float = 0.0
    convoy_bonus_enabled: bool = True
    convoy_min_rate: float = 0.15
    convoy_max_rate: float = 0.25
    convoy_window_minutes: int = 15
    subsidies: list[JobSubsidyOut] = []
    templates: list[JobTemplateOut] = []


@dashboard_router.get(
    "/jobs",
    response={200: JobsResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Active jobs and this player's completed-job contributions",
)
async def jobs(request, character_guid: str | None = Query(None)):
    """List active jobs plus the member's own per-job contributions."""
    user, error = await _require_member(request)
    if error:
        return 403, {"error": error}
    player = user.player
    assert player is not None

    character = await _resolve_character_by_guid(player, character_guid)
    if character is None and character_guid is not None:
        return 403, {"error": "invalid_character"}

    from amc.commands.jobs import get_active_workers_by_job
    from amc.jobs import (
        CONVOY_BONUS_ENABLED,
        CONVOY_BONUS_MAX_RATE,
        CONVOY_BONUS_MIN_MEMBERS,
        CONVOY_BONUS_WINDOW_SECONDS,
        calculate_treasury_multiplier,
        convoy_bonus_rate,
    )
    from amc.models import (
        Delivery,
        DeliveryJob,
        DeliveryJobTemplate,
        JobPostingConfig,
        SubsidyRule,
    )
    from amc_finance.models import Account

    now = timezone.now()
    active_workers = await get_active_workers_by_job()
    active = []
    # Server-wide state; not character-scoped.
    async for job in (
        DeliveryJob.objects.filter(
            quantity_fulfilled__lt=F("quantity_requested"),
            expired_at__gte=now,
        )
        .select_related("created_from")
        .prefetch_related("source_points", "destination_points", "cargos")
        .order_by("id")[:MAX_LIMIT]
    ):
        cargos = [
            cargo.label if cargo.label else _cargo_label(cargo.key)
            async for cargo in job.cargos.all()
        ]
        if not cargos and job.cargo_key:
            cargos = [_cargo_label(job.cargo_key)]
        worker_entry = active_workers.get(job.id)
        active.append(
            {
                "id": job.id,
                "name": job.name,
                "quantity_requested": job.quantity_requested,
                "quantity_fulfilled": job.quantity_fulfilled,
                "fulfilled": job.quantity_fulfilled >= job.quantity_requested,
                "expired_at": job.expired_at,
                "completion_bonus": job.completion_bonus,
                # Real field: the public webui endpoint hardcodes this to 0.
                "bonus_multiplier": job.bonus_multiplier,
                "cargos": cargos,
                "source_points": [
                    point.name async for point in job.source_points.all()
                ],
                "destination_points": [
                    point.name async for point in job.destination_points.all()
                ],
                "description": job.description,
                "rp_mode": bool(job.rp_mode),
                "template_id": job.created_from_id,
                "template_name": (
                    job.created_from.name if job.created_from_id else None
                ),
                "escrowed_amount": int(job.escrowed_amount or 0),
                "active_workers": (
                    sorted(worker_entry["names"].values()) if worker_entry else []
                ),
                "in_transit_count": (
                    len(worker_entry["deliveries"]) if worker_entry else 0
                ),
                "contributors": [],
            }
        )

    if active:
        contrib_by_job: dict[int, list[dict[str, object]]] = {}
        async for row in (
            Delivery.objects.filter(
                job_id__in=[item["id"] for item in active],
                character__isnull=False,
            )
            .values("job_id", "character__name")
            .annotate(quantity=Sum("quantity"))
            .order_by("job_id", "-quantity", "character__name")
        ):
            contrib_by_job.setdefault(row["job_id"], []).append(
                {
                    "character_name": row["character__name"],
                    "quantity": int(row["quantity"] or 0),
                }
            )
        for item in active:
            item["contributors"] = contrib_by_job.get(item["id"], [])

    # Read-only treasury balance & posting config for multiplier banner.
    treasury_raw = (
        await Account.objects.filter(
            account_type=Account.AccountType.ASSET,
            book=Account.Book.GOVERNMENT,
            character=None,
            name="Treasury Fund",
        )
        .values_list("balance", flat=True)
        .afirst()
    )
    treasury_balance = float(treasury_raw or 0)
    posting_config = await JobPostingConfig.objects.filter(pk=1).afirst()
    equilibrium = float(posting_config.treasury_equilibrium) if posting_config else 0.0
    sensitivity = float(posting_config.treasury_sensitivity) if posting_config else 1.5
    cap_ratio = float(posting_config.treasury_cap_ratio) if posting_config else 4.0
    treasury_multiplier = calculate_treasury_multiplier(
        treasury_balance,
        equilibrium=equilibrium,
        sensitivity=sensitivity,
        cap_ratio=cap_ratio,
    )

    subsidies = [
        {
            "id": rule.id,
            "name": rule.name,
            "priority": rule.priority,
            "reward_type": rule.reward_type,
            "reward_value": float(rule.reward_value),
            "requires_on_time": bool(rule.requires_on_time),
            "scales_with_damage": bool(rule.scales_with_damage),
            "cargos": [
                c.label if c.label else _cargo_label(c.key)
                async for c in rule.cargos.all()
            ],
            "sources": [a.name async for a in rule.source_areas.all()]
            + [p.name async for p in rule.source_delivery_points.all()],
            "destinations": [a.name async for a in rule.destination_areas.all()]
            + [p.name async for p in rule.destination_delivery_points.all()],
        }
        async for rule in SubsidyRule.objects.filter(active=True)
        .prefetch_related(
            "cargos",
            "source_areas",
            "source_delivery_points",
            "destination_areas",
            "destination_delivery_points",
        )
        .order_by("-priority", "id")[:50]
    ]

    templates = [
        {
            "id": tpl.id,
            "name": tpl.name,
            "default_quantity": tpl.default_quantity,
            "bonus_multiplier": tpl.bonus_multiplier,
            "completion_bonus": tpl.completion_bonus,
            "rp_mode": bool(tpl.rp_mode),
            "duration_hours": tpl.duration_hours,
            "success_score": tpl.success_score,
            "lifetime_completions": tpl.lifetime_completions,
            "lifetime_expirations": tpl.lifetime_expirations,
        }
        async for tpl in DeliveryJobTemplate.objects.filter(enabled=True).order_by(
            "-bonus_multiplier", "-completion_bonus", "name"
        )[:50]
    ]

    # One SQL GROUP BY aggregate for this character's job contributions.
    history: list[dict] = []
    if character is not None:
        history = [
            {
                "id": row["job_id"],
                "name": row["job__name"],
                "latest_timestamp": row["latest_timestamp"],
                "fulfilled": row["fulfilled"] or 0,
                "payment": row["payment"] or 0,
                "subsidy": row["subsidy"] or 0,
                "completion_bonus": row["job__completion_bonus"],
                "bonus_multiplier": row["job__bonus_multiplier"],
            }
            async for row in (
                Delivery.objects.filter(character=character, job__isnull=False)
                .values(
                    "job_id",
                    "job__name",
                    "job__completion_bonus",
                    "job__bonus_multiplier",
                )
                .annotate(
                    latest_timestamp=Max("timestamp"),
                    fulfilled=Sum("quantity"),
                    payment=Sum("payment"),
                    subsidy=Sum("subsidy"),
                )
                .order_by("-latest_timestamp", "-job_id")[:50]
            )
        ]

    return {
        "character_id": character.pk if character else None,
        "character_guid": character.guid if character else None,
        "character_name": character.name if character else None,
        "active": active,
        "history": history,
        "treasury_balance": treasury_balance,
        "treasury_multiplier": treasury_multiplier,
        "treasury_equilibrium": equilibrium,
        "convoy_bonus_enabled": bool(CONVOY_BONUS_ENABLED),
        "convoy_min_rate": float(convoy_bonus_rate(CONVOY_BONUS_MIN_MEMBERS)),
        "convoy_max_rate": float(CONVOY_BONUS_MAX_RATE),
        "convoy_window_minutes": int(CONVOY_BONUS_WINDOW_SECONDS // 60),
        "subsidies": subsidies,
        "templates": templates,
    }


# --- Government employee record -------------------------------------------


class GovMonth(Schema):
    month: str
    contribution: int


class GovEvent(Schema):
    timestamp: datetime
    contribution: int


class GovResponse(CharacterContext):
    is_employee: bool
    until: datetime | None = None
    contributions: int
    level: int
    monthly: list[GovMonth]
    recent: list[GovEvent]


def _month_keys(now: datetime, count: int = 12) -> list[str]:
    """The last `count` calendar months in Bangkok, oldest first."""
    local = now.astimezone(BANGKOK)
    keys: list[str] = []
    year, month = local.year, local.month
    for _ in range(count):
        keys.append(f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            year -= 1
            month = 12
    return list(reversed(keys))


@dashboard_router.get(
    "/gov",
    response={200: GovResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Current player's government-employee record",
)
async def gov(request, character_guid: str | None = Query(None)):
    """Return the member's own gov status; inactive is a valid 200 state."""
    user, error = await _require_member(request)
    if error:
        return 403, {"error": error}
    player = user.player
    assert player is not None

    character = await _resolve_character_by_guid(player, character_guid)
    if character is None and character_guid is not None:
        return 403, {"error": "invalid_character"}

    from amc.gov_employee import calculate_gov_level
    from amc.models import GovContributionLog

    # Zero state only when the player has no linked characters at all.
    if character is None:
        keys = _month_keys(timezone.now())
        return {
            "character_id": None,
            "character_guid": None,
            "character_name": None,
            "is_employee": False,
            "until": None,
            "contributions": 0,
            "level": calculate_gov_level(0),
            "monthly": [{"month": key, "contribution": 0} for key in keys],
            "recent": [],
        }

    now = timezone.now()
    keys = _month_keys(now)
    first_year, first_month = (int(part) for part in keys[0].split("-"))
    window_start = datetime(first_year, first_month, 1, tzinfo=BANGKOK).astimezone(
        dt_timezone.utc
    )
    monthly_totals: dict[str, int] = {}
    async for row in (
        GovContributionLog.objects.filter(
            character=character, timestamp__gte=window_start
        )
        .annotate(month=TruncMonth("timestamp", tzinfo=BANGKOK))
        .values("month")
        .annotate(total=Sum("contribution"))
        .order_by("month")
    ):
        month_value = row["month"]
        if month_value is not None:
            monthly_totals[month_value.astimezone(BANGKOK).strftime("%Y-%m")] = int(
                row["total"] or 0
            )

    recent = [
        {"timestamp": row.timestamp, "contribution": row.contribution}
        async for row in GovContributionLog.objects.filter(
            character=character
        ).order_by("-timestamp")[:10]
    ]
    contributions = character.gov_employee_contributions
    return {
        "character_id": character.pk,
        "character_guid": character.guid,
        "character_name": character.name,
        "is_employee": bool(character.is_gov_employee),
        "until": character.gov_employee_until,
        "contributions": contributions,
        # Never surface the stored gov_employee_level: expiry resets it to 0
        # while contributions (and therefore the real level) persist.
        "level": calculate_gov_level(contributions),
        "monthly": [
            {"month": key, "contribution": monthly_totals.get(key, 0)} for key in keys
        ],
        "recent": recent,
    }


# --- Overview -------------------------------------------------------------


class SummaryResponse(CharacterContext):
    characters: int
    deliveries_30d: int
    active_jobs: int
    is_gov_employee: bool
    loan_balance: int


@dashboard_router.get(
    "/summary",
    response={200: SummaryResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Small, player-scoped overview counts",
)
async def summary(request, character_guid: str | None = Query(None)):
    """Bounded counts for the overview; never fans out to feature endpoints."""
    user, error = await _require_member(request)
    if error:
        return 403, {"error": error}
    player = user.player
    assert player is not None

    character = await _resolve_character_by_guid(player, character_guid)
    if character is None and character_guid is not None:
        return 403, {"error": "invalid_character"}

    from amc.models import Character, Delivery, DeliveryJob
    from amc_finance.loans import get_player_loan_balance

    now = timezone.now()
    return {
        "character_id": character.pk if character else None,
        "character_guid": character.guid if character else None,
        "character_name": character.name if character else None,
        # Player-level count: the selector loads the same list from /me.
        "characters": await Character.objects.filter(player=player).acount(),
        "deliveries_30d": await Delivery.objects.filter(
            character=character,
            timestamp__gte=now - timedelta(days=30),
        ).acount(),
        # Public server state (the same list /jobs shows), not another
        # player's private data; a bounded count query, not a table scan.
        "active_jobs": await DeliveryJob.objects.filter(
            quantity_fulfilled__lt=F("quantity_requested"),
            expired_at__gte=now,
        ).acount(),
        "is_gov_employee": bool(character and character.is_gov_employee),
        "loan_balance": (
            int(await get_player_loan_balance(character)) if character else 0
        ),
    }


# --- Login streak ---------------------------------------------------------


class StreakResponse(Schema):
    """Daily login reward state; account-wide, never character-scoped."""

    current_streak: int
    shields_available: int
    shields_earned: int
    shields_used: int
    # Login days still needed to bank the next shield day.
    next_shield_in: int
    shield_every_days: int
    claimed_today: bool
    last_claim_date: date | None = None
    # What the next claim pays, and the streak cap that amount reaches.
    next_reward: int
    max_reward: int
    # Display tag written into the player's name, e.g. "L9"; null below the
    # threshold where the tag is not shown at all.
    name_tag: str | None = None
    tag_min_streak: int


@dashboard_router.get(
    "/streak",
    response={200: StreakResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Daily login streak and shield days (account-wide)",
)
async def streak(request):
    """Mirror the in-game daily login reward for the signed-in member.

    The streak lives on the Steam account, not a character, so this handler
    takes no ``character_guid``: switching characters must not change it.
    Shield arithmetic is delegated to ``amc.login_reward`` so the dashboard can
    never disagree with what the in-game claim actually does.
    """
    user, error = await _require_member(request)
    if error:
        return 403, {"error": error}
    player = user.player
    assert player is not None

    from amc.login_reward import (
        MAX_REWARD,
        SHIELD_EARN_DAYS,
        next_streak_state,
        reward_amount_for_streak,
        shields_available,
    )
    from amc.player_tags import LOGIN_STREAK_TAG_MIN

    today = timezone.localdate()
    current = max(0, player.login_streak or 0)
    used = max(0, player.login_shields_used or 0)
    last_claim = player.last_login_reward_date
    claimed_today = last_claim == today
    # Same-day claims are frozen, so this is also the value today's claim paid.
    upcoming, _ = next_streak_state(current, last_claim, today, used)
    earned = current // SHIELD_EARN_DAYS

    return {
        "current_streak": current,
        "shields_available": shields_available(current, used),
        "shields_earned": earned,
        "shields_used": used,
        "next_shield_in": SHIELD_EARN_DAYS - (current % SHIELD_EARN_DAYS),
        "shield_every_days": SHIELD_EARN_DAYS,
        "claimed_today": claimed_today,
        "last_claim_date": last_claim,
        "next_reward": reward_amount_for_streak(upcoming),
        "max_reward": MAX_REWARD,
        "name_tag": f"L{current}" if current >= LOGIN_STREAK_TAG_MIN else None,
        "tag_min_streak": LOGIN_STREAK_TAG_MIN,
    }


# --- Command catalogue ----------------------------------------------------


class DashboardCommandOut(Schema):
    command: str
    aliases: list[str]
    description: str
    category: str
    deprecated: bool
    webPanel: str | None = None


class CommandsResponse(Schema):
    commands: list[DashboardCommandOut]


@dashboard_router.get(
    "/commands",
    response={200: CommandsResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Command catalogue with honest web-panel badges",
)
async def commands(request):
    """Delegate to the live registry; only read-only commands get a badge."""
    user, error = await _require_member(request)
    if error:
        return 403, {"error": error}

    from django.utils.encoding import force_str

    from amc.command_framework import registry

    return {
        "commands": [
            {
                "command": entry["name"],
                "aliases": list(entry.get("aliases", [])),
                "description": force_str(entry.get("description", "")),
                "category": entry.get("category", "General"),
                "deprecated": bool(entry.get("deprecated", False)),
                "webPanel": WEB_PANEL.get(entry["name"]),
            }
            for entry in registry.commands
        ]
    }
