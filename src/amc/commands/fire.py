"""Fire Department commands — ``/fireduty``, ``/respond`` and ``/fire``.

Free toggle (no verification code, no 24h cap), mirroring ``/police`` rather
than ``/workforgov``: an on-duty firefighter keeps their own income and earns
a salary multiplier on top, instead of redirecting everything to treasury.

``/fire`` is the active-fire board (status, size, place, AMC incident id) and
``/fire <id>`` claims that incident; bare ``/respond`` claims the nearest fire.
``/firetruck`` lives in ``amc.commands.admin`` and is gated on fire duty: only
an on-duty firefighter can deploy an engine.
"""

import logging
import math

from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from amc.command_framework import CommandContext, registry
from amc.fire_department import (
    FIRE_DECLARE_RADIUS_UNITS,
    FIRE_STATUS_BEING_SPRAYED,
    FIRE_STATUS_BURNING,
    FIRE_STATUS_RESPONDING,
    FIRE_STATUS_SPOTTED,
    FIRE_WEEKLY_PAYOUT_RANKS,
    activate_fire_duty,
    current_week_start,
    deactivate_fire_duty,
    fire_duty_badge,
    fire_incident_status,
    fire_rank,
    get_fire_salary_multiplier,
    get_fire_weekly_bonuses,
    is_fire_duty,
    location_coords,
    next_fire_rank,
    place_for_coords,
    respond_to_fire,
    respond_to_nearest_fire,
)
from amc.models import (
    Character,
    FireIncident,
    FireIncidentResponder,
    FireWeeklyResponse,
)
from amc.mod_server import send_system_message
from amc.police import is_police

# How many fires the /fire popup lists before collapsing the rest to a count.
FIRE_LIST_LIMIT = 5

# Rows in the /fire leaderboard section.
FIRE_LEADERBOARD_LIMIT = 5

# Sprayers named on one fire row before collapsing the rest to a count.
FIRE_SPRAYER_NAME_LIMIT = 3

FIRE_STATUS_LABELS = {
    FIRE_STATUS_BURNING: gettext_lazy("Burning"),
    FIRE_STATUS_SPOTTED: gettext_lazy("Spotted"),
    FIRE_STATUS_RESPONDING: gettext_lazy("Responder on site"),
    FIRE_STATUS_BEING_SPRAYED: gettext_lazy("Being sprayed"),
}

logger = logging.getLogger(__name__)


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
    cells = character.fire_cells_extinguished or 0
    rank = fire_rank(cells)
    badge = fire_duty_badge(rank)
    upcoming = next_fire_rank(cells)
    if upcoming is None:
        rank_line = _("<Small>Rank: {rank}</>").format(rank=rank)
    elif rank is None:
        rank_line = _("<Small>Next rank: {next_rank} at {threshold:,} cells</>").format(
            next_rank=upcoming[1], threshold=upcoming[0]
        )
    else:
        rank_line = _(
            "<Small>Rank: {rank} — next {next_rank} at {threshold:,} cells</>"
        ).format(rank=rank, next_rank=upcoming[1], threshold=upcoming[0])

    await ctx.reply(
        _(
            "<Title>Fire Department</>\n\n"
            "You are now on fire duty as <Highlight>{badge}</>.\n"
            "<Small>Salary: {multiplier}x UBI while on duty</>\n"
            "<Small>Cells extinguished: {cells:,}</>\n"
            "{rank_line}\n"
            "<Small>Use /firetruck to deploy an engine on the spot.</>\n\n"
            "<Small>Type /fireduty again to go off duty.</>"
        ).format(
            badge=badge,
            multiplier=f"{multiplier.normalize():f}".rstrip("0").rstrip("."),
            cells=character.fire_cells_extinguished,
            rank_line=rank_line,
        )
    )
    await ctx.announce(f"{character.name} is now on fire duty ({badge})!")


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
            "<Small>Stay on scene — your response counts when the fire is out.</>"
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
    description=gettext_lazy(
        "Active fires, fire leaderboard, or /fire <id> to respond"
    ),
    category="Faction",
    featured=True,
)
async def cmd_fire(ctx: CommandContext, fire_id: int | None = None):
    """``/fire`` — active-fire board + leaderboards; ``/fire <id>`` — claim.

    The AMC incident id (the FireIncident pk, shown as ``#N``) is the only
    id a player ever types: the game's own fire_id is shared/duplicated and
    never shown.
    """
    if fire_id is not None:
        await _respond_to_fire_id(ctx, fire_id)
        return
    await _show_fire_board(ctx)


