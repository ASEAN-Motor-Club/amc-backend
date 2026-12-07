import asyncio
import math
from typing import Optional

from django.core.cache import cache
from django.db.models import Exists, OuterRef
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from amc.command_framework import CommandContext, registry
from amc.events import (
    auto_starting_grid,
    setup_event,
    show_scheduled_event_results_popup,
    staggered_start,
)
from amc.models import BotInvocationLog, GameEvent, GameEventCharacter, ScheduledEvent
from amc.utils import countdown, format_in_local_tz

STAGGERED_START_DEFAULT_DELAY = 20.0  # matches amc.events.staggered_start's own default


async def resolve_stagger_delay(active_event, delay_arg) -> float:
    """Manual argument > scheduled event's configured delay > 20s default."""
    if delay_arg is not None:
        return float(delay_arg)
    scheduled_event = getattr(active_event, "scheduled_event", None)
    if scheduled_event is not None and scheduled_event.staggered_start_delay > 0:
        return float(scheduled_event.staggered_start_delay)
    return STAGGERED_START_DEFAULT_DELAY


@registry.register(
    "/staggered_start",
    description=gettext_lazy("Start event with staggered delay"),
    category="Events",
)
async def cmd_staggered_start(ctx: CommandContext, delay: int | None = None):
    active_event = await (
        GameEvent.objects.filter(
            Exists(
                GameEventCharacter.objects.filter(
                    game_event=OuterRef("pk"), character=ctx.character
                )
            )
        )
        .select_related("race_setup", "scheduled_event")
        # .afirst() over an empty queryset returns None, while .alatest() raises
        # GameEvent.DoesNotExist — that turned "you have not joined an event
        # yet" into a command traceback for the player who created it.
        .order_by("-last_updated")
        .afirst()
    )

    if not active_event:
        await ctx.reply(
            _("You are not in an active event. Join it from the Events tab first.")
        )
        return
    await staggered_start(
        ctx.http_client,
        ctx.http_client_mod,
        active_event,
        player_id=ctx.player.unique_id,
        delay=await resolve_stagger_delay(active_event, delay),
    )


@registry.register(
    "/auto_grid",
    description=gettext_lazy(
        "Automatically grid players for event "
        "(optionally by the id of a previous event, or 'last')"
    ),
    category="Events",
)
async def cmd_auto_grid(ctx: CommandContext, event_id: str | None = None):
    active_event = await (
        GameEvent.objects.filter(
            Exists(
                GameEventCharacter.objects.filter(
                    game_event=OuterRef("pk"), character=ctx.character
                )
            )
        )
        .select_related("race_setup")
        # See cmd_staggered_start: .alatest() raises on an empty queryset.
        .order_by("-last_updated")
        .afirst()
    )

    if not active_event:
        await ctx.reply(
            _("You are not in an active event. Join it from the Events tab first.")
        )
        return

    if not event_id:
        await auto_starting_grid(ctx.http_client_mod, active_event)
        return

    try:
        grid_order, previous, ranked = await resolve_grid_order(
            event_id, character=ctx.character
        )
        placed = await auto_starting_grid(
            ctx.http_client_mod, active_event, grid_order=grid_order
        )
    except ValueError as e:
        # Includes "None of the ranked drivers are in this event": answer in
        # chat instead of failing the command handler.
        await ctx.reply(str(e))
        return
    await ctx.reply(
        _("[GRID] {placed} of {ranked} classified finishers from #{event_id} are in this event.").format(
            placed=placed, ranked=ranked, event_id=previous.id
        )
    )


async def resolve_grid_order(event_id: str, character=None):
    """Player unique ids of a previous event's clean finishers, best rank first.

    ``event_id`` is the ``GameEvent`` id shown as ``#225`` in results and chat —
    the handle operators and players quote at each other. ``last``/``prev``
    instead uses the caller's own most recently finished event. Returns
    ``(unique_ids, game_event, classified_count)``; raises ValueError with a
    user-facing message when there is nothing to grid from.
    """
    if event_id.lower() in ("last", "prev"):
        previous = await _latest_finished_event(character)
    else:
        try:
            # Accept the form the embed and replies show ("Event #225").
            wanted_id = int(str(event_id).lstrip("#"))
        except ValueError:
            raise ValueError(
                _("Event id must be a number (e.g. /auto_grid 225), not {value}").format(
                    value=event_id
                )
            ) from None
        previous = await GameEvent.objects.select_related("race_setup").filter(
            pk=wanted_id
        ).afirst()
        if previous is None:
            raise ValueError(_("No event #{id}").format(id=wanted_id))
        if previous.state != 3:
            # Only a finished event has a final classification to grid by.
            raise ValueError(
                _("Event #{id} is not finished yet").format(id=wanted_id)
            )
    rows = [
        row
        async for row in GameEventCharacter.objects.filter(
            game_event=previous, finished=True, disqualified=False
        )
        .select_related("character", "character__player")
        .order_by("rank", "net_time")
    ]
    if not rows:
        raise ValueError(
            _(
                "Event #{id} has no classified finishers "
                "(every entry was disqualified or did not finish)"
            ).format(id=previous.id)
        )
    return [row.character.player.unique_id for row in rows], previous, len(rows)


