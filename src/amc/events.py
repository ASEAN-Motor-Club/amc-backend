import asyncio
import logging
import math
import random
import re
import uuid
from datetime import timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

import aiohttp
import discord
from django.conf import settings
from django.db.models import Exists, F, OuterRef, Prefetch, Window
from django.db.models.functions import RowNumber
from django.utils import timezone
from asgiref.sync import sync_to_async

from amc.config import (
    RESPECT_PER_CHECKPOINT,
    UNDERGROUND_CHAMPIONSHIP_NAME,
    underground_blood_money,
)
from amc.game_server import announce
from amc.grid_spline import compute_grid_slots, load_roads
from amc.heightmap import terrain_z_cm
from amc.mod_server import (
    send_message_as_player,
    show_popup,
    teleport_player,
    transfer_money,
)
from amc.models import (
    Character,
    GameEvent,
    GameEventCharacter,
    LapSectionTime,
    RaceSetup,
    ScheduledEvent,
    TTClass,
)
from amc.utils import skip_if_running
from amc_finance.services import check_treasury_floor, send_fund_to_player_wallet

logger = logging.getLogger("amc.events")


def generate_guid():
    """
    Generates a random GUID (UUID version 4).

    Returns:
        str: The generated GUID as a string.
    """
    return str(uuid.uuid4()).replace("-", "").upper()


async def setup_event(timestamp, player_id, scheduled_event, http_client_mod):
    async with http_client_mod.get("/events") as resp:
        events = (await resp.json()).get("data", [])
        for event in events:
            if event["OwnerCharacterId"]["UniqueNetId"] == str(player_id):
                raise Exception("You already have an active event")

    async with http_client_mod.get(f"/players/{player_id}") as resp:
        players = (await resp.json()).get("data", [])
        if not players:
            raise Exception("Player not found")
        player = players[0]

    event_type = getattr(scheduled_event, "event_type", 1) or 1

    # B2 rotation (Yuuka 2026-10-03): the class is decided at ROTATION time
    # and pinned onto the SE by the daily tick; /setup_event posts the
    # decided event — it NEVER rolls. A classless SE (non-underground or
    # un-rotated) stays classless and is never criminalized.
    # The IR name tag (" - IR - <HP>") is what the SSE hook parses back into
    # GameEvent.tt_class, arming the start-line DQ / wanted / police flow —
    # and it defeats the game's native-template name match (popup-override).
    tt_class = None
    if getattr(scheduled_event, "tt_class_id", None):
        tt_class = scheduled_event.tt_class
    if tt_class:
        event_name = f"{scheduled_event.name} - IR - {tt_class.max_hp}"
    else:
        event_name = scheduled_event.name

    data = {
        "EventGuid": generate_guid(),
        "EventName": event_name,
        "EventType": event_type,
        "OwnerCharacterId": {
            "CharacterGuid": player["CharacterGuid"].rjust(32, "0"),
            "UniqueNetId": str(player_id),
        },
    }

    race_setup = None
    if event_type == 1:
        # Copy before mutating — race_setup.config is the template's stored
        # dict (JSONField); rewriting waypoints in place would poison every
        # later reader of this instance (Location→Translation rename makes
        # the next Location lookup KeyError) and re-hash the stored setup.
        race_setup = dict(scheduled_event.race_setup.config)
        race_setup["Route"] = dict(race_setup["Route"])
        race_setup["Route"]["Waypoints"] = [
            {
                "Translation": waypoint["Location"],
                "Scale3D": waypoint["Scale3D"],
                "Rotation": waypoint["Rotation"],
            }
            for waypoint in race_setup["Route"]["Waypoints"]
        ]
        race_setup["VehicleKeys"] = []
        race_setup["EngineKeys"] = []
        data["RaceSetup"] = race_setup
    elif event_type == 2:
        data["CaptureTheFlagSetup"] = scheduled_event.capture_the_flag_setup.config

    # PRE-CREATE the GameEvent row BEFORE the POST (Yuuka 2026-10-18):
    # the game's ServerAddEvent hook echoes an EMPTY RaceSetup, and the SSE
    # handler hashes that empty config — the windowed SE match then finds
    # nothing and the row is born with scheduled_event=None and
    # race_legality="legal" (prod: GE 7511, an Underground event that never
    # got its wanted star; SE/legality are only attached on LATER upserts,
    # never re-stamped). Everything the row needs is known HERE — guid,
    # name, SE, setup, class pin, legality — so create it before the POST
    # and the add-hook upsert becomes a pure update. get_or_create keeps a
    # /setup_event retry from colliding on the guid unique index.
    from amc.handlers.events import _race_legality_for

    event_guid = data["EventGuid"]
    # _race_legality_for lazy-loads scheduled_event.championship — a sync
    # ORM query that raises SynchronousOnlyOperation when the SE arrives
    # without the FK preloaded (async caller context). Run it in a thread.
    race_legality = await sync_to_async(_race_legality_for)(scheduled_event)
    owner = await Character.objects.filter(
        player__unique_id=str(player_id),
        guid=player["CharacterGuid"],
    ).afirst()
    await GameEvent.objects.aget_or_create(
        guid=event_guid,
        defaults={
            "name": data["EventName"],
            "state": 1,
            "race_setup": scheduled_event.race_setup,
            "owner": owner,
            "scheduled_event": scheduled_event,
            "auto_created": False,
            "tt_class": tt_class,
            "race_legality": race_legality,
        },
    )

    # The row above is created before the POST so the add-hook upsert is a
    # pure update. If the mod rejects the POST, drop it here: otherwise a
    # retry (new guid) leaves an orphan row that crosscheck may resurrect as
    # a phantom event.
    failure = None
    try:
        async with http_client_mod.post("/events", json=data) as response:
            if response.status < 400:
                return True
            failure = f"HTTP {response.status}: {await response.text()}"
    except Exception as exc:
        failure = f"request failed: {exc}"

    await GameEvent.objects.filter(guid=event_guid).adelete()
    logger.error("setup_event: mod rejected event %s: %s", event_guid, failure[:1000])
    # Never surface the mod's raw Lua traceback to the player.
    raise Exception(
        "The game server could not create the event; please retry."
    ) from None


