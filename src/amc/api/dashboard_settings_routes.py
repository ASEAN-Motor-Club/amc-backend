"""Dashboard player/character profile and settings endpoints.

Endpoints: EP-12..EP-14, EP-19, EP-60, EP-61, EP-76.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from decimal import Decimal

import aiohttp
from django.conf import settings
from django.contrib.gis.db.models.functions import Distance
from django.contrib.gis.geos import Point
from django.db.models import Count, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone
from ninja import Query, Router, Schema

from amc.api.bot_events import _get_redis_url
from amc.api.dashboard_deps import (
    CapabilitiesOut,
    ErrorResponse,
    compute_capabilities,
    require_member,
    resolve_character,
)
from amc.api.dashboard_routes import BANGKOK, MAX_DAYS, MAX_LIMIT, _cargo_label, _clamp, _require_member
from amc.api.dashboard_write_support import (
    MAX_CHARACTER_GUID_LENGTH,
    is_character_online,
    record_audit,
)
from amc.chat_translation import LANGUAGE_LABELS
from amc.criminals import compute_stars
from amc.gov_employee import calculate_gov_level
from amc.mod_server import FAST_TIMEOUT
from amc.models import (
    CharacterLocation,
    DashboardAuditLog,
    Delivery,
    DeliveryPoint,
    GuildSession,
    PlayerStatusLog,
    PoliceSession,
    SubsidyArea,
    Wanted,
)
from amc.name_policy import _is_reserved_display
from amc.player_tags import refresh_player_name, strip_all_tags
from amc.sessions import MAX_SESSION
from amc.subsidies import DEFAULT_SAVING_RATE
from amc_backend.dashboard_auth import DashboardJWTBearer
from amc_finance.loans import (
    get_credit_score_label,
    get_player_bank_balance,
    get_player_loan_balance,
)

import redis.asyncio as aioredis

logger = logging.getLogger(__name__)

dashboard_settings_router = Router(tags=["dashboard-settings"])

RENAME_COOLDOWN_SECONDS = 300
MAX_RENAME_LENGTH = 20

_AUTH_RESPONSES = {
    403: ErrorResponse,
}


class SessionEntryOut(Schema):
    id: int
    login_at: datetime | None = None
    logout_at: datetime | None = None
    duration_seconds: int | None = None
    active: bool = False
    host: str = ""
    plausible: bool = True


class SessionsResponse(Schema):
    character_guid: str | None = None
    character_name: str | None = None
    days: int = 30
    count: int = 0
    total_seconds: int = 0
    sessions: list[SessionEntryOut] = []


class CharacterLevelsOut(Schema):
    driver: int = 0
    bus: int = 0
    taxi: int = 0
    police: int = 0
    truck: int = 0
    wrecker: int = 0
    racer: int = 0
    gov: int = 0


class CharacterFlagsOut(Schema):
    is_gov_employee: bool = False
    gov_employee_until: datetime | None = None
    police_on_duty: bool = False
    rp_mode: bool = False
    reject_ubi: bool = False
    no_teleport: bool = False
    exclusive_progression: bool | None = None
    is_wanted: bool = False
    wanted_stars: int = 0
    is_jailed: bool = False
    jailed_until: datetime | None = None
    is_name_locked: bool = False
    forced_name: str | None = None
    guild_abbreviation: str | None = None
    guild_name: str | None = None


class CharacterTotalsOut(Schema):
    bank_balance: int = 0
    loan_balance: int = 0
    credit_score: int = 100
    credit_label: str = "Neutral"
    cash: int | None = None
    total_donations: int = 0
    gov_contributions: int = 0
    police_confiscated_total: int = 0
    criminal_score: int = 0
    respect: int = 0
    deliveries_count: int = 0
    deliveries_payment: int = 0
    deliveries_subsidy: int = 0
    total_session_seconds: int = 0
    saving_rate: float = 1.0
    loan_repayment_rate: float = 0.0


class RenamePolicyOut(Schema):
    max_length: int = MAX_RENAME_LENGTH
    locked: bool = False
    forced_name: str | None = None
    cooldown_seconds: int = RENAME_COOLDOWN_SECONDS
    cooldown_remaining_seconds: int = 0


class CharacterSheetResponse(Schema):
    character_guid: str | None = None
    character_name: str | None = None
    name: str | None = None
    custom_name: str | None = None
    last_online: datetime | None = None
    last_vehicle_key: str | None = None
    levels: CharacterLevelsOut = CharacterLevelsOut()
    flags: CharacterFlagsOut = CharacterFlagsOut()
    totals: CharacterTotalsOut = CharacterTotalsOut()
    rename_policy: RenamePolicyOut = RenamePolicyOut()


class CharacterLocationResponse(Schema):
    character_guid: str | None = None
    character_name: str | None = None
    x: float | None = None
    y: float | None = None
    z: float | None = None
    zone: str | None = None
    region: str | None = None
    nearest_point: str | None = None
    nearest_point_distance_m: float | None = None
    vehicle_key: str | None = None
    timestamp: datetime | None = None


class CargoSummaryOut(Schema):
    cargo: str
    count: int
    quantity: int
    payment: int
    subsidy: int
    total_earnings: int


class DailySummaryOut(Schema):
    date: str
    count: int
    quantity: int
    payment: int
    subsidy: int
    total_earnings: int


class DeliverySummaryTotalsOut(Schema):
    count: int = 0
    quantity: int = 0
    payment: int = 0
    subsidy: int = 0
    total_earnings: int = 0


class DeliveriesSummaryResponse(Schema):
    character_guid: str | None = None
    character_name: str | None = None
    days: int = 30
    totals: DeliverySummaryTotalsOut = DeliverySummaryTotalsOut()
    by_cargo: list[CargoSummaryOut] = []
    by_day: list[DailySummaryOut] = []


class LanguageOptionOut(Schema):
    code: str
    label: str


class AccountCharacterOut(Schema):
    id: int
    guid: str | None = None
    name: str
    custom_name: str | None = None
    last_online: datetime | None = None
    driver_level: int | None = None
    is_gov_employee: bool = False
    rp_mode: bool = False
    reject_ubi: bool = False
    saving_rate: float = 1.0
    loan_repayment_rate: float = 0.0


class PlayerAccountResponse(Schema):
    player_id: int
    language: str = "en-gb"
    language_label: str = "English"
    available_languages: list[LanguageOptionOut] = []
    discord_user_id: str | None = None
    discord_name: str | None = None
    verified: bool = False
    member: bool = False
    social_score: int = 0
    login_streak: int = 0
    job_streak: int = 0
    longest_job_streak: int = 0
    forced_name: str | None = None
    characters: list[AccountCharacterOut] = []
    capabilities: CapabilitiesOut


class CharacterRenameRequest(Schema):
    character_guid: str | None = None
    name: str = ""


class CharacterRenameResponse(Schema):
    status: str = "ok"
    character_guid: str | None = None
    old_name: str
    name: str
    custom_name: str | None = None
    online: bool = False
    mod_notified: bool = False


class RenameErrorResponse(Schema):
    error: str
    retry_after_s: int | None = None


class LanguagePatchRequest(Schema):
    language: str = "en-gb"


class LanguageResponse(Schema):
    language: str
    label: str


# Mirrors ``amc.commands.language.cmd_language`` exactly: the same aliases, the
# same stored forms. Keep the two maps in step if either grows.
_LANGUAGE_ALIASES: dict[str, str] = {
    "en": "en-gb",
    "en-gb": "en-gb",
    "id": "id",
    "indonesia": "id",
    "indonesian": "id",
    "zh": "zh-hans",
    "zh-hans": "zh-hans",
    "cn": "zh-hans",
    "chinese": "zh-hans",
}

# And the stored locale back to its display label. English and Chinese reuse
# the translation labels; Indonesian uses its native name.
_LANGUAGE_LABELS: dict[str, str] = {
    "en-gb": LANGUAGE_LABELS["en"],
    "id": "Bahasa Indonesia",
    "zh-hans": LANGUAGE_LABELS["zh-hans"],
}

# 10 writes per player per minute. A Redis counter like the SSE chat stream's
# pub/sub connection: same host settings, same benign-failure posture.
_LANGUAGE_RATE_LIMIT = 10
_LANGUAGE_RATE_WINDOW_S = 60


async def _language_rate_limited(player_id: int) -> bool:
    """Count this player's language writes in the current window.

    Fails open: a Redis outage must not block a harmless preference write.
    """
    try:
        client = aioredis.from_url(
            _get_redis_url(), socket_connect_timeout=0.5, socket_timeout=0.5
        )
        try:
            key = f"dashboard:language:rate:{player_id}"
            count = await client.incr(key)
            if count == 1:
                await client.expire(key, _LANGUAGE_RATE_WINDOW_S)
            return int(count) > _LANGUAGE_RATE_LIMIT
        finally:
            await client.aclose()
    except Exception:
        logger.warning("language rate-limit check skipped", exc_info=True)
        return False


def _language_payload(language: str | None) -> dict[str, str]:
    stored = language if language in _LANGUAGE_LABELS else "en-gb"
    return {"language": stored, "label": _LANGUAGE_LABELS[stored]}


async def _resolve_owned_character(player, character_guid: str | None):
    """Resolve an owned character by GUID, returning ``(char, error_tuple)``."""
    if character_guid is not None:
        stripped = character_guid.strip()
        if not stripped or len(stripped) > MAX_CHARACTER_GUID_LENGTH:
            return None, (403, {"error": "invalid_character"})
        character = await resolve_character(player, stripped)
        if character is None:
            return None, (403, {"error": "invalid_character"})
        return character, None
    return await resolve_character(player, None), None


async def _rename_cooldown_remaining(player, character) -> int:
    """Return remaining seconds on this character's dashboard rename cooldown."""
    cutoff = timezone.now() - timedelta(seconds=RENAME_COOLDOWN_SECONDS)
    latest = (
        await DashboardAuditLog.objects.filter(
            actor_player=player,
            actor_character=character,
            action="character_rename",
            outcome="ok",
            created_at__gte=cutoff,
        )
        .order_by("-created_at")
        .values_list("created_at", flat=True)
        .afirst()
    )
    if latest is None:
        return 0
    elapsed = (timezone.now() - latest).total_seconds()
    return max(0, int(RENAME_COOLDOWN_SECONDS - elapsed))


