"""Fire Department commands — ``/fireduty`` and ``/firetruck``.

Free toggle (no verification code, no 24h cap), mirroring ``/police`` rather
than ``/workforgov``: an on-duty firefighter keeps their own income and earns
a salary multiplier on top, instead of redirecting everything to treasury.

``/firetruck`` exists because the long way round — drive from the station to a
fire that may be several km away — is exactly the part players skip by logging
off. An on-duty firefighter deploys an engine on the spot instead, and it goes
away when they stand down.
"""

import logging
import math

from django.core.cache import cache
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from amc.command_framework import CommandContext, registry
from amc.fire_department import (
    FIRE_DECLARE_RADIUS_UNITS,
    FIRE_RESPONSE_DAILY_CAP,
    FIRE_RESPONSE_REWARD,
    FIRE_STATUS_BEING_SPRAYED,
    FIRE_STATUS_BURNING,
    FIRE_STATUS_RESPONDING,
    FIRE_STATUS_SPOTTED,
    activate_fire_duty,
    calculate_fire_level,
    deactivate_fire_duty,
    fire_incident_status,
    get_fire_salary_multiplier,
    is_fire_duty,
    location_coords,
    respond_to_fire,
    respond_to_nearest_fire,
)
from amc.models import FireIncident, FireIncidentResponder
from amc.mod_server import despawn_by_tag, send_system_message, spawn_vehicle
from amc.police import is_police

# Display label, not the VehicleKey ("Brutus_FireEngine").
FIRE_TRUCK_LABEL = "Brutus Fire Engine"
FIRE_TRUCK_COOLDOWN_SECONDS = 60
# Per-character tag on the spawned actor. Players can OWN a Brutus Fire Engine,
# so recall must never touch "the player's current vehicle" — it despawns only
# the actor we spawned, by its own tag.
FIRE_TRUCK_TAG_PREFIX = "fire-engine-"

# How many fires the /fire popup lists before collapsing the rest to a count.
FIRE_LIST_LIMIT = 8

FIRE_STATUS_LABELS = {
    FIRE_STATUS_BURNING: gettext_lazy("Burning"),
    FIRE_STATUS_SPOTTED: gettext_lazy("Spotted"),
    FIRE_STATUS_RESPONDING: gettext_lazy("Responder on site"),
    FIRE_STATUS_BEING_SPRAYED: gettext_lazy("Being sprayed"),
}

logger = logging.getLogger(__name__)


def _is_fire_engine(vehicle_name: str | None) -> bool:
    return bool(vehicle_name and "Fire Engine" in vehicle_name)


@registry.register(
    "/fireduty",
    description=gettext_lazy("Toggle Fire Department duty on/off"),
    category="Faction",
    featured=True,
)
async def cmd_fireduty(ctx: CommandContext):
    character = ctx.character

    if await is_fire_duty(character):
        await deactivate_fire_duty(character, ctx.http_client_mod)
        await send_system_message(
            ctx.http_client_mod,
            _("You are now off fire duty."),
            character_guid=character.guid,
        )
        await _recall_fire_truck(ctx)
        return

    if await is_police(character):
        await ctx.reply(
            _(
                "<Title>Fire Duty</>\n\n"
                "You are on police duty. Go off duty with <Highlight>/police</> first."
            )
        )
        return

    await activate_fire_duty(character, ctx.http_client_mod)
    multiplier = await get_fire_salary_multiplier()

    await ctx.reply(
        _(
            "<Title>Fire Department</>\n\n"
            "You are now on fire duty as <Highlight>[AMC FD]</>.\n"
            "<Small>Salary: {multiplier}x UBI while on duty</>\n"
            "<Small>Response reward: <Money>{reward:,}</> per completed fire "
            "you are on scene for (max {cap}/day)</>\n"
            "<Small>Rank: FD{level} ({cells:,} cells extinguished)</>\n"
            "<Small>Use /firetruck to deploy an engine on the spot.</>\n\n"
            "<Small>Type /fireduty again to go off duty.</>"
        ).format(
            multiplier=f"{multiplier.normalize():f}".rstrip("0").rstrip("."),
            reward=FIRE_RESPONSE_REWARD,
            cap=FIRE_RESPONSE_DAILY_CAP,
            level=calculate_fire_level(character.fire_cells_extinguished),
            cells=character.fire_cells_extinguished,
        )
    )
    await ctx.announce(f"{character.name} is now on fire duty ([AMC FD])!")