async def match_scheduled_event(name, race_setup):
    """Match a live game event to a ScheduledEvent.

    Primary: an open-window SE whose race_setup hash equals the event's —
    exact config match. Fallback: the IR-suffix name match. /setup_event
    posts "<SE name> - IR - <hp>", but key-shape drift between the stored
    template config (Location form) and the game's re-emission (Translation
    form, populated VehicleKeys) can defeat the hash even when the route is
    identical — observed live 2026-10 (Get the Priest SE 61, Swapped Cargo
    SE 65) which dropped the leaderboard link from the results embed.
    Player ad-hoc events never match: their names don't carry the IR
    suffix and no SE name is a full prefix of them.
    """
    if race_setup is not None:
        scheduled_event = await (
            ScheduledEvent.objects.filter(
                race_setup=race_setup,
                start_time__lte=timezone.now(),
                end_time__gte=timezone.now(),
            )
            .order_by("start_time")  # deterministic pick if several match
            .select_related("championship")
            .afirst()
        )
        if scheduled_event is not None:
            return scheduled_event

    ir_suffix = re.compile(r"^( - IR - \d+)?$")
    async for se in ScheduledEvent.objects.filter(
        start_time__lte=timezone.now(),
        end_time__gte=timezone.now(),
    ).order_by("start_time").select_related("championship"):
        if not se.name:
            continue
        remainder = name[len(se.name) :]
        if name.startswith(se.name) and ir_suffix.match(remainder):
            return se
    return None


async def process_event(event):
    transition = None
    race_setup = None
    if "RaceSetup" in event:
        race_setup_hash = RaceSetup.calculate_hash(event["RaceSetup"])
        race_setup, _ = await RaceSetup.objects.aget_or_create(
            hash=race_setup_hash,
            defaults={
                "config": event["RaceSetup"],
                "name": event["RaceSetup"].get("Route", {}).get("RouteName"),
            },
        )
    owner = await Character.objects.filter(
        player__unique_id=event["OwnerCharacterId"]["UniqueNetId"],
        guid=event["OwnerCharacterId"]["CharacterGuid"],
    ).afirst()

    scheduled_event = await match_scheduled_event(event["EventName"], race_setup)

    try:
        game_event = await (
            GameEvent.objects.filter(
                guid=event["EventGuid"],
                state__lte=event["State"],
            )
            .select_related("scheduled_event")
            .alatest("start_time")
        )

        if game_event.state != event["State"]:
            transition = (game_event.state, event["State"])

        game_event.state = event["State"]
        game_event.owner = owner
        game_event.race_setup = race_setup
        if not game_event.scheduled_event:
            game_event.scheduled_event = scheduled_event
        await game_event.asave()
    except GameEvent.DoesNotExist:
        try:
            # TODO: Refactor, use the above query as the existing_event
            existing_event = await (
                GameEvent.objects.filter(
                    guid=event["EventGuid"],
                    discord_message_id__isnull=False,
                )
                .exclude(
                    Exists(
                        GameEventCharacter.objects.filter(
                            game_event=OuterRef("pk"), finished=True
                        )
                    )
                )
                .alatest("last_updated")
            )
            discord_message_id = existing_event.discord_message_id
        except GameEvent.DoesNotExist:
            discord_message_id = None

        game_event = await GameEvent.objects.acreate(
            guid=event["EventGuid"],
            name=event["EventName"],
            state=event["State"],
            race_setup=race_setup,
            discord_message_id=discord_message_id,
            owner=owner,
            scheduled_event=scheduled_event,
        )

    async def process_player(player_info):
        character, *_ = await Character.objects.aget_or_create_character_player(
            player_info["PlayerName"],
            int(player_info["CharacterId"]["UniqueNetId"]),
            character_guid=player_info["CharacterId"]["CharacterGuid"],
        )
        player_finished = await GameEventCharacter.objects.filter(
            character=character, game_event=game_event, finished=True
        ).aexists()
        if player_finished:
            # Do not update finished players
            return

        defaults = {
            "last_section_total_time_seconds": player_info[
                "LastSectionTotalTimeSeconds"
            ],
            "section_index": player_info["SectionIndex"],
            "best_lap_time": player_info["BestLapTime"],
            "rank": player_info["Rank"],
            "laps": player_info["Laps"],
            "finished": player_info["bFinished"],
            "disqualified": player_info["bDisqualified"],
            "lap_times": list(player_info["LapTimes"]),
        }
        if game_event.state < 2:
            defaults = {
                **defaults,
                "wrong_vehicle": player_info["bWrongVehicle"],
                "wrong_engine": player_info["bWrongEngine"],
            }
        if (
            game_event.state == 2
            and player_info["SectionIndex"] == 0
            and player_info["Laps"] == 1
        ):
            # There's a bug where the first section is a big number
            if player_info["LastSectionTotalTimeSeconds"] < 10_000_000:
                defaults["first_section_total_time_seconds"] = player_info[
                    "LastSectionTotalTimeSeconds"
                ]
            else:
                defaults["first_section_total_time_seconds"] = 0

        game_event_character, _ = await GameEventCharacter.objects.aupdate_or_create(
            character=character,
            game_event=game_event,
            defaults=defaults,
            create_defaults={
                **defaults,
                "wrong_vehicle": player_info["bWrongVehicle"],
                "wrong_engine": player_info["bWrongEngine"],
            },
        )

        if (
            game_event.state >= 2
            and game_event_character.section_index >= 0
            and game_event_character.laps >= 1
        ):
            laps = game_event_character.laps - 1
            section_index = game_event_character.section_index
            await LapSectionTime.objects.aupdate_or_create(
                game_event_character=game_event_character,
                section_index=section_index,
                lap=laps,
                defaults={
                    "total_time_seconds": game_event_character.last_section_total_time_seconds,
                    "rank": game_event_character.rank,
                },
            )

        return game_event_character

    await asyncio.gather(
        *[process_player(player_info) for player_info in event["Players"]]
    )

    return game_event, transition, scheduled_event


