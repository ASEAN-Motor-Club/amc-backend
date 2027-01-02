import asyncio
import json
import logging
from datetime import datetime, time, timedelta

import aiohttp
import redis.asyncio as aioredis
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.cache import cache
from django.db.models import (
    Avg,
    BigIntegerField,
    Count,
    F,
    Max,
    Sum,
    Value,
)
from django.db.models.expressions import RawSQL
from django.db.models.functions import Coalesce, NullIf
from django.http import StreamingHttpResponse
from django.utils import timezone
from ninja import Router
from ninja.errors import HttpError

from amc.api.bot_events import BOT_EVENTS_CHANNEL, _get_redis_url
from amc.api.v1.schema import (
    ActiveFireSchema,
    ActiveRescueSchema,
    FireLeaderboardSchema,
    CharacterDeliverySchema,
    CharacterProfileSchema,
    CharacterSessionSchema,
    CharacterVehicleSchema,
    ContributorSchema,
    DeliveryPointStorageSchema,
    DepotSchema,
    DonationsLeaderboardSchema,
    EconomyOverviewSchema,
    NPLLoanSchema,
    PoliceLeaderboardSchema,
    PoliceStatsSchema,
    RescueLeaderboardSchema,
    RescueRequestSchema,
    SectorDrilldownSchema,
    SectorHealthSchema,
    ServerStatusSchema,
    StorageItemSchema,
    SupplyChainContributorSchema,
    SupplyChainEventListSchema,
    SupplyChainEventSchema,
    TeleportPointSchema,
    VehicleCatalogSchema,
)
from amc.chat_translation import resolve_chat_target, translate_texts
from amc.enums import VEHICLE_DATA, CargoKey, VehicleKey
from amc.fire_department import (
    FIRE_PLACE_MAX_DISTANCE_UNITS,
    FIRE_RANK_THRESHOLDS,
    current_week_start,
    fire_rank,
    next_fire_rank,
)
from amc.models import (
    Character,
    CharacterVehicle,
    Delivery,
    DeliveryPoint,
    DeliveryPointStorage,
    FireIncident,
    FireWeeklyResponse,
    PlayerStatusLog,
    RescueRequest,
    ServerStatus,
    SupplyChainContribution,
    SupplyChainEvent,
    TeleportPoint,
)

# ═══════════════════════════════════════════════════════════════
# Phase 4: Economy & Real-Time Data
# ═══════════════════════════════════════════════════════════════

economy_router = Router()


@economy_router.get("/overview/", response=EconomyOverviewSchema)
async def economy_overview(request):
    """Aggregate economy statistics: treasury, donations, subsidies, loans."""
    from amc_finance.loans import get_non_performing_loans
    from amc_finance.models import Account, LedgerEntry
    from amc_finance.services import get_treasury_fund_balance

    treasury_balance = await get_treasury_fund_balance()

    total_donations = await LedgerEntry.objects.filter_donations().aaggregate(
        total=Sum("credit", default=0)
    )
    total_subsidies = await LedgerEntry.objects.filter_subsidies().aaggregate(
        total=Sum("debit", default=0)
    )
    active_loan_count = await Account.objects.filter(
        account_type=Account.AccountType.ASSET,
        book=Account.Book.BANK,
        character__isnull=False,
        balance__gt=0,
    ).acount()

    npl_loans = await sync_to_async(get_non_performing_loans)()

    return {
        "treasury_balance": float(treasury_balance),
        "total_donations_all_time": float(total_donations["total"]),
        "total_subsidy_spend_all_time": float(total_subsidies["total"]),
        "active_loan_count": active_loan_count,
        "npl_count": len(npl_loans),
    }


@economy_router.get("/contributors/", response=list[ContributorSchema])
async def economy_contributors(request, days: int = 7, limit: int = 20):
    """Contribution leaderboard: starvation-weighted, BOM-propagated scores.

    score per delivery = min(units, destination INPUT deficit before the
    delivery) * cargo weight (see amc.economy_weights). Days window ends now.
    """
    from datetime import timedelta

    from amc.economy_dashboard import contribution_leaderboard

    end = timezone.now()
    days = max(1, min(days, 90))
    board = await contribution_leaderboard(end - timedelta(days=days), end, limit)
    return board


@economy_router.get("/sectors/", response=list[SectorHealthSchema])
async def economy_sector_health(request):
    """Per-sector supply health: fill ratio over current INPUT storages."""
    from amc.economy_dashboard import sector_health

    return await sector_health()


