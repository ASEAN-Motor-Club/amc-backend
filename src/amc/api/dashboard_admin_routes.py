"""Dashboard admin operations console endpoints (EP-85..EP-101).

All routes require ``require_admin`` as their very first gate, returning
401 without a token, 403 ``not_member`` for linked non-members, and
404 ``not_found`` for any non-admin member (Decision D4).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import asyncio
from datetime import timedelta
from decimal import Decimal, InvalidOperation
import logging
import math
from typing import Any

import aiohttp
from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.gis.geos import Point
from django.db.models import Q
from django.utils import timezone
from ninja import Query, Router, Schema

from amc.api.dashboard_deps import (
    ErrorResponse,
    is_player_admin,
    require_admin,
)
from amc.api.dashboard_write_support import record_audit
from amc.api.player_positions_common import get_players_mod
from amc.commands.admin import FUEL_PUMP_ASSET_PATH
from amc.criminals import (
    _compute_stars,
    create_or_refresh_wanted,
    initial_heat_for_stars,
)
from amc.enums import VehicleKey, VehicleKeyByLabel
from amc.forced_name import log_forced_name_change
from amc.mod_server import (
    FAST_TIMEOUT,
    clear_suspect,
    despawn_by_tag,
    get_vehicle_cargos,
    mute_player,
    spawn_assets,
    spawn_dealership,
    spawn_garage,
    teleport_player,
    unmute_player,
)
from amc.models import (
    Character,
    DashboardAuditLog,
    DeliveryPoint,
    GameEvent,
    Garage,
    JobPostingConfig,
    Player,
    PoliceSession,
    RescueRequest,
    TeleportPoint,
    VehicleDealership,
    Wanted,
    WantedSystemConfig,
    WorldObject,
)
from amc.mute import clear_persistent_mute, is_muted, persist_mute
from amc.no_teleport import sync_no_teleport
from amc.player_tags import refresh_player_name, strip_all_tags
from amc_backend.dashboard_auth import DashboardJWTBearer
from amc_finance.models import BankPolicy

logger = logging.getLogger(__name__)

dashboard_admin_router = Router(tags=["dashboard-admin"])

_ADMIN_ERROR_RESPONSES = {
    400: ErrorResponse,
    403: ErrorResponse,
    404: ErrorResponse,
    409: ErrorResponse,
    422: ErrorResponse,
    503: ErrorResponse,
}

ALLOWED_WORLD_KINDS = frozenset(
    {"teleport_point", "garage", "fuel_pump", "dealership"}
)
MAX_PLAYERS_LIST = 100
MAX_FORCED_NAME_LENGTH = 32
MAX_MUTE_MINUTES = 525_600  # 1 year
MAX_TELEPORT_POINT_NAME_LENGTH = 20

_JOB_POSTING_KNOB_SPECS: dict[str, tuple[str, float, float]] = {
    "posting_rate_multiplier": ("float", 0.0, 10.0),
    "target_success_rate": ("float", 0.05, 1.0),
    "min_multiplier": ("float", 0.1, 5.0),
    "max_multiplier": ("float", 0.1, 10.0),
    "min_active_jobs": ("int", 0, 100),
    "max_posts_per_tick": ("int", 1, 50),
    "treasury_sensitivity": ("float", 0.0, 10.0),
    "treasury_cap_ratio": ("float", 1.0, 20.0),
    "treasury_reserve_days": ("int", 1, 90),
    "auto_treasury_equilibrium": ("bool", 0, 1),
    "activity_target_jobs_per_day": ("int", 1, 500),
    "activity_sensitivity": ("float", 0.0, 5.0),
    "activity_min_multiplier": ("float", 0.1, 2.0),
    "activity_max_multiplier": ("float", 0.5, 5.0),
    "trade_priority_enabled": ("bool", 0, 1),
    "trade_boost_multiplier": ("float", 1.0, 10.0),
    "trade_suppress_multiplier": ("float", 0.0, 1.0),
    "storage_urgency_weight": ("float", 0.0, 10.0),
}

_BANK_POLICY_KNOB_SPECS: dict[str, tuple[str, float, float]] = {
    "daily_interest_rate": ("decimal", 0.0, 0.25),
    "gov_salary_multiplier": ("decimal", 0.0, 10.0),
    "wealth_tax_multiplier": ("decimal", 0.0, 10.0),
}

_WANTED_KNOB_SPECS: dict[str, tuple[str, float, float]] = {
    "police_required": ("bool", 0, 1),
    "markwanted_ttl_minutes": ("int", 1, 1440),
}


class AdminSummaryResponse(Schema):
    counts: dict = {}
    alerts: list[dict] = []


class AdminPlayersResponse(Schema):
    items: list[dict] = []


class AdminPlayerDetailResponse(Schema):
    target_id: int
    unique_id: int | None = None
    discord_user_id: int | None = None
    discord_name: str | None = None
    forced_name: str | None = None
    muted: bool = False
    muted_until: str | None = None
    admin: bool = False
    suspect: bool = False
    online: bool | None = None
    notes: str = ""
    characters: list[dict] = []


class AdminMuteRequest(Schema):
    duration_minutes: int | None = None
    reason: str = ""


class AdminCargoResponse(Schema):
    target_id: int
    character_guid: str | None = None
    in_vehicle: bool = True
    cargo: list[dict] = []


class AdminTeleportRequest(Schema):
    point_name: str | None = None
    x: float | None = None
    y: float | None = None
    z: float | None = None


class AdminForceRenameRequest(Schema):
    name: str = ""


class AdminNoTeleportRequest(Schema):
    enabled: bool = True
    character_guid: str | None = None


class AdminWantedRequest(Schema):
    stars: int = 1


class AdminWorldResponse(Schema):
    assets: dict = {}


class AdminWorldSpawnRequest(Schema):
    kind: str = ""
    params: dict = {}


class AdminWorldRemoveRequest(Schema):
    kind: str = ""
    asset_id: int = 0


class AdminEconomyResponse(Schema):
    job_posting: dict = {}
    bank_policy: dict = {}
    wanted: dict = {}


class AdminEconomyPatchRequest(Schema):
    updates: dict = {}


class AdminAuditResponse(Schema):
    items: list[dict] = []


class ActionStatusResponse(Schema):
    status: str
    detail: dict | None = None


@asynccontextmanager
async def _mod_client_session():
    mod_url = (getattr(settings, "MOD_SERVER_API_URL", None) or "").strip()
    if not mod_url:
        yield None
        return
    async with aiohttp.ClientSession(base_url=mod_url, timeout=FAST_TIMEOUT) as session:
        yield session


async def _fetch_mod_roster(
    session: aiohttp.ClientSession | None = None,
) -> list[dict[str, Any]] | None:
    """Return live mod roster entries, or ``None`` if the mod API is unavailable."""
    try:
        if session is not None:
            roster = await get_players_mod(session, use_cache=False)
        else:
            mod_url = (getattr(settings, "MOD_SERVER_API_URL", None) or "").strip()
            if not mod_url:
                return None
            async with aiohttp.ClientSession(
                base_url=mod_url, timeout=FAST_TIMEOUT
            ) as owned:
                roster = await get_players_mod(owned, use_cache=False)
        return roster if isinstance(roster, list) else []
    except Exception:
        logger.warning("Admin endpoint: mod roster unavailable", exc_info=True)
        return None


def _index_roster(
    roster: list[dict[str, Any]] | None,
) -> tuple[dict[int, dict[str, Any]], dict[str, dict[str, Any]]] | None:
    """Return ``(by_unique_id, by_upper_guid)`` when roster is reachable."""
    if roster is None:
        return None
    by_uid: dict[int, dict[str, Any]] = {}
    by_guid: dict[str, dict[str, Any]] = {}
    for entry in roster:
        if not isinstance(entry, dict):
            continue
        raw_uid = entry.get("UniqueID")
        try:
            if raw_uid is not None and str(raw_uid).strip():
                by_uid[int(str(raw_uid).strip())] = entry
        except (ValueError, TypeError):
            pass
        raw_guid = str(entry.get("CharacterGuid") or "").strip().upper()
        if raw_guid:
            by_guid[raw_guid] = entry
    return by_uid, by_guid


def _resolve_online_entry(
    player: Player,
    chars: list[Character],
    roster_index: tuple[dict[int, dict[str, Any]], dict[str, dict[str, Any]]] | None,
) -> tuple[bool | None, str | None]:
    """Return ``(online_flag, online_character_guid)`` for a player."""
    if roster_index is None:
        return None, None
    by_uid, by_guid = roster_index
    for char in chars:
        if char.guid and char.guid.upper() in by_guid:
            return True, char.guid
    if player.unique_id in by_uid:
        entry = by_uid[player.unique_id]
        guid = str(entry.get("CharacterGuid") or "").strip() or None
        return True, guid
    return False, None


async def _pick_target_character(
    player: Player,
    roster_index: tuple[dict[int, dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
) -> Character | None:
    chars = [c async for c in player.characters.order_by("id")]
    if not chars:
        return None
    if roster_index is not None:
        _, by_guid = roster_index
        for char in chars:
            if char.guid and char.guid.upper() in by_guid:
                return char
    for char in chars:
        if char.guid:
            return char
    return chars[0]


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _serialize_economy(
    job_cfg: JobPostingConfig,
    bank_policy: BankPolicy,
    wanted_cfg: WantedSystemConfig,
) -> dict[str, dict[str, Any]]:
    return {
        "job_posting": {
            "posting_rate_multiplier": float(job_cfg.posting_rate_multiplier),
            "target_success_rate": float(job_cfg.target_success_rate),
            "min_multiplier": float(job_cfg.min_multiplier),
            "max_multiplier": float(job_cfg.max_multiplier),
            "min_active_jobs": int(job_cfg.min_active_jobs),
            "max_posts_per_tick": int(job_cfg.max_posts_per_tick),
            "treasury_sensitivity": float(job_cfg.treasury_sensitivity),
            "treasury_cap_ratio": float(job_cfg.treasury_cap_ratio),
            "treasury_reserve_days": int(job_cfg.treasury_reserve_days),
            "auto_treasury_equilibrium": bool(job_cfg.auto_treasury_equilibrium),
            "activity_target_jobs_per_day": int(job_cfg.activity_target_jobs_per_day),
            "activity_sensitivity": float(job_cfg.activity_sensitivity),
            "activity_min_multiplier": float(job_cfg.activity_min_multiplier),
            "activity_max_multiplier": float(job_cfg.activity_max_multiplier),
            "trade_priority_enabled": bool(job_cfg.trade_priority_enabled),
            "trade_boost_multiplier": float(job_cfg.trade_boost_multiplier),
            "trade_suppress_multiplier": float(job_cfg.trade_suppress_multiplier),
            "storage_urgency_weight": float(job_cfg.storage_urgency_weight),
        },
        "bank_policy": {
            "daily_interest_rate": float(bank_policy.daily_interest_rate),
            "gov_salary_multiplier": float(bank_policy.gov_salary_multiplier),
            "wealth_tax_multiplier": float(bank_policy.wealth_tax_multiplier),
        },
        "wanted": {
            "police_required": bool(wanted_cfg.police_required),
            "markwanted_ttl_minutes": int(wanted_cfg.markwanted_ttl_minutes),
        },
    }


def _validate_knob_value(kind: str, low: float, high: float, raw: Any) -> Any:
    if kind == "bool":
        if not isinstance(raw, bool):
            raise ValueError("expected boolean")
        return raw
    if isinstance(raw, bool):
        raise ValueError("boolean not allowed for numeric field")
    if kind == "int":
        if isinstance(raw, float):
            if not math.isfinite(raw) or not raw.is_integer():
                raise ValueError("expected integer")
            val_int = int(raw)
        elif isinstance(raw, int):
            val_int = raw
        elif isinstance(raw, str) and raw.strip():
            val_int = int(raw.strip())
        else:
            raise ValueError("expected integer")
        if val_int < int(low) or val_int > int(high):
            raise ValueError(f"value out of bounds [{int(low)}, {int(high)}]")
        return val_int
    if kind == "float":
        val_f = _finite_float(raw)
        if val_f is None or val_f < low or val_f > high:
            raise ValueError(f"value out of bounds [{low}, {high}]")
        return val_f
    if kind == "decimal":
        val_f = _finite_float(raw)
        if val_f is None or val_f < low or val_f > high:
            raise ValueError(f"value out of bounds [{low}, {high}]")
        try:
            return Decimal(str(raw)).normalize() if isinstance(raw, str) else Decimal(str(val_f))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("invalid decimal") from exc
    raise ValueError("unsupported field type")


@dashboard_admin_router.get(
    "/admin/summary",
    response={200: AdminSummaryResponse, **_ADMIN_ERROR_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin overview counts and alerts (EP-85)",
)
async def admin_summary(request):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err

    now = timezone.now()
    roster = await _fetch_mod_roster()
    online_count = len(roster) if roster is not None else None

    players_total = await Player.objects.acount()
    characters_total = await Character.objects.acount()
    active_rescues = await RescueRequest.objects.acount()
    active_bounties = await Wanted.objects.filter(
        expired_at__isnull=True, wanted_remaining__gt=0
    ).acount()
    active_events = await GameEvent.objects.filter(state__lt=3).acount()
    muted_characters = await Character.objects.filter(
        player__muted_until__gt=now
    ).acount()
    forced_names = (
        await Player.objects.filter(forced_name__isnull=False)
        .exclude(forced_name="")
        .acount()
    )
    recent_audits_24h = await DashboardAuditLog.objects.filter(
        created_at__gte=now - timedelta(hours=24)
    ).acount()
    failed_audits_24h = await DashboardAuditLog.objects.filter(
        created_at__gte=now - timedelta(hours=24),
        outcome__in=["error", "failed", "denied"],
    ).acount()

    alerts: list[dict[str, Any]] = []
    if online_count is None:
        alerts.append(
            {
                "id": "mod_unavailable",
                "severity": "warn",
                "title": "Mod server unreachable",
                "detail": "Live player roster and in-game actions are currently degraded.",
                "href": "/admin/players",
            }
        )
    if active_rescues > 0:
        alerts.append(
            {
                "id": "active_rescues",
                "severity": "info",
                "title": f"{active_rescues} active rescue request(s)",
                "detail": "Players are waiting for roadside assistance.",
                "href": "/assistance",
            }
        )
    if active_bounties > 0:
        alerts.append(
            {
                "id": "active_bounties",
                "severity": "info",
                "title": f"{active_bounties} active wanted suspect(s)",
                "detail": "Active wanted flags are running.",
                "href": "/admin/players",
            }
        )
    if failed_audits_24h > 0:
        alerts.append(
            {
                "id": "failed_audits_24h",
                "severity": "warn",
                "title": f"{failed_audits_24h} failed audit event(s) in 24h",
                "detail": "Review recent failures in the admin audit log.",
                "href": "/admin?tab=audit",
            }
        )

    return 200, {
        "counts": {
            "players_total": players_total,
            "characters_total": characters_total,
            "online_count": online_count,
            "active_rescues": active_rescues,
            "active_bounties": active_bounties,
            "active_events": active_events,
            "muted_characters": muted_characters,
            "forced_names": forced_names,
            "recent_audits_24h": recent_audits_24h,
        },
        "alerts": alerts,
    }


@dashboard_admin_router.get(
    "/admin/players",
    response={200: AdminPlayersResponse, **_ADMIN_ERROR_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Merged roster and DB player search (EP-86)",
)
async def admin_players(request, q: str | None = Query(None)):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err

    roster = await _fetch_mod_roster()
    roster_index = _index_roster(roster)

    qs = Player.objects.prefetch_related("characters")
    query_text = (q or "").strip()
    if query_text:
        cond = (
            Q(discord_name__icontains=query_text)
            | Q(forced_name__icontains=query_text)
            | Q(characters__name__icontains=query_text)
            | Q(characters__custom_name__icontains=query_text)
            | Q(characters__guid__iexact=query_text)
        )
        if query_text.isascii() and query_text.isdigit():
            num = int(query_text)
            if 0 <= num <= 9_223_372_036_854_775_807:
                cond = cond | Q(unique_id=num) | Q(discord_user_id=num)
        qs = qs.filter(cond).distinct().order_by("unique_id")[:MAX_PLAYERS_LIST]
    else:
        qs = qs.order_by("-unique_id")[:MAX_PLAYERS_LIST]

    players = [p async for p in qs]
    if not query_text and roster_index is not None:
        by_uid, _ = roster_index
        seen_uids = {p.unique_id for p in players}
        missing_online_uids = [uid for uid in by_uid if uid not in seen_uids]
        if missing_online_uids:
            extra = [
                p
                async for p in Player.objects.filter(
                    unique_id__in=missing_online_uids
                ).prefetch_related("characters")
            ]
            players = (extra + players)[:MAX_PLAYERS_LIST]

    items: list[dict[str, Any]] = []
    for p in players:
        chars = list(p.characters.all())
        online_flag, online_guid = _resolve_online_entry(p, chars, roster_index)
        items.append(
            {
                "target_id": p.unique_id,
                "unique_id": p.unique_id,
                "discord_user_id": p.discord_user_id,
                "discord_name": p.discord_name,
                "forced_name": p.forced_name,
                "muted": is_muted(p),
                "muted_until": p.muted_until.isoformat() if p.muted_until else None,
                "admin": is_player_admin(p),
                "online": online_flag,
                "online_character_guid": online_guid,
                "characters": [
                    {
                        "id": c.pk,
                        "guid": c.guid,
                        "name": c.name,
                        "custom_name": c.custom_name,
                        "no_teleport": bool(c.no_teleport),
                        "online": (
                            (
                                bool(c.guid and c.guid.upper() in roster_index[1])
                            )
                            if roster_index is not None
                            else None
                        ),
                    }
                    for c in chars
                ],
            }
        )

    if roster_index is not None:
        items.sort(key=lambda item: (item["online"] is not True, -item["unique_id"]))

    return 200, {"items": items}


@dashboard_admin_router.get(
    "/admin/players/{target_id}",
    response={200: AdminPlayerDetailResponse, **_ADMIN_ERROR_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin player detail drawer (EP-87)",
)
async def admin_player_detail(request, target_id: int):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err

    player = await Player.objects.filter(unique_id=target_id).afirst()
    if player is None:
        return 404, {"error": "player_not_found"}

    now = timezone.now()
    roster = await _fetch_mod_roster()
    roster_index = _index_roster(roster)
    chars = [c async for c in player.characters.order_by("id")]
    char_ids = [c.pk for c in chars]

    on_duty_ids: set[int] = set()
    wanted_map: dict[int, dict[str, Any]] = {}
    if char_ids:
        on_duty_ids = {
            cid
            async for cid in PoliceSession.objects.filter(
                character_id__in=char_ids, ended_at__isnull=True
            ).values_list("character_id", flat=True)
        }
        async for w in Wanted.objects.filter(
            character_id__in=char_ids,
            expired_at__isnull=True,
            wanted_remaining__gt=0,
        ):
            wanted_map[w.character_id] = {
                "stars": _compute_stars(w.wanted_remaining),
                "wanted_remaining": float(w.wanted_remaining),
                "bounty": int(w.amount),
                "origin": w.origin,
            }

    player_muted = is_muted(player)
    online_flag, _ = _resolve_online_entry(player, chars, roster_index)

    char_rows = []
    for c in chars:
        char_online: bool | None
        if roster_index is None:
            char_online = None
        else:
            char_online = bool(c.guid and c.guid.upper() in roster_index[1])
        char_rows.append(
            {
                "id": c.pk,
                "guid": c.guid,
                "name": c.name,
                "custom_name": c.custom_name,
                "forced_name": player.forced_name,
                "no_teleport": bool(c.no_teleport),
                "muted": player_muted,
                "banned": False,
                "rp_mode": bool(c.rp_mode),
                "gov_employee": bool(c.is_gov_employee),
                "jailed": bool(c.jailed_until and c.jailed_until > now),
                "jailed_until": c.jailed_until.isoformat() if c.jailed_until else None,
                "police_on_duty": c.pk in on_duty_ids,
                "wanted": wanted_map.get(c.pk),
                "online": char_online,
                "last_online": c.last_online.isoformat() if c.last_online else None,
            }
        )

    return 200, {
        "target_id": player.unique_id,
        "unique_id": player.unique_id,
        "discord_user_id": player.discord_user_id,
        "discord_name": player.discord_name,
        "forced_name": player.forced_name,
        "muted": player_muted,
        "muted_until": player.muted_until.isoformat() if player.muted_until else None,
        "admin": is_player_admin(player),
        "suspect": bool(player.suspect),
        "online": online_flag,
        "notes": player.notes,
        "characters": char_rows,
    }


@dashboard_admin_router.post(
    "/admin/players/{target_id}/mute",
    response={200: ActionStatusResponse, **_ADMIN_ERROR_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin persisted mute (EP-88)",
)
async def admin_mute_player(
    request, target_id: int, payload: AdminMuteRequest | None = None
):
    member, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    assert member is not None

    player = await Player.objects.filter(unique_id=target_id).afirst()
    if player is None:
        return 404, {"error": "player_not_found"}

    duration_minutes = payload.duration_minutes if payload is not None else None
    reason = (payload.reason if payload is not None else "").strip()[:200]
    if duration_minutes is not None:
        if isinstance(duration_minutes, bool) or duration_minutes <= 0 or duration_minutes > MAX_MUTE_MINUTES:
            return 422, {"error": "invalid_duration"}
        mute_for: bool | int = int(duration_minutes) * 60
    else:
        mute_for = True

    muted_until = await persist_mute(player, mute_for)

    mod_synced = False
    async with _mod_client_session() as mod_session:
        if mod_session is not None:
            roster = await _fetch_mod_roster(mod_session)
            roster_index = _index_roster(roster)
            online, _ = _resolve_online_entry(
                player, [c async for c in player.characters.all()], roster_index
            )
            if online:
                try:
                    await mute_player(
                        mod_session, str(player.unique_id), mute_for=mute_for
                    )
                    target_char = await _pick_target_character(player, roster_index)
                    if target_char is not None:
                        await refresh_player_name(target_char, mod_session)
                    mod_synced = True
                except Exception:
                    logger.warning(
                        "Admin mute persisted in DB but mod sync failed for %s",
                        player.unique_id,
                        exc_info=True,
                    )

    await record_audit(
        member.player,
        None,
        "admin_mute_player",
        target_kind="player",
        target_id=str(player.unique_id),
        outcome="ok",
        detail={
            "duration_minutes": duration_minutes,
            "reason": reason,
            "muted_until": muted_until.isoformat() if muted_until else None,
            "mod_synced": mod_synced,
        },
        request=request,
    )
    return 200, {
        "status": "muted",
        "detail": {
            "muted_until": muted_until.isoformat() if muted_until else None,
            "mod_synced": mod_synced,
        },
    }


@dashboard_admin_router.post(
    "/admin/players/{target_id}/unmute",
    response={200: ActionStatusResponse, **_ADMIN_ERROR_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin unmute and clear persisted flag (EP-89)",
)
async def admin_unmute_player(request, target_id: int):
    member, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    assert member is not None

    player = await Player.objects.filter(unique_id=target_id).afirst()
    if player is None:
        return 404, {"error": "player_not_found"}

    await clear_persistent_mute(player)

    mod_synced = False
    async with _mod_client_session() as mod_session:
        if mod_session is not None:
            roster = await _fetch_mod_roster(mod_session)
            roster_index = _index_roster(roster)
            online, _ = _resolve_online_entry(
                player, [c async for c in player.characters.all()], roster_index
            )
            if online:
                try:
                    await unmute_player(mod_session, str(player.unique_id))
                    target_char = await _pick_target_character(player, roster_index)
                    if target_char is not None:
                        await refresh_player_name(target_char, mod_session)
                    mod_synced = True
                except Exception:
                    logger.warning(
                        "Admin unmute cleared in DB but mod sync failed for %s",
                        player.unique_id,
                        exc_info=True,
                    )

    await record_audit(
        member.player,
        None,
        "admin_unmute_player",
        target_kind="player",
        target_id=str(player.unique_id),
        outcome="ok",
        detail={"mod_synced": mod_synced},
        request=request,
    )
    return 200, {"status": "unmuted", "detail": {"mod_synced": mod_synced}}


@dashboard_admin_router.get(
    "/admin/players/{target_id}/cargo",
    response={200: AdminCargoResponse, **_ADMIN_ERROR_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin online cargo inspect (EP-90)",
)
async def admin_player_cargo(request, target_id: int):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err

    player = await Player.objects.filter(unique_id=target_id).afirst()
    if player is None:
        return 404, {"error": "player_not_found"}

    async with _mod_client_session() as mod_session:
        if mod_session is None:
            return 503, {"error": "mod_unavailable"}
        roster = await _fetch_mod_roster(mod_session)
        roster_index = _index_roster(roster)
        if roster_index is None:
            return 503, {"error": "mod_unavailable"}

        chars = [c async for c in player.characters.order_by("id")]
        online, online_guid = _resolve_online_entry(player, chars, roster_index)
        if not online or not online_guid:
            return 409, {"error": "offline"}

        try:
            vehicles = await get_vehicle_cargos(mod_session, online_guid)
        except Exception:
            logger.warning(
                "Admin cargo inspect failed for player=%s guid=%s",
                player.unique_id,
                online_guid,
                exc_info=True,
            )
            return 503, {"error": "mod_unavailable"}

    if vehicles is None:
        return 200, {
            "target_id": player.unique_id,
            "character_guid": online_guid,
            "in_vehicle": False,
            "cargo": [],
        }

    cargo_items: list[dict[str, Any]] = []
    for idx, vehicle in enumerate(vehicles):
        vehicle_name = (
            str(vehicle.get("fullName") or f"Vehicle {idx + 1}")
            .split(" ")[0]
            .replace("_C", "")
        )
        for space in vehicle.get("cargoSpaces", []) or []:
            for item in space.get("cargos", []) or []:
                payment = item.get("Net_Payment") or {}
                pay_amount = payment.get("ShadowedValue") or payment.get(
                    "BaseValue", 0
                )
                cargo_items.append(
                    {
                        "vehicle": vehicle_name,
                        "cargo_key": item.get("Net_CargoKey", "Unknown"),
                        "weight": item.get("Net_Weight", 0),
                        "delivery_id": item.get("Net_DeliveryId", 0),
                        "payment": pay_amount,
                        "damage": item.get("Net_Damage", 0),
                        "empty_container": bool(
                            item.get("Net_bIsEmptyContainer", False)
                        ),
                    }
                )

    return 200, {
        "target_id": player.unique_id,
        "character_guid": online_guid,
        "in_vehicle": True,
        "cargo": cargo_items,
    }


@dashboard_admin_router.post(
    "/admin/players/{target_id}/teleport",
    response={200: ActionStatusResponse, **_ADMIN_ERROR_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin player teleport (EP-91)",
)
async def admin_teleport_player(
    request, target_id: int, payload: AdminTeleportRequest | None = None
):
    member, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    assert member is not None

    player = await Player.objects.filter(unique_id=target_id).afirst()
    if player is None:
        return 404, {"error": "player_not_found"}

    if payload is None:
        return 422, {"error": "invalid_location"}

    point_name = (payload.point_name or "").strip()
    if point_name:
        tp = await TeleportPoint.objects.filter(
            name__iexact=point_name, character__isnull=True
        ).afirst()
        if tp is None:
            return 404, {"error": "teleport_point_not_found"}
        tx, ty, tz = (
            float(tp.location.x),
            float(tp.location.y),
            float(tp.location.z),
        )
        resolved_label = tp.name
    else:
        tx = _finite_float(payload.x)
        ty = _finite_float(payload.y)
        tz = _finite_float(payload.z)
        if tx is None or ty is None or tz is None:
            return 422, {"error": "invalid_coordinates"}
        resolved_label = "coordinates"

    async with _mod_client_session() as mod_session:
        if mod_session is None:
            return 503, {"error": "mod_unavailable"}
        roster = await _fetch_mod_roster(mod_session)
        roster_index = _index_roster(roster)
        if roster_index is None:
            return 503, {"error": "mod_unavailable"}
        chars = [c async for c in player.characters.order_by("id")]
        online, _ = _resolve_online_entry(player, chars, roster_index)
        if not online:
            return 409, {"error": "offline"}

        try:
            await teleport_player(
                mod_session,
                str(player.unique_id),
                {"X": tx, "Y": ty, "Z": tz},
            )
        except Exception:
            logger.warning(
                "Admin teleport failed for player=%s",
                player.unique_id,
                exc_info=True,
            )
            await record_audit(
                member.player,
                None,
                "admin_teleport_player",
                target_kind="player",
                target_id=str(player.unique_id),
                outcome="error",
                detail={"target": resolved_label, "x": tx, "y": ty, "z": tz},
                request=request,
            )
            return 503, {"error": "teleport_failed"}

    await record_audit(
        member.player,
        None,
        "admin_teleport_player",
        target_kind="player",
        target_id=str(player.unique_id),
        outcome="ok",
        detail={"target": resolved_label, "x": tx, "y": ty, "z": tz},
        request=request,
    )
    return 200, {
        "status": "teleported",
        "detail": {"target": resolved_label, "x": tx, "y": ty, "z": tz},
    }


@dashboard_admin_router.post(
    "/admin/players/{target_id}/force-rename",
    response={200: ActionStatusResponse, **_ADMIN_ERROR_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin forced name lock (EP-92)",
)
async def admin_force_rename(
    request, target_id: int, payload: AdminForceRenameRequest | None = None
):
    member, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    assert member is not None

    if payload is None:
        return 422, {"error": "invalid_name"}

    clean_name = strip_all_tags(payload.name or "").strip()
    if not clean_name or len(clean_name) > MAX_FORCED_NAME_LENGTH:
        return 422, {"error": "invalid_name"}

    player = await Player.objects.filter(unique_id=target_id).afirst()
    if player is None:
        return 404, {"error": "player_not_found"}

    old_name = player.forced_name
    player.forced_name = clean_name
    await player.asave(update_fields=["forced_name"])

    await log_forced_name_change(
        player,
        action="set",
        old_name=old_name,
        new_name=clean_name,
        actor_player=member.player,
    )

    mod_synced = False
    async with _mod_client_session() as mod_session:
        roster_index = None
        online = False
        if mod_session is not None:
            roster = await _fetch_mod_roster(mod_session)
            roster_index = _index_roster(roster)
            online_flag, _ = _resolve_online_entry(
                player, [c async for c in player.characters.all()], roster_index
            )
            online = bool(online_flag)
        target_char = await _pick_target_character(player, roster_index)
        if target_char is not None:
            await refresh_player_name(target_char, mod_session if online else None)
            mod_synced = online and mod_session is not None

    await record_audit(
        member.player,
        None,
        "admin_force_rename",
        target_kind="player",
        target_id=str(player.unique_id),
        outcome="ok",
        detail={"old_name": old_name, "new_name": clean_name, "mod_synced": mod_synced},
        request=request,
    )
    return 200, {
        "status": "renamed",
        "detail": {"forced_name": clean_name, "mod_synced": mod_synced},
    }


@dashboard_admin_router.post(
    "/admin/players/{target_id}/clear-name",
    response={200: ActionStatusResponse, **_ADMIN_ERROR_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin clear forced name lock (EP-93)",
)
async def admin_clear_name(request, target_id: int):
    member, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    assert member is not None

    player = await Player.objects.filter(unique_id=target_id).afirst()
    if player is None:
        return 404, {"error": "player_not_found"}

    old_name = player.forced_name
    if old_name is not None:
        player.forced_name = None
        await player.asave(update_fields=["forced_name"])
        await log_forced_name_change(
            player,
            action="clear",
            old_name=old_name,
            new_name=None,
            actor_player=member.player,
        )

    mod_synced = False
    async with _mod_client_session() as mod_session:
        roster_index = None
        online = False
        if mod_session is not None:
            roster = await _fetch_mod_roster(mod_session)
            roster_index = _index_roster(roster)
            online_flag, _ = _resolve_online_entry(
                player, [c async for c in player.characters.all()], roster_index
            )
            online = bool(online_flag)
        target_char = await _pick_target_character(player, roster_index)
        if target_char is not None:
            await refresh_player_name(target_char, mod_session if online else None)
            mod_synced = online and mod_session is not None

    await record_audit(
        member.player,
        None,
        "admin_clear_name",
        target_kind="player",
        target_id=str(player.unique_id),
        outcome="ok",
        detail={"old_name": old_name, "mod_synced": mod_synced},
        request=request,
    )
    return 200, {"status": "cleared", "detail": {"mod_synced": mod_synced}}


@dashboard_admin_router.post(
    "/admin/players/{target_id}/noteleport",
    response={200: ActionStatusResponse, **_ADMIN_ERROR_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin silent no-teleport flag (EP-94)",
)
async def admin_noteleport(
    request, target_id: int, payload: AdminNoTeleportRequest | None = None
):
    member, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    assert member is not None

    player = await Player.objects.filter(unique_id=target_id).afirst()
    if player is None:
        return 404, {"error": "player_not_found"}

    enabled = True if payload is None else bool(payload.enabled)
    char_guid = (
        payload.character_guid.strip()
        if payload is not None and payload.character_guid
        else None
    )

    if char_guid:
        target_chars = [
            c async for c in player.characters.filter(guid=char_guid).order_by("id")
        ]
    else:
        target_chars = [c async for c in player.characters.order_by("id")]

    if not target_chars:
        return 404, {"error": "character_not_found"}

    char_ids = [c.pk for c in target_chars]
    await Character.objects.filter(pk__in=char_ids).aupdate(no_teleport=enabled)
    for c in target_chars:
        c.no_teleport = enabled

    async with _mod_client_session() as mod_session:
        if mod_session is not None:
            for c in target_chars:
                if c.guid:
                    await sync_no_teleport(c, mod_session)

    await record_audit(
        member.player,
        None,
        "admin_noteleport",
        target_kind="player",
        target_id=str(player.unique_id),
        outcome="ok",
        detail={"enabled": enabled, "character_ids": char_ids},
        request=request,
    )
    return 200, {
        "status": "locked" if enabled else "unlocked",
        "detail": {"enabled": enabled, "character_ids": char_ids},
    }


@dashboard_admin_router.post(
    "/admin/players/{target_id}/wanted",
    response={200: ActionStatusResponse, **_ADMIN_ERROR_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin set wanted state (EP-95)",
)
async def admin_set_wanted(
    request, target_id: int, payload: AdminWantedRequest | None = None
):
    member, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    assert member is not None

    if payload is None or isinstance(payload.stars, bool):
        return 422, {"error": "invalid_stars"}
    stars = payload.stars
    if stars < 0 or stars > 5:
        return 422, {"error": "invalid_stars"}

    player = await Player.objects.filter(unique_id=target_id).afirst()
    if player is None:
        return 404, {"error": "player_not_found"}

    roster_index = None
    async with _mod_client_session() as mod_session:
        online = False
        if mod_session is not None:
            roster = await _fetch_mod_roster(mod_session)
            roster_index = _index_roster(roster)
            online_flag, _ = _resolve_online_entry(
                player, [c async for c in player.characters.all()], roster_index
            )
            online = bool(online_flag)

        target_char = await _pick_target_character(player, roster_index)
        if target_char is None:
            return 404, {"error": "character_not_found"}

        active_mod = mod_session if online else None
        if stars == 0:
            await Wanted.objects.filter(
                character__player=player, expired_at__isnull=True
            ).aupdate(expired_at=timezone.now(), wanted_remaining=0)
            await refresh_player_name(target_char, active_mod)
            if active_mod is not None and target_char.guid:
                try:
                    await clear_suspect(active_mod, target_char.guid)
                except Exception:
                    logger.warning(
                        "clear_suspect failed for %s", target_char.guid, exc_info=True
                    )
                await sync_no_teleport(target_char, active_mod)
        else:
            before_tasks = set(asyncio.all_tasks())
            await create_or_refresh_wanted(
                target_char,
                active_mod,
                wanted_remaining=initial_heat_for_stars(stars),
                wanted_stars=None,
                set_by=None,
                bounty=0,
                notify=active_mod is not None,
            )
            spawned = [
                t for t in (asyncio.all_tasks() - before_tasks) if not t.done()
            ]
            if spawned:
                await asyncio.gather(*spawned, return_exceptions=True)

    await record_audit(
        member.player,
        None,
        "admin_set_wanted",
        target_kind="player",
        target_id=str(player.unique_id),
        outcome="ok",
        detail={"stars": stars, "character_id": target_char.pk},
        request=request,
    )
    return 200, {
        "status": "cleared" if stars == 0 else "wanted_set",
        "detail": {"stars": stars, "character_id": target_char.pk},
    }


@dashboard_admin_router.get(
    "/admin/world",
    response={200: AdminWorldResponse, **_ADMIN_ERROR_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin grouped world assets (EP-96)",
)
async def admin_world(request):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err

    teleport_points = [
        {
            "id": tp.pk,
            "name": tp.name,
            "x": float(tp.location.x),
            "y": float(tp.location.y),
            "z": float(tp.location.z),
        }
        async for tp in TeleportPoint.objects.filter(character__isnull=True).order_by(
            "name"
        )
    ]
    garages = [
        {
            "id": g.pk,
            "notes": g.notes,
            "tag": g.tag,
            "hostname": g.hostname,
            "spawn_on_restart": bool(g.spawn_on_restart),
            "location": (g.config or {}).get("Location"),
        }
        async for g in Garage.objects.order_by("id")
    ]
    dealerships = [
        {
            "id": d.pk,
            "vehicle_key": d.vehicle_key,
            "x": float(d.location.x),
            "y": float(d.location.y),
            "z": float(d.location.z),
            "yaw": float(d.yaw),
            "spawn_on_restart": bool(d.spawn_on_restart),
            "notes": d.notes,
        }
        async for d in VehicleDealership.objects.order_by("id")
    ]
    fuel_pumps = [
        {
            "id": w.pk,
            "x": float(w.location_x),
            "y": float(w.location_y),
            "z": float(w.location_z),
            "yaw": float(w.yaw),
            "tag": w.tag,
            "notes": w.notes,
        }
        async for w in WorldObject.objects.filter(
            asset_path=FUEL_PUMP_ASSET_PATH
        ).order_by("id")
    ]
    delivery_points = [
        {
            "guid": dp.guid,
            "name": dp.name,
            "type": dp.type,
            "trade_role": dp.trade_role,
        }
        async for dp in DeliveryPoint.objects.filter(removed=False).order_by("name")[
            :200
        ]
    ]

    return 200, {
        "assets": {
            "teleport_points": teleport_points,
            "garages": garages,
            "dealerships": dealerships,
            "fuel_pumps": fuel_pumps,
            "delivery_points": delivery_points,
            "spawnable_kinds": sorted(ALLOWED_WORLD_KINDS),
        }
    }


@dashboard_admin_router.post(
    "/admin/world/spawn",
    response={200: ActionStatusResponse, **_ADMIN_ERROR_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin allow-listed world asset spawn (EP-97)",
)
async def admin_world_spawn(request, payload: AdminWorldSpawnRequest | None = None):
    member, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    assert member is not None

    if payload is None:
        return 422, {"error": "invalid_world_kind"}

    kind = (payload.kind or "").strip()
    if kind not in ALLOWED_WORLD_KINDS:
        return 422, {"error": "invalid_world_kind"}

    params = payload.params or {}
    x = _finite_float(params.get("x"))
    y = _finite_float(params.get("y"))
    z = _finite_float(params.get("z"))
    if x is None or y is None or z is None:
        return 422, {"error": "invalid_coordinates"}

    yaw = _finite_float(params.get("yaw", 0.0))
    if yaw is None:
        return 422, {"error": "invalid_coordinates"}

    notes = str(params.get("notes") or "").strip()[:200]
    created_id: int

    if kind == "teleport_point":
        tp_name = str(params.get("name") or "").strip()
        if not tp_name or len(tp_name) > MAX_TELEPORT_POINT_NAME_LENGTH:
            return 422, {"error": "invalid_name"}
        if await TeleportPoint.objects.filter(
            name__iexact=tp_name, character__isnull=True
        ).aexists():
            return 409, {"error": "already_exists"}
        tp = await TeleportPoint.objects.acreate(
            name=tp_name,
            character=None,
            location=Point(x, y, z),
        )
        created_id = tp.pk

    elif kind == "garage":
        loc = {"X": x, "Y": y, "Z": z}
        rot = {"Roll": 0.0, "Pitch": 0.0, "Yaw": yaw}
        hostname = str(params.get("hostname") or "asean-mt-server").strip()[:128] or "asean-mt-server"
        tag = None
        async with _mod_client_session() as mod_session:
            if mod_session is not None:
                try:
                    resp = await spawn_garage(mod_session, loc, rot)
                    if isinstance(resp, dict):
                        tag = resp.get("tag")
                except Exception:
                    logger.warning("Admin spawn_garage mod call failed", exc_info=True)
        garage = await Garage.objects.acreate(
            config={"Location": loc, "Rotation": rot},
            notes=notes,
            tag=tag,
            hostname=hostname,
            spawn_on_restart=bool(params.get("spawn_on_restart", True)),
        )
        created_id = garage.pk

    elif kind == "fuel_pump":
        wo = await WorldObject.objects.acreate(
            asset_path=FUEL_PUMP_ASSET_PATH,
            location_x=x,
            location_y=y,
            location_z=z,
            yaw=yaw,
            notes=notes,
        )
        wo.tag = f"fuel_pump_{wo.pk}"
        await wo.asave(update_fields=["tag"])
        async with _mod_client_session() as mod_session:
            if mod_session is not None:
                try:
                    await spawn_assets(mod_session, [wo.generate_asset_data()])
                except Exception:
                    logger.warning(
                        "Admin spawn fuel_pump mod call failed", exc_info=True
                    )
        created_id = wo.pk

    else:  # dealership
        raw_key = str(params.get("vehicle_key") or "").strip()
        if raw_key in VehicleKey.values:
            resolved_key = raw_key
        elif raw_key in VehicleKeyByLabel:
            resolved_key = VehicleKeyByLabel[raw_key]
        else:
            return 422, {"error": "invalid_vehicle_key"}

        async with _mod_client_session() as mod_session:
            if mod_session is not None:
                try:
                    await spawn_dealership(
                        mod_session, resolved_key, {"X": x, "Y": y, "Z": z}, yaw
                    )
                except Exception:
                    logger.warning(
                        "Admin spawn_dealership mod call failed", exc_info=True
                    )
        dealership = await VehicleDealership.objects.acreate(
            vehicle_key=resolved_key,
            location=Point(x, y, z),
            yaw=yaw,
            spawn_on_restart=bool(params.get("spawn_on_restart", True)),
            notes=notes,
        )
        created_id = dealership.pk

    await record_audit(
        member.player,
        None,
        "admin_world_spawn",
        target_kind=kind,
        target_id=str(created_id),
        outcome="ok",
        detail={"kind": kind, "asset_id": created_id, "x": x, "y": y, "z": z},
        request=request,
    )
    return 200, {
        "status": "spawned",
        "detail": {"kind": kind, "asset_id": created_id},
    }


@dashboard_admin_router.post(
    "/admin/world/remove",
    response={200: ActionStatusResponse, **_ADMIN_ERROR_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin row-scoped world asset remove (EP-98)",
)
async def admin_world_remove(request, payload: AdminWorldRemoveRequest | None = None):
    member, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    assert member is not None

    if payload is None:
        return 422, {"error": "invalid_world_kind"}

    kind = (payload.kind or "").strip()
    if kind not in ALLOWED_WORLD_KINDS:
        return 422, {"error": "invalid_world_kind"}

    asset_id = payload.asset_id
    if isinstance(asset_id, bool) or not isinstance(asset_id, int) or asset_id <= 0:
        return 422, {"error": "invalid_asset_id"}

    if kind == "teleport_point":
        tp = await TeleportPoint.objects.filter(
            pk=asset_id, character__isnull=True
        ).afirst()
        if tp is None:
            return 404, {"error": "asset_not_found"}
        await tp.adelete()

    elif kind == "garage":
        garage = await Garage.objects.filter(pk=asset_id).afirst()
        if garage is None:
            return 404, {"error": "asset_not_found"}
        if garage.tag:
            async with _mod_client_session() as mod_session:
                if mod_session is not None:
                    try:
                        await despawn_by_tag(mod_session, garage.tag)
                    except Exception:
                        logger.warning(
                            "Admin despawn garage tag=%s failed",
                            garage.tag,
                            exc_info=True,
                        )
        await garage.adelete()

    elif kind == "fuel_pump":
        wo = await WorldObject.objects.filter(
            pk=asset_id, asset_path=FUEL_PUMP_ASSET_PATH
        ).afirst()
        if wo is None:
            return 404, {"error": "asset_not_found"}
        if wo.tag:
            async with _mod_client_session() as mod_session:
                if mod_session is not None:
                    try:
                        await despawn_by_tag(mod_session, wo.tag)
                    except Exception:
                        logger.warning(
                            "Admin despawn fuel_pump tag=%s failed",
                            wo.tag,
                            exc_info=True,
                        )
        await wo.adelete()

    else:  # dealership
        dealership = await VehicleDealership.objects.filter(pk=asset_id).afirst()
        if dealership is None:
            return 404, {"error": "asset_not_found"}
        await dealership.adelete()

    await record_audit(
        member.player,
        None,
        "admin_world_remove",
        target_kind=kind,
        target_id=str(asset_id),
        outcome="ok",
        detail={"kind": kind, "asset_id": asset_id},
        request=request,
    )
    return 200, {
        "status": "removed",
        "detail": {"kind": kind, "asset_id": asset_id},
    }


@dashboard_admin_router.get(
    "/admin/economy",
    response={200: AdminEconomyResponse, **_ADMIN_ERROR_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin economy configs (EP-99)",
)
async def admin_economy(request):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err

    job_cfg = await JobPostingConfig.aget_config()
    bank_policy = await sync_to_async(BankPolicy.load)()
    wanted_cfg = await WantedSystemConfig.aget_config()
    return 200, _serialize_economy(job_cfg, bank_policy, wanted_cfg)


@dashboard_admin_router.patch(
    "/admin/economy",
    response={200: ActionStatusResponse, **_ADMIN_ERROR_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin bounded economy knob update (EP-100)",
)
async def admin_economy_patch(
    request, payload: AdminEconomyPatchRequest | None = None
):
    member, err = require_admin(getattr(request, "auth", None))
    if err:
        return err
    assert member is not None

    if payload is None or not isinstance(payload.updates, dict) or not payload.updates:
        return 422, {"error": "empty_updates"}

    raw_updates = payload.updates
    job_updates: dict[str, Any] = {}
    bank_updates: dict[str, Any] = {}
    wanted_updates: dict[str, Any] = {}

    def _route_kv(section: str | None, key: str, raw_val: Any) -> None:
        if section == "job_posting" or (section is None and key in _JOB_POSTING_KNOB_SPECS):
            if key not in _JOB_POSTING_KNOB_SPECS:
                raise KeyError(key)
            kind, low, high = _JOB_POSTING_KNOB_SPECS[key]
            job_updates[key] = _validate_knob_value(kind, low, high, raw_val)
        elif section == "bank_policy" or (section is None and key in _BANK_POLICY_KNOB_SPECS):
            if key not in _BANK_POLICY_KNOB_SPECS:
                raise KeyError(key)
            kind, low, high = _BANK_POLICY_KNOB_SPECS[key]
            bank_updates[key] = _validate_knob_value(kind, low, high, raw_val)
        elif section == "wanted" or (section is None and key in _WANTED_KNOB_SPECS):
            if key not in _WANTED_KNOB_SPECS:
                raise KeyError(key)
            kind, low, high = _WANTED_KNOB_SPECS[key]
            wanted_updates[key] = _validate_knob_value(kind, low, high, raw_val)
        else:
            raise KeyError(key)

    try:
        for k, v in raw_updates.items():
            if k in ("job_posting", "bank_policy", "wanted") and isinstance(v, dict):
                for sub_k, sub_v in v.items():
                    _route_kv(k, sub_k, sub_v)
            else:
                _route_kv(None, k, v)
    except KeyError:
        return 422, {"error": "unknown_economy_field"}
    except (ValueError, TypeError):
        return 422, {"error": "invalid_economy_value"}

    if not job_updates and not bank_updates and not wanted_updates:
        return 422, {"error": "empty_updates"}

    job_cfg = await JobPostingConfig.aget_config()
    bank_policy = await sync_to_async(BankPolicy.load)()
    wanted_cfg = await WantedSystemConfig.aget_config()

    for field, val in job_updates.items():
        setattr(job_cfg, field, val)
    for field, val in bank_updates.items():
        setattr(bank_policy, field, val)
    for field, val in wanted_updates.items():
        setattr(wanted_cfg, field, val)

    if job_cfg.min_multiplier > job_cfg.max_multiplier:
        return 422, {"error": "invalid_economy_value"}
    if job_cfg.activity_min_multiplier > job_cfg.activity_max_multiplier:
        return 422, {"error": "invalid_economy_value"}

    if job_updates:
        await job_cfg.asave()
    if bank_updates:
        await bank_policy.asave()
    if wanted_updates:
        await wanted_cfg.asave()

    applied = {
        **job_updates,
        **{k: float(v) for k, v in bank_updates.items()},
        **wanted_updates,
    }
    await record_audit(
        member.player,
        None,
        "admin_economy_patch",
        target_kind="economy",
        target_id="config",
        outcome="ok",
        detail={"updates": applied},
        request=request,
    )
    return 200, {"status": "updated", "detail": {"updates": applied}}


@dashboard_admin_router.get(
    "/admin/audit",
    response={200: AdminAuditResponse, **_ADMIN_ERROR_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Admin DashboardAuditLog query (EP-101)",
)
async def admin_audit(
    request,
    limit: int = Query(50, ge=1, le=200),
    action: str | None = Query(None),
    outcome: str | None = Query(None),
):
    _, err = require_admin(getattr(request, "auth", None))
    if err:
        return err

    qs = DashboardAuditLog.objects.select_related(
        "actor_player", "actor_character"
    ).order_by("-created_at", "-id")

    if action and action.strip():
        qs = qs.filter(action=action.strip())
    if outcome and outcome.strip():
        qs = qs.filter(outcome=outcome.strip())

    items: list[dict[str, Any]] = []
    async for row in qs[:limit]:
        actor_name = None
        if row.actor_character_id and row.actor_character is not None:
            actor_name = row.actor_character.name
        elif row.actor_player_id and row.actor_player is not None:
            actor_name = row.actor_player.discord_name or str(row.actor_player.unique_id)
        else:
            actor_name = str(row.actor_player_id)

        items.append(
            {
                "id": row.pk,
                "actor_player_id": row.actor_player_id,
                "actor_name": actor_name,
                "action": row.action,
                "target_kind": row.target_kind,
                "target_id": row.target_id,
                "outcome": row.outcome,
                "detail": row.detail,
                "request_id": row.request_id,
                "created_at": row.created_at.isoformat(),
            }
        )

    return 200, {"items": items}