def format_time(total_seconds: float) -> str:
    if total_seconds is None or total_seconds < 0:
        return "-"
    """Converts seconds (float) into MM:SS.sss format.

  Args:
    total_seconds: The total number of seconds as a float.

  Returns:
    A string representing the time in MM:SS.sss format.
  """
    if total_seconds is None:
        # Participants without any section crossing have a NULL net time —
        # render a dash instead of crashing the popup build.
        return "-"
    if not isinstance(total_seconds, (int, float)):
        raise TypeError("Input must be a number (int or float).")
    if total_seconds < 0:
        raise ValueError("Input seconds cannot be negative.")

    minutes = int(total_seconds // 60)
    seconds = total_seconds % 60

    # Format minutes to always have two digits
    formatted_minutes = f"{minutes:02d}"

    # Format seconds to have two digits for the integer part
    # and three digits for the fractional part
    formatted_seconds = f"{seconds:06.3f}"  # 06.3f ensures XX.YYY format

    return f"{formatted_minutes}:{formatted_seconds}"


def format_lap(seconds):
    """Lap time for display; '-' when no lap was recorded."""
    if seconds is None or seconds <= 0:
        return "-"
    return format_time(seconds)


def participant_lap_segment(participant):
    """' BL <best> LL <last>' suffix for Discord participant lines.

    Empty string when the participant recorded no laps, so sprint and
    time-trial lines stay byte-identical to the legacy format.
    """
    laps = participant.lap_times or []
    best = format_lap(participant.best_lap_time)
    last = format_lap(laps[-1]) if laps else "-"
    if best == "-" and last == "-":
        return ""
    return f" BL {best} LL {last}"


def _lap_breakdown_lines(participants):
    """Per-lap performance breakdown rendered under the results table.

    One row per recorded lap per participant: lap number, lap time, delta
    to the participant's own best lap ("BEST" on the fastest), and the
    position that lap achieved among all participants' same-index laps
    (so a driver can see which lap lost them the race).  The section is
    omitted entirely when nobody recorded a lap, so sprint / time-trial
    popups stay byte-identical to the legacy layout.

    Display-side sentinel filter: boot-age values can leak into
    ``lap_times`` via the game's own start snapshots (live evidence
    2026-09-05: 6329.98 as a first entry) and are never real laps — a
    single lap above 600s is not renderable on any current route.
    """
    def display_laps(participant):
        return [t for t in (participant.lap_times or []) if 0 < t <= 600]

    blocks = []  # (participant, laps) for everyone with at least one lap
    per_lap_laps = []  # per_lap_laps[i] = lap-i times across participants
    for participant in participants:
        laps = display_laps(participant)
        if not laps:
            continue
        blocks.append((participant, laps))
        for i, t in enumerate(laps):
            if len(per_lap_laps) <= i:
                per_lap_laps.append([])
            per_lap_laps[i].append(t)

    if not blocks:
        return []

    def lap_position(i, t):
        if len(per_lap_laps[i]) <= 1:
            return ""
        faster = sum(1 for other in per_lap_laps[i] if other < t)
        return f"P{faster + 1}"

    lines = ["", "<Title>Lap breakdown</>"]
    for participant, laps in blocks:
        best = min(laps)
        lines.append(f"<Bold>{participant.character.name.ljust(16)}</>")
        for i, t in enumerate(laps):
            marker = "BEST" if t == best else f"+{t - best:.3f}"
            position = lap_position(i, t)
            suffix = f"  {position}" if position else ""
            lines.append(f"  L{i + 1}  {t:>9.3f}s  {marker:>9}{suffix}")
    return lines


def print_results(participants):
    def best_lap(participant):
        return format_lap(participant.best_lap_time)

    def last_lap(participant):
        laps = participant.lap_times or []
        return format_lap(laps[-1]) if laps else "-"

    # Lap columns only appear when at least one participant recorded a lap
    # (multi-lap events). Sprint / time-trial popups keep the legacy layout.
    show_laps = any(
        (p.best_lap_time or 0) > 0 or p.lap_times for p in participants
    )

    def print_result(participant, rank):
        flags = []
        if not participant.finished:
            flags.append("DNF")
        if participant.wrong_engine:
            flags.append("ENGINE")
        if participant.wrong_vehicle:
            flags.append("VEHICLE")

        flags = ", ".join(flags)
        line = f"#{str(rank).zfill(2)}: <Bold>{participant.character.name.ljust(16)}</> {format_time(participant.net_time).ljust(14)}"
        if show_laps:
            line += f" BL {best_lap(participant).ljust(9)} LL {last_lap(participant).ljust(9)}"
        line += f" <Warning>{flags}</>"
        return line

    lines = [
        print_result(participant, rank)
        for rank, participant in enumerate(participants, start=1)
    ]
    lines += _lap_breakdown_lines(participants)
    return "\n".join(lines)


async def show_results_popup(
    http_client, participants, player_id=None, character_guid=None
):
    message = f"<Title>Results</>\n\n{print_results(participants)}"
    if player_id is not None or character_guid is not None:
        await show_popup(
            http_client, message, player_id=player_id, character_guid=character_guid
        )
        return

    for participant in participants:
        await show_popup(
            http_client,
            message,
            character_guid=participant.character.guid,
        )


async def show_scheduled_event_results_popup(
    http_client, scheduled_event, player_id=None, character_guid=None
):
    participants = [
        p
        async for p in GameEventCharacter.objects.results_for_scheduled_event(
            scheduled_event
        )
    ]
    await show_results_popup(
        http_client, participants, player_id=player_id, character_guid=character_guid
    )


@skip_if_running
async def monitor_events(ctx, http_client):
    discord_client = ctx.get("discord_client")
    events_cog = discord_client.get_cog("EventsCog") if discord_client else None

    try:
        async with http_client.get("/events") as resp:
            events = (await resp.json()).get("data", [])
            results = await asyncio.gather(*[process_event(event) for event in events])

            for game_event, transition, scheduled_event in results:
                if transition == (2, 3):  # Finished
                    participants = [
                        p
                        async for p in (
                            GameEventCharacter.objects.select_related(
                                "character", "character__player"
                            ).filter(
                                game_event=game_event,
                            )
                        )
                    ]
                    await show_results_popup(http_client, participants)
                    try:
                        if (
                            scheduled_event
                            and events_cog
                            and hasattr(events_cog, "update_scheduled_event_embed")
                        ):
                            loop = asyncio.get_running_loop()
                            loop.run_in_executor(
                                None,
                                lambda: asyncio.run_coroutine_threadsafe(
                                    events_cog.update_scheduled_event_embed(
                                        scheduled_event.id
                                    ),
                                    discord_client.loop,
                                ),
                            )
                    except Exception as e:
                        print(f"Failed to update scheduled event embed: {e}")

    except Exception:
        pass


def create_event_embed(game_event):
    """Displays the event information in an embed."""

    race_setup = game_event.race_setup
    url = f"https://api.aseanmotorclub.com/race_setups/{race_setup.hash}/"
    track_editor_link = (
        f"https://www.aseanmotorclub.com/track?uri={quote(url, safe='')}"
    )
    embed = discord.Embed(
        title=f"🏁 Event: {game_event.name}",
        color=discord.Color.blue(),  # You can choose any color
        url=track_editor_link,
    )

    embed.add_field(name="🔀 Route", value=str(race_setup), inline=False)

    if game_event.scheduled_event is not None:
        embed.add_field(
            name="🕒 Results",
            value=f"https://www.aseanmotorclub.com/championship?event={game_event.scheduled_event.id}",
            inline=False,
        )

    if race_setup.vehicles:
        embed.add_field(
            name="Vehicles", value=", ".join(race_setup.vehicles), inline=False
        )
    if race_setup.engines:
        embed.add_field(
            name="Engines", value=", ".join(race_setup.engines), inline=False
        )

    participant_list_str = ""
    for rank, participant in enumerate(game_event.participants.all(), start=1):
        try:
            if participant.finished:
                progress_str = format_time(participant.net_time)
            else:
                total_laps = max(race_setup.num_laps, 1)
                total_waypoints = race_setup.num_sections

                if race_setup.num_laps == 0:
                    total_waypoints = total_waypoints - 1

                progress_percentage = 0.0
                if total_waypoints > 0:
                    progress_percentage = (
                        100.0 * max(participant.laps - 1, 0) / total_laps
                    )
                    progress_percentage += (
                        100.0
                        * max(participant.section_index, 0)
                        / float(total_waypoints)
                        / total_laps
                    )
                if race_setup.num_laps > 0:
                    progress_str = f"{participant.laps}/{race_setup.num_laps} Laps - {progress_percentage:.1f}%"
                else:
                    progress_str = f"{progress_percentage:.1f}%"

            participant_line = f"{rank}. {participant.character.name} ({progress_str})"
            participant_line += participant_lap_segment(participant)

            if participant.wrong_vehicle:
                participant_line += " [Wrong Vehicle]"
            if participant.wrong_engine:
                participant_line += " [Wrong Engine]"

            participant_list_str += f"{participant_line}\n"
        except Exception as e:
            print(f"Failed to display participant: {e}")

    embed.add_field(
        name="👥 Participants", value=participant_list_str.strip(), inline=False
    )

    # You can add more fields from the 'event' dictionary if needed
    match game_event.state:
        case 1:
            state_str = "Ready"
        case 2:
            state_str = "In Progress"
        case 3:
            state_str = "Finished"
        case 0:
            state_str = "Not Ready"
        case _:
            state_str = "Unknown"
    embed.set_footer(text=f"Status: {state_str} • Event #{game_event.id}")

    return embed


async def send_event_embed(game_event, channel):
    embed = create_event_embed(game_event)

    ## Create embed
    if game_event.discord_message_id is None:
        message = await channel.send("", embed=embed)
        game_event.discord_message_id = message.id
        await game_event.asave(update_fields=["discord_message_id"])
    else:
        try:
            message = await channel.fetch_message(game_event.discord_message_id)
            await message.edit(content="", embed=embed)
        except discord.NotFound:
            message = await channel.send("", embed=embed)
            game_event.discord_message_id = message.id
            await game_event.asave(update_fields=["discord_message_id"])


@skip_if_running
async def send_event_embeds(ctx):
    http_client = ctx.get("http_client_mod")
    discord_client = ctx.get("discord_client")
    if not discord_client:
        return
    if not isinstance(discord_client.loop, asyncio.AbstractEventLoop):
        return
    if not discord_client.is_ready():
        await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(
                discord_client.wait_until_ready(), discord_client.loop
            )
        )
    channel = discord_client.get_channel(settings.DISCORD_EVENTS_CHANNEL_ID)

    try:
        async with http_client.get("/events") as resp:
            if resp.status != 200:
                return
            events = (await resp.json()).get("data", [])
    except aiohttp.ClientConnectorError:
        return

    event_guids = [event["EventGuid"] for event in events]
    qs = (
        GameEvent.objects.select_related("race_setup", "scheduled_event")
        .prefetch_related(
            Prefetch(
                "participants",
                queryset=GameEventCharacter.objects.select_related("character"),
            )
        )
        .annotate(
            rank=Window(
                expression=RowNumber(),
                partition_by=[F("guid")],
                order_by=[F("last_updated").desc()],
            )
        )
        .filter(rank=1, guid__in=event_guids)
    )

    # Also include recently-finished events that still have an embed to refresh.
    # Once the mod server removes a finished event from /events, the main query
    # above won't pick it up.  Grab any event with a discord_message_id that was
    # updated in the last 10 minutes so the embed shows final results.
    recently_finished_qs = (
        GameEvent.objects.select_related("race_setup", "scheduled_event")
        .prefetch_related(
            Prefetch(
                "participants",
                queryset=GameEventCharacter.objects.select_related("character"),
            )
        )
        .annotate(
            rank=Window(
                expression=RowNumber(),
                partition_by=[F("guid")],
                order_by=[F("last_updated").desc()],
            )
        )
        .filter(
            rank=1,
            discord_message_id__isnull=False,
            state=3,
            last_updated__gte=timezone.now() - timedelta(minutes=10),
        )
        .exclude(guid__in=event_guids)
    )

    async for game_event in qs:
        asyncio.run_coroutine_threadsafe(
            send_event_embed(game_event, channel), discord_client.loop
        )

    async for game_event in recently_finished_qs:
        asyncio.run_coroutine_threadsafe(
            send_event_embed(game_event, channel), discord_client.loop
        )

    # Remove expired embeds

    expired_discord_message_ids = list(
        set(
            [
                discord_message_id
                async for discord_message_id in (
                    GameEvent.objects.filter(
                        discord_message_id__isnull=False,
                        last_updated__gte=timezone.now() - timedelta(days=7),
                    )
                    .exclude(
                        Exists(
                            GameEventCharacter.objects.filter(
                                game_event=OuterRef("pk"), finished=True
                            )
                        )
                    )
                    .difference(qs)
                    .order_by("-last_updated")
                    .values_list("discord_message_id", flat=True)
                )[:50]
            ]
        )
    )

    async def delete_expired_messages(mIds):
        expired_discord_messages = [discord.Object(id=str(mId)) for mId in mIds]
        if expired_discord_messages:
            try:
                await GameEvent.objects.filter(discord_message_id__in=mIds).aupdate(
                    discord_message_id=None
                )
                await channel.delete_messages(expired_discord_messages)
            except Exception as e:
                print(f"Failed to delete {mIds}: {e}", flush=True)

    async def delete_unattached_embeds():
        to_delete = []
        async for m in channel.history(limit=20):
            if not (await GameEvent.objects.filter(discord_message_id=m.id).aexists()):
                to_delete.append(m)
        await channel.delete_messages(to_delete)

    asyncio.run_coroutine_threadsafe(
        delete_expired_messages(expired_discord_message_ids), discord_client.loop
    )
    asyncio.run_coroutine_threadsafe(delete_unattached_embeds(), discord_client.loop)