async def _latest_finished_event(character):
    """The newest finished GameEvent the character took part in."""
    if character is None:
        raise ValueError("No character for 'last' — use an event id instead")
    participant = (
        await GameEventCharacter.objects.filter(
            character=character,
            game_event__state=3,
            game_event__race_setup__isnull=False,
        )
        .select_related("game_event", "game_event__race_setup")
        .order_by("-game_event__last_updated")
        .afirst()
    )
    if participant is None:
        raise ValueError("You have no finished event to grid from")
    return participant.game_event


@registry.register(
    "/results",
    description=gettext_lazy("See the results of active events"),
    category="Events",
)
async def cmd_results(ctx: CommandContext):
    active_event = (
        await ScheduledEvent.objects.filter_active_at(ctx.timestamp)
        .select_related("race_setup")
        .afirst()
    )
    if not active_event:
        await ctx.reply(_("No active events"))
        return
    await show_scheduled_event_results_popup(
        ctx.http_client_mod,
        active_event,
        character_guid=ctx.character.guid,
        player_id=str(ctx.player.unique_id),
    )


@registry.register(
    "/setup_event",
    description=gettext_lazy("Creates an event properly"),
    category="Events",
)
async def cmd_setup_event(ctx: CommandContext, event_id: Optional[int] = None):
    try:
        if event_id:
            scheduled_event = (
                await ScheduledEvent.objects.select_related("race_setup", "tt_class")
                .filter(race_setup__isnull=False)
                .aget(pk=event_id)
            )
        else:
            # No id: start the CURRENT ACTIVE event (window live right now).
            # Original SE system (Yuuka 2026-10-03): the rotation opens ONE
            # underground window per day, so the active pick is just "the
            # windowed race SE" — prefer the newest windowed race setup.
            base = ScheduledEvent.objects.filter(
                race_setup__isnull=False,
            ).filter_active_at(ctx.timestamp)
            scheduled_event = (
                await base.select_related("race_setup", "tt_class")
                .order_by("-start_time")
                .afirst()
            )
            if scheduled_event is None:
                await ctx.reply(_("No active events right now."))
                return

        event_setup = await setup_event(
            ctx.timestamp, ctx.player.unique_id, scheduled_event, ctx.http_client_mod
        )
        if not event_setup:
            await ctx.reply(_("There does not seem to be an active event."))
        else:
            # A silent success reads as "nothing happened" in game: the event
            # only shows up in the Events tab. Name it and say how to get in.
            await ctx.reply(
                _(
                    "Event is up: {name}. Open the Events tab and join it to race."
                ).format(name=scheduled_event.name)
            )
    except Exception as e:
        await ctx.reply(_("Failed to setup event: {error}").format(error=e))
        raise e

    await BotInvocationLog.objects.acreate(
        timestamp=ctx.timestamp, character=ctx.character, prompt="/setup_event"
    )


@registry.register(
    "/events",
    description=gettext_lazy("List current and upcoming scheduled events"),
    category="Events",
    featured=True,
)
async def cmd_events_list(ctx: CommandContext):
    # Only events whose window is live RIGHT NOW — the old version listed
    # everything with end_time in the future, a long stale list.
    events: list[str] = []
    # Original SE system behavior (Yuuka 2026-10-03): list EVERY windowed SE
    # with its own description. The rotation opens one underground window
    # per day, so the listing naturally shows today's event — no exclusion,
    # no mirrors.
    qs = ScheduledEvent.objects.filter_active_at(ctx.timestamp)
    async for event in qs.order_by("start_time"):
        start_txt = format_in_local_tz(event.start_time)
        end_txt = format_in_local_tz(event.end_time)
        events.append(
            _(
                "<Title>{name}</>\n"
                "Use <Highlight>/setup_event</> to start it\n"
                "<Secondary>{start} - {end}</>\n"
                "{description}"
            ).format(
                name=event.name,
                start=start_txt,
                end=end_txt,
                description=event.description_in_game or event.description,
            )
        )

    if not events:
        await ctx.reply(_("No active events right now."))
        return

    await ctx.reply(_("[EVENTS]\n\n{events}").format(events="\n\n".join(events)))