@economy_router.get("/sectors/{sector}/", response=SectorDrilldownSchema)
async def economy_sector_drilldown(
    request, sector: str, starved_only: bool = False, limit: int = 100
):
    """Expand a sector to its delivery points and their storages (live)."""
    from amc.economy_dashboard import sector_drilldown

    detail = await sector_drilldown(sector, starved_only=starved_only, limit=limit)
    if detail is None:
        raise HttpError(404, f"unknown sector: {sector}")
    return detail


@economy_router.get("/depots/", response=list[DepotSchema])
async def economy_depots(request):
    """Active player-company depots: box-pallet storages + recent inflow.

    Only DPs the game sync still reports (removed=False); depots that
    disappeared in-game stay in the DB flagged removed and are excluded.
    """
    from amc.economy_dashboard import depot_storages

    return await depot_storages()


@economy_router.get("/npl/", response=list[NPLLoanSchema])
async def npl_loans(request):
    """List characters with non-performing loans (public transparency)."""
    from amc_finance.loans import get_non_performing_loans

    loans = await sync_to_async(get_non_performing_loans)()

    return [
        {
            "character_id": account.character.id,
            "character_name": account.character.name,
            "loan_balance": float(account.balance),
            "total_repaid_in_period": float(account.total_repaid_in_period),
            "min_required_repayment": float(account.min_required_repayment),
            "repayment_period_days": account.repayment_period_days,
        }
        for account in loans
    ]


@economy_router.get(
    "/donations/leaderboard/", response=list[DonationsLeaderboardSchema]
)
async def donations_leaderboard(request, limit: int = 20):
    """Top donors by total lifetime donations."""
    characters = Character.objects.filter(total_donations__gt=0).order_by(
        "-total_donations"
    )[:limit]

    return [
        {
            "character_id": character.id,
            "character_name": character.name,
            "total_donations": float(character.total_donations),
        }
        async for character in characters
    ]


# ── Delivery Point Storage ───────────────────────────────────────────

storage_router = Router()


@storage_router.get("/{guid}/storage/", response=list[StorageItemSchema])
async def delivery_point_storage(request, guid: str):
    """Current storage levels at a single delivery point."""
    storages = DeliveryPointStorage.objects.filter(
        delivery_point__guid=guid
    ).select_related("cargo")

    return [
        {
            "cargo_key": s.cargo_key,
            "cargo_label": s.cargo.label if s.cargo else None,
            "kind": s.kind,
            "amount": s.amount,
            "capacity": s.capacity,
        }
        async for s in storages
    ]


@storage_router.get("/storage/", response=list[DeliveryPointStorageSchema])
async def all_storage(request):
    """Bulk snapshot of storage levels across all delivery points."""
    delivery_points = DeliveryPoint.objects.prefetch_related(
        "storages", "storages__cargo"
    ).all()

    results = []
    async for dp in delivery_points:
        storages = [
            {
                "cargo_key": s.cargo_key,
                "cargo_label": s.cargo.label if s.cargo else None,
                "kind": s.kind,
                "amount": s.amount,
                "capacity": s.capacity,
            }
            async for s in dp.storages.all()
        ]
        if storages:
            results.append(
                {
                    "delivery_point_guid": str(dp.guid),
                    "delivery_point_name": dp.name or "",
                    "storages": storages,
                }
            )

    return results


# ── Character Profiles & Data ────────────────────────────────────────

characters_router = Router()


@characters_router.get("/{int:character_id}/profile/", response=CharacterProfileSchema)
async def character_profile(request, character_id: int):
    """Extended character profile (privacy-safe: no money, no social score)."""
    from amc_finance.loans import get_credit_score_label

    character = await Character.objects.select_related("player").aget(id=character_id)

    is_gov_employee = (
        character.gov_employee_until is not None
        and character.gov_employee_until > timezone.now()
    )

    return {
        "id": character.id,
        "name": character.name,
        "player_id": str(character.player.unique_id),
        "driver_level": character.driver_level,
        "bus_level": character.bus_level,
        "taxi_level": character.taxi_level,
        "police_level": character.police_level,
        "truck_level": character.truck_level,
        "wrecker_level": character.wrecker_level,
        "racer_level": character.racer_level,
        "credit_score_tier": get_credit_score_label(character.credit_score),
        "is_government_employee": is_gov_employee,
        "total_donations": float(character.total_donations),
    }