async def staggered_start(
    http_client_game, http_client_mod, game_event, player_id=None, delay=20.0
):
    async with http_client_mod.get(f"/events/{game_event.guid}") as resp:
        events = (await resp.json()).get("data", [])

    if not events:
        raise Exception("Event not found")
    event = events[0]

    if event["State"] != 1:
        raise Exception("Event is not in Ready state")

    participants = [player_info for player_info in event["Players"]]
    line_up_message = f"<Title>Staggered Start Line Up</>\n\nThe event will start in 30 seconds!\nYour time will only be counted when you cross the starting line\n<Secondary>Delay between participants = {delay} seconds</>\n<Announce>ONLY start when your name is called!!</>\n\n"
    line_up_message += "\n".join(
        [
            f"{idx}. {player_info['PlayerName']}"
            for idx, player_info in enumerate(participants, start=1)
        ]
    )
    for player_info in participants:
        await show_popup(
            http_client_mod,
            line_up_message,
            player_id=player_info["CharacterId"]["UniqueNetId"],
        )

    await announce(
        "The event is starting in 30 seconds!",
        http_client_game,
    )
    await asyncio.sleep(30.0)  # in-game countdown

    await announce(
        "The event is starting starting!",
        http_client_game,
    )

    await http_client_mod.post(
        f"/events/{event['EventGuid']}/state",
        json={
            "State": 2,
        },
    )

    await asyncio.sleep(5.0)  # in-game countdown

    for player_info in participants:
        await asyncio.sleep(delay)
        await asyncio.gather(
            announce(
                f"{player_info['PlayerName']} GO!!!",
                http_client_game,
            ),
            send_message_as_player(
                http_client_mod,
                "GO!!!",
                player_info["CharacterId"]["UniqueNetId"],
                category=7,
            ),
        )