@registry.register(
    "/firetruck",
    description=gettext_lazy("Deploy a fire engine on the spot (on duty only)"),
    category="Faction",
    featured=True,
)
async def cmd_firetruck(ctx: CommandContext):
    """Spawn a duty fire engine at the player and seat them as driver.

    The spawned actor is session-only (never enters the player's garage), so
    there is no free permanent vehicle and nothing to clean up after a restart.
    """
    character = ctx.character
    if not await is_fire_duty(character):
        await ctx.reply(
            _(
                "<Title>Fire Truck</>\n\n"
                "Only on-duty firefighters can deploy an engine. "
                "Use <Highlight>/fireduty</> first."
            )
        )
        return

    info = ctx.player_info or {}
    current_vehicle = info.get("vehicle")
    current_name = (
        current_vehicle.get("name") if isinstance(current_vehicle, dict) else None
    )
    if _is_fire_engine(current_name):
        await ctx.reply(_("<Title>Fire Truck</>\n\nYou already have an engine out."))
        return
    if current_vehicle:
        await ctx.reply(
            _(
                "<Title>Fire Truck</>\n\n"
                "Get out of your current vehicle first, then deploy."
            )
        )
        return

    location = info.get("Location")
    if not location:
        await ctx.reply(_("<Title>Fire Truck</>\n\nCould not determine your position."))
        return

    cache_key = f"firetruck_spawn:{character.guid}"
    if await cache.aget(cache_key):
        await ctx.reply(
            _("<Title>Fire Truck</>\n\nWait a moment before deploying again.")
        )
        return

    try:
        await spawn_vehicle(
            ctx.http_client_mod,
            FIRE_TRUCK_LABEL,
            location,
            driver_guid=character.guid,
            tag="fire_vehicles",
            # `/assets/despawn` matches the actor TAG LIST (see the rental flow),
            # not the group `tag` — the per-character entry is what recall uses.
            extra_data={"tags": [f"{FIRE_TRUCK_TAG_PREFIX}{character.guid}"]},
        )
    except Exception:
        logger.warning("firetruck spawn failed for %s", character.name, exc_info=True)
        await ctx.reply(
            _("<Title>Fire Truck</>\n\nDeployment failed. Try again in a moment.")
        )
        return

    await cache.aset(cache_key, True, timeout=FIRE_TRUCK_COOLDOWN_SECONDS)
    # Remember that this character has an engine in the world, so standing down
    # costs nothing (no mod HTTP call) for the 95% who never deploy one.
    await cache.aset(
        _deployed_key(character.guid), True, timeout=FIRE_TRUCK_COOLDOWN_SECONDS * 60
    )
    await ctx.reply(
        _(
            "<Title>Fire Truck</>\n\n"
            "Engine deployed — you are in the driver seat.\n"
            "<Small>It leaves when you go off duty.</>"
        )
    )


@registry.register(
    ["/respond"],
    description=gettext_lazy("Respond to the nearest active fire"),
    category="RP & Rescue",
)
async def cmd_respond_fire(ctx: CommandContext):
    """Claim the fire nearest you. No fire id is typed — the backend resolves it.

    Bare `/respond` only; rescue keeps `/respond <rescue_id>` (that pattern
    requires an integer and both patterns are end-anchored).
    """
    info = ctx.player_info or {}
    incident, distance = await respond_to_nearest_fire(
        ctx.character, info.get("Location")
    )

    if incident is None:
        if distance is None:
            await ctx.reply(
                _("<Title>Respond</>\n\nCould not determine your position.")
            )
        else:
            await ctx.reply(
                _("<Title>Respond</>\n\nNo active fire within {km} km of you.").format(
                    km=int(FIRE_DECLARE_RADIUS_UNITS / 100_000)
                )
            )
        return

    distance = distance or 0.0
    await ctx.reply(
        _(
            "<Title>Responding</>\n\n"
            "Claimed fire #{id} — {distance} km away ({cells} cells).\n"
            "<Small>Stay on scene — the reward is paid when the fire is out.</>"
        ).format(
            id=incident.id,
            distance=f"{distance / 100_000:.1f}",
            cells=incident.peak_cells,
        )
    )