@characters_router.get(
    "/{int:character_id}/vehicles/", response=list[CharacterVehicleSchema]
)
async def character_vehicles(request, character_id: int):
    """Vehicles owned by a character."""
    vehicles = CharacterVehicle.objects.filter(character_id=character_id)

    return [
        {
            "id": v.id,
            "vehicle_id": v.vehicle_id,
            "vehicle_name": v.config.get("VehicleName") if v.config else None,
            "alias": v.alias,
            "for_sale": v.for_sale,
            "rental": v.rental,
        }
        async for v in vehicles
    ]


@characters_router.get(
    "/{int:character_id}/deliveries/", response=list[CharacterDeliverySchema]
)
async def character_deliveries(
    request, character_id: int, limit: int = 50, offset: int = 0
):
    """Delivery history for a character (no payment amounts — privacy)."""
    deliveries = Delivery.objects.filter(character_id=character_id).order_by(
        "-timestamp"
    )[offset : offset + limit]

    return [
        {
            "id": d.id,
            "timestamp": d.timestamp.isoformat(),
            "cargo_key": d.cargo_key,
            "quantity": d.quantity,
            "rp_mode": d.rp_mode,
        }
        async for d in deliveries
    ]


@characters_router.get(
    "/{int:character_id}/sessions/", response=list[CharacterSessionSchema]
)
async def character_sessions(
    request, character_id: int, days: int = 30, limit: int = 50
):
    """Login/logout session history for a character (last N days)."""
    cutoff = timezone.now() - timedelta(days=days)
    sessions = PlayerStatusLog.objects.filter(
        character_id=character_id,
        timespan__startswith__gte=cutoff,
    ).order_by("-timespan")[:limit]

    return [
        {
            "start_time": s.timespan.lower.isoformat() if s.timespan.lower else "",
            "end_time": s.timespan.upper.isoformat() if s.timespan.upper else None,
            "duration_seconds": int(
                (s.timespan.upper - s.timespan.lower).total_seconds()
            )
            if s.timespan.lower and s.timespan.upper
            else 0,
        }
        async for s in sessions
    ]


@characters_router.get("/guid/{guid}/parts/")
async def character_parts(request, guid: str, mode: str = "parts"):
    """Read-only parts/mod report for the in-game overlay's report window.

    Same content as the ``/check_parts`` and ``/check_mods`` popups, in a shape
    the client can render (see :mod:`amc.parts_report`). Keyed by character
    GUID because that is what the client mod has; there is no caller identity,
    so the police-duty whitelist is not applied and the footer says so.
    """
    from amc.mod_server import get_player_last_vehicle, get_player_last_vehicle_parts
    from amc.parts_report import (
        MODE_MODS,
        MODE_PARTS,
        build_document,
        no_vehicle_document,
        unknown_character_document,
    )

    if mode not in (MODE_PARTS, MODE_MODS):
        raise HttpError(400, "mode must be 'parts' or 'mods'")

    # Case-insensitive: the GUID arrives from the game's player table, whose
    # casing is not the store's. A mismatch here used to read as "Unknown
    # character" and looked like a missing character.
    character = await Character.objects.filter(guid__iexact=guid).afirst()
    if character is None:
        return await asyncio.to_thread(unknown_character_document, guid)

    async with aiohttp.ClientSession(base_url=settings.MOD_SERVER_API_URL) as session:
        try:
            last_vehicle, parts_data = await asyncio.gather(
                get_player_last_vehicle(session, str(character.guid)),
                get_player_last_vehicle_parts(
                    session, str(character.guid), complete=False
                ),
            )
        except Exception as exc:
            # The mod answers 400 "Invalid player controller" when the character
            # is not connected and 404 when they have no last vehicle (the helper
            # maps 404 to an empty payload). Neither means the mod is down.
            if "(400)" in str(exc) or "(404)" in str(exc):
                return await asyncio.to_thread(no_vehicle_document, character.name)
            logging.getLogger(__name__).exception(
                "parts report: mod server fetch failed for %s", guid
            )
            raise HttpError(503, "Mod server unavailable")

    vehicle = last_vehicle.get("vehicle")
    if not vehicle:
        return await asyncio.to_thread(no_vehicle_document, character.name)

    return await asyncio.to_thread(
        build_document,
        character_name=character.name,
        vehicle_full_name=vehicle["fullName"],
        parts=parts_data.get("parts", []),
        mode=mode,
    )


# ── Live players ─────────────────────────────────────────────────────

players_router = Router()