def _rotate_vector_by_quaternion(vector, quat):
    """
    Rotates a 3D vector by a quaternion.

    Args:
        vector (dict): The vector to rotate {'x': float, 'y': float, 'z': float}.
        quat (dict): The quaternion for rotation {'w': float, 'x': float, 'y': float, 'z': float}.

    Returns:
        dict: The rotated vector.
    """
    # Normalize the quaternion to be safe
    q_mag = math.sqrt(quat["W"] ** 2 + quat["X"] ** 2 + quat["Y"] ** 2 + quat["Z"] ** 2)
    if q_mag == 0:
        return vector  # Avoid division by zero
    qw, qx, qy, qz = (
        quat["W"] / q_mag,
        quat["X"] / q_mag,
        quat["Y"] / q_mag,
        quat["Z"] / q_mag,
    )

    # Hamilton product: q * v * q_conjugate
    # First, q * v
    w_res = -qx * vector["X"] - qy * vector["Y"] - qz * vector["Z"]
    x_res = qw * vector["X"] + qy * vector["Z"] - qz * vector["Y"]
    y_res = qw * vector["Y"] - qx * vector["Z"] + qz * vector["X"]
    z_res = qw * vector["Z"] + qx * vector["Y"] - qy * vector["X"]

    # Then, (q * v) * q_conjugate
    final_x = w_res * -qx + x_res * qw + y_res * -qz - z_res * -qy
    final_y = w_res * -qy - x_res * -qz + y_res * qw + z_res * -qx
    final_z = w_res * -qz + x_res * -qy - y_res * -qx + z_res * qw

    return {"X": final_x, "Y": final_y, "Z": final_z}