def _fire_distance_units(incident, coords) -> float:
    return math.dist(coords, (incident.x, incident.y, incident.z))


@registry.register(
    "/fire",
    description=gettext_lazy("Show active fires, or /fire <id> to respond"),
    category="Faction",
    featured=True,
)
async def cmd_fire(ctx: CommandContext, fire_id: int | None = None):
    """``/fire`` — the active-fire board; ``/fire <id>`` — claim that fire.

    The AMC incident id (the FireIncident pk, shown as ``#N``) is the only
    id a player ever types: the game's own fire_id is shared/duplicated and
    never shown.
    """
    if fire_id is not None:
        await _respond_to_fire_id(ctx, fire_id)
        return
    await _show_active_fires(ctx)


async def _show_active_fires(ctx: CommandContext):
    incidents = [
        incident
        async for incident in FireIncident.objects.filter(closed_at__isnull=True)
    ]
    if not incidents:
        await ctx.reply(_("<Title>Active Fires</>\n\nNo fires burning right now."))
        return

    responders_by_incident: dict[int, list] = {}
    async for responder in FireIncidentResponder.objects.filter(
        incident_id__in=[incident.id for incident in incidents]
    ):
        responders_by_incident.setdefault(responder.incident_id, []).append(responder)

    coords = location_coords((ctx.player_info or {}).get("Location"))
    if coords is not None:
        incidents.sort(key=lambda incident: _fire_distance_units(incident, coords))
    else:
        incidents.sort(key=lambda incident: (-incident.peak_cells, incident.id))

    lines = [_("<Title>Active Fires</>")]
    for incident in incidents[:FIRE_LIST_LIMIT]:
        status = FIRE_STATUS_LABELS[
            fire_incident_status(incident, responders_by_incident.get(incident.id, []))
        ]
        entry = (
            f"<Bold>#{incident.id}</> — {status} · "
            f"{_('{cells} cells').format(cells=incident.peak_cells)}"
        )
        details = []
        if incident.place:
            details.append(_("Near {place}").format(place=incident.place))
        if coords is not None:
            km = _fire_distance_units(incident, coords) / 100_000
            details.append(_("{km} km away").format(km=f"{km:.1f}"))
        if details:
            entry += "\n<Small>" + " · ".join(details) + "</>"
        lines.append(entry)

    hidden = len(incidents) - FIRE_LIST_LIMIT
    if hidden > 0:
        lines.append(_("<Small>+{hidden} more not shown</>").format(hidden=hidden))
    lines.append(_("<Small>Respond with /fire <id>.</>"))
    await ctx.reply("\n".join(lines))


async def _respond_to_fire_id(ctx: CommandContext, fire_id: int):
    incident = await respond_to_fire(ctx.character, fire_id)
    if incident is None:
        await ctx.reply(
            _("<Title>Respond</>\n\nNo active fire with id #{id}.").format(id=fire_id)
        )
        return
    place = (
        _(" near {place}").format(place=incident.place) if incident.place else ""
    )
    await ctx.reply(
        _(
            "<Title>Responding</>\n\n"
            "Claimed fire #{id}{place} ({cells} cells).\n"
            "<Small>Stay on scene — the reward is paid when the fire is out.</>"
        ).format(id=incident.id, place=place, cells=incident.peak_cells)
    )


def _deployed_key(guid: str) -> str:
    return f"firetruck_deployed:{guid}"


async def _recall_fire_truck(ctx: CommandContext):
    """Despawn this character's deployed engines on stand-down.

    Tag-targeted on purpose: a player may own a Brutus Fire Engine of their
    own, and "despawn whatever they are sitting in" would take their car.
    """
    key = _deployed_key(ctx.character.guid)
    if not await cache.aget(key):
        return
    try:
        await despawn_by_tag(
            ctx.http_client_mod,
            f"{FIRE_TRUCK_TAG_PREFIX}{ctx.character.guid}",
        )
        await cache.adelete(key)
    except Exception:
        logger.warning(
            "firetruck recall failed for %s", ctx.character.name, exc_info=True
        )
