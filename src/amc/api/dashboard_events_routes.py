"""Dashboard events read, legality, live control, and SSE stream.

Endpoints: EP-79..EP-82, EP-102..EP-104.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

import aiohttp
import redis.asyncio as aioredis
from django.conf import settings
from django.core.cache import cache
from django.db.models import Count, Prefetch
from django.http import JsonResponse, StreamingHttpResponse
from django.utils import timezone
from ninja import Query, Router, Schema

from amc.api.bot_events import _get_redis_url
from amc.api.dashboard_deps import (
    ErrorResponse,
    is_player_admin,
    require_capability,
    require_member,
    resolve_character,
)
from amc.api.dashboard_write_support import record_audit
from amc.commands.events import resolve_grid_order, resolve_stagger_delay
from amc.enums import VehicleKey
from amc.events import auto_starting_grid, setup_event, staggered_start
from amc.mod_server import FAST_TIMEOUT, broadcast_server_message, create_event
from amc.models import (
    Championship,
    ChampionshipPoint,
    GameEvent,
    GameEventCharacter,
    RescueRequest,
    ScheduledEvent,
)
from amc.rescue_reminder import RESCUE_EXPIRY_MINUTES
from amc.utils import countdown
from amc_backend.dashboard_auth import DashboardJWTBearer

logger = logging.getLogger(__name__)

dashboard_events_router = Router(tags=["dashboard-events"])

_VALID_CONTROL_ACTIONS = frozenset({"setup", "countdown", "grid", "staggered"})
_COUNTDOWN_MIN_SECONDS = 3
_COUNTDOWN_MAX_SECONDS = 30
_COUNTDOWN_DEFAULT_SECONDS = 5
_STAGGER_MIN_SECONDS = 1.0
_STAGGER_MAX_SECONDS = 60.0
_STREAM_POLL_INTERVAL_S = 15.0
_DASHBOARD_EVENTS_CHANNEL = "dashboard_events"
_STREAM_SENSITIVE_KEYS = frozenset(
    {"player_id", "discord_id", "character_guid", "unique_id", "steam_id"}
)
_STREAM_PUBLIC_CHAT_TYPES = frozenset({"normal", "public", "system", "event", "rescue"})


def _sanitize_stream_event(payload: Any) -> dict[str, Any] | None:
    """Filter public dashboard SSE notifications, stripping PII & non-public chat."""
    if not isinstance(payload, dict):
        return None
    chat_type = str(payload.get("chat_type") or payload.get("channel") or "").strip().lower()
    if chat_type and chat_type not in _STREAM_PUBLIC_CHAT_TYPES:
        return None
    text_val = payload.get("message") or payload.get("text") or payload.get("content")
    if isinstance(text_val, str) and text_val.lstrip().startswith("/"):
        return None
    return {
        k: v
        for k, v in payload.items()
        if k not in _STREAM_SENSITIVE_KEYS and not str(k).endswith("_id_secret")
    }

_background_tasks: set[asyncio.Task] = set()


def _on_background_task_done(task: asyncio.Task) -> None:
    _background_tasks.discard(task)
    if task.cancelled():
        return
    try:
        exc = task.exception()
    except Exception:
        return
    if exc is not None:
        logger.error("Event control background task failed", exc_info=exc)


def _spawn_task(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_on_background_task_done)
    return task


@asynccontextmanager
async def _mod_client_session():
    mod_url = getattr(settings, "MOD_SERVER_API_URL", None)
    if not mod_url:
        yield None
        return
    async with aiohttp.ClientSession(base_url=mod_url, timeout=FAST_TIMEOUT) as session:
        yield session


@asynccontextmanager
async def _game_client_session():
    game_url = getattr(settings, "GAME_SERVER_API_URL", None)
    if not game_url:
        yield None
        return
    async with aiohttp.ClientSession(
        base_url=game_url, timeout=FAST_TIMEOUT
    ) as session:
        yield session

STANDINGS_CACHE_TTL_S = 2
_PAST_EVENTS_LIMIT = 30
_UPCOMING_EVENTS_LIMIT = 50
_LIVE_EVENTS_LIMIT = 50
_CHAMPIONSHIPS_LIMIT = 20

_STATE_LABELS: dict[int, str] = {
    0: "Not Ready",
    1: "Ready",
    2: "In Progress",
    3: "Finished",
}

_VEHICLE_LABELS: dict[str, str] = dict(VehicleKey.choices)


class EventListResponse(Schema):
    live: list[dict] = []
    upcoming: list[dict] = []
    past: list[dict] = []
    championships: list[dict] = []


class EventDetailResponse(Schema):
    id: int
    guid: str = ""
    name: str = ""
    state: int = 0
    state_label: str = "Unknown"
    start_time: datetime | None = None
    last_updated: datetime | None = None
    race_legality: str = "legal"
    can_control: bool = False
    is_owner: bool = False
    is_participating: bool = False
    owner: dict | None = None
    scheduled_event: dict | None = None
    race_setup: dict | None = None
    participants: list[dict] = []


class EventResultsResponse(Schema):
    event_id: int
    event_name: str = ""
    state: int = 0
    race_legality: str = "legal"
    fastest_lap: dict | None = None
    results: list[dict] = []


class EventLegalityRequest(Schema):
    legality: str | None = None
    character_guid: str | None = None
    announce: bool = False


class EventLegalityResponse(Schema):
    status: str
    event_id: int
    race_legality: str
    announced: bool = False


class EventStandingsResponse(Schema):
    event_id: int
    state: int = 0
    state_label: str = "Unknown"
    race_legality: str = "legal"
    fastest_lap: dict | None = None
    standings: list[dict] = []
    updated_at: datetime | None = None


class EventControlRequest(Schema):
    character_guid: str | None = None
    countdown_seconds: Any = None
    stagger_delay_seconds: Any = None
    delay: Any = None
    grid_event_id: Any = None
    scheduled_event_id: Any = None
    params: dict[str, Any] = {}


class EventControlResponse(Schema):
    status: str
    action: str
    event_id: int
    event_guid: str = ""
    detail: dict[str, Any] = {}


def _state_label(state: int) -> str:
    return _STATE_LABELS.get(state, "Unknown")


def _vehicle_label(vehicle_key: str | None) -> str | None:
    if not vehicle_key:
        return None
    return _VEHICLE_LABELS.get(vehicle_key, vehicle_key)


def _discord_url_for_scheduled_event(se: ScheduledEvent) -> str | None:
    guild_id = getattr(settings, "DASHBOARD_GUILD_ID", None) or getattr(
        settings, "DISCORD_GUILD_ID", None
    )
    if not guild_id:
        return None
    if se.discord_event_id:
        return f"https://discord.com/events/{guild_id}/{se.discord_event_id}"
    if se.discord_thread_id:
        return f"https://discord.com/channels/{guild_id}/{se.discord_thread_id}"
    return None


def _standing_sort_key(participant: GameEventCharacter) -> tuple:
    return (
        bool(participant.disqualified),
        bool(participant.wrong_engine),
        bool(participant.wrong_vehicle),
        not bool(participant.finished),
        -(participant.laps or 0),
        -(participant.section_index if participant.section_index is not None else -1),
        participant.net_time is None,
        float(participant.net_time)
        if participant.net_time is not None
        else float("inf"),
        participant.id,
    )


def _participant_preview(
    participant: GameEventCharacter, position: int
) -> dict[str, Any]:
    best_lap = (
        float(participant.best_lap_time)
        if participant.best_lap_time and participant.best_lap_time > 0
        else None
    )
    net_time = (
        float(participant.net_time) if participant.net_time is not None else None
    )
    return {
        "position": position,
        "character_name": participant.character.name,
        "character_guid": participant.character.guid,
        "laps": participant.laps,
        "section_index": participant.section_index,
        "finished": bool(participant.finished),
        "disqualified": bool(participant.disqualified),
        "net_time": net_time,
        "best_lap_time": best_lap,
    }


def _effective_race_setup(event: GameEvent):
    if event.race_setup is not None:
        return event.race_setup
    if event.scheduled_event is not None:
        return event.scheduled_event.race_setup
    return None


def _serialize_race_setup(event: GameEvent) -> dict[str, Any] | None:
    race_setup = _effective_race_setup(event)
    se = event.scheduled_event
    tt_class = event.tt_class or (se.tt_class if se is not None else None)
    if race_setup is None and tt_class is None and se is None:
        return None

    config = (race_setup.config or {}) if race_setup is not None else {}
    allowed_vehicle_types: list[str] = []
    if se is not None and se.allowed_vehicle_types:
        allowed_vehicle_types = list(se.allowed_vehicle_types)
    elif tt_class is not None and tt_class.allowed_vehicle_types:
        allowed_vehicle_types = list(tt_class.allowed_vehicle_types)

    level_rules: dict[str, Any] = {}
    for key in ("MinLevel", "MinRacerLevel", "MinDriverLevel", "MaxLevel"):
        if key in config and config[key] is not None:
            level_rules[key] = config[key]

    return {
        "track_name": race_setup.route_name if race_setup is not None else None,
        "num_laps": race_setup.num_laps if race_setup is not None else 0,
        "num_sections": race_setup.num_sections if race_setup is not None else 0,
        "hash": race_setup.hash if race_setup is not None else None,
        "vehicles": list(race_setup.vehicles) if race_setup is not None else [],
        "engines": list(race_setup.engines) if race_setup is not None else [],
        "max_hp": tt_class.max_hp if tt_class is not None else None,
        "tt_class_name": tt_class.name if tt_class is not None else None,
        "allowed_vehicle_types": allowed_vehicle_types,
        "level_rules": level_rules,
    }


def _build_standings_rows(
    event: GameEvent, participants: list[GameEventCharacter]
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    sorted_participants = sorted(participants, key=_standing_sort_key)

    leader_time: float | None = None
    if sorted_participants:
        first = sorted_participants[0]
        if (
            not first.disqualified
            and not first.wrong_engine
            and not first.wrong_vehicle
            and first.finished
            and first.net_time is not None
        ):
            leader_time = float(first.net_time)

    rows: list[dict[str, Any]] = []
    fastest_lap: dict[str, Any] | None = None

    for position, participant in enumerate(sorted_participants, start=1):
        net_time = (
            float(participant.net_time) if participant.net_time is not None else None
        )
        best_lap = (
            float(participant.best_lap_time)
            if participant.best_lap_time and participant.best_lap_time > 0
            else None
        )
        valid_finish = (
            not participant.disqualified
            and not participant.wrong_engine
            and not participant.wrong_vehicle
            and bool(participant.finished)
            and net_time is not None
        )
        gap_ms: int | None = None
        if valid_finish and leader_time is not None and net_time is not None:
            gap_ms = 0 if position == 1 else max(0, round((net_time - leader_time) * 1000))

        vehicle_key = participant.character.last_vehicle_key
        vehicle_name = _vehicle_label(vehicle_key)

        team_data: dict[str, Any] | None = None
        try:
            cp = participant.championship_point
        except ChampionshipPoint.DoesNotExist:
            cp = None
        if cp is not None and cp.team is not None:
            team_data = {
                "id": cp.team.id,
                "tag": cp.team.tag,
                "name": cp.team.name,
            }

        dnf = bool(not participant.finished and event.state == 3)

        rows.append(
            {
                "position": position,
                "participant_id": participant.id,
                "character_id": participant.character_id,
                "character_name": participant.character.name,
                "character_guid": participant.character.guid,
                "vehicle_key": vehicle_key,
                "vehicle_name": vehicle_name,
                "net_time": net_time,
                "total_time": net_time,
                "best_lap": best_lap,
                "best_lap_time": best_lap,
                "lap_times": [float(t) for t in (participant.lap_times or [])],
                "gap_ms": gap_ms,
                "laps": participant.laps,
                "section_index": participant.section_index,
                "finished": bool(participant.finished),
                "disqualified": bool(participant.disqualified),
                "dnf": dnf,
                "wrong_engine": bool(participant.wrong_engine),
                "wrong_vehicle": bool(participant.wrong_vehicle),
                "team": team_data,
            }
        )

        if (
            best_lap is not None
            and not participant.disqualified
            and (fastest_lap is None or best_lap < fastest_lap["best_lap"])
        ):
            fastest_lap = {
                "character_name": participant.character.name,
                "character_guid": participant.character.guid,
                "best_lap": best_lap,
                "vehicle_key": vehicle_key,
                "vehicle_name": vehicle_name,
            }

    return rows, fastest_lap


async def _load_event_participants(event: GameEvent) -> list[GameEventCharacter]:
    return [
        p
        async for p in GameEventCharacter.objects.filter(game_event=event)
        .select_related(
            "character",
            "championship_point",
            "championship_point__team",
        )
    ]


def _standings_cache_key(event_id: int) -> str:
    return f"dashboard:event:standings:{event_id}"


@dashboard_events_router.get(
    "/events",
    response={200: EventListResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="List live, upcoming, past events, and championships (EP-79)",
)
async def list_events(request, character_guid: str | None = Query(None)):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}

    player = user.player
    assert player is not None

    character = await resolve_character(player, character_guid)
    if character_guid is not None and character is None:
        return 403, {"error": "invalid_character"}

    now = timezone.now()

    live_qs = (
        GameEvent.objects.filter(state__lt=3)
        .select_related(
            "scheduled_event",
            "scheduled_event__race_setup",
            "race_setup",
            "tt_class",
            "owner",
        )
        .prefetch_related(
            Prefetch(
                "participants",
                queryset=GameEventCharacter.objects.select_related("character"),
            )
        )
        .order_by("-last_updated", "-id")[:_LIVE_EVENTS_LIMIT]
    )

    live: list[dict[str, Any]] = []
    async for event in live_qs:
        participants = sorted(event.participants.all(), key=_standing_sort_key)
        race_setup = _effective_race_setup(event)
        is_owner = bool(character is not None and event.owner_id == character.id)
        is_participating = bool(
            character is not None
            and any(p.character_id == character.id for p in participants)
        )
        live.append(
            {
                "id": event.id,
                "guid": event.guid,
                "name": event.name,
                "state": event.state,
                "state_label": _state_label(event.state),
                "start_time": event.start_time,
                "last_updated": event.last_updated,
                "race_legality": event.race_legality,
                "track_name": race_setup.route_name if race_setup is not None else None,
                "num_laps": race_setup.num_laps if race_setup is not None else 0,
                "race_setup_hash": race_setup.hash if race_setup is not None else None,
                "tt_class": (
                    {
                        "id": event.tt_class.id,
                        "name": event.tt_class.name,
                        "max_hp": event.tt_class.max_hp,
                    }
                    if event.tt_class is not None
                    else None
                ),
                "scheduled_event_id": event.scheduled_event_id,
                "scheduled_event_name": (
                    event.scheduled_event.name
                    if event.scheduled_event is not None
                    else None
                ),
                "owner_name": event.owner.name if event.owner is not None else None,
                "owner_guid": event.owner.guid if event.owner is not None else None,
                "participant_count": len(participants),
                "is_owner": is_owner,
                "is_participating": is_participating,
                "top_standings": [
                    _participant_preview(p, pos)
                    for pos, p in enumerate(participants[:3], start=1)
                ],
            }
        )

    upcoming_qs = (
        ScheduledEvent.objects.filter(start_time__gt=now)
        .select_related("race_setup", "championship", "tt_class")
        .order_by("start_time", "id")[:_UPCOMING_EVENTS_LIMIT]
    )
    upcoming: list[dict[str, Any]] = []
    async for se in upcoming_qs:
        upcoming.append(
            {
                "id": se.id,
                "name": se.name,
                "start_time": se.start_time,
                "end_time": se.end_time,
                "description": se.description,
                "time_trial": bool(se.time_trial),
                "track_name": (
                    se.race_setup.route_name if se.race_setup is not None else None
                ),
                "num_laps": se.race_setup.num_laps if se.race_setup is not None else 0,
                "race_setup_hash": (
                    se.race_setup.hash if se.race_setup is not None else None
                ),
                "championship": (
                    {"id": se.championship.id, "name": se.championship.name}
                    if se.championship is not None
                    else None
                ),
                "tt_class": (
                    {
                        "id": se.tt_class.id,
                        "name": se.tt_class.name,
                        "max_hp": se.tt_class.max_hp,
                    }
                    if se.tt_class is not None
                    else None
                ),
                "discord_event_id": se.discord_event_id,
                "discord_thread_id": se.discord_thread_id,
                "discord_url": _discord_url_for_scheduled_event(se),
            }
        )

    past_qs = (
        GameEvent.objects.filter(state=3)
        .select_related(
            "scheduled_event",
            "scheduled_event__race_setup",
            "race_setup",
        )
        .prefetch_related(
            Prefetch(
                "participants",
                queryset=GameEventCharacter.objects.select_related("character"),
            )
        )
        .order_by("-start_time", "-id")[:_PAST_EVENTS_LIMIT]
    )
    past: list[dict[str, Any]] = []
    async for event in past_qs:
        participants = sorted(event.participants.all(), key=_standing_sort_key)
        race_setup = _effective_race_setup(event)
        winner = (
            participants[0]
            if participants
            and participants[0].finished
            and not participants[0].disqualified
            else None
        )
        best_time = (
            float(winner.net_time)
            if winner is not None and winner.net_time is not None
            else None
        )
        best_lap_candidates = [
            float(p.best_lap_time)
            for p in participants
            if p.best_lap_time and p.best_lap_time > 0 and not p.disqualified
        ]
        past.append(
            {
                "id": event.id,
                "guid": event.guid,
                "name": event.name,
                "start_time": event.start_time,
                "last_updated": event.last_updated,
                "race_legality": event.race_legality,
                "track_name": race_setup.route_name if race_setup is not None else None,
                "num_laps": race_setup.num_laps if race_setup is not None else 0,
                "scheduled_event_id": event.scheduled_event_id,
                "scheduled_event_name": (
                    event.scheduled_event.name
                    if event.scheduled_event is not None
                    else None
                ),
                "participant_count": len(participants),
                "winner_name": winner.character.name if winner is not None else None,
                "best_time": best_time,
                "best_lap_time": (
                    min(best_lap_candidates) if best_lap_candidates else None
                ),
                "podium": [
                    _participant_preview(p, pos)
                    for pos, p in enumerate(participants[:3], start=1)
                ],
            }
        )

    championships: list[dict[str, Any]] = [
        {
            "id": champ.id,
            "name": champ.name,
            "description": champ.description,
            "discord_thread_id": champ.discord_thread_id,
            "event_count": champ.event_count,
        }
        async for champ in Championship.objects.annotate(
            event_count=Count("scheduled_events", distinct=True)
        ).order_by("-id")[:_CHAMPIONSHIPS_LIMIT]
    ]

    return 200, {
        "live": live,
        "upcoming": upcoming,
        "past": past,
        "championships": championships,
    }


@dashboard_events_router.get(
    "/events/{event_id}",
    response={200: EventDetailResponse, 403: ErrorResponse, 404: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Event detail, rules, participants, and control eligibility (EP-80)",
)
async def get_event(
    request, event_id: int, character_guid: str | None = Query(None)
):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}

    player = user.player
    assert player is not None

    character = await resolve_character(player, character_guid)
    if character_guid is not None and character is None:
        return 403, {"error": "invalid_character"}

    event = await (
        GameEvent.objects.select_related(
            "scheduled_event",
            "scheduled_event__championship",
            "scheduled_event__race_setup",
            "scheduled_event__tt_class",
            "race_setup",
            "tt_class",
            "owner",
        )
        .filter(pk=event_id)
        .afirst()
    )
    if event is None:
        return 404, {"error": "not_found"}

    participants = await _load_event_participants(event)
    rows, _ = _build_standings_rows(event, participants)

    is_admin = is_player_admin(player)
    is_owner = bool(character is not None and event.owner_id == character.id)
    can_control = bool(is_admin or is_owner)
    is_participating = bool(
        event.state < 3
        and character is not None
        and any(p.character_id == character.id for p in participants)
    )

    se = event.scheduled_event
    scheduled_event_data = (
        {
            "id": se.id,
            "name": se.name,
            "start_time": se.start_time,
            "end_time": se.end_time,
            "description": se.description,
            "time_trial": bool(se.time_trial),
            "championship": (
                {"id": se.championship.id, "name": se.championship.name}
                if se.championship is not None
                else None
            ),
            "discord_url": _discord_url_for_scheduled_event(se),
        }
        if se is not None
        else None
    )

    owner_data = (
        {
            "id": event.owner.id,
            "name": event.owner.name,
            "guid": event.owner.guid,
        }
        if event.owner is not None
        else None
    )

    return 200, {
        "id": event.id,
        "guid": event.guid,
        "name": event.name,
        "state": event.state,
        "state_label": _state_label(event.state),
        "start_time": event.start_time,
        "last_updated": event.last_updated,
        "race_legality": event.race_legality,
        "can_control": can_control,
        "is_owner": is_owner,
        "is_participating": is_participating,
        "owner": owner_data,
        "scheduled_event": scheduled_event_data,
        "race_setup": _serialize_race_setup(event),
        "participants": rows,
    }


@dashboard_events_router.get(
    "/events/{event_id}/results",
    response={200: EventResultsResponse, 403: ErrorResponse, 404: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Event results with gaps, fastest lap, and DNF/DQ flags (EP-81)",
)
async def get_event_results(request, event_id: int):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}

    event = await GameEvent.objects.filter(pk=event_id).afirst()
    if event is None:
        return 404, {"error": "not_found"}

    participants = await _load_event_participants(event)
    rows, fastest_lap = _build_standings_rows(event, participants)

    return 200, {
        "event_id": event.id,
        "event_name": event.name,
        "state": event.state,
        "race_legality": event.race_legality,
        "fastest_lap": fastest_lap,
        "results": rows,
    }


@dashboard_events_router.post(
    "/events/{event_id}/legality",
    response={
        200: EventLegalityResponse,
        403: ErrorResponse,
        404: ErrorResponse,
        422: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Toggle or set event legal/illegal status (EP-82)",
)
async def toggle_event_legality(
    request,
    event_id: int,
    payload: EventLegalityRequest | None = None,
    character_guid: str | None = Query(None),
):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}

    player = user.player
    assert player is not None

    requested_guid = (
        payload.character_guid
        if payload is not None and payload.character_guid is not None
        else character_guid
    )
    character = await resolve_character(player, requested_guid)
    if requested_guid is not None and character is None:
        return 403, {"error": "invalid_character"}

    event = await GameEvent.objects.filter(pk=event_id).afirst()
    if event is None:
        return 404, {"error": "not_found"}

    is_admin = is_player_admin(player)
    is_owner = bool(character is not None and event.owner_id == character.id)
    if not (is_admin or is_owner):
        await record_audit(
            player,
            character,
            "event.legality",
            target_kind="game_event",
            target_id=str(event.id),
            outcome="forbidden",
            request=request,
        )
        return 403, {"error": "forbidden"}

    previous_legality = event.race_legality
    if payload is not None and payload.legality is not None:
        target_legality = payload.legality.strip().lower()
        if target_legality not in ("legal", "illegal"):
            return 422, {"error": "invalid_legality"}
    else:
        target_legality = "illegal" if previous_legality != "illegal" else "legal"

    event.race_legality = target_legality
    await event.asave(update_fields=["race_legality"])

    try:
        await cache.adelete(_standings_cache_key(event.id))
    except Exception:
        logger.warning(
            "Failed to invalidate standings cache for event %s",
            event.id,
            exc_info=True,
        )

    announced = False
    if payload is not None and payload.announce:
        game_url = getattr(settings, "GAME_SERVER_API_URL", None)
        if game_url:
            try:
                label = "ILLEGAL" if target_legality == "illegal" else "LEGAL"
                async with aiohttp.ClientSession(
                    base_url=game_url,
                    timeout=aiohttp.ClientTimeout(total=5),
                ) as session:
                    await broadcast_server_message(
                        session,
                        f"Race legality updated: {event.name} is now {label}.",
                    )
                announced = True
            except Exception:
                logger.warning(
                    "Failed to announce legality update for event %s",
                    event.id,
                    exc_info=True,
                )

    await record_audit(
        player,
        character,
        "event.legality",
        target_kind="game_event",
        target_id=str(event.id),
        outcome="ok",
        detail={
            "event_id": event.id,
            "event_guid": event.guid,
            "event_name": event.name,
            "previous_legality": previous_legality,
            "race_legality": target_legality,
            "announced": announced,
        },
        request=request,
    )

    return 200, {
        "status": "ok",
        "event_id": event.id,
        "race_legality": target_legality,
        "announced": announced,
    }


@dashboard_events_router.get(
    "/events/{event_id}/standings",
    response={200: EventStandingsResponse, 403: ErrorResponse, 404: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Live event standings with 2 s cache (EP-102)",
)
async def get_event_standings(request, event_id: int):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}

    cache_key = _standings_cache_key(event_id)
    try:
        cached = await cache.aget(cache_key)
    except Exception:
        logger.warning(
            "Failed to read standings cache for event %s", event_id, exc_info=True
        )
        cached = None
    if cached is not None:
        return 200, cached

    event = await GameEvent.objects.filter(pk=event_id).afirst()
    if event is None:
        return 404, {"error": "not_found"}

    participants = await _load_event_participants(event)
    rows, fastest_lap = _build_standings_rows(event, participants)

    payload = {
        "event_id": event.id,
        "state": event.state,
        "state_label": _state_label(event.state),
        "race_legality": event.race_legality,
        "fastest_lap": fastest_lap,
        "standings": rows,
        "updated_at": timezone.now(),
    }

    try:
        await cache.aset(cache_key, payload, timeout=STANDINGS_CACHE_TTL_S)
    except Exception:
        logger.warning(
            "Failed to write standings cache for event %s", event_id, exc_info=True
        )

    return 200, payload


def _parse_countdown_seconds(payload: EventControlRequest | None) -> int:
    params = (payload.params or {}) if payload is not None else {}
    raw = None
    if payload is not None and payload.countdown_seconds is not None:
        raw = payload.countdown_seconds
    elif "countdown_seconds" in params and params["countdown_seconds"] is not None:
        raw = params["countdown_seconds"]
    elif "seconds" in params and params["seconds"] is not None:
        raw = params["seconds"]
    if raw is None:
        return _COUNTDOWN_DEFAULT_SECONDS
    if isinstance(raw, bool):
        raise ValueError("invalid_countdown_seconds")
    if isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            raise ValueError("invalid_countdown_seconds")
        val = int(raw)
    else:
        try:
            val = int(raw)
        except (TypeError, ValueError):
            raise ValueError("invalid_countdown_seconds") from None
    if not (_COUNTDOWN_MIN_SECONDS <= val <= _COUNTDOWN_MAX_SECONDS):
        raise ValueError("invalid_countdown_seconds")
    return val


def _parse_stagger_delay(payload: EventControlRequest | None) -> float | None:
    params = (payload.params or {}) if payload is not None else {}
    raw = None
    if payload is not None and payload.stagger_delay_seconds is not None:
        raw = payload.stagger_delay_seconds
    elif payload is not None and payload.delay is not None:
        raw = payload.delay
    elif (
        "stagger_delay_seconds" in params
        and params["stagger_delay_seconds"] is not None
    ):
        raw = params["stagger_delay_seconds"]
    elif "delay" in params and params["delay"] is not None:
        raw = params["delay"]
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError("invalid_stagger_delay")
    try:
        val = float(raw)
    except (TypeError, ValueError):
        raise ValueError("invalid_stagger_delay") from None
    if not math.isfinite(val) or not (
        _STAGGER_MIN_SECONDS <= val <= _STAGGER_MAX_SECONDS
    ):
        raise ValueError("invalid_stagger_delay")
    return val


def _extract_grid_event_id(payload: EventControlRequest | None) -> str | None:
    params = (payload.params or {}) if payload is not None else {}
    raw = None
    if payload is not None and payload.grid_event_id is not None:
        raw = payload.grid_event_id
    elif "grid_event_id" in params and params["grid_event_id"] is not None:
        raw = params["grid_event_id"]
    elif "event_id" in params and params["event_id"] is not None:
        raw = params["event_id"]
    if raw is None:
        return None
    stripped = str(raw).strip()
    return stripped or None


def _extract_scheduled_event_id(payload: EventControlRequest | None) -> int | None:
    params = (payload.params or {}) if payload is not None else {}
    raw = None
    if payload is not None and payload.scheduled_event_id is not None:
        raw = payload.scheduled_event_id
    elif "scheduled_event_id" in params and params["scheduled_event_id"] is not None:
        raw = params["scheduled_event_id"]
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError("invalid_scheduled_event_id")
    try:
        val = int(raw)
    except (TypeError, ValueError):
        raise ValueError("invalid_scheduled_event_id") from None
    if val <= 0:
        raise ValueError("invalid_scheduled_event_id")
    return val


async def _invalidate_standings_cache(event_id: int) -> None:
    try:
        await cache.adelete(_standings_cache_key(event_id))
    except Exception:
        logger.warning(
            "Failed to invalidate standings cache for event %s",
            event_id,
            exc_info=True,
        )


async def _run_countdown_task(player_id: str, seconds: int) -> None:
    async with _mod_client_session() as mod_session:
        if mod_session is None:
            return
        await countdown(mod_session, player_id, start=seconds, delay=1.0)


async def _run_staggered_start_task(
    game_event: GameEvent, player_id: str, delay: float
) -> None:
    async with (
        _game_client_session() as game_session,
        _mod_client_session() as mod_session,
    ):
        if game_session is None or mod_session is None:
            return
        await staggered_start(
            game_session,
            mod_session,
            game_event,
            player_id=player_id,
            delay=delay,
        )


@dashboard_events_router.post(
    "/events/{event_id}/control/{action}",
    response={
        200: EventControlResponse,
        403: ErrorResponse,
        404: ErrorResponse,
        422: ErrorResponse,
        502: ErrorResponse,
        503: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Live event control action: setup|countdown|grid|staggered (EP-103)",
)
async def control_event(
    request,
    event_id: int,
    action: str,
    payload: EventControlRequest | None = None,
    character_guid: str | None = Query(None),
):
    user, err = await require_capability(getattr(request, "auth", None), "event_staff")
    if err or user is None:
        return err or (403, {"error": "forbidden"})

    player = user.player
    assert player is not None

    normalized_action = action.strip().lower()
    if normalized_action not in _VALID_CONTROL_ACTIONS:
        return 422, {"error": "invalid_action"}

    requested_guid = (
        payload.character_guid
        if payload is not None and payload.character_guid is not None
        else character_guid
    )
    character = await resolve_character(player, requested_guid)
    if requested_guid is not None and character is None:
        return 403, {"error": "invalid_character"}

    event = await (
        GameEvent.objects.select_related(
            "race_setup",
            "scheduled_event",
            "scheduled_event__race_setup",
            "scheduled_event__tt_class",
            "tt_class",
            "owner",
        )
        .filter(pk=event_id)
        .afirst()
    )
    if event is None:
        return 404, {"error": "not_found"}

    is_admin = is_player_admin(player)
    is_owner = bool(character is not None and event.owner_id == character.id)
    if not (is_admin or is_owner):
        await record_audit(
            player,
            character,
            f"event.control.{normalized_action}",
            target_kind="game_event",
            target_id=str(event.id),
            outcome="forbidden",
            request=request,
        )
        return 403, {"error": "forbidden"}

    countdown_seconds = _COUNTDOWN_DEFAULT_SECONDS
    stagger_delay: float | None = None
    grid_order: list[int] | None = None
    previous_event: GameEvent | None = None
    scheduled_event: ScheduledEvent | None = event.scheduled_event

    if normalized_action == "countdown":
        try:
            countdown_seconds = _parse_countdown_seconds(payload)
        except ValueError as exc:
            return 422, {"error": str(exc)}
    elif normalized_action == "staggered":
        try:
            stagger_delay = _parse_stagger_delay(payload)
        except ValueError as exc:
            return 422, {"error": str(exc)}
    elif normalized_action == "grid":
        race_setup = _effective_race_setup(event)
        if race_setup is None:
            return 422, {"error": "missing_race_setup"}
        grid_event_id = _extract_grid_event_id(payload)
        if grid_event_id is not None:
            try:
                grid_order, previous_event, _ = await resolve_grid_order(
                    grid_event_id, character=character
                )
            except ValueError:
                return 422, {"error": "invalid_grid_order"}
    elif normalized_action == "setup":
        try:
            se_id = _extract_scheduled_event_id(payload)
        except ValueError as exc:
            return 422, {"error": str(exc)}
        if se_id is not None:
            scheduled_event = await (
                ScheduledEvent.objects.select_related("race_setup", "tt_class")
                .filter(pk=se_id)
                .afirst()
            )
            if scheduled_event is None:
                return 404, {"error": "scheduled_event_not_found"}
        has_se_setup = bool(
            scheduled_event is not None and scheduled_event.race_setup_id is not None
        )
        if not has_se_setup and event.race_setup is None:
            return 422, {"error": "missing_race_setup"}

    mod_url = getattr(settings, "MOD_SERVER_API_URL", None)
    if not mod_url:
        return 503, {"error": "mod_unavailable"}

    if normalized_action == "staggered":
        game_url = getattr(settings, "GAME_SERVER_API_URL", None)
        if not game_url:
            return 503, {"error": "game_server_unavailable"}

    target_player_id = str(
        event.owner.player_id if event.owner is not None else player.unique_id
    )
    detail: dict[str, Any] = {}
    status_label = "ok"

    if normalized_action == "setup":
        async with _mod_client_session() as mod_session:
            if mod_session is None:
                return 503, {"error": "mod_unavailable"}
            try:
                if (
                    scheduled_event is not None
                    and scheduled_event.race_setup_id is not None
                ):
                    await setup_event(
                        timezone.now(), target_player_id, scheduled_event, mod_session
                    )
                    detail = {
                        "mode": "scheduled_event",
                        "scheduled_event_id": scheduled_event.id,
                    }
                else:
                    assert event.race_setup is not None
                    created_guid = await create_event(
                        mod_session,
                        event.name,
                        event.race_setup.config,
                        event_guid=event.guid or None,
                    )
                    detail = {"mode": "race_setup", "created_guid": created_guid}
            except ValueError as exc:
                return 422, {"error": str(exc) or "setup_rejected"}
            except Exception:
                logger.exception("Event control setup failed for event %s", event.id)
                return 502, {"error": "mod_request_failed"}
    elif normalized_action == "grid":
        if event.race_setup is None:
            event.race_setup = _effective_race_setup(event)
        async with _mod_client_session() as mod_session:
            if mod_session is None:
                return 503, {"error": "mod_unavailable"}
            try:
                placed = await auto_starting_grid(
                    mod_session, event, grid_order=grid_order
                )
            except ValueError as exc:
                return 422, {"error": str(exc) or "grid_rejected"}
            except Exception:
                logger.exception(
                    "Event control auto_grid failed for event %s", event.id
                )
                return 502, {"error": "mod_request_failed"}
        detail = {
            "placed": placed,
            "grid_event_id": previous_event.id if previous_event is not None else None,
        }
    elif normalized_action == "countdown":
        _spawn_task(_run_countdown_task(target_player_id, countdown_seconds))
        status_label = "started"
        detail = {"countdown_seconds": countdown_seconds}
    elif normalized_action == "staggered":
        resolved_delay = (
            stagger_delay
            if stagger_delay is not None
            else await resolve_stagger_delay(event, None)
        )
        _spawn_task(_run_staggered_start_task(event, target_player_id, resolved_delay))
        status_label = "started"
        detail = {"stagger_delay_seconds": resolved_delay}

    await _invalidate_standings_cache(event.id)
    await record_audit(
        player,
        character,
        f"event.control.{normalized_action}",
        target_kind="game_event",
        target_id=str(event.id),
        outcome="ok",
        detail={
            "event_id": event.id,
            "event_guid": event.guid,
            "event_name": event.name,
            "action": normalized_action,
            **detail,
        },
        request=request,
    )

    return 200, {
        "status": status_label,
        "action": normalized_action,
        "event_id": event.id,
        "event_guid": event.guid,
        "detail": detail,
    }


def _format_sse_frame(event_name: str, data: dict[str, Any], event_id: int) -> str:
    return f"id: {event_id}\nevent: {event_name}\ndata: {json.dumps(data)}\n\n"


async def _build_stream_snapshot(character) -> dict[str, Any]:
    now = timezone.now()
    window_start = now - timedelta(minutes=RESCUE_EXPIRY_MINUTES)
    active_rescue_count = await RescueRequest.objects.filter(
        timestamp__gte=window_start
    ).acount()
    active_event_count = await GameEvent.objects.filter(state__lt=3).acount()
    return {
        "active_rescue_count": active_rescue_count,
        "active_event_count": active_event_count,
        "character_name": character.name if character is not None else None,
        "character_guid": character.guid if character is not None else None,
        "timestamp": now.isoformat(),
    }


def _resolve_stream_redis_url() -> str:
    return getattr(settings, "REDIS_URL", None) or _get_redis_url()


@dashboard_events_router.get(
    "/stream",
    auth=DashboardJWTBearer(),
    summary="General dashboard SSE event stream (EP-104)",
)
async def dashboard_stream(
    request,
    character_guid: str | None = Query(None),
    once: bool = Query(False),
):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return JsonResponse({"error": error or "not_member"}, status=403)

    player = user.player
    assert player is not None

    character = await resolve_character(player, character_guid)
    if character_guid is not None and character is None:
        return JsonResponse({"error": "invalid_character"}, status=403)

    last_event_id = (request.headers.get("Last-Event-ID") or "").strip()
    seq = (
        int(last_event_id)
        if last_event_id.isascii() and last_event_id.isdigit()
        else 0
    )

    if once:
        snapshot = await _build_stream_snapshot(character)
        seq += 1
        response = StreamingHttpResponse(
            iter([_format_sse_frame("snapshot", snapshot, seq)]),
            content_type="text/event-stream",
        )
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        return response

    async def event_stream():
        nonlocal seq
        snapshot = await _build_stream_snapshot(character)
        seq += 1
        yield _format_sse_frame("snapshot", snapshot, seq)

        last_counts = (
            snapshot["active_rescue_count"],
            snapshot["active_event_count"],
        )
        redis_client: aioredis.Redis | None = None
        pubsub = None
        try:
            try:
                redis_client = aioredis.from_url(_resolve_stream_redis_url())
                pubsub = redis_client.pubsub()
                await pubsub.subscribe(_DASHBOARD_EVENTS_CHANNEL)
            except Exception:
                logger.warning(
                    "Redis unavailable for dashboard stream; falling back to polling",
                    exc_info=True,
                )
                if pubsub is not None:
                    try:
                        await pubsub.aclose()
                    except Exception:
                        pass
                    pubsub = None
                if redis_client is not None:
                    try:
                        await redis_client.aclose()
                    except Exception:
                        pass
                    redis_client = None

            while True:
                notification: dict[str, Any] | None = None
                if pubsub is not None:
                    try:
                        message = await asyncio.wait_for(
                            pubsub.get_message(
                                ignore_subscribe_messages=True,
                                timeout=_STREAM_POLL_INTERVAL_S,
                            ),
                            timeout=_STREAM_POLL_INTERVAL_S + 2.0,
                        )
                    except asyncio.TimeoutError:
                        message = None
                    except Exception:
                        logger.warning(
                            "Dashboard stream Redis read error; degrading to polling",
                            exc_info=True,
                        )
                        try:
                            await pubsub.aclose()
                        except Exception:
                            pass
                        pubsub = None
                        if redis_client is not None:
                            try:
                                await redis_client.aclose()
                            except Exception:
                                pass
                            redis_client = None
                        message = None

                    if message and message.get("type") == "message":
                        raw_data = message.get("data")
                        if isinstance(raw_data, bytes):
                            raw_data = raw_data.decode(errors="replace")
                        try:
                            parsed = json.loads(raw_data)
                            notification = _sanitize_stream_event(parsed)
                        except (TypeError, ValueError):
                            notification = None
                else:
                    await asyncio.sleep(_STREAM_POLL_INTERVAL_S)

                latest = await _build_stream_snapshot(character)
                counts = (
                    latest["active_rescue_count"],
                    latest["active_event_count"],
                )
                seq += 1
                if notification is not None or counts != last_counts:
                    last_counts = counts
                    update_payload = {
                        **latest,
                        "event": notification,
                    }
                    yield _format_sse_frame("update", update_payload, seq)
                else:
                    yield _format_sse_frame("keepalive", latest, seq)
        finally:
            if pubsub is not None:
                try:
                    await pubsub.unsubscribe(_DASHBOARD_EVENTS_CHANNEL)
                except Exception:
                    pass
                try:
                    await pubsub.aclose()
                except Exception:
                    pass
            if redis_client is not None:
                try:
                    await redis_client.aclose()
                except Exception:
                    pass

    response = StreamingHttpResponse(event_stream(), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response