# Below this the waypoint pair says nothing about travel direction (a start and
# first checkpoint drawn on top of each other).
MIN_ROUTE_DIRECTION_CM = 200.0


def _race_direction(waypoints, start_quat):
    """World-space direction the race travels away from the start line.

    Waypoint 0 is the start line and waypoint 1 the next checkpoint, in race
    order — the same ordering the game itself uses for ``SectionIndex``
    progress. The start line's own ``Rotation`` is NOT reliable for this: across
    the staging race setups it disagrees with the waypoint order on ~44% of
    routes (the stored quaternion often points back along the drawn spline), so
    trusting it lays the grid out ahead of the line with every car facing the
    wrong way.

    Falls back to the quaternion when the setup has fewer than two waypoints or
    they sit closer together than :data:`MIN_ROUTE_DIRECTION_CM`.
    """
    quat_forward = _rotate_vector_by_quaternion({"X": -1, "Y": 0, "Z": 0}, start_quat)
    if len(waypoints or []) >= 2:
        start, nxt = waypoints[0].get("Location"), waypoints[1].get("Location")
        if start and nxt:
            dx, dy = nxt["X"] - start["X"], nxt["Y"] - start["Y"]
            length = math.hypot(dx, dy)
            if length >= MIN_ROUTE_DIRECTION_CM:
                direction = {"X": dx / length, "Y": dy / length, "Z": 0.0}
                dot = (
                    quat_forward["X"] * direction["X"]
                    + quat_forward["Y"] * direction["Y"]
                )
                if dot < 0:
                    logger.info(
                        "start-line rotation points %.0f deg off the route; "
                        "using the waypoint direction",
                        math.degrees(math.acos(max(-1.0, min(1.0, dot)))),
                    )
                return direction
    return quat_forward


async def auto_starting_grid(http_client_mod, game_event, grid_order=None):
    """Teleport the event's players onto the starting grid.

    ``grid_order`` (optional) is a list of player unique ids, best first — used
    for "grid by previous result". Only those drivers are placed, in that order;
    anyone else in the event keeps whatever position they already have. Returns
    how many cars were gridded.
    """
    async with http_client_mod.get(f"/events/{game_event.guid}") as resp:
        events = (await resp.json()).get("data", [])

    if not events:
        raise Exception("Event not found")
    event = events[0]

    if event["State"] != 1:
        raise Exception("Event is not in Ready state")

    participants = [player_info for player_info in event["Players"]]

    if grid_order is not None:
        by_player_id = {
            str(player_info["CharacterId"]["UniqueNetId"]): player_info
            for player_info in participants
        }
        participants = [
            by_player_id[ranked_id]
            for ranked_id in (str(player_id) for player_id in grid_order)
            if ranked_id in by_player_id
        ]
        if not participants:
            raise ValueError("None of the ranked drivers are in this event")

    config = {
        "lateral_spacing": game_event.race_setup.lateral_spacing,
        "longitudinal_spacing": game_event.race_setup.longitudinal_spacing,
        "initial_offset": game_event.race_setup.initial_offset,
        "pole_side": "right" if game_event.race_setup.pole_side_right else "left",
        "reverse_starting_direction": game_event.race_setup.reverse_starting_direction,
    }
    starting_point = game_event.race_setup.waypoints[0]
    start_pos = starting_point["Location"]
    start_quat = starting_point["Rotation"]
    lateral_spacing = int(config.get("lateral_spacing", 600))
    longitudinal_spacing = int(config.get("longitudinal_spacing", 1000))
    initial_offset = int(config.get("initial_offset", 1000))
    pole_side = str(config.get("pole_side", "right"))

    # The grid follows the road the start line sits on, so cars stay on the
    # centreline through a curved start section instead of stacking in a
    # straight line off the road.
    forward_vec = _race_direction(game_event.race_setup.waypoints, start_quat)
    roads = await asyncio.to_thread(load_roads)
    slots = compute_grid_slots(
        (start_pos["X"], start_pos["Y"], start_pos["Z"]),
        (forward_vec["X"], forward_vec["Y"], forward_vec["Z"]),
        len(participants),
        lateral_spacing=lateral_spacing,
        longitudinal_spacing=longitudinal_spacing,
        initial_offset=initial_offset,
        pole_side_right=pole_side == "right",
        reverse_starting_direction=bool(
            config.get("reverse_starting_direction", False)
        ),
        roads=roads,
        ground_z=terrain_z_cm,
    )

    for player_info, slot in zip(participants, slots):
        await asyncio.sleep(0.2)
        await teleport_player(
            http_client_mod,
            player_info["CharacterId"]["UniqueNetId"],
            {"X": slot.x, "Y": slot.y, "Z": slot.z},
            {"Roll": 0, "Pitch": 0, "Yaw": slot.yaw},
        )
    return len(slots)


def _underground_description(tt_class, checkpoints: int, allowed: list[str]) -> str:
    """Class-specific requirements text (written onto the active SE by
    the daily rotation tick — description IS what /events shows)."""
    from amc.config import BLOOD_MONEY_PER_CHECKPOINT

    allowed = allowed or []
    first = checkpoints * BLOOD_MONEY_PER_CHECKPOINT
    flat = underground_blood_money(checkpoints, 5)
    allowed_text = (
        f"{' & '.join(allowed)} vehicles only" if allowed else "any vehicle type"
    )
    lines = [
        f"Underground street race — {tt_class.name}: max {tt_class.max_hp} HP, "
        f"vanilla tires only, {allowed_text}."
    ]
    if BLOOD_MONEY_PER_CHECKPOINT > 0:
        lines.append(
            f"Blood Money: 1st {first} → halves each place → flat {flat} from 5th on. "
            f"Respect: {checkpoints * RESPECT_PER_CHECKPOINT}."
        )
    else:
        # Rate 0 = payouts disabled pending community discussion.
        lines.append(f"Respect: {checkpoints * RESPECT_PER_CHECKPOINT}.")
    return "\n".join(lines)