async def _show_fire_board(ctx: CommandContext):
    """`/fire` popup: fire duty, active fires, then the leaderboard and weekly top 3."""
    incidents = [
        incident
        async for incident in FireIncident.objects.filter(closed_at__isnull=True)
    ]

    responders_by_incident: dict[int, list] = {}
    if incidents:
        async for responder in FireIncidentResponder.objects.filter(
            incident_id__in=[incident.id for incident in incidents]
        ).select_related("character"):
            responders_by_incident.setdefault(responder.incident_id, []).append(
                responder
            )

    coords = location_coords((ctx.player_info or {}).get("Location"))
    if coords is not None:
        incidents.sort(key=lambda incident: _fire_distance_units(incident, coords))
    else:
        incidents.sort(key=lambda incident: (-incident.peak_cells, incident.id))

    lines: list[str] = [
        _("<Title>Fire Department</>"),
        _("A large fire reported in town is listed below."),
        _("Respond with <Highlight>/fire <id></> to claim a fire."),
    ]
    lines.extend(await _fire_duty_section(ctx))
    lines.append("")
    lines.append(_("<Title>Active Fires</>"))
    if incidents:
        for incident in incidents[:FIRE_LIST_LIMIT]:
            status = FIRE_STATUS_LABELS[
                fire_incident_status(
                    incident, responders_by_incident.get(incident.id, [])
                )
            ]
            entry = (
                f"<Bold>#{incident.id}</> — {status} · "
                f"{_('{cells} cells').format(cells=incident.peak_cells)}"
            )
            details = []
            place = incident.place or await place_for_coords(
                incident.x, incident.y, incident.z
            )
            if place:
                details.append(_("Near {place}").format(place=place))
            if coords is not None:
                km = _fire_distance_units(incident, coords) / 100_000
                details.append(_("{km} km away").format(km=f"{km:.1f}"))
            if details:
                entry += "\n<Small>" + " · ".join(details) + "</>"
            sprayers = sorted(
                responder.character.name
                for responder in responders_by_incident.get(incident.id, [])
                if responder.spray_reported
            )
            if sprayers:
                names = ", ".join(sprayers[:FIRE_SPRAYER_NAME_LIMIT])
                extra = len(sprayers) - FIRE_SPRAYER_NAME_LIMIT
                if extra > 0:
                    names += _(" +{more} more").format(more=extra)
                entry += (
                    "\n<Small>" + _("Spraying: {names}").format(names=names) + "</>"
                )
            lines.append(entry)

        hidden = len(incidents) - FIRE_LIST_LIMIT
        if hidden > 0:
            lines.append(_("<Small>+{hidden} more not shown</>").format(hidden=hidden))
        lines.append(_("<Small>Respond with /fire <id>.</>"))
    else:
        lines.append(_("No fires burning right now."))

    leader = [
        (name, responses)
        async for name, responses in Character.objects.filter(
            fire_responses__gt=0
        )
        .order_by("-fire_responses", "name")
        .values_list("name", "fire_responses")[:FIRE_LEADERBOARD_LIMIT]
    ]
    if leader:
        lines.append("")
        lines.append(_("<Title>Fire Leaderboard</>"))
        for i, (name, responses) in enumerate(leader, start=1):
            plural = "" if responses == 1 else "s"
            lines.append(f"{i}. {name} — <Bold>{responses}</> fire{plural}")

        me = getattr(ctx, "character", None)
        if me is not None:
            mine = (
                await Character.objects.filter(pk=me.pk)
                .values_list("fire_responses", flat=True)
                .aget()
            )
            if mine:
                lines.append(
                    _("<Small>Your record: {count} fires responded</>").format(
                        count=mine
                    )
                )

    week_rows = [
        (name, responses)
        async for name, responses in FireWeeklyResponse.objects.filter(
            week_start=current_week_start(), responses__gt=0
        )
        .order_by("-responses", "-cells", "character_id")
        .values_list("character__name", "responses")[:FIRE_WEEKLY_PAYOUT_RANKS]
    ]
    if week_rows:
        lines.append("")
        lines.append(_("<Title>This Week</>"))
        for i, (name, responses) in enumerate(week_rows, start=1):
            plural = "" if responses == 1 else "s"
            lines.append(f"{i}. {name} — <Bold>{responses}</> fire{plural}")
        b1, b2, b3, rest = await get_fire_weekly_bonuses()
        lines.append(
            _(
                "<Small>Weekly bonus: {b1:,} / {b2:,} / {b3:,} for the top 3, "
                "{rest:,} for every other responder.</>"
            ).format(b1=b1, b2=b2, b3=b3, rest=rest)
        )

    await ctx.reply("\n".join(lines))


async def _fire_duty_section(ctx: CommandContext) -> list[str]:
    """Fire Duty panel: current state, what it pays, and how to toggle it."""
    character = getattr(ctx, "character", None)
    if character is None:
        return []
    on_duty = await is_fire_duty(character)
    multiplier = await get_fire_salary_multiplier()
    badge = fire_duty_badge(fire_rank(character.fire_cells_extinguished or 0))
    lines = ["", _("<Title>Fire Duty</>")]
    lines.append(
        _("You are on duty ({badge}).").format(badge=badge)
        if on_duty
        else _("You are off duty.")
    )
    lines.append(
        _("Salary: {multiplier}x UBI while on duty").format(
            multiplier=f"{multiplier.normalize():f}".rstrip("0").rstrip("."),
        )
    )
    if on_duty:
        lines.append(_("<Small>Spawn engine: /firetruck</>"))
    else:
        lines.append(_("<Small>Spawn engine: /firetruck (on duty only)</>"))
    lines.append(
        _("<Small>Type /fireduty to go off duty.</>")
        if on_duty
        else _("<Small>Type /fireduty to go on duty.</>")
    )
    return lines


async def _respond_to_fire_id(ctx: CommandContext, fire_id: int):
    incident = await respond_to_fire(ctx.character, fire_id)
    if incident is None:
        await ctx.reply(
            _("<Title>Respond</>\n\nNo active fire with id #{id}.").format(id=fire_id)
        )
        return
    place_name = incident.place or await place_for_coords(
        incident.x, incident.y, incident.z
    )
    place = _(" near {place}").format(place=place_name) if place_name else ""
    await ctx.reply(
        _(
            "<Title>Responding</>\n\n"
            "Claimed fire #{id}{place} ({cells} cells).\n"
            "<Small>Stay on scene — your response counts when the fire is out.</>"
        ).format(id=incident.id, place=place, cells=incident.peak_cells)
    )
