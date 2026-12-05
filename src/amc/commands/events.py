import asyncio
from typing import Optional

from django.db.models import Exists, OuterRef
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
            "You are not in an active event. Join it from the Events tab first."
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
        "Automatically grid players for event (optionally by a previous event's hash)"
    ),
    category="Events",
)
async def cmd_auto_grid(ctx: CommandContext, hash_prefix: str | None = None):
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
            "You are not in an active event. Join it from the Events tab first."
        )
        return

    if not hash_prefix:
        await auto_starting_grid(ctx.http_client_mod, active_event)
        return

    try:
        grid_order, previous, ranked = await resolve_grid_order(hash_prefix)
    except ValueError as e:
        await ctx.reply(str(e))
        return

    placed = await auto_starting_grid(
        ctx.http_client_mod, active_event, grid_order=grid_order
    )
    await ctx.reply(
        f"[GRID] {placed} of {ranked} classified finishers from "
        f"#{previous.id} ({previous.guid[:8]}) are in this event."
    )


async def resolve_grid_order(hash_prefix: str):
    """Player unique ids of a previous event's clean finishers, best rank first.

    Returns ``(unique_ids, game_event, classified_count)``; raises ValueError
    with a user-facing message when the prefix is ambiguous or has no result.
    """
    matches = [
        event
        async for event in GameEvent.objects.filter(
            guid__istartswith=hash_prefix
        ).order_by("-last_updated")
    ]
    if not matches:
        raise ValueError(f"No event matches hash {hash_prefix.upper()}")
    # A guid is reused across GameEvent rows (the game re-creates the same event
    # id), so the most recently updated row is the run the caller means.
    previous = matches[0]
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
            f"#{previous.id} ({previous.guid[:8]}) has no classified finishers "
            f"(every entry was disqualified or did not finish)"
        )
    return [row.character.player.unique_id for row in rows], previous, len(rows)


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
        await ctx.reply("No active events")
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
                await ctx.reply("No active events right now.")
                return

        event_setup = await setup_event(
            ctx.timestamp, ctx.player.unique_id, scheduled_event, ctx.http_client_mod
        )
        if not event_setup:
            await ctx.reply("There does not seem to be an active event.")
        else:
            # A silent success reads as "nothing happened" in game: the event
            # only shows up in the Events tab. Name it and say how to get in.
            await ctx.reply(
                f"Event is up: {scheduled_event.name}. "
                "Open the Events tab and join it to race."
            )
    except Exception as e:
        await ctx.reply(f"Failed to setup event: {e}")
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
        events.append(f"""<Title>{event.name}</>
Use <Highlight>/setup_event</> to start it
<Secondary>{start_txt} - {end_txt}</>
{event.description_in_game or event.description}""")

    if not events:
        await ctx.reply("No active events right now.")
        return

    await ctx.reply(f"[EVENTS]\n\n{'\n\n'.join(events)}")


@registry.register(
    "/countdown",
    description=gettext_lazy("Initiate a 5 second countdown"),
    category="Events",
)
async def cmd_countdown(ctx: CommandContext):
    asyncio.create_task(
        countdown(ctx.http_client_mod, str(ctx.player.unique_id))
    )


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
            "<Title>No event</>\nYou are not inside an active event."
        )
        return

    if not is_admin and event.owner_id != ctx.character.id:
        await ctx.reply(
            "<Title>Not your event</>\nOnly the event owner can change its legality."
        )
        return

    event.race_legality = "illegal" if event.race_legality != "illegal" else "legal"
    await event.asave(update_fields=["race_legality"])
    label = "ILLEGAL" if event.race_legality == "illegal" else "LEGAL"
    await ctx.reply(
        f"<Title>Race legality updated</>\n"
        f"{event.name} is now <Highlight>{label}</>."
    )