@skip_if_running
async def pay_underground_rotation_rewards(ctx, live_guids: set[str] | None):
    """Rotation-end Blood Money / Respect payout (Yuuka 2026-09-29).

    An underground event that is no longer live in-game and not yet paid
    settles exactly once: every participant who actually raced (laps > 0)
    gets Blood Money by finish position (halving ladder, flattened from
    5th) plus Respect (rate 0 today). Idempotent via GameEvent.rewards_paid.
    """
    http_client_mod = ctx["http_client_mod"]
    unpaid = GameEvent.objects.filter(
        rewards_paid=False,
        scheduled_event__championship__name=UNDERGROUND_CHAMPIONSHIP_NAME,
    ).select_related("scheduled_event", "scheduled_event__tt_class", "race_setup")
    async for game_event in unpaid:
        if live_guids is not None and game_event.guid in live_guids:
            continue
        # Claim the row FIRST — a single writer settles the payout.
        claimed = await GameEvent.objects.filter(
            pk=game_event.pk, rewards_paid=False
        ).aupdate(rewards_paid=True)
        if not claimed:
            continue
        checkpoints = len(
            (game_event.race_setup.config.get("Route", {}).get("Waypoints")) or []
        ) if game_event.race_setup else 0
        racers = (
            game_event.participants.filter(laps__gt=0)
            .select_related("character")
            .order_by(
                "-finished",
                F("net_time").asc(nulls_last=True),
                "-laps",
                "-section_index",
            )
        )
        position = 0
        paid, failed = [], []
        async for row in racers:
            position += 1
            amount = underground_blood_money(checkpoints, position)
            character = row.character
            try:
                if amount > 0:
                    # Treasury-funded: the government loses the money. Skip
                    # BOTH the game transfer and the ledger entry when the
                    # Treasury Fund would breach its floor (same pattern as
                    # subsidise_player) — no payout from thin air.
                    if not await check_treasury_floor(amount):
                        failed.append(
                            f"{character.name}=P{position}:{amount}:treasury"
                        )
                        print(
                            f"Underground payout: treasury at floor, skipping "
                            f"{character.name} ({game_event.name} P{position})"
                        )
                    else:
                        await transfer_money(
                            http_client_mod,
                            amount,
                            f"Blood Money — {game_event.name} (P{position})",
                            str(character.player_id),
                        )
                        # Ledger: Dr Treasury Expenses / Cr Treasury Fund.
                        await send_fund_to_player_wallet(
                            amount,
                            character,
                            f"Blood Money — {game_event.name} (P{position})",
                        )
                if RESPECT_PER_CHECKPOINT > 0:
                    respect_amount = checkpoints * RESPECT_PER_CHECKPOINT
                    character.respect = (character.respect or 0) + respect_amount
                    # Criminal-level pipe (Yuuka 2026-09-30): underground
                    # respect feeds the criminal score too — the rap sheet
                    # counts the race, the level derives live from the
                    # score (same F-expression accrual as illicit
                    # deliveries in special_cargo).
                    character.criminal_score = F("criminal_score") + respect_amount
                    await character.asave(update_fields=["respect", "criminal_score"])
                paid.append(f"{character.name}=P{position}:{amount}")
            except Exception as e:
                # Per-racer containment: one failed transfer never blocks
                # the rest. The event stays marked paid (no double-pay on
                # retries) and the miss is logged loudly.
                failed.append(f"{character.name}=P{position}:{amount}")
                print(
                    f"Underground payout: transfer FAILED for {character.name} "
                    f"({game_event.name} P{position}, {amount}): {e}"
                )
        print(
            f"Underground payout: {game_event.name} ({game_event.guid}) "
            f"C={checkpoints} paid=[{', '.join(paid)}] failed=[{', '.join(failed)}]"
        )


def _rotation_reset(now):
    """The 08:00 (+07) reset boundary covering `now`: the reset currently in
    progress starts at 08:00 (+07); the next one is +24h. Cron fires at
    08:00:15 server-local, so ticks land just after the boundary. 08:00
    (Yuuka 2026-10-02: "make it 30 minutes less") sits BEFORE the daily
    08:30 server restart, so the restart no longer eats the post."""
    tz = ZoneInfo("Asia/Bangkok")
    local = now.astimezone(tz).replace(second=0, microsecond=0)
    boundary = local.replace(hour=8, minute=0)
    if local < boundary:
        boundary -= timedelta(days=1)
    return boundary


# Underground HP grid (Yuuka 2026-10-12): the rotation walks multiples of
# 10 inside the band; the next value must differ from the previous posted
# one by at least _HP_GRID_MIN_DIFF (kills 110→120-style bland steps) but
# is otherwise an UNBOUNDED jump — 110 → 420 can happen.
HP_GRID_MIN = 110
HP_GRID_MAX = 620
HP_GRID_STEP = 10
HP_GRID_MIN_DIFF = 30


async def _roll_grid_tt_class() -> TTClass | None:
    """Pick today's underground HP class by the grid-walk rule.

    prev = the most recent classed underground-championship GameEvent
    (sticky state from history, never from SE rows — the daily post uses
    the template SE directly and mod-created events never mirror into
    instance SEs). First-ever run starts at the grid floor. The drawn
    value is get-or-created as a real TTClass row so the posted name tag
    ("… - IR - <hp>") parses back and start-line DQ / wanted enforcement
    arm; a value with no row would silently unclass the event.
    """
    prev = (
        await GameEvent.objects.filter(
            tt_class__isnull=False,
            scheduled_event__championship__name=UNDERGROUND_CHAMPIONSHIP_NAME,
        )
        .select_related("tt_class")
        .order_by("-last_updated")
        .afirst()
    )
    prev_hp = prev.tt_class.max_hp if prev else None
    if prev_hp is None:
        hp = HP_GRID_MIN
    else:
        candidates = [
            hp
            for hp in range(HP_GRID_MIN, HP_GRID_MAX + 1, HP_GRID_STEP)
            if abs(hp - prev_hp) >= HP_GRID_MIN_DIFF
        ]
        if not candidates:  # unreachable on this grid; keep the floor
            hp = HP_GRID_MIN
        else:
            hp = random.choice(candidates)
    return await TTClass.aget_or_create_for_hp(hp)