@dashboard_settings_router.get(
    "/sessions",
    response={200: SessionsResponse, **_AUTH_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="PlayerStatusLog sessions for the selected character (EP-12)",
)
async def get_sessions(
    request,
    character_guid: str | None = Query(None),
    days: int = Query(30),
    limit: int = Query(50),
):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    character, err = await _resolve_owned_character(player, character_guid)
    if err is not None:
        return err

    days = _clamp(days, 1, MAX_DAYS)
    limit = _clamp(limit, 1, MAX_LIMIT)
    if character is None:
        return 200, {
            "character_guid": None,
            "character_name": None,
            "days": days,
            "count": 0,
            "total_seconds": 0,
            "sessions": [],
        }

    now = timezone.now()
    today = now.astimezone(BANGKOK).date()
    start = today - timedelta(days=days - 1)
    cutoff = datetime(start.year, start.month, start.day, tzinfo=BANGKOK)

    window = PlayerStatusLog.objects.filter(
        character=character,
        timespan__startswith__gte=cutoff,
    )
    count = await window.acount()
    agg = await window.filter(duration__lte=MAX_SESSION).aaggregate(
        total=Sum("duration", default=timedelta(0))
    )
    total_seconds = int((agg["total"] or timedelta(0)).total_seconds())

    sessions = []
    async for row in window.order_by("-timespan__startswith")[:limit]:
        login_at = row.timespan.lower
        logout_at = row.timespan.upper
        active = logout_at is None
        duration = row.duration
        duration_seconds = int(duration.total_seconds()) if duration is not None else None
        plausible = active or (duration is not None and duration <= MAX_SESSION)
        sessions.append(
            {
                "id": row.pk,
                "login_at": login_at,
                "logout_at": logout_at,
                "duration_seconds": duration_seconds,
                "active": active,
                "host": row.host,
                "plausible": plausible,
            }
        )

    return 200, {
        "character_guid": character.guid,
        "character_name": character.name,
        "days": days,
        "count": count,
        "total_seconds": total_seconds,
        "sessions": sessions,
    }


@dashboard_settings_router.get(
    "/character",
    response={200: CharacterSheetResponse, **_AUTH_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Full character sheet: levels, flags, and totals (EP-13)",
)
async def get_character(request, character_guid: str | None = Query(None)):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    character, err = await _resolve_owned_character(player, character_guid)
    if err is not None:
        return err

    if character is None:
        return 200, {
            "character_guid": None,
            "character_name": None,
            "name": None,
            "custom_name": None,
            "last_online": None,
            "last_vehicle_key": None,
            "levels": {},
            "flags": {},
            "totals": {},
            "rename_policy": {
                "max_length": MAX_RENAME_LENGTH,
                "locked": bool(player.forced_name),
                "forced_name": player.forced_name,
                "cooldown_seconds": RENAME_COOLDOWN_SECONDS,
                "cooldown_remaining_seconds": 0,
            },
        }

    now = timezone.now()
    gov_level = (
        calculate_gov_level(character.gov_employee_contributions)
        if character.is_gov_employee
        else 0
    )
    police_on_duty = await PoliceSession.objects.filter(
        character=character, ended_at__isnull=True
    ).aexists()
    wanted = await Wanted.objects.filter(
        character=character, expired_at__isnull=True
    ).afirst()
    wanted_stars = (
        compute_stars(wanted.wanted_remaining)
        if wanted and wanted.wanted_remaining > 0
        else 0
    )
    active_guild = (
        await GuildSession.objects.filter(character=character, ended_at__isnull=True)
        .select_related("guild")
        .afirst()
    )

    bank_balance = int(await get_player_bank_balance(character))
    loan_balance = int(await get_player_loan_balance(character))
    delivery_agg = await Delivery.objects.filter(character=character).aaggregate(
        count=Count("pk"),
        payment=Sum("payment"),
        subsidy=Sum("subsidy"),
    )
    session_agg = await PlayerStatusLog.objects.filter(
        character=character, duration__lte=MAX_SESSION
    ).aaggregate(total=Sum("duration", default=timedelta(0)))

    saving_rate = (
        float(character.saving_rate)
        if character.saving_rate is not None
        else float(Decimal(DEFAULT_SAVING_RATE))
    )
    repayment_rate = (
        float(character.loan_repayment_rate)
        if character.loan_repayment_rate is not None
        else 0.0
    )
    cooldown_remaining = await _rename_cooldown_remaining(player, character)

    return 200, {
        "character_guid": character.guid,
        "character_name": character.name,
        "name": character.name,
        "custom_name": character.custom_name,
        "last_online": character.last_online,
        "last_vehicle_key": character.last_vehicle_key,
        "levels": {
            "driver": character.driver_level or 0,
            "bus": character.bus_level or 0,
            "taxi": character.taxi_level or 0,
            "police": character.police_level or 0,
            "truck": character.truck_level or 0,
            "wrecker": character.wrecker_level or 0,
            "racer": character.racer_level or 0,
            "gov": gov_level,
        },
        "flags": {
            "is_gov_employee": bool(character.is_gov_employee),
            "gov_employee_until": character.gov_employee_until,
            "police_on_duty": police_on_duty,
            "rp_mode": bool(character.rp_mode),
            "reject_ubi": bool(character.reject_ubi),
            "no_teleport": bool(character.no_teleport),
            "exclusive_progression": character.exclusive_progression,
            "is_wanted": wanted_stars > 0,
            "wanted_stars": wanted_stars,
            "is_jailed": bool(character.jailed_until and character.jailed_until > now),
            "jailed_until": character.jailed_until,
            "is_name_locked": bool(player.forced_name),
            "forced_name": player.forced_name,
            "guild_abbreviation": active_guild.guild.abbreviation if active_guild else None,
            "guild_name": active_guild.guild.name if active_guild else None,
        },
        "totals": {
            "bank_balance": bank_balance,
            "loan_balance": loan_balance,
            "credit_score": character.credit_score,
            "credit_label": get_credit_score_label(character.credit_score),
            "cash": character.money,
            "total_donations": int(character.total_donations or 0),
            "gov_contributions": int(character.gov_employee_contributions or 0),
            "police_confiscated_total": int(character.police_confiscated_total or 0),
            "criminal_score": int(character.criminal_score or 0),
            "respect": int(character.respect or 0),
            "deliveries_count": int(delivery_agg["count"] or 0),
            "deliveries_payment": int(delivery_agg["payment"] or 0),
            "deliveries_subsidy": int(delivery_agg["subsidy"] or 0),
            "total_session_seconds": int(
                (session_agg["total"] or timedelta(0)).total_seconds()
            ),
            "saving_rate": saving_rate,
            "loan_repayment_rate": repayment_rate,
        },
        "rename_policy": {
            "max_length": MAX_RENAME_LENGTH,
            "locked": bool(player.forced_name),
            "forced_name": player.forced_name,
            "cooldown_seconds": RENAME_COOLDOWN_SECONDS,
            "cooldown_remaining_seconds": cooldown_remaining,
        },
    }


@dashboard_settings_router.get(
    "/character/location",
    response={200: CharacterLocationResponse, **_AUTH_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Last known character coordinates and timestamp (EP-14)",
)
async def get_character_location(request, character_guid: str | None = Query(None)):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    character, err = await _resolve_owned_character(player, character_guid)
    if err is not None:
        return err

    if character is None:
        return 200, {
            "character_guid": None,
            "character_name": None,
            "x": None,
            "y": None,
            "z": None,
            "zone": None,
            "region": None,
            "nearest_point": None,
            "nearest_point_distance_m": None,
            "vehicle_key": None,
            "timestamp": None,
        }

    latest_loc = (
        await CharacterLocation.objects.filter(character=character)
        .order_by("-timestamp")
        .afirst()
    )
    point = None
    loc_timestamp = None
    vehicle_key = character.last_vehicle_key
    if latest_loc is not None and latest_loc.location is not None:
        point = latest_loc.location
        loc_timestamp = latest_loc.timestamp
        if latest_loc.vehicle_key:
            vehicle_key = latest_loc.vehicle_key
    elif character.last_location is not None:
        point = character.last_location
        loc_timestamp = character.last_online

    if point is None:
        return 200, {
            "character_guid": character.guid,
            "character_name": character.name,
            "x": None,
            "y": None,
            "z": None,
            "zone": None,
            "region": None,
            "nearest_point": None,
            "nearest_point_distance_m": None,
            "vehicle_key": vehicle_key,
            "timestamp": loc_timestamp,
        }

    x = float(point.x)
    y = float(point.y)
    z = float(point.z) if point.z is not None else 0.0

    zone = (
        await SubsidyArea.objects.filter(polygon__contains=Point(x, y, srid=3857))
        .values_list("name", flat=True)
        .afirst()
    )
    nearest_point = None
    nearest_distance_m = None
    try:
        nearest = (
            await DeliveryPoint.objects.filter(removed=False)
            .annotate(dist=Distance("coord", Point(x, y, z, srid=3857)))
            .order_by("dist")
            .values("name", "dist")
            .afirst()
        )
        if nearest is not None:
            nearest_point = nearest["name"]
            dist_val = nearest["dist"]
            if dist_val is not None:
                raw_units = float(getattr(dist_val, "m", dist_val))
                nearest_distance_m = round(raw_units / 100.0, 1)
    except Exception:
        logger.debug("Nearest delivery point lookup skipped", exc_info=True)

    return 200, {
        "character_guid": character.guid,
        "character_name": character.name,
        "x": x,
        "y": y,
        "z": z,
        "zone": zone,
        "region": zone or nearest_point,
        "nearest_point": nearest_point,
        "nearest_point_distance_m": nearest_distance_m,
        "vehicle_key": vehicle_key,
        "timestamp": loc_timestamp,
    }


@dashboard_settings_router.get(
    "/deliveries/summary",
    response={200: DeliveriesSummaryResponse, **_AUTH_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Delivery SQL aggregates by cargo and day (EP-19)",
)
async def get_deliveries_summary(
    request,
    character_guid: str | None = Query(None),
    days: int = Query(30),
):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    character, err = await _resolve_owned_character(player, character_guid)
    if err is not None:
        return err

    days = _clamp(days, 1, MAX_DAYS)
    if character is None:
        return 200, {
            "character_guid": None,
            "character_name": None,
            "days": days,
            "totals": {
                "count": 0,
                "quantity": 0,
                "payment": 0,
                "subsidy": 0,
                "total_earnings": 0,
            },
            "by_cargo": [],
            "by_day": [],
        }

    now = timezone.now()
    today = now.astimezone(BANGKOK).date()
    start = today - timedelta(days=days - 1)
    cutoff = datetime(start.year, start.month, start.day, tzinfo=BANGKOK)

    window = Delivery.objects.filter(character=character, timestamp__gte=cutoff)
    totals_raw = await window.aaggregate(
        count=Count("pk"),
        quantity=Sum("quantity"),
        payment=Sum("payment"),
        subsidy=Sum("subsidy"),
    )
    total_payment = int(totals_raw["payment"] or 0)
    total_subsidy = int(totals_raw["subsidy"] or 0)

    by_cargo = [
        {
            "cargo": _cargo_label(row["cargo_key"]),
            "count": int(row["count"] or 0),
            "quantity": int(row["quantity"] or 0),
            "payment": int(row["payment"] or 0),
            "subsidy": int(row["subsidy"] or 0),
            "total_earnings": int((row["payment"] or 0) + (row["subsidy"] or 0)),
        }
        async for row in (
            window.values("cargo_key")
            .annotate(
                count=Count("pk"),
                quantity=Sum("quantity"),
                payment=Sum("payment"),
                subsidy=Sum("subsidy"),
            )
            .order_by("-payment", "-count")
        )
    ]

    by_day = [
        {
            "date": row["day"].isoformat(),
            "count": int(row["count"] or 0),
            "quantity": int(row["quantity"] or 0),
            "payment": int(row["payment"] or 0),
            "subsidy": int(row["subsidy"] or 0),
            "total_earnings": int((row["payment"] or 0) + (row["subsidy"] or 0)),
        }
        async for row in (
            window.annotate(day=TruncDate("timestamp", tzinfo=BANGKOK))
            .values("day")
            .annotate(
                count=Count("pk"),
                quantity=Sum("quantity"),
                payment=Sum("payment"),
                subsidy=Sum("subsidy"),
            )
            .order_by("day")
        )
    ]

    return 200, {
        "character_guid": character.guid,
        "character_name": character.name,
        "days": days,
        "totals": {
            "count": int(totals_raw["count"] or 0),
            "quantity": int(totals_raw["quantity"] or 0),
            "payment": total_payment,
            "subsidy": total_subsidy,
            "total_earnings": total_payment + total_subsidy,
        },
        "by_cargo": by_cargo,
        "by_day": by_day,
    }


@dashboard_settings_router.post(
    "/character/rename",
    response={
        200: CharacterRenameResponse,
        403: ErrorResponse,
        422: ErrorResponse,
        429: RenameErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Rename character (EP-60)",
)
async def rename_character(request, payload: CharacterRenameRequest | None = None):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    requested_guid = payload.character_guid if payload else None
    character, err = await _resolve_owned_character(player, requested_guid)
    if err is not None:
        return err
    if character is None:
        return 403, {"error": "invalid_character"}

    if player.forced_name:
        return 403, {"error": "forced_name_locked"}

    raw_name = (payload.name if payload else "") or ""
    if re.search(r"\[GOV\d*\]", raw_name, re.IGNORECASE) and not character.is_gov_employee:
        return 422, {"error": "reserved_gov_tag"}

    clean_name = strip_all_tags(raw_name).strip()
    if not clean_name or len(clean_name) > MAX_RENAME_LENGTH or "(" in clean_name:
        return 422, {"error": "invalid_name"}

    if _is_reserved_display(clean_name):
        return 422, {"error": "reserved_tag"}

    if clean_name == character.name:
        return 422, {"error": "unchanged"}

    cooldown_remaining = await _rename_cooldown_remaining(player, character)
    if cooldown_remaining > 0:
        return 429, {
            "error": "rename_cooldown",
            "retry_after_s": cooldown_remaining,
        }

    old_name = character.name
    character.name = clean_name
    await character.asave(update_fields=["name"])

    online = await is_character_online(character)
    mod_notified = False
    mod_url = getattr(settings, "MOD_SERVER_API_URL", None)
    if online and mod_url:
        try:
            async with aiohttp.ClientSession(
                base_url=mod_url, timeout=FAST_TIMEOUT
            ) as mod_session:
                await refresh_player_name(character, mod_session, force=True)
            mod_notified = True
        except Exception:
            logger.warning(
                "Failed to push rename for character %s to mod server",
                character.guid,
                exc_info=True,
            )
            await refresh_player_name(character, None)
    else:
        await refresh_player_name(character, None)

    await record_audit(
        player,
        character,
        "character_rename",
        target_kind="character",
        target_id=str(character.guid or character.pk),
        outcome="ok",
        detail={
            "old_name": old_name,
            "new_name": clean_name,
            "online": online,
            "mod_notified": mod_notified,
        },
        request=request,
    )

    return 200, {
        "status": "ok",
        "character_guid": character.guid,
        "old_name": old_name,
        "name": character.name,
        "custom_name": character.custom_name,
        "online": online,
        "mod_notified": mod_notified,
    }


@dashboard_settings_router.get(
    "/settings",
    response={200: LanguageResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Current account language preference (EP-61 read)",
)
async def get_settings(request):
    user, error = await _require_member(request)
    if error or user is None:
        return 403, {"error": error or "not_member"}
    assert user.player is not None
    return 200, _language_payload(user.player.language)


@dashboard_settings_router.patch(
    "/settings/language",
    response={
        200: LanguageResponse,
        403: ErrorResponse,
        422: ErrorResponse,
        429: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Update preferred language (EP-61)",
)
async def patch_language(request, payload: LanguagePatchRequest | None = None):
    user, error = await _require_member(request)
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    if await _language_rate_limited(player.pk):
        return 429, {"error": "rate_limited"}

    requested = (payload.language if payload else "").strip().lower()
    stored = _LANGUAGE_ALIASES.get(requested)
    if stored is None:
        return 422, {"error": "invalid_language"}

    # Identity comes from the JWT-resolved player only; the body carries no id.
    previous = player.language
    player.language = stored
    await player.asave(update_fields=["language"])
    await record_audit(
        player,
        None,
        "settings.language",
        target_kind="player",
        target_id=str(player.pk),
        detail={"previous": previous, "language": stored},
        request=request,
    )
    return 200, _language_payload(stored)


@dashboard_settings_router.get(
    "/player",
    response={200: PlayerAccountResponse, **_AUTH_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Account settings, language, Discord link, and characters (EP-76)",
)
async def get_player_account(request):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    lang = _language_payload(player.language)
    characters = [
        {
            "id": ch.pk,
            "guid": ch.guid,
            "name": ch.name,
            "custom_name": ch.custom_name,
            "last_online": ch.last_online,
            "driver_level": ch.driver_level,
            "is_gov_employee": bool(ch.is_gov_employee),
            "rp_mode": bool(ch.rp_mode),
            "reject_ubi": bool(ch.reject_ubi),
            "saving_rate": (
                float(ch.saving_rate)
                if ch.saving_rate is not None
                else float(Decimal(DEFAULT_SAVING_RATE))
            ),
            "loan_repayment_rate": (
                float(ch.loan_repayment_rate)
                if ch.loan_repayment_rate is not None
                else 0.0
            ),
        }
        async for ch in player.characters.order_by("id")
    ]
    capabilities = await compute_capabilities(player)

    return 200, {
        "player_id": player.unique_id,
        "language": lang["language"],
        "language_label": lang["label"],
        "available_languages": [
            {"code": code, "label": label}
            for code, label in _LANGUAGE_LABELS.items()
        ],
        "discord_user_id": (
            str(player.discord_user_id) if player.discord_user_id is not None else None
        ),
        "discord_name": player.discord_name,
        "verified": bool(player.verified),
        "member": bool(user.member),
        "social_score": int(player.social_score or 0),
        "login_streak": int(player.login_streak or 0),
        "job_streak": int(player.job_streak or 0),
        "longest_job_streak": int(player.longest_job_streak or 0),
        "forced_name": player.forced_name,
        "characters": characters,
        "capabilities": capabilities,
    }