@players_router.get("/")
async def online_players(request):
    """The mod's live player table, for the in-game overlay's player picker.

    The client cannot call the mod's HTTP API itself: it listens on the game
    server's loopback (``modApiUrl`` defaults to ``http://127.0.0.1:5001``), so
    a player's overlay asking it directly gets "Connection Failed" and falls
    back to a one-entry list. This proxies the same ``/players`` table —
    ``PlayerName`` and ``CharacterGuid``, which is what the parts report and the
    moderation commands key on — through the backend the client can reach.

    Returns the mod's envelope unchanged (``{"data": [...]}``) so the client
    parses one shape whether it talks to the mod directly (a server-local
    build) or through here.
    """
    from amc.mod_server import get_players

    async with aiohttp.ClientSession(base_url=settings.MOD_SERVER_API_URL) as session:
        try:
            players = await get_players(session)
        except Exception:
            logging.getLogger(__name__).exception("players: mod server fetch failed")
            raise HttpError(503, "Mod server unavailable")

    return {"data": players or []}


# ── Vehicle Catalog & Enums ──────────────────────────────────────────

vehicles_router = Router()


@vehicles_router.get("/catalog/", response=list[VehicleCatalogSchema])
async def vehicle_catalog(request):
    """Full vehicle catalog with costs from game data."""
    return [
        {
            "key": key,
            "label": VehicleKey(key).label if key in VehicleKey.values else key,
            "cost": data["cost"],
        }
        for key, data in VEHICLE_DATA.items()
    ]


@vehicles_router.get("/enums/", response=dict)
async def vehicle_enums(request):
    """Vehicle and cargo key enumerations."""
    return {
        "vehicles": [
            {"value": value, "label": label} for value, label in VehicleKey.choices
        ],
        "cargos": [
            {"value": value, "label": label} for value, label in CargoKey.choices
        ],
    }


# ═══════════════════════════════════════════════════════════════
# Phase 5: Events & Competition
# ═══════════════════════════════════════════════════════════════

supply_chain_router = Router()


@supply_chain_router.get("/", response=list[SupplyChainEventListSchema])
async def list_supply_chain_events(request):
    """List active and upcoming supply chain events."""
    events = SupplyChainEvent.objects.filter_active_or_future().order_by("start_at")

    return [
        {
            "id": event.id,
            "name": event.name,
            "start_at": event.start_at.isoformat(),
            "end_at": event.end_at.isoformat(),
            "is_active": event.is_active,
        }
        async for event in events
    ]


@supply_chain_router.get("/{int:event_id}/", response=SupplyChainEventSchema)
async def supply_chain_event_detail(request, event_id: int):
    """Supply chain event with objectives and progress."""
    event = await SupplyChainEvent.objects.aget(id=event_id)

    objectives = []
    async for obj in event.objectives.prefetch_related("cargos").all():
        cargo_names = [c.label async for c in obj.cargos.all()]
        objectives.append(
            {
                "id": obj.id,
                "cargo_names": cargo_names,
                "quantity_fulfilled": obj.quantity_fulfilled,
                "ceiling": obj.ceiling,
                "reward_weight": obj.reward_weight,
                "is_primary": obj.is_primary,
            }
        )

    return {
        "id": event.id,
        "name": event.name,
        "description": event.description,
        "start_at": event.start_at.isoformat(),
        "end_at": event.end_at.isoformat(),
        "reward_per_item": event.reward_per_item,
        "is_active": event.is_active,
        "objectives": objectives,
    }


@supply_chain_router.get(
    "/{int:event_id}/leaderboard/", response=list[SupplyChainContributorSchema]
)
async def supply_chain_leaderboard(request, event_id: int, limit: int = 20):
    """Top contributors to a supply chain event."""
    contributors = (
        SupplyChainContribution.objects.filter(objective__event_id=event_id)
        .values("character_id", "character__name")
        .annotate(total_quantity=Sum("quantity"))
        .order_by("-total_quantity")[:limit]
    )

    return [
        {
            "character_id": c["character_id"],
            "character_name": c["character__name"],
            "total_quantity": c["total_quantity"],
        }
        async for c in contributors
    ]


# ═══════════════════════════════════════════════════════════════
# Phase 6: Server & Community
# ═══════════════════════════════════════════════════════════════

server_router = Router()


@server_router.get("/status/", response={200: ServerStatusSchema, 204: None})
async def server_status(request):
    """Current server status (latest sample)."""
    cache_key = "server_status_latest"
    cached = await cache.aget(cache_key)
    if cached is not None:
        return cached

    status = await ServerStatus.objects.order_by("-timestamp").afirst()
    if not status:
        return 204, None

    payload = {
        "timestamp": status.timestamp.isoformat(),
        "num_players": status.num_players,
        "fps": status.fps,
        "used_memory": status.used_memory,
        "fd_total": status.fd_total,
        "fd_max_num": status.fd_max_num,
    }
    await cache.aset(cache_key, payload, timeout=5)
    return payload


