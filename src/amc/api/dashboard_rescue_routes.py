"""Dashboard rescue, police duty, RP mode, and roadside assistance endpoints.

Endpoints: EP-62, EP-63, EP-69..EP-71, EP-74, EP-114..EP-116.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import logging
import math

import aiohttp
from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.gis.geos import Point
from django.core.cache import cache
from django.db.models import Exists, OuterRef, Sum
from django.utils import timezone
from ninja import Query, Router, Schema

from amc.api.dashboard_deps import (
    compute_capabilities,
    require_member,
    resolve_character,
)
from amc.api.dashboard_write_support import (
    MAX_CHARACTER_GUID_LENGTH,
    claim_idempotency,
    complete_idempotency,
    hash_payload,
    is_character_online,
    record_audit,
    release_idempotency,
)
from amc.api.player_positions_common import get_players_mod
from amc.commands import events as events_cmd
from amc.commands.refuel import (
    CALL_OUT,
    EV_CLASS_ASSETS,  # noqa: F401 — canonical EV class set from amc.commands.refuel
    FUEL_EPSILON,
    charge_refuel_fee,
    fee_for,
    fill_in_steps_for,
    get_player_fuel,
    pump_seconds,
    pump_steps,
    rate_for,
    refund_refuel_fee,
    vehicle_fuel_for,
)
from amc.config import RP_MIN_DURATION_HOURS
from amc.criminals import compute_stars
from amc.game_server import announce, get_player_info
from amc.mod_server import (
    FAST_TIMEOUT,
    despawn_player_vehicle,
    get_player as get_player_mod,
    get_player_customization,
    get_player_last_vehicle,
    repair_player,
    send_system_message,
)
from amc.models import (
    Confiscation,
    GameEvent,
    GameEventCharacter,
    PolicePatrolLog,
    PolicePenaltyLog,
    PoliceSession,
    RPSession,
    RescueRequest,
    Wanted,
)
from amc.player_tags import refresh_player_name
from amc.police import (
    POLICE_LEVEL_STEP,
    activate_police,
    calculate_police_level,
    deactivate_police,
    get_active_police_count,
    is_police,
)
from amc.rescue_reminder import RESCUE_EXPIRY_MINUTES
from amc.vehicles import format_vehicle_name
from amc_backend.dashboard_auth import DashboardJWTBearer
from amc_finance.loans import get_player_bank_balance

logger = logging.getLogger(__name__)

dashboard_rescue_router = Router(tags=["dashboard-rescue"])

RESCUE_COOLDOWN_SECONDS = RESCUE_EXPIRY_MINUTES * 60
MAX_RESCUE_MESSAGE_LENGTH = 500

# Strong references to spawned background tasks so Python's GC cannot cancel them mid-flight.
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
        logger.error("Dashboard background task failed", exc_info=exc)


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


async def _resolve_member_character(player, raw_guid: str | None):
    """Resolve an optional character GUID for read endpoints with strict ownership."""
    if raw_guid is not None:
        stripped = raw_guid.strip()
        if not stripped or len(stripped) > MAX_CHARACTER_GUID_LENGTH:
            return None, (403, {"error": "invalid_character"})
        character = await resolve_character(player, stripped)
        if character is None:
            return None, (403, {"error": "invalid_character"})
        return character, None
    return await resolve_character(player, None), None


async def _require_online_character(player, raw_guid: str | None):
    """Resolve character with strict ownership, then enforce live online status."""
    character, err = await _resolve_member_character(player, raw_guid)
    if err is not None:
        return None, err
    if character is None:
        return None, (403, {"error": "invalid_character"})
    if not await is_character_online(character):
        return None, (409, {"error": "offline"})
    return character, None


class RescueErrorResponse(Schema):
    error: str
    cooldown_remaining_seconds: int | None = None
    remaining_minutes: int | None = None
    unlock_at: datetime | None = None
    criminal_score: int | None = None


class PoliceDutyRequest(Schema):
    character_guid: str | None = None
    on_duty: bool | None = None
    confirm_criminal_reset: bool = False


class PoliceDutyResponse(Schema):
    status: str
    on_duty: bool


class RescueBoardResponse(Schema):
    open_rescues: list[dict] = []
    cooldown_remaining_seconds: int = 0


class RescueCreateRequest(Schema):
    character_guid: str | None = None
    message: str = ""


class RescueCreateResponse(Schema):
    status: str
    rescue_id: int
    cooldown_remaining_seconds: int


class RescueRespondRequest(Schema):
    character_guid: str | None = None


class RescueRespondResponse(Schema):
    status: str
    rescue_id: int


class PoliceBoardResponse(Schema):
    character_guid: str | None = None
    character_name: str | None = None
    wanted: list[dict] = []
    stats: dict = {}
    shifts: list[dict] = []


class RpModeRequest(Schema):
    character_guid: str | None = None
    enabled: bool | None = None


class RpModeResponse(Schema):
    status: str
    rp_mode: bool
    unlock_at: datetime | None = None


class RefuelStatusOut(Schema):
    in_vehicle: bool = False
    fuel_now: float | None = None
    capacity: float | None = None
    litres_needed: float = 0.0
    fuel_label: str | None = None
    billed_rate: float | None = None
    call_out: int = CALL_OUT
    estimated_fee: int = 0
    bank_balance: int = 0
    can_afford: bool = False
    rp_blocked: bool = False
    already_full: bool = False


class RepairStatusOut(Schema):
    in_active_event: bool = False
    active_event_id: int | None = None
    active_event_name: str | None = None
    countdown_active: bool = False


class AssistanceStatusResponse(Schema):
    character_guid: str | None = None
    character_name: str | None = None
    online: bool = False
    rp_mode: bool = False
    rp_disable_unlock_at: datetime | None = None
    rp_cooldown_remaining_minutes: int = 0
    open_rescues_count: int = 0
    rescue_cooldown_remaining_seconds: int = 0
    cooldown_remaining_seconds: int = 0
    refuel: RefuelStatusOut
    repair: RepairStatusOut


class AssistanceActionRequest(Schema):
    character_guid: str | None = None


class RefuelDispatchResponse(Schema):
    status: str
    litres: float
    estimated_seconds: int
    fee: int
    fuel_label: str


class RepairDispatchResponse(Schema):
    status: str
    countdown_seconds: int


async def _active_game_event_for_character(character):
    return await (
        GameEvent.objects.filter(
            Exists(
                GameEventCharacter.objects.filter(
                    game_event=OuterRef("pk"), character=character
                )
            ),
            state__lt=3,
        )
        .order_by("-start_time")
        .afirst()
    )


async def _run_refuel_fill_task(
    *,
    character,
    player,
    litres_needed: float,
    fuel_now: float,
    capacity: float,
    fuel_type: str | None,
    bill,
    steps: int,
    lock_key: str,
) -> None:
    """Perform stepped refuel in background and refund automatically on failure."""
    settled = False
    try:
        async with _mod_client_session() as mod_session:
            delivered, fill_capacity, failure = await fill_in_steps_for(
                mod_session, character.guid, litres_needed, fuel_now, steps
            )
            if delivered <= FUEL_EPSILON:
                await refund_refuel_fee(
                    mod_session, character, player, bill.fee, bill.fee
                )
                settled = True
                msg = (
                    "No vehicle found to refuel — your fee has been refunded."
                    if failure == "no_vehicle"
                    else "Refuel failed — your fee has been refunded."
                )
            else:
                final_bill = bill
                if delivered < litres_needed - FUEL_EPSILON:
                    cap = fill_capacity or capacity
                    due = fee_for(delivered, cap, fuel_type)
                    if due.fee < bill.fee:
                        refund_amt = bill.fee - due.fee
                        await refund_refuel_fee(
                            mod_session, character, player, refund_amt, refund_amt
                        )
                        final_bill = due
                settled = True
                msg = (
                    f"Refuelled {delivered:.1f} L at {final_bill.rate}/L "
                    f"({final_bill.label}) + {final_bill.call_out:,} call-out. "
                    f"Fee: {final_bill.fee:,}"
                )
            if mod_session is not None:
                try:
                    await send_system_message(
                        mod_session, msg, character_guid=character.guid
                    )
                except Exception:
                    logger.debug(
                        "Failed to send refuel notice to %s", character.guid, exc_info=True
                    )
    except Exception:
        logger.exception("Background refuel task crashed for %s", character.guid)
        if not settled:
            try:
                async with _mod_client_session() as refund_session:
                    await refund_refuel_fee(
                        refund_session, character, player, bill.fee, bill.fee
                    )
            except Exception:
                logger.exception(
                    "Fallback refuel refund failed for %s", character.guid
                )
    finally:
        try:
            await cache.adelete(lock_key)
        except Exception:
            logger.debug("Failed releasing refuel lock %s", lock_key, exc_info=True)


async def _run_repair_countdown_task(
    *,
    player_id: str,
    character_guid: str,
    event_guid: str,
    lock_key: str,
) -> None:
    """Hold the player still for 5 s, then repair; cancel on any movement."""
    try:
        async with _mod_client_session() as mod_session:
            if mod_session is None:
                return
            player_data = await get_player_mod(mod_session, player_id, force_refresh=True)
            start = events_cmd._player_location(player_data)
            if start is None:
                await events_cmd._say_repair(
                    mod_session, player_id, "Repair cancelled — position unknown."
                )
                return

            for remaining in range(events_cmd.REPAIR_COUNTDOWN_SECONDS, 0, -1):
                await events_cmd._say_repair(
                    mod_session, player_id, f"Repair in {remaining}..."
                )
                await asyncio.sleep(events_cmd.REPAIR_COUNTDOWN_TICK_SECONDS)

                player_data = await get_player_mod(
                    mod_session, player_id, force_refresh=True
                )
                if player_data is None:
                    return
                if (
                    "JoinedEventGuids" in player_data
                    and event_guid not in events_cmd._joined_event_guids(player_data)
                ):
                    await events_cmd._say_repair(
                        mod_session,
                        player_id,
                        "Repair cancelled — you left the event.",
                    )
                    return
                current = events_cmd._player_location(player_data)
                if current is None:
                    await events_cmd._say_repair(
                        mod_session,
                        player_id,
                        "Repair cancelled — position unknown.",
                    )
                    return
                if (
                    events_cmd._moved_units(start, current)
                    > events_cmd.REPAIR_MOVE_TOLERANCE_UNITS
                ):
                    await events_cmd._say_repair(
                        mod_session, player_id, "Repair cancelled — you moved."
                    )
                    return

            status, payload = await repair_player(mod_session, character_guid)
            await events_cmd._say_repair(
                mod_session,
                player_id,
                events_cmd._repair_result_message(status, payload),
            )
    except Exception:
        logger.exception("Dashboard repair task failed for %s", player_id)
    finally:
        try:
            await cache.adelete(lock_key)
        except Exception:
            logger.debug("Failed deleting repair lock %s", lock_key, exc_info=True)


@dashboard_rescue_router.post(
    "/character/police-duty",
    response={
        200: PoliceDutyResponse,
        403: RescueErrorResponse,
        409: RescueErrorResponse,
    },
    auth=DashboardJWTBearer(),
    exclude_none=True,
    summary="Toggle police duty status (EP-63)",
)
async def toggle_police_duty(request, payload: PoliceDutyRequest | None = None):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    character, char_err = await _resolve_member_character(
        player, payload.character_guid if payload else None
    )
    if char_err is not None:
        return char_err
    if character is None:
        return 403, {"error": "invalid_character"}

    currently_on_duty = await is_police(character)
    target_on_duty = (
        not currently_on_duty
        if (payload is None or payload.on_duty is None)
        else bool(payload.on_duty)
    )

    if target_on_duty == currently_on_duty:
        return 200, {
            "status": "on_duty" if currently_on_duty else "off_duty",
            "on_duty": currently_on_duty,
        }

    if not target_on_duty:
        async with _mod_client_session() as mod_session:
            session_for_call = (
                mod_session
                if (
                    mod_session is not None
                    and await is_character_online(character, session=mod_session)
                )
                else None
            )
            await deactivate_police(character, session_for_call)
            if session_for_call is not None:
                try:
                    await send_system_message(
                        session_for_call,
                        "You are now off police duty.",
                        character_guid=character.guid,
                    )
                except Exception:
                    logger.debug(
                        "Failed off-duty notice for %s", character.guid, exc_info=True
                    )
        await record_audit(
            player,
            character,
            "character.police_duty",
            target_kind="character",
            target_id=str(character.guid),
            outcome="ok",
            detail={"on_duty": False},
            request=request,
        )
        return 200, {"status": "off_duty", "on_duty": False}

    # Going ON duty
    async with _mod_client_session() as mod_session:
        if not await is_character_online(character, session=mod_session):
            await record_audit(
                player,
                character,
                "character.police_duty",
                target_kind="character",
                target_id=str(character.guid),
                outcome="offline",
                request=request,
            )
            return 409, {"error": "offline"}

        has_wanted = await Wanted.objects.filter(
            character=character, expired_at__isnull=True
        ).aexists()
        if has_wanted:
            await record_audit(
                player,
                character,
                "character.police_duty",
                target_kind="character",
                target_id=str(character.guid),
                outcome="wanted_blocked",
                request=request,
            )
            return 409, {"error": "wanted_blocked"}

        customization = None
        if mod_session is not None and character.guid:
            try:
                customization = await get_player_customization(
                    mod_session, character.guid
                )
            except Exception:
                logger.debug(
                    "Customization probe failed for %s; falling back to DB costume",
                    character.guid,
                    exc_info=True,
                )
        costume_key = (
            customization.get("Costume")
            if isinstance(customization, dict)
            else character.costume_item_key
        )
        if costume_key not in settings.POLICE_COSTUMES:
            await record_audit(
                player,
                character,
                "character.police_duty",
                target_kind="character",
                target_id=str(character.guid),
                outcome="police_uniform_required",
                request=request,
            )
            return 409, {"error": "police_uniform_required"}

        # Vehicle check against live mod roster
        if mod_session is not None:
            try:
                roster = await get_players_mod(mod_session, use_cache=False)
                guid_upper = (character.guid or "").upper()
                for entry in roster or []:
                    if (
                        isinstance(entry, dict)
                        and str(entry.get("CharacterGuid") or "").upper() == guid_upper
                    ):
                        vkey = str(entry.get("VehicleKey") or "").strip()
                        if vkey and vkey.lower() != "none":
                            await record_audit(
                                player,
                                character,
                                "character.police_duty",
                                target_kind="character",
                                target_id=str(character.guid),
                                outcome="in_vehicle",
                                request=request,
                            )
                            return 409, {"error": "in_vehicle"}
                        break
            except Exception:
                logger.debug("Vehicle check skipped for police duty", exc_info=True)

        if character.criminal_score > 0:
            if not (payload and payload.confirm_criminal_reset):
                await record_audit(
                    player,
                    character,
                    "character.police_duty",
                    target_kind="character",
                    target_id=str(character.guid),
                    outcome="criminal_score_reset_required",
                    detail={"criminal_score": int(character.criminal_score)},
                    request=request,
                )
                return 409, {
                    "error": "criminal_score_reset_required",
                    "criminal_score": int(character.criminal_score),
                }
            character.criminal_score = 0
            await character.asave(update_fields=["criminal_score"])

        await activate_police(character, mod_session)

    async with _game_client_session() as game_session:
        if game_session is not None:
            try:
                await announce(
                    f"{character.name} is now on police duty!", game_session
                )
            except Exception:
                logger.debug("Police duty announcement failed", exc_info=True)

    await record_audit(
        player,
        character,
        "character.police_duty",
        target_kind="character",
        target_id=str(character.guid),
        outcome="ok",
        detail={"on_duty": True},
        request=request,
    )
    return 200, {"status": "on_duty", "on_duty": True}


@dashboard_rescue_router.get(
    "/rescue/board",
    response={200: RescueBoardResponse, 403: RescueErrorResponse},
    auth=DashboardJWTBearer(),
    exclude_none=True,
    summary="Open rescue requests and caller cooldown (EP-69)",
)
async def rescue_board(request, character_guid: str | None = Query(None)):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    character, char_err = await _resolve_member_character(player, character_guid)
    if char_err is not None:
        return char_err

    now = timezone.now()
    window_start = now - timedelta(minutes=RESCUE_EXPIRY_MINUTES)

    def _load_open_rescues():
        qs = (
            RescueRequest.objects.filter(timestamp__gte=window_start)
            .select_related("character", "character__player")
            .prefetch_related("responders")
            .order_by("-timestamp")
        )
        items = []
        for req in qs:
            responders = list(req.responders.all())
            items.append(
                {
                    "id": req.id,
                    "timestamp": req.timestamp.isoformat(),
                    "character_guid": req.character.guid,
                    "character_name": req.character.name,
                    "message": req.message or "",
                    "location": (
                        {"x": req.location.x, "y": req.location.y, "z": req.location.z}
                        if req.location
                        else None
                    ),
                    "responder_count": len(responders),
                    "responders": [
                        {
                            "player_id": r.unique_id,
                            "name": r.discord_name or str(r.unique_id),
                        }
                        for r in responders
                    ],
                    "responded_by_me": any(r.pk == player.pk for r in responders),
                    "is_own": req.character.player_id == player.pk,
                    "expires_at": (
                        req.timestamp + timedelta(minutes=RESCUE_EXPIRY_MINUTES)
                    ).isoformat(),
                }
            )
        return items

    open_rescues = await sync_to_async(_load_open_rescues, thread_sensitive=True)()

    cooldown_remaining = 0
    if character is not None:
        latest = await (
            RescueRequest.objects.filter(
                character=character, timestamp__gte=window_start
            )
            .order_by("-timestamp")
            .afirst()
        )
        if latest is not None:
            elapsed = (now - latest.timestamp).total_seconds()
            cooldown_remaining = max(0, math.ceil(RESCUE_COOLDOWN_SECONDS - elapsed))

    return 200, {
        "open_rescues": open_rescues,
        "cooldown_remaining_seconds": cooldown_remaining,
    }


async def _notify_rescuer_system_message(
    message: str, character_guid: str | None
) -> None:
    """Open an owned mod HTTP session so spawned rescue alerts outlive the HTTP request."""
    async with _mod_client_session() as mod_session:
        if mod_session is None:
            return
        try:
            await send_system_message(
                mod_session,
                message,
                character_guid=character_guid,
            )
        except Exception:
            logger.debug("Rescuer system notification failed", exc_info=True)


@dashboard_rescue_router.post(
    "/rescue",
    response={
        200: RescueCreateResponse,
        403: RescueErrorResponse,
        409: RescueErrorResponse,
        429: RescueErrorResponse,
    },
    auth=DashboardJWTBearer(),
    exclude_none=True,
    summary="Create an online rescue request (EP-70)",
)
async def create_rescue(request, payload: RescueCreateRequest | None = None):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    character, char_err = await _require_online_character(
        player, payload.character_guid if payload else None
    )
    if char_err is not None:
        return char_err
    assert character is not None

    now = timezone.now()
    cooldown_window = now - timedelta(minutes=RESCUE_EXPIRY_MINUTES)
    recent = await (
        RescueRequest.objects.filter(
            character=character, timestamp__gte=cooldown_window
        )
        .order_by("-timestamp")
        .afirst()
    )
    if recent is not None:
        elapsed = (now - recent.timestamp).total_seconds()
        remaining = max(1, math.ceil(RESCUE_COOLDOWN_SECONDS - elapsed))
        await record_audit(
            player,
            character,
            "rescue.create",
            target_kind="rescue_request",
            outcome="cooldown",
            detail={"cooldown_remaining_seconds": remaining},
            request=request,
        )
        return 429, {
            "error": "rescue_cooldown",
            "cooldown_remaining_seconds": remaining,
        }

    message = (payload.message if payload else "").strip()[:MAX_RESCUE_MESSAGE_LENGTH]

    vehicle_name = "Vehicles"
    notified_rescuers = False
    async with _mod_client_session() as mod_session:
        if mod_session is not None:
            try:
                last_vehicle = await get_player_last_vehicle(
                    mod_session, str(character.guid)
                )
                vehicle = (last_vehicle or {}).get("vehicle")
                if vehicle and vehicle.get("fullName"):
                    vehicle_name = format_vehicle_name(vehicle["fullName"])
            except Exception:
                logger.debug("Could not fetch last vehicle for rescue", exc_info=True)

            try:
                players = await get_players_mod(mod_session, use_cache=False)
                for p in players or []:
                    if not isinstance(p, dict):
                        continue
                    pname = p.get("PlayerName", "")
                    if "[ARWRS]" in pname or "[DOT]" in pname:
                        _spawn_task(
                            _notify_rescuer_system_message(
                                f"{character.name} needs help!",
                                p.get("CharacterGuid"),
                            )
                        )
                        notified_rescuers = True
            except Exception:
                logger.debug("Could not notify in-game rescuers", exc_info=True)

    location = None
    async with _game_client_session() as game_session:
        if game_session is not None:
            try:
                player_info = await get_player_info(
                    game_session, str(player.unique_id)
                )
                if player_info and player_info.get("Location"):
                    loc = player_info["Location"]
                    location = Point(loc["X"], loc["Y"], loc.get("Z", 0), srid=0)
            except Exception:
                logger.debug("Could not fetch player location for rescue", exc_info=True)

    rescue_request = await RescueRequest.objects.acreate(
        character=character,
        message=message,
        location=location,
        last_reminded_at=now,
    )

    async with _game_client_session() as game_session:
        if game_session is not None:
            try:
                await announce(
                    f"{character.name} needs a rescue! {vehicle_name}. "
                    f"Respond with /respond {rescue_request.id}",
                    game_session,
                )
            except Exception:
                logger.debug("Could not announce rescue request", exc_info=True)

    await record_audit(
        player,
        character,
        "rescue.create",
        target_kind="rescue_request",
        target_id=str(rescue_request.id),
        outcome="ok",
        detail={"message": message, "notified_rescuers": notified_rescuers},
        request=request,
    )
    return 200, {
        "status": "created",
        "rescue_id": rescue_request.id,
        "cooldown_remaining_seconds": RESCUE_COOLDOWN_SECONDS,
    }


@dashboard_rescue_router.post(
    "/rescue/{rescue_id}/respond",
    response={
        200: RescueRespondResponse,
        400: RescueErrorResponse,
        403: RescueErrorResponse,
        404: RescueErrorResponse,
        409: RescueErrorResponse,
    },
    auth=DashboardJWTBearer(),
    exclude_none=True,
    summary="Respond to an open rescue request (EP-71)",
)
async def respond_rescue(
    request, rescue_id: int, payload: RescueRespondRequest | None = None
):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    character, char_err = await _require_online_character(
        player, payload.character_guid if payload else None
    )
    if char_err is not None:
        return char_err
    assert character is not None

    rescue_request = await (
        RescueRequest.objects.select_related("character", "character__player")
        .filter(pk=rescue_id)
        .afirst()
    )
    if rescue_request is None:
        return 404, {"error": "rescue_not_found"}

    if rescue_request.character.player_id == player.pk:
        await record_audit(
            player,
            character,
            "rescue.respond",
            target_kind="rescue_request",
            target_id=str(rescue_request.id),
            outcome="cannot_respond_own_rescue",
            request=request,
        )
        return 400, {"error": "cannot_respond_own_rescue"}

    already_responding = await rescue_request.responders.filter(pk=player.pk).aexists()
    if not already_responding:
        await rescue_request.responders.aadd(player)
        async with _game_client_session() as game_session:
            if game_session is not None:
                try:
                    await announce(
                        f"{character.name} is responding to {rescue_request.character.name}'s rescue request!",
                        game_session,
                    )
                except Exception:
                    logger.debug("Rescue response announce failed", exc_info=True)

    await record_audit(
        player,
        character,
        "rescue.respond",
        target_kind="rescue_request",
        target_id=str(rescue_request.id),
        outcome="ok",
        detail={
            "requester": rescue_request.character.name,
            "already_responding": already_responding,
        },
        request=request,
    )
    return 200, {"status": "responding", "rescue_id": rescue_request.id}


@dashboard_rescue_router.get(
    "/police",
    response={200: PoliceBoardResponse, 403: RescueErrorResponse},
    auth=DashboardJWTBearer(),
    exclude_none=True,
    summary="Police duty board: wanted list, stats, shifts (EP-74)",
)
async def police_board(request, character_guid: str | None = Query(None)):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    character, char_err = await _resolve_member_character(player, character_guid)
    if char_err is not None:
        return char_err

    caps = await compute_capabilities(
        player, character if character_guid is not None else None
    )
    if not (caps["police_on_duty"] or caps["admin"]):
        return 403, {"error": "forbidden"}

    online_guids: set[str] = set()
    async with _mod_client_session() as mod_session:
        if mod_session is not None:
            try:
                roster = await get_players_mod(mod_session, use_cache=False)
                for entry in roster or []:
                    if isinstance(entry, dict) and entry.get("CharacterGuid"):
                        online_guids.add(str(entry["CharacterGuid"]).upper())
            except Exception:
                logger.debug("Police board roster fetch failed", exc_info=True)

    active_cop_ids = {
        s.character_id
        async for s in PoliceSession.objects.filter(ended_at__isnull=True)
    }

    wanted_list = []
    async for wanted in (
        Wanted.objects.filter(expired_at__isnull=True, wanted_remaining__gt=0)
        .select_related("character")
        .order_by("-amount", "-wanted_remaining")
    ):
        if wanted.character_id in active_cop_ids:
            continue
        guid_upper = (wanted.character.guid or "").upper()
        wanted_list.append(
            {
                "id": wanted.id,
                "character_guid": wanted.character.guid,
                "character_name": wanted.character.name,
                "stars": compute_stars(wanted.wanted_remaining),
                "wanted_remaining": round(float(wanted.wanted_remaining), 1),
                "bounty": int(wanted.amount),
                "origin": wanted.origin or "illicit_cargo",
                "online": bool(guid_upper and guid_upper in online_guids),
                "created_at": wanted.created_at.isoformat(),
            }
        )
    wanted_list.sort(key=lambda w: (not w["online"], -w["bounty"], -w["stars"]))

    now = timezone.now()
    cutoff_7d = now - timedelta(days=7)

    confiscated_total = int(character.police_confiscated_total) if character else 0
    police_level = calculate_police_level(confiscated_total)
    active_officers_count = await get_active_police_count()
    patrols_7d = await PolicePatrolLog.objects.filter(
        player=player, timestamp__gte=cutoff_7d
    ).acount()
    penalties_7d = await PolicePenaltyLog.objects.filter(
        player=player, timestamp__gte=cutoff_7d
    ).acount()

    if character is not None:
        conf_agg = await Confiscation.objects.filter(officer=character).aaggregate(
            total=Sum("amount")
        )
        confiscations_count = await Confiscation.objects.filter(
            officer=character
        ).acount()
        confiscations_amount = int(conf_agg["total"] or 0)
    else:
        confiscations_count = 0
        confiscations_amount = 0

    shift_qs = (
        PoliceSession.objects.filter(character=character)
        if character is not None
        else PoliceSession.objects.filter(character__player=player)
    )
    shifts = []
    async for s in shift_qs.select_related("character").order_by("-started_at")[:20]:
        end_ref = s.ended_at or now
        shifts.append(
            {
                "id": s.id,
                "character_name": s.character.name,
                "started_at": s.started_at.isoformat(),
                "ended_at": s.ended_at.isoformat() if s.ended_at else None,
                "active": s.ended_at is None,
                "duration_seconds": max(
                    0, int((end_ref - s.started_at).total_seconds())
                ),
            }
        )

    stats = {
        "police_level": police_level,
        "confiscated_total": confiscated_total,
        "next_level_at": police_level * POLICE_LEVEL_STEP,
        "active_officers_count": active_officers_count,
        "on_duty": bool(caps["police_on_duty"]),
        "is_admin": bool(caps["admin"]),
        "patrols_7d": patrols_7d,
        "penalties_7d": penalties_7d,
        "confiscations_count": confiscations_count,
        "confiscations_amount": confiscations_amount,
        "active_wanted_count": len(wanted_list),
        "total_active_bounty": sum(w["bounty"] for w in wanted_list),
    }

    return 200, {
        "character_guid": character.guid if character else None,
        "character_name": character.name if character else None,
        "wanted": wanted_list,
        "stats": stats,
        "shifts": shifts,
    }


@dashboard_rescue_router.post(
    "/character/rp-mode",
    response={200: RpModeResponse, 403: RescueErrorResponse, 409: RescueErrorResponse},
    auth=DashboardJWTBearer(),
    exclude_none=True,
    summary="Toggle RP mode (EP-62)",
)
async def toggle_rp_mode(request, payload: RpModeRequest | None = None):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    character, char_err = await _resolve_member_character(
        player, payload.character_guid if payload else None
    )
    if char_err is not None:
        return char_err
    if character is None:
        return 403, {"error": "invalid_character"}

    target_enabled = (
        not bool(character.rp_mode)
        if (payload is None or payload.enabled is None)
        else bool(payload.enabled)
    )

    if target_enabled == bool(character.rp_mode):
        return 200, {
            "status": "rp_enabled" if character.rp_mode else "rp_disabled",
            "rp_mode": bool(character.rp_mode),
        }

    now = timezone.now()
    if not target_enabled:
        session = await RPSession.aget_active(character)
        if session is not None:
            min_duration = timedelta(hours=RP_MIN_DURATION_HOURS)
            unlock_at = session.created_at + min_duration
            if now < unlock_at:
                remaining = unlock_at - now
                minutes = max(1, math.ceil(remaining.total_seconds() / 60))
                await record_audit(
                    player,
                    character,
                    "character.rp_mode",
                    target_kind="character",
                    target_id=str(character.guid),
                    outcome="cooldown_active",
                    detail={"remaining_minutes": minutes},
                    request=request,
                )
                return 409, {
                    "error": "rp_cooldown_active",
                    "remaining_minutes": minutes,
                    "unlock_at": unlock_at,
                }
            session.expires_at = now
            await session.asave(update_fields=["expires_at"])

        character.rp_mode = False
        await character.asave(update_fields=["rp_mode"])

        async with _mod_client_session() as mod_session:
            if mod_session is not None and await is_character_online(
                character, session=mod_session
            ):
                try:
                    await refresh_player_name(character, mod_session)
                except Exception:
                    logger.debug(
                        "Failed name refresh on RP disable for %s",
                        character.guid,
                        exc_info=True,
                    )

        await record_audit(
            player,
            character,
            "character.rp_mode",
            target_kind="character",
            target_id=str(character.guid),
            outcome="ok",
            detail={"rp_mode": False},
            request=request,
        )
        return 200, {"status": "rp_disabled", "rp_mode": False}

    # Enabling RP mode
    await RPSession.objects.filter(
        character=character, expires_at__isnull=True
    ).aupdate(expires_at=now)
    rp_session = await RPSession.objects.acreate(character=character, created_at=now)
    character.rp_mode = True
    await character.asave(update_fields=["rp_mode"])

    async with _mod_client_session() as mod_session:
        if mod_session is not None and await is_character_online(
            character, session=mod_session
        ):
            try:
                await refresh_player_name(character, mod_session)
            except Exception:
                logger.debug(
                    "Failed name refresh on RP enable for %s",
                    character.guid,
                    exc_info=True,
                )
            try:
                await despawn_player_vehicle(
                    mod_session, str(character.guid), category="all"
                )
            except Exception:
                logger.debug(
                    "Failed vehicle despawn on RP enable for %s",
                    character.guid,
                    exc_info=True,
                )

    unlock_at = rp_session.created_at + timedelta(hours=RP_MIN_DURATION_HOURS)
    await record_audit(
        player,
        character,
        "character.rp_mode",
        target_kind="character",
        target_id=str(character.guid),
        outcome="ok",
        detail={"rp_mode": True},
        request=request,
    )
    return 200, {
        "status": "rp_enabled",
        "rp_mode": True,
        "unlock_at": unlock_at,
    }


@dashboard_rescue_router.get(
    "/assistance/status",
    response={200: AssistanceStatusResponse, 403: RescueErrorResponse},
    auth=DashboardJWTBearer(),
    exclude_none=True,
    summary="Roadside refuel/repair eligibility and cooldown (EP-114)",
)
async def assistance_status(request, character_guid: str | None = Query(None)):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    character, char_err = await _resolve_member_character(player, character_guid)
    if char_err is not None:
        return char_err

    now = timezone.now()
    window_start = now - timedelta(minutes=RESCUE_EXPIRY_MINUTES)
    open_rescues_count = await RescueRequest.objects.filter(
        timestamp__gte=window_start
    ).acount()

    if character is None:
        return 200, {
            "character_guid": None,
            "character_name": None,
            "online": False,
            "rp_mode": False,
            "rp_disable_unlock_at": None,
            "rp_cooldown_remaining_minutes": 0,
            "open_rescues_count": open_rescues_count,
            "rescue_cooldown_remaining_seconds": 0,
            "cooldown_remaining_seconds": 0,
            "refuel": RefuelStatusOut().model_dump(),
            "repair": RepairStatusOut().model_dump(),
        }

    # RP mode & cooldown
    rp_mode = bool(character.rp_mode)
    rp_disable_unlock_at = None
    rp_cooldown_remaining_minutes = 0
    if rp_mode:
        rp_session = await RPSession.aget_active(character)
        if rp_session is not None:
            unlock_at = rp_session.created_at + timedelta(hours=RP_MIN_DURATION_HOURS)
            rp_disable_unlock_at = unlock_at
            rem_s = (unlock_at - now).total_seconds()
            if rem_s > 0:
                rp_cooldown_remaining_minutes = max(1, math.ceil(rem_s / 60))

    # Rescue cooldown
    latest_rescue = await (
        RescueRequest.objects.filter(
            character=character, timestamp__gte=window_start
        )
        .order_by("-timestamp")
        .afirst()
    )
    rescue_cooldown_remaining = 0
    if latest_rescue is not None:
        elapsed = (now - latest_rescue.timestamp).total_seconds()
        rescue_cooldown_remaining = max(0, math.ceil(RESCUE_COOLDOWN_SECONDS - elapsed))

    bank_balance = int(await get_player_bank_balance(character))

    in_vehicle = False
    fuel_now: float | None = None
    capacity: float | None = None
    litres_needed = 0.0
    fuel_label: str | None = None
    billed_rate: float | None = None
    estimated_fee = 0
    can_afford = False
    already_full = False

    async with _mod_client_session() as mod_session:
        online = await is_character_online(character, session=mod_session)
        if online:
            fuel_state = None
            try:
                fuel_state = await get_player_fuel(mod_session, str(player.unique_id))
            except Exception:
                logger.debug("Fuel probe failed for %s", player.unique_id, exc_info=True)

            if fuel_state is not None:
                fuel_now, capacity = fuel_state
                in_vehicle = True
                litres_needed = max(capacity - fuel_now, 0.0)
                already_full = litres_needed <= FUEL_EPSILON
                fuel_type = await vehicle_fuel_for(mod_session, character.guid)
                if already_full:
                    billed_rate, fuel_label = rate_for(capacity, fuel_type)
                    estimated_fee = 0
                    can_afford = True
                else:
                    bill = fee_for(litres_needed, capacity, fuel_type)
                    fuel_label = bill.label
                    billed_rate = bill.rate
                    estimated_fee = bill.fee
                    can_afford = bank_balance >= bill.fee

    active_event = await _active_game_event_for_character(character)
    try:
        countdown_active = bool(await cache.aget(f"repair_countdown:{player.unique_id}"))
    except Exception:
        countdown_active = bool(cache.get(f"repair_countdown:{player.unique_id}"))

    return 200, {
        "character_guid": character.guid,
        "character_name": character.name,
        "online": online,
        "rp_mode": rp_mode,
        "rp_disable_unlock_at": rp_disable_unlock_at,
        "rp_cooldown_remaining_minutes": rp_cooldown_remaining_minutes,
        "open_rescues_count": open_rescues_count,
        "rescue_cooldown_remaining_seconds": rescue_cooldown_remaining,
        "cooldown_remaining_seconds": rescue_cooldown_remaining,
        "refuel": {
            "in_vehicle": in_vehicle,
            "fuel_now": round(fuel_now, 2) if fuel_now is not None else None,
            "capacity": round(capacity, 2) if capacity is not None else None,
            "litres_needed": round(litres_needed, 2),
            "fuel_label": fuel_label,
            "billed_rate": billed_rate,
            "call_out": CALL_OUT,
            "estimated_fee": estimated_fee,
            "bank_balance": bank_balance,
            "can_afford": can_afford,
            "rp_blocked": rp_mode,
            "already_full": already_full,
        },
        "repair": {
            "in_active_event": active_event is not None,
            "active_event_id": active_event.pk if active_event else None,
            "active_event_name": active_event.name if active_event else None,
            "countdown_active": countdown_active,
        },
    }


@dashboard_rescue_router.post(
    "/assistance/refuel",
    response={
        202: RefuelDispatchResponse,
        400: RescueErrorResponse,
        403: RescueErrorResponse,
        409: RescueErrorResponse,
        502: RescueErrorResponse,
    },
    auth=DashboardJWTBearer(),
    exclude_none=True,
    summary="Request roadside refuel (EP-115)",
)
async def assistance_refuel(request, payload: AssistanceActionRequest | None = None):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    # 1) require_online_character (409 offline BEFORE any ledger write)
    character, char_err = await _require_online_character(
        player, payload.character_guid if payload else None
    )
    if char_err is not None:
        return char_err
    assert character is not None

    # 2) claim_idempotency
    idem_key = (request.headers.get("Idempotency-Key") or "").strip()
    payload_hash = hash_payload({"character_guid": character.guid})
    idem_row, idem_err = await claim_idempotency(
        player, "/assistance/refuel", idem_key, payload_hash
    )
    if idem_err is not None:
        return idem_err
    assert idem_row is not None

    async def _finish(status_code: int, body: dict, *, outcome: str):
        await complete_idempotency(idem_row, status_code, body)
        await record_audit(
            player,
            character,
            "assistance.refuel",
            target_kind="character",
            target_id=str(character.guid),
            outcome=outcome,
            detail=body,
            idempotency_key=idem_key,
            request=request,
        )
        return status_code, body

    # 3) Reject RP mode
    if character.rp_mode:
        return await _finish(
            403, {"error": "rp_mode_blocked"}, outcome="rp_mode_blocked"
        )

    refuel_lock_key = f"refuel_in_progress:{character.guid}"
    lock_acquired = False
    try:
        lock_acquired = bool(await cache.aadd(refuel_lock_key, 1, timeout=120))
    except Exception:
        lock_acquired = bool(cache.add(refuel_lock_key, 1, timeout=120))

    if not lock_acquired:
        return await _finish(
            409,
            {"error": "refuel_in_progress"},
            outcome="refuel_in_progress",
        )

    # 4) Probe live fuel state
    try:
        async with _mod_client_session() as mod_session:
            try:
                state = await get_player_fuel(mod_session, str(player.unique_id))
            except Exception:
                logger.warning("Refuel fuel probe failed for %s", player.unique_id, exc_info=True)
                state = None

            if state is None:
                await cache.adelete(refuel_lock_key)
                return await _finish(409, {"error": "no_vehicle"}, outcome="no_vehicle")

            fuel_now, capacity = state
            litres_needed = max(capacity - fuel_now, 0.0)
            if litres_needed <= FUEL_EPSILON:
                await cache.adelete(refuel_lock_key)
                return await _finish(409, {"error": "tank_full"}, outcome="tank_full")

            # 5) Compute fee_for and check bank balance
            fuel_type = await vehicle_fuel_for(mod_session, character.guid)
            bill = fee_for(litres_needed, capacity, fuel_type)
            balance = await get_player_bank_balance(character)
            if balance < bill.fee:
                await cache.adelete(refuel_lock_key)
                return await _finish(
                    400,
                    {"error": "insufficient_funds"},
                    outcome="insufficient_funds",
                )

            # 6) Charge ledger + in-game wallet, then dispatch stepped fill asynchronously
            try:
                await charge_refuel_fee(mod_session, character, player, bill)
            except ValueError:
                await cache.adelete(refuel_lock_key)
                return await _finish(
                    400,
                    {"error": "insufficient_funds"},
                    outcome="insufficient_funds",
                )
            except Exception:
                await cache.adelete(refuel_lock_key)
                logger.warning("Refuel charge failed for %s", character.guid, exc_info=True)
                return await _finish(
                    502, {"error": "charge_failed"}, outcome="charge_failed"
                )

        seconds = pump_seconds(litres_needed)
        steps = pump_steps(seconds)
        _spawn_task(
            _run_refuel_fill_task(
                character=character,
                player=player,
                litres_needed=litres_needed,
                fuel_now=fuel_now,
                capacity=capacity,
                fuel_type=fuel_type,
                bill=bill,
                steps=steps,
                lock_key=refuel_lock_key,
            )
        )

        body = {
            "status": "dispatched",
            "litres": round(litres_needed, 2),
            "estimated_seconds": int(round(seconds)),
            "fee": bill.fee,
            "fuel_label": bill.label,
        }
        return await _finish(202, body, outcome="ok")
    except Exception:
        await cache.adelete(refuel_lock_key)
        await release_idempotency(idem_row)
        raise


@dashboard_rescue_router.post(
    "/assistance/repair",
    response={
        200: RepairDispatchResponse,
        403: RescueErrorResponse,
        409: RescueErrorResponse,
    },
    auth=DashboardJWTBearer(),
    exclude_none=True,
    summary="Request roadside repair (EP-116)",
)
async def assistance_repair(request, payload: AssistanceActionRequest | None = None):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    character, char_err = await _require_online_character(
        player, payload.character_guid if payload else None
    )
    if char_err is not None:
        return char_err
    assert character is not None

    active_event = await _active_game_event_for_character(character)
    if active_event is None:
        await record_audit(
            player,
            character,
            "assistance.repair",
            target_kind="character",
            target_id=str(character.guid),
            outcome="not_in_active_event",
            request=request,
        )
        return 409, {"error": "not_in_active_event"}

    # If the live mod payload explicitly reports JoinedEventGuids, verify membership there too.
    async with _mod_client_session() as mod_session:
        if mod_session is not None:
            try:
                player_data = await get_player_mod(
                    mod_session, str(player.unique_id), force_refresh=True
                )
                if (
                    isinstance(player_data, dict)
                    and "JoinedEventGuids" in player_data
                    and active_event.guid
                    not in events_cmd._joined_event_guids(player_data)
                ):
                    await record_audit(
                        player,
                        character,
                        "assistance.repair",
                        target_kind="game_event",
                        target_id=str(active_event.pk),
                        outcome="not_in_active_event",
                        request=request,
                    )
                    return 409, {"error": "not_in_active_event"}
            except Exception:
                logger.debug(
                    "Live event check skipped for %s; using DB GameEvent",
                    player.unique_id,
                    exc_info=True,
                )

    lock_key = f"repair_countdown:{player.unique_id}"
    try:
        added_lock = bool(
            await cache.aadd(
                lock_key,
                active_event.guid,
                timeout=events_cmd.REPAIR_COUNTDOWN_SECONDS + 30,
            )
        )
    except Exception:
        added_lock = bool(
            cache.add(
                lock_key,
                active_event.guid,
                timeout=events_cmd.REPAIR_COUNTDOWN_SECONDS + 30,
            )
        )
    if not added_lock:
        await record_audit(
            player,
            character,
            "assistance.repair",
            target_kind="game_event",
            target_id=str(active_event.pk),
            outcome="repair_in_progress",
            request=request,
        )
        return 409, {"error": "repair_in_progress"}

    _spawn_task(
        _run_repair_countdown_task(
            player_id=str(player.unique_id),
            character_guid=character.guid,
            event_guid=active_event.guid,
            lock_key=lock_key,
        )
    )

    await record_audit(
        player,
        character,
        "assistance.repair",
        target_kind="game_event",
        target_id=str(active_event.pk),
        outcome="ok",
        detail={"event_guid": active_event.guid, "event_name": active_event.name},
        request=request,
    )
    return 200, {
        "status": "countdown_started",
        "countdown_seconds": events_cmd.REPAIR_COUNTDOWN_SECONDS,
    }
