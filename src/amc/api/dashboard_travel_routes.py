"""Dashboard travel / teleport endpoints.

Endpoints: ``GET /travel/points`` and EP-75 (``POST /teleport``).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import timedelta
import logging
import math

import aiohttp
from django.conf import settings
from django.utils import timezone
from ninja import Query, Router, Schema

from amc.api.dashboard_deps import (
    ErrorResponse,
    is_player_admin,
    require_member,
    resolve_character,
)
from amc.api.dashboard_write_support import (
    MAX_CHARACTER_GUID_LENGTH,
    is_character_online,
    record_audit,
    require_online_character,
)
from amc.api.player_positions_common import get_players_mod
from amc.commands.teleport import CM_PER_KM
from amc.mod_server import FAST_TIMEOUT, teleport_player
from amc.models import (
    DashboardAuditLog,
    PendingWanted,
    PoliceSession,
    TeleportPoint,
    Wanted,
)
from amc.no_teleport import is_teleport_locked
from amc_backend.dashboard_auth import DashboardJWTBearer

logger = logging.getLogger(__name__)

dashboard_travel_router = Router(tags=["dashboard-travel"])

TELEPORT_COOLDOWN_SECONDS = 15

_TRAVEL_READ_RESPONSES = {
    403: ErrorResponse,
}


class TravelPointOut(Schema):
    name: str
    x: float
    y: float
    z: float
    distance_km: float | None = None
    restricted: bool = False


class TravelPointsResponse(Schema):
    character_guid: str | None = None
    character_name: str | None = None
    online: bool = False
    rp_mode: bool = False
    teleport_locked: bool = False
    block_reason: str | None = None
    cooldown_remaining_seconds: int = 0
    can_teleport: bool = False
    points: list[TravelPointOut] = []


class TeleportRequest(Schema):
    character_guid: str | None = None
    point_name: str = ""


class TeleportResponse(Schema):
    status: str
    point_name: str
    x: float
    y: float
    z: float
    cooldown_remaining_seconds: int = TELEPORT_COOLDOWN_SECONDS


class TeleportCooldownResponse(Schema):
    error: str
    cooldown_remaining_seconds: int


@asynccontextmanager
async def _mod_client_session():
    mod_url = getattr(settings, "MOD_SERVER_API_URL", None)
    if not mod_url:
        yield None
        return
    async with aiohttp.ClientSession(base_url=mod_url, timeout=FAST_TIMEOUT) as session:
        yield session


async def _resolve_member_character(player, raw_guid: str | None):
    if raw_guid is not None:
        stripped = raw_guid.strip()
        if not stripped or len(stripped) > MAX_CHARACTER_GUID_LENGTH:
            return None, (403, {"error": "invalid_character"})
        character = await resolve_character(player, stripped)
        if character is None:
            return None, (403, {"error": "invalid_character"})
        return character, None
    return await resolve_character(player, None), None


async def _teleport_cooldown_remaining(character) -> int:
    if TELEPORT_COOLDOWN_SECONDS <= 0:
        return 0
    now = timezone.now()
    window_start = now - timedelta(seconds=TELEPORT_COOLDOWN_SECONDS)
    latest = await (
        DashboardAuditLog.objects.filter(
            actor_character=character,
            action="travel.teleport",
            outcome="ok",
            created_at__gte=window_start,
        )
        .order_by("-created_at")
        .afirst()
    )
    if latest is None:
        return 0
    elapsed = (now - latest.created_at).total_seconds()
    return max(0, math.ceil(TELEPORT_COOLDOWN_SECONDS - elapsed))


async def _teleport_block_state(character) -> tuple[str | None, bool]:
    """Return ``(block_reason_code, is_police_on_duty)`` matching ``/tp`` guards."""
    now = timezone.now()
    if character.rp_mode:
        return "rp_mode_blocked", False
    if character.jailed_until and character.jailed_until > now:
        return "jailed", False
    if character.no_teleport:
        return "teleport_blocked", False
    if await Wanted.objects.filter(
        character=character,
        expired_at__isnull=True,
        wanted_remaining__gt=0,
    ).aexists():
        return "teleport_blocked", False
    if await PendingWanted.objects.filter(character=character).aexists():
        return "teleport_blocked", False
    is_police = await PoliceSession.objects.filter(
        character=character, ended_at__isnull=True
    ).aexists()
    if is_police:
        return "police_duty_blocked", True
    if await is_teleport_locked(character):
        return "teleport_blocked", False
    return None, False


async def _character_xy(character, mod_session) -> tuple[float, float] | None:
    """Return live mod XY if online on roster, else character.last_location XY."""
    guid = (getattr(character, "guid", None) or "").upper()
    if mod_session is not None and guid:
        try:
            roster = await get_players_mod(mod_session, use_cache=False)
            for entry in roster or []:
                if not isinstance(entry, dict):
                    continue
                if str(entry.get("CharacterGuid") or "").upper() == guid:
                    loc = entry.get("Location")
                    if isinstance(loc, dict) and "X" in loc and "Y" in loc:
                        return float(loc["X"]), float(loc["Y"])
                    break
        except Exception:
            logger.debug("Live roster location probe failed for %s", guid, exc_info=True)
    last_loc = getattr(character, "last_location", None)
    if last_loc is not None:
        return float(last_loc.x), float(last_loc.y)
    return None


@dashboard_travel_router.get(
    "/travel/points",
    response={200: TravelPointsResponse, **_TRAVEL_READ_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="List named public teleport points and character travel readiness",
)
async def travel_points(request, character_guid: str | None = Query(None)):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    character, char_err = await _resolve_member_character(player, character_guid)
    if char_err is not None:
        return char_err

    public_points = [
        tp async for tp in TeleportPoint.objects.filter(character__isnull=True).order_by("name")
    ]

    if character is None:
        return 200, {
            "character_guid": None,
            "character_name": None,
            "online": False,
            "rp_mode": False,
            "teleport_locked": False,
            "block_reason": "no_character",
            "cooldown_remaining_seconds": 0,
            "can_teleport": False,
            "points": [
                {
                    "name": tp.name,
                    "x": float(tp.location.x),
                    "y": float(tp.location.y),
                    "z": float(tp.location.z),
                    "distance_km": None,
                    "restricted": False,
                }
                for tp in public_points
            ],
        }

    async with _mod_client_session() as mod_session:
        online = await is_character_online(character, session=mod_session)
        player_xy = await _character_xy(character, mod_session) if online else None
        if player_xy is None and character.last_location is not None:
            player_xy = (float(character.last_location.x), float(character.last_location.y))

    block_code, is_police = await _teleport_block_state(character)
    cooldown_remaining = await _teleport_cooldown_remaining(character)
    rp_mode = bool(character.rp_mode)
    teleport_locked = block_code is not None and block_code != "rp_mode_blocked"

    effective_reason = block_code
    if not online:
        effective_reason = effective_reason or "offline"
    elif cooldown_remaining > 0:
        effective_reason = effective_reason or "teleport_cooldown"

    can_teleport = online and block_code is None and cooldown_remaining == 0

    points_out = []
    for tp in public_points:
        loc = tp.location
        dist_km: float | None = None
        if player_xy is not None:
            dx = float(loc.x) - player_xy[0]
            dy = float(loc.y) - player_xy[1]
            dist_km = round(math.hypot(dx, dy) / CM_PER_KM, 2)
        restricted = is_police and tp.name.lower() in ("dasa", "harbor")
        points_out.append(
            {
                "name": tp.name,
                "x": float(loc.x),
                "y": float(loc.y),
                "z": float(loc.z),
                "distance_km": dist_km,
                "restricted": restricted,
            }
        )

    return 200, {
        "character_guid": character.guid,
        "character_name": character.name,
        "online": online,
        "rp_mode": rp_mode,
        "teleport_locked": teleport_locked,
        "block_reason": effective_reason,
        "cooldown_remaining_seconds": cooldown_remaining,
        "can_teleport": can_teleport,
        "points": points_out,
    }


@dashboard_travel_router.post(
    "/teleport",
    response={
        200: TeleportResponse,
        403: ErrorResponse,
        404: ErrorResponse,
        409: ErrorResponse,
        422: ErrorResponse,
        429: TeleportCooldownResponse,
        502: ErrorResponse,
        503: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Teleport online character to a named public point (EP-75)",
)
async def teleport(request, payload: TeleportRequest | None = None):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    raw_guid = payload.character_guid if payload is not None else None
    point_name = (payload.point_name if payload is not None else "").strip()

    async with _mod_client_session() as mod_session:
        character, char_err = await require_online_character(
            player, raw_guid, session=mod_session
        )
        if char_err is not None:
            return char_err
        assert character is not None

        if not point_name:
            await record_audit(
                player,
                character,
                "travel.teleport",
                target_kind="teleport_point",
                outcome="point_name_required",
                request=request,
            )
            return 422, {"error": "point_name_required"}

        block_code, _ = await _teleport_block_state(character)
        if block_code is not None:
            await record_audit(
                player,
                character,
                "travel.teleport",
                target_kind="teleport_point",
                target_id=point_name[:128],
                outcome=block_code,
                request=request,
            )
            return 403, {"error": block_code}

        teleport_point = await (
            TeleportPoint.objects.filter(character__isnull=True, name__iexact=point_name)
            .afirst()
        )
        if teleport_point is None:
            await record_audit(
                player,
                character,
                "travel.teleport",
                target_kind="teleport_point",
                target_id=point_name[:128],
                outcome="point_not_found",
                request=request,
            )
            return 404, {"error": "point_not_found"}

        cooldown_remaining = await _teleport_cooldown_remaining(character)
        if cooldown_remaining > 0:
            await record_audit(
                player,
                character,
                "travel.teleport",
                target_kind="teleport_point",
                target_id=teleport_point.name,
                outcome="cooldown",
                detail={"cooldown_remaining_seconds": cooldown_remaining},
                request=request,
            )
            return 429, {
                "error": "teleport_cooldown",
                "cooldown_remaining_seconds": cooldown_remaining,
            }

        if mod_session is None:
            await record_audit(
                player,
                character,
                "travel.teleport",
                target_kind="teleport_point",
                target_id=teleport_point.name,
                outcome="mod_unavailable",
                request=request,
            )
            return 503, {"error": "mod_server_unavailable"}

        loc = teleport_point.location
        location_payload = {"X": float(loc.x), "Y": float(loc.y), "Z": float(loc.z)}
        is_admin = is_player_admin(player)

        try:
            await teleport_player(
                mod_session,
                str(player.unique_id),
                location_payload,
                no_vehicles=not is_admin,
                reset_trailers=not is_admin,
                reset_carried_vehicles=not is_admin,
                remove_cargo=True,
            )
        except Exception:
            logger.warning(
                "Dashboard teleport failed for player=%s point=%s",
                player.unique_id,
                teleport_point.name,
                exc_info=True,
            )
            await record_audit(
                player,
                character,
                "travel.teleport",
                target_kind="teleport_point",
                target_id=teleport_point.name,
                outcome="mod_error",
                detail=location_payload,
                request=request,
            )
            return 502, {"error": "teleport_failed"}

    await record_audit(
        player,
        character,
        "travel.teleport",
        target_kind="teleport_point",
        target_id=teleport_point.name,
        outcome="ok",
        detail=location_payload,
        request=request,
    )
    return 200, {
        "status": "teleported",
        "point_name": teleport_point.name,
        "x": float(loc.x),
        "y": float(loc.y),
        "z": float(loc.z),
        "cooldown_remaining_seconds": TELEPORT_COOLDOWN_SECONDS,
    }