@registry.register(
    "/countdown",
    description=gettext_lazy("Initiate a 5 second countdown"),
    category="Events",
)
async def cmd_countdown(ctx: CommandContext):
    asyncio.create_task(
        countdown(ctx.http_client_mod, str(ctx.player.unique_id))
    )


REPAIR_COUNTDOWN_SECONDS = 5
REPAIR_COUNTDOWN_TICK_SECONDS = 1.0
# World units are centimetres: 200 units = 2 m of displacement since the
# countdown started before it counts as "you are moving".
REPAIR_MOVE_TOLERANCE_UNITS = 200.0


def _joined_event_guids(player_data) -> list[str]:
    """Live event join list from the mod's ``/players`` payload.

    A Lua empty table serializes as ``{}`` (dict), a populated one as a list,
    so both shapes are accepted.
    """
    raw = (player_data or {}).get("JoinedEventGuids") or ()
    if isinstance(raw, dict):
        return [str(guid) for guid in raw.values() if guid]
    return [str(guid) for guid in raw if guid]


def _player_location(player_data):
    """(x, y, z) from the mod payload, or None when the field is missing."""
    location = (player_data or {}).get("Location") or {}
    try:
        return (
            float(location["X"]),
            float(location["Y"]),
            float(location["Z"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _moved_units(start, current) -> float:
    return math.sqrt(sum((a - b) ** 2 for a, b in zip(start, current, strict=True)))


async def _live_event_for_player(ctx: CommandContext) -> str | None:
    """GUID of a live event this player is actually inside, else None.

    ``GameEvent`` rows are deliberately NOT the source of truth: they go stale
    (a crashed or restart-interrupted event keeps ``state < 3`` forever), so a
    DB row alone would hand out repairs outside an event. The ``/players``
    payload is the running game's own player state, and each joined GUID is
    re-checked against ``GET /events/<guid>`` so a vanished event cannot grant
    eligibility either.
    """
    from amc.mod_server import get_event_state, get_player

    player_data = await get_player(
        ctx.http_client_mod, str(ctx.player.unique_id), force_refresh=True
    )
    for event_guid in _joined_event_guids(player_data):
        try:
            if await get_event_state(ctx.http_client_mod, event_guid) is not None:
                return event_guid
        except Exception:  # noqa: BLE001, S112 — one bad GUID must not deny the others
            continue
    return None


async def _say_repair(session, player_id, message):
    """Company chat, not local chat: the repair call must reach the whole crew.

    EMTChatCategory: Normal=0, Announce=1, Company=2, Party=3, Event=4,
    WhisperIn=5, WhisperOut=6, SmallArea=7. Chat lines are PLAIN TEXT — the
    rich-text markup (<Bold>, <Title>, ...) only renders in popups.
    """
    from amc.mod_server import send_message_as_player

    CHAT_CATEGORY_COMPANY = 2
    await send_message_as_player(
        session, message, player_id, category=CHAT_CATEGORY_COMPANY
    )


def _repair_result_message(status, payload) -> str:
    if status == 200 and payload:
        parts = payload.get("parts") or {}
        repaired = parts.get("repaired") or 0
        damaged = parts.get("damaged") or 0
        failed = parts.get("failed") or 0
        message = _("Repaired {repaired} of {damaged} damaged parts.").format(
            repaired=repaired, damaged=damaged
        )
        if failed:
            message += _(" ({failed} part writes failed)").format(failed=failed)
        return message
    if status == 409:
        return _("No repair: you are not in a usable vehicle.")
    if status == 404:
        return _("No repair: the repair service is not available on this server.")
    return _("No repair: request failed (status {status}).").format(status=status)


async def _repair_after_countdown(ctx: CommandContext, event_guid: str, lock_key: str):
    """Hold the player still for 5 s, then repair; cancel on any movement."""
    from amc.mod_server import get_player, repair_player

    player_id = str(ctx.player.unique_id)
    try:
        player_data = await get_player(
            ctx.http_client_mod, player_id, force_refresh=True
        )
        start = _player_location(player_data)
        if start is None:
            await _say_repair(
                ctx.http_client_mod,
                player_id,
                _("Repair cancelled — position unknown."),
            )
            return

        for remaining in range(REPAIR_COUNTDOWN_SECONDS, 0, -1):
            await _say_repair(
                ctx.http_client_mod,
                player_id,
                _("Repair in {remaining}...").format(remaining=remaining),
            )
            await asyncio.sleep(REPAIR_COUNTDOWN_TICK_SECONDS)

            player_data = await get_player(
                ctx.http_client_mod, player_id, force_refresh=True
            )
            if player_data is None:
                return  # disconnected: nobody left to tell
            if event_guid not in _joined_event_guids(player_data):
                await _say_repair(
                    ctx.http_client_mod,
                    player_id,
                    _("Repair cancelled — you left the event."),
                )
                return
            current = _player_location(player_data)
            if current is None:
                await _say_repair(
                    ctx.http_client_mod,
                    player_id,
                    _("Repair cancelled — position unknown."),
                )
                return
            if _moved_units(start, current) > REPAIR_MOVE_TOLERANCE_UNITS:
                await _say_repair(
                    ctx.http_client_mod,
                    player_id,
                    _("Repair cancelled — you moved."),
                )
                return

        status, payload = await repair_player(ctx.http_client_mod, ctx.character.guid)
        await _say_repair(
            ctx.http_client_mod, player_id, _repair_result_message(status, payload)
        )
    except Exception as exc:  # noqa: BLE001 — a background task must not die silently
        print(f"/repair failed for {player_id}: {exc}")
        try:
            await _say_repair(
                ctx.http_client_mod, player_id, _("Repair failed — try again.")
            )
        except Exception:  # noqa: BLE001, S110 — best-effort notice
            pass
    finally:
        cache.delete(lock_key)


@registry.register(
    "/repair",
    description=gettext_lazy(
        "Repair your vehicle during an active event "
        "(5 second countdown, cancelled if you move)"
    ),
    category="Events",
)
async def cmd_repair(ctx: CommandContext):
    try:
        event_guid = await _live_event_for_player(ctx)
    except Exception as exc:  # noqa: BLE001 — mod/transport failure, degrade to a reply
        print(f"/repair eligibility check failed: {exc}")
        await ctx.reply(_("Repair: the service is unavailable right now."))
        return

    if event_guid is None:
        await ctx.reply(_("Repair: you must be in an active event to repair."))
        return

    lock_key = f"repair_countdown:{ctx.player.unique_id}"
    if not cache.add(lock_key, event_guid, timeout=REPAIR_COUNTDOWN_SECONDS + 30):
        await ctx.reply(_("Repair: a countdown is already running."))
        return

    asyncio.create_task(_repair_after_countdown(ctx, event_guid, lock_key))


@registry.register(
    "/racelegality",
    description=gettext_lazy(
        "Toggle the event you are in between legal and illegal "
        "(illegal races get start-line DQ, the 60s announcement and "
        "the star Wanted)"
    ),
    category="Events",
)
async def cmd_race_legality(ctx: CommandContext):
    # Available to everyone (Yuuka 2026-09-27: "make it available for
    # no admins too") — but only the event OWNER (or an admin) may
    # flip it, so random players can't sabotage other people's races.
    is_admin = bool(ctx.player_info and ctx.player_info.get("bIsAdmin"))

    event = await (
        GameEvent.objects.filter(
            Exists(
                GameEventCharacter.objects.filter(
                    game_event=OuterRef("pk"), character=ctx.character
                )
            ),
            state__lt=3,
        )
        # .alatest() raises GameEvent.DoesNotExist on an empty queryset, so the
        # "not inside an active event" reply below was unreachable.
        .order_by("-start_time")
        .afirst()
    )

    if not event:
        await ctx.reply(
            _("<Title>No event</>\nYou are not inside an active event.")
        )
        return

    if not is_admin and event.owner_id != ctx.character.id:
        await ctx.reply(
            _(
                "<Title>Not your event</>\nOnly the event owner can change its legality."
            )
        )
        return

    event.race_legality = "illegal" if event.race_legality != "illegal" else "legal"
    await event.asave(update_fields=["race_legality"])
    label = _("ILLEGAL") if event.race_legality == "illegal" else _("LEGAL")
    await ctx.reply(
        _("<Title>Race legality updated</>\n{name} is now <Highlight>{label}</>.").format(
            name=event.name, label=label
        )
    )