@server_router.get("/status/history/", response=list[ServerStatusSchema])
async def server_status_history(request, hours: int = 24, limit: int = 288):
    """Server status history (default last 24h, sampled at ~5min intervals = 288)."""
    hours = max(1, min(hours, 168))
    limit = max(1, min(limit, 288))
    cache_key = f"server_status_history:{hours}:{limit}"
    cached = await cache.aget(cache_key)
    if cached is not None:
        return cached

    cutoff = timezone.now() - timedelta(hours=hours)
    qs = ServerStatus.objects.filter(timestamp__gte=cutoff)
    has_more = await qs.order_by()[limit : limit + 1].aexists()

    if not has_more:
        statuses = qs.order_by("-timestamp")[:limit]
        result = [
            {
                "timestamp": s.timestamp.isoformat(),
                "num_players": s.num_players,
                "fps": s.fps,
                "used_memory": s.used_memory,
                "fd_total": s.fd_total,
                "fd_max_num": s.fd_max_num,
            }
            async for s in statuses
        ]
    else:
        bucket_s = max(60, (hours * 3600) // limit)
        bucket_expr = RawSQL(
            "FLOOR(EXTRACT(EPOCH FROM timestamp) / %s)::bigint",
            (bucket_s,),
            output_field=BigIntegerField(),
        )
        rows = (
            qs.annotate(bucket=bucket_expr)
            .values("bucket")
            .annotate(
                max_ts=Max("timestamp"),
                avg_players=Avg("num_players"),
                avg_fps=Avg("fps"),
                avg_memory=Avg("used_memory"),
                max_fd_total=Max("fd_total"),
                max_fd_max_num=Max("fd_max_num"),
            )
            .order_by("-bucket")[:limit]
        )
        result = [
            {
                "timestamp": row["max_ts"].isoformat(),
                "num_players": int(round(row["avg_players"])),
                "fps": int(round(row["avg_fps"])),
                "used_memory": int(round(row["avg_memory"])),
                "fd_total": row["max_fd_total"],
                "fd_max_num": row["max_fd_max_num"],
            }
            async for row in rows
        ]

    await cache.aset(cache_key, result, timeout=30)
    return result


police_router = Router()


@police_router.get("/stats/", response=PoliceStatsSchema)
async def police_stats(request, days: int = 7):
    """Aggregate police activity (anonymized — no player names)."""
    from amc.models import PolicePatrolLog, PolicePenaltyLog, PoliceShiftLog

    cutoff = timezone.now() - timedelta(days=days)

    total_patrols = await PolicePatrolLog.objects.filter(timestamp__gte=cutoff).acount()

    total_penalties = await PolicePenaltyLog.objects.filter(
        timestamp__gte=cutoff
    ).acount()

    # Active shifts: count START actions minus END actions in period
    starts = await PoliceShiftLog.objects.filter(
        timestamp__gte=cutoff, action=PoliceShiftLog.Action.START
    ).acount()
    ends = await PoliceShiftLog.objects.filter(
        timestamp__gte=cutoff, action=PoliceShiftLog.Action.END
    ).acount()
    active_shifts = max(0, starts - ends)

    return {
        "total_patrols": total_patrols,
        "total_penalties": total_penalties,
        "active_shifts": active_shifts,
    }


# Police responder board columns, matching the in-game /patrol board.
POLICE_BOARD_WEEK_SIZE = 5
POLICE_BOARD_ALL_TIME_SIZE = 10


@police_router.get("/leaderboard/", response=PoliceLeaderboardSchema)
async def police_leaderboard(request):
    """Police duty response leaderboard (patrols + pull-overs, on-duty only).

    Weekly rows come from ``PoliceWeeklyResponse`` (the same bucket the
    weekly payout reads); all-time ranks on ``Character.police_responses``.
    """
    from amc.models import PoliceWeeklyResponse

    week_start = current_week_start()
    week = [
        {"name": row.character.name, "responses": row.responses}
        async for row in PoliceWeeklyResponse.objects.filter(
            week_start=week_start, responses__gt=0
        )
        .select_related("character")
        .order_by("-responses", "character_id")[:POLICE_BOARD_WEEK_SIZE]
    ]
    all_time = [
        {"name": character.name, "responses": character.police_responses}
        async for character in Character.objects.filter(
            police_responses__gt=0
        ).order_by("-police_responses", "name")[:POLICE_BOARD_ALL_TIME_SIZE]
    ]
    return {
        "week_start": week_start.isoformat(),
        "week": week,
        "all_time": all_time,
    }


rescue_router = Router()


@rescue_router.get("/recent/", response=list[RescueRequestSchema])
async def recent_rescues(request, limit: int = 20):
    """Recent rescue requests (anonymized — no player names)."""
    rescues = RescueRequest.objects.order_by("-timestamp")[:limit]

    return [
        {
            "id": r.id,
            "timestamp": r.timestamp.isoformat(),
            "responder_count": await r.responders.acount(),
            "message": r.message or "",
            "location": (
                {"x": r.location.x, "y": r.location.y, "z": r.location.z}
                if r.location
                else None
            ),
        }
        async for r in rescues
    ]


# The rescue layer on the web map: the in-game request expires after 5 minutes
# and the map drops the marker 10 minutes after it was made — the window is the
# same one the board counts, so both read from the request's own timestamp.
RESCUE_ACTIVE_WINDOW_MINUTES = 10


@rescue_router.get("/active/", response=list[ActiveRescueSchema])
async def active_rescues(request, since_minutes: int = RESCUE_ACTIVE_WINDOW_MINUTES):
    """Rescue requests from the last few minutes, for the map's live layer.

    Anonymized like ``/recent/`` — no player or character names. The window is
    bounded by the request timestamp so the client can hide stale markers with
    the same rule.
    """
    cutoff = timezone.now() - timedelta(minutes=since_minutes)
    rescues = (
        RescueRequest.objects.filter(timestamp__gte=cutoff)
        .annotate(responder_count=Count("responders"))
        .order_by("-timestamp")[:50]
    )

    return [
        {
            "id": r.id,
            "timestamp": r.timestamp.isoformat(),
            "message": r.message or "",
            "responder_count": r.responder_count,
            "location": (
                {"x": r.location.x, "y": r.location.y, "z": r.location.z}
                if r.location
                else None
            ),
        }
        async for r in rescues
    ]


# Responder board sizes, mirroring the Discord leaderboard's columns.
RESCUE_BOARD_WEEK_SIZE = 5
RESCUE_BOARD_ALL_TIME_SIZE = 10


async def _player_display_names() -> dict[int, str]:
    """Newest character name per player id — the board's name rule."""
    return {
        player_id: name
        async for player_id, name in Character.objects.order_by("player_id", "-id")
        .distinct("player_id")
        .values_list("player_id", "name")
    }


@rescue_router.get("/leaderboard/", response=RescueLeaderboardSchema)
async def rescue_leaderboard(request):
    """Rescue responder leaderboard: this week's top 5 and the all-time top 10.

    Counted per player from rescue responses; answering your own request does
    not count, matching the Discord leaderboard.
    """
    week_start = current_week_start()
    week_from = timezone.make_aware(datetime.combine(week_start, time.min))
    answered = RescueRequest.responders.through.objects.exclude(
        rescuerequest__character__player_id=F("player_id")
    )
    names = await _player_display_names()

    async def board(queryset, limit):
        rows = [
            {"name": names.get(row["player_id"], "Unknown"), "count": row["count"]}
            async for row in queryset.values("player_id").annotate(count=Count("*"))
        ]
        rows.sort(key=lambda row: (-row["count"], row["name"]))
        return rows[:limit]

    return {
        "week_start": week_start.isoformat(),
        "week": await board(
            answered.filter(rescuerequest__timestamp__gte=week_from),
            RESCUE_BOARD_WEEK_SIZE,
        ),
        "all_time": await board(answered, RESCUE_BOARD_ALL_TIME_SIZE),
    }


# The fire layer on the web map. An open incident is one the poller last saw
# within this window; a stale open row (poller down) must not keep a fire on the
# map, and a closed row is out the moment the poller closes it.
FIRE_ACTIVE_WINDOW_MINUTES = 30


fire_router = Router()


@fire_router.get("/active/", response=list[ActiveFireSchema])
async def active_fires(request, since_minutes: int = FIRE_ACTIVE_WINDOW_MINUTES):
    """Fires currently burning, for the map's live fire layer.

    ``place`` is the incident's announced place when it has one, else the
    nearest ``FirePlaceSample`` within ``FIRE_PLACE_MAX_DISTANCE_UNITS``
    (the same coordinate→place rule the in-game ``/fire`` board uses).
    """
    cutoff = timezone.now() - timedelta(minutes=since_minutes)
    # Same nearest-announcement rule the in-game /fire board uses
    # (fire_department.place_for_coords), expressed in SQL so the lookup is one
    # query: the incident's own announced place wins, else the nearest sample
    # inside the 3 km lookup radius, else no place at all.
    nearest_place = RawSQL(
        """(
            SELECT ps.place FROM amc_fireplacesample ps
            WHERE (ps.x - amc_fireincident.x) * (ps.x - amc_fireincident.x)
                + (ps.y - amc_fireincident.y) * (ps.y - amc_fireincident.y)
                + (ps.z - amc_fireincident.z) * (ps.z - amc_fireincident.z)
                <= %s * %s
            ORDER BY (ps.x - amc_fireincident.x) * (ps.x - amc_fireincident.x)
                + (ps.y - amc_fireincident.y) * (ps.y - amc_fireincident.y)
                + (ps.z - amc_fireincident.z) * (ps.z - amc_fireincident.z)
            LIMIT 1
        )""",
        (FIRE_PLACE_MAX_DISTANCE_UNITS, FIRE_PLACE_MAX_DISTANCE_UNITS),
    )
    incidents = (
        FireIncident.objects.filter(closed_at__isnull=True, last_seen__gte=cutoff)
        .annotate(nearest_place=nearest_place)
        .annotate(
            place_name=Coalesce(
                NullIf(F("place"), Value("")), F("nearest_place"), Value("")
            )
        )
        .order_by("-peak_cells", "first_seen")
        .values("id", "x", "y", "z", "place_name", "peak_cells", "first_seen")[:50]
    )

    return [
        {
            "id": fire["id"],
            "x": fire["x"],
            "y": fire["y"],
            "z": fire["z"],
            "place": fire["place_name"],
            "cells": fire["peak_cells"],
            "first_seen": fire["first_seen"].isoformat(),
        }
        async for fire in incidents
    ]


# Fire responder board columns, matching the Discord leaderboard.
FIRE_BOARD_WEEK_SIZE = 5
FIRE_BOARD_ALL_TIME_SIZE = 10


@fire_router.get("/leaderboard/", response=FireLeaderboardSchema)
async def fire_leaderboard(request):
    """Firefighting responder leaderboard + the FD rank ladder.

    Weekly rows come from ``FireWeeklyResponse`` (the same bucket the weekly
    payout reads); all-time ranks on the lifetime counters of ``Character``.
    A responder's rank comes from their lifetime extinguished cells.
    """
    week_start = current_week_start()

    def entry(name, responses, cells, lifetime_cells):
        return {
            "name": name,
            "responses": responses,
            "cells": cells,
            "rank": fire_rank(lifetime_cells),
        }

    week = [
        entry(
            row.character.name,
            row.responses,
            row.cells,
            row.character.fire_cells_extinguished,
        )
        async for row in FireWeeklyResponse.objects.filter(
            week_start=week_start, responses__gt=0
        )
        .select_related("character")
        .order_by("-responses", "-cells", "character_id")[:FIRE_BOARD_WEEK_SIZE]
    ]
    all_time = [
        entry(
            character.name,
            character.fire_responses,
            character.fire_cells_extinguished,
            character.fire_cells_extinguished,
        )
        async for character in Character.objects.filter(fire_responses__gt=0).order_by(
            "-fire_responses", "name"
        )[:FIRE_BOARD_ALL_TIME_SIZE]
    ]

    # Ladder: each rung lists the characters holding that rank, biggest first.
    holders: dict[str, list[str]] = {
        rank: [] for _threshold, rank in FIRE_RANK_THRESHOLDS
    }
    async for character in Character.objects.filter(
        fire_cells_extinguished__gte=FIRE_RANK_THRESHOLDS[0][0]
    ).order_by("-fire_cells_extinguished", "name"):
        rank = fire_rank(character.fire_cells_extinguished)
        if rank:
            holders[rank].append(character.name)
    ladder = [
        {"rank": rank, "threshold": threshold, "holders": holders[rank]}
        for threshold, rank in FIRE_RANK_THRESHOLDS
    ]

    top = [
        character
        async for character in Character.objects.filter(
            fire_cells_extinguished__gt=0
        ).order_by("-fire_cells_extinguished", "name")[:1]
    ]
    next_promotion = None
    if top:
        climbed = next_fire_rank(top[0].fire_cells_extinguished)
        if climbed:
            next_promotion = {
                "name": top[0].name,
                "cells": top[0].fire_cells_extinguished,
                "rank": climbed[1],
                "threshold": climbed[0],
            }

    return {
        "week_start": week_start.isoformat(),
        "week": week,
        "all_time": all_time,
        "ladder": ladder,
        "next_promotion": next_promotion,
    }


teleport_router = Router()


@teleport_router.get("/", response=list[TeleportPointSchema])
async def list_public_teleport_points(request):
    teleport_points = TeleportPoint.objects.filter(character__isnull=True)

    return [
        {
            "name": tp.name,
            "x": tp.location.x,
            "y": tp.location.y,
            "z": tp.location.z,
        }
        async for tp in teleport_points
    ]


# ═══════════════════════════════════════════════════════════════
# Live chat (SSE) — the overlay admin panel's one-way feed
# ═══════════════════════════════════════════════════════════════

chat_router = Router()

# A quiet Redis poll waits this long, then a keep-alive heartbeat goes out.
_CHAT_STREAM_POLL_S = 10.0
# One translation call must not stall the feed behind a slow LLM.
_CHAT_TRANSLATION_TIMEOUT_S = 8.0


def _is_public_chat(text: str) -> bool:
    """Hide slash-command traffic; the feed is a conversation, not a log."""
    return bool(text.strip()) and not text.lstrip().startswith("/")


def _translated_fields(text: str, translations: dict) -> dict:
    translation = translations.get(text.strip())
    if translation is None or not translation.translated:
        return {"translated_text": None, "detected_language": None}
    return {
        "translated_text": translation.text,
        "detected_language": translation.source_language or None,
    }


def _chat_event_payload(event: dict, text: str, translations: dict) -> dict:
    return {
        "type": "chat",
        "timestamp": event.get("timestamp") or timezone.now().isoformat(),
        "player_name": event.get("player_name") or "Unknown",
        "player_id": event.get("player_id"),
        "message": text,
        **_translated_fields(text, translations),
    }


@chat_router.get(
    "/stream/",
    summary="Live public in-game chat as Server-Sent Events",
)
async def chat_stream(request, target: str = "en"):
    """One-way SSE feed of in-game public chat with the server's translation.

    Every ``data:`` line is one JSON event::

        {"type": "chat", "timestamp": ..., "player_name": ..., "message": ...,
         "translated_text": ...|null, "detected_language": ...|null}

    and an idle connection receives ``{"type": "heartbeat"}`` every ~10 s.
    ``?target=`` selects the translation target (default ``en``; ``off``
    streams the original text). Translations are cached per line, so every
    subscriber of the same line shares one LLM call.
    """
    effective_target = resolve_chat_target(target)

    async def event_stream():
        logger = logging.getLogger(__name__)
        redis_client = aioredis.from_url(_get_redis_url())
        pubsub = redis_client.pubsub()
        await pubsub.subscribe(BOT_EVENTS_CHANNEL)
        try:
            while True:
                try:
                    message = await asyncio.wait_for(
                        pubsub.get_message(
                            ignore_subscribe_messages=True,
                            timeout=_CHAT_STREAM_POLL_S,
                        ),
                        timeout=_CHAT_STREAM_POLL_S + 5.0,
                    )
                except TimeoutError:
                    message = None

                event = None
                if message and message["type"] == "message":
                    data = message["data"]
                    if isinstance(data, bytes):
                        data = data.decode()
                    try:
                        parsed = json.loads(data)
                    except (TypeError, ValueError):
                        parsed = None
                    if not isinstance(parsed, dict):
                        parsed = None
                    elif parsed.get("type") == "chat_message":
                        text = str(parsed.get("message", ""))
                        if _is_public_chat(text):
                            event = (parsed, text)

                if event is None:
                    heartbeat = {
                        "type": "heartbeat",
                        "timestamp": timezone.now().isoformat(),
                    }
                    yield f"data: {json.dumps(heartbeat)}\n\n"
                    continue

                parsed, text = event
                translations = {}
                if effective_target != "off":
                    try:
                        translations = await asyncio.wait_for(
                            translate_texts([text], effective_target),
                            timeout=_CHAT_TRANSLATION_TIMEOUT_S,
                        )
                    except Exception:
                        logger.warning(
                            "chat stream translation failed; sending raw text",
                            exc_info=True,
                        )
                payload = _chat_event_payload(parsed, text, translations)
                yield f"data: {json.dumps(payload)}\n\n"
        finally:
            try:
                await pubsub.unsubscribe(BOT_EVENTS_CHANNEL)
            finally:
                await pubsub.aclose()
                await redis_client.aclose()

    response = StreamingHttpResponse(event_stream(), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response