@skip_if_running
async def post_random_events(ctx):
    """Daily underground rotation (B2, Yuuka 2026-10-03): cycle SE WINDOWS.

    This is NO LONGER an auto-poster — the backend never POSTs events to
    the game. The original AMC Cup system is the model: an SE inside its
    [start_time, end_time] window is available to /setup_event, and /events
    shows its description. Each daily tick:
      1. settles underground payouts (events that left the live list),
      2. picks the pool's next SE ROUND-ROBIN (ordered by id, resuming
         after the previous window's active SE),
      3. rolls the HP class ONCE and pins it onto that SE,
      4. writes the class-specific requirements description onto the SE
         (description IS what /events shows — Yuuka; 58-71 are rotation
         slots whose description_in_game is window state),
      5. windows it [reset, reset+1d) and closes every other underground
         SE window; cup-era originals are never touched.
    /setup_event then posts the decided event; it never rolls anything.
    """
    http_client_mod = ctx["http_client_mod"]

    # 1) Payout settle (unchanged semantics): every classed underground
    #    event no longer live and not yet paid settles exactly once.
    live_guids: set[str] | None = None
    try:
        async with http_client_mod.get("/events") as resp:
            if resp.status < 400:
                payload = (await resp.json()).get("data", [])
                events = payload.values() if isinstance(payload, dict) else payload
                live_guids = {
                    ev.get("EventGuid", "") for ev in events if ev.get("EventGuid")
                }
    except Exception as e:
        print(f"Rotation: failed to fetch live events: {e}")
    if live_guids is not None:
        await pay_underground_rotation_rewards(ctx, live_guids)

    window_start = _rotation_reset(timezone.now())
    window_end = window_start + timedelta(days=1)

    # 2a) Per-window class state (Yuuka 2026-10-12): a slot pinned in a
    #     PREVIOUS window is a template again until this tick re-pins it.
    #     Without this the classless pool drains one slot per day until the
    #     rotation goes dark (prod hit 9 of 14 pinned within 11 days of the
    #     B2 launch). Underground slots only — cup-era originals live in
    #     other championships and keep their authored classes. A manual
    #     HP pin on an underground template is transient by design: the
    #     next daily tick re-classes it anyway.
    await ScheduledEvent.objects.filter(
        championship__name=UNDERGROUND_CHAMPIONSHIP_NAME,
        is_rotation_instance=False,
        tt_class__isnull=False,
    ).aupdate(tt_class=None)

    # 2) Pool: underground-championship SEs with a 0-lap setup, classless
    #    (class is per-window state), never a mirror row.
    pool = [
        se
        async for se in ScheduledEvent.objects.filter(
            race_setup__isnull=False,
            tt_class__isnull=True,
            is_rotation_instance=False,
            championship__name=UNDERGROUND_CHAMPIONSHIP_NAME,
        )
        .order_by("id")
        .select_related("race_setup")
        if (se.race_setup.num_laps or 0) == 0
    ]
    if not pool:
        print("Rotation: empty pool — no underground SEs to cycle")
        return

    # Round-robin: resume after the SE that held the PREVIOUS window (the
    # underground SE whose window ended inside the previous reset window).
    prev_window_start = window_start - timedelta(days=1)
    prev_active = (
        await ScheduledEvent.objects.filter(
            championship__name=UNDERGROUND_CHAMPIONSHIP_NAME,
            is_rotation_instance=False,
            start_time__lt=window_start,
            start_time__gte=prev_window_start,
            end_time__gte=prev_window_start,
        )
        .order_by("id")
        .afirst()
    )
    picked = pool[0]
    if prev_active is not None:
        idx = next(
            (i for i, se in enumerate(pool) if se.pk == prev_active.pk), None
        )
        if idx is not None and idx + 1 < len(pool):
            picked = pool[idx + 1]

    # 3) Roll the class ONCE at rotation time and pin it onto the SE
    #    (grid-walk rule — see _roll_grid_tt_class).
    tt_class = await _roll_grid_tt_class()
    if not tt_class:
        print("Rotation: no TTClass row could be created — cannot pin a class")
        return

    # 4) Class-specific requirements text (Yuuka: description IS what
    #    /events shows). Window state, rewritten every tick. Per-event
    #    vehicle-type override (PR #337): empty = inherit the class list,
    #    and an empty result means NO vehicle-type restriction at all.
    override = list(picked.allowed_vehicle_types or [])
    allowed = override or tt_class.allowed_vehicle_types or []
    description = _underground_description(
        tt_class, len((picked.race_setup.config.get("Route", {}).get("Waypoints")) or []), allowed
    )

    picked.allowed_vehicle_types = override or None
    picked.tt_class = tt_class
    picked.start_time = window_start
    picked.end_time = window_end
    picked.description = description
    picked.description_in_game = description
    await picked.asave(
        update_fields=[
            "tt_class",
            "allowed_vehicle_types",
            "start_time",
            "end_time",
            "description",
            "description_in_game",
        ]
    )

    # 5) Close every OTHER underground SE window (cup-era originals and
    #    non-underground SEs are never touched by the rotation).
    await ScheduledEvent.objects.filter(
        championship__name=UNDERGROUND_CHAMPIONSHIP_NAME,
        is_rotation_instance=False,
    ).exclude(pk=picked.pk).aupdate(end_time=window_start)

    print(
        f"Rotation: {picked.name} (SE {picked.pk}) is today's event — "
        f"IR - {tt_class.max_hp}, window {window_start.isoformat()} .. {window_end.isoformat()}"
    )
    await announce(
        f"Today's underground event: {picked.name} - IR - {tt_class.max_hp}. "
        "Use /events to see it.",
        ctx["http_client"],
    )

