import asyncio
import random
from django.utils import timezone
from django.db import IntegrityError, transaction
from django.db.models import Exists, F, Max, OuterRef
from django.contrib.gis.geos import Point
from django.core.cache import cache
from django.conf import settings
from asgiref.sync import sync_to_async
from psycopg.types.range import Range
from amc.models import ServerLog
from amc.server_logs import (
    parse_log_line,
    LogEvent,
    PlayerChatMessageLogEvent,
    PlayerRestockedDepotLogEvent,
    PlayerVehicleLogEvent,
    PlayerCreatedCompanyLogEvent,
    PlayerLevelChangedLogEvent,
    PlayerLoginLogEvent,
    LegacyPlayerLogoutLogEvent,
    PlayerLogoutLogEvent,
    CompanyAddedLogEvent,
    CompanyRemovedLogEvent,
    AnnouncementLogEvent,
    FireSpottedLogEvent,
    FireExtinguishedLogEvent,
    FireSpottedAnnouncementLogEvent,
    SecurityAlertLogEvent,
    ServerStartedLogEvent,
    UnknownLogEntry,
)
from amc.models import (
    Team,
    Character,
    ExclusiveProgressionBreak,
    PlayerStatusLog,
    PlayerChatLog,
    PlayerVehicleLog,
    PlayerRestockDepotLog,
    Company,
    VehicleDealership,
    DeliveryPoint,
    CharacterVehicle,
    Garage,
    WorldText,
    WorldObject,
    NewsItem,
    ScheduledEvent,
    FactionMembership,
    PoliceSession,
    TeleportPoint,
)
from amc.game_server import announce, get_players, get_player_info
from amc.login_reward import claim_daily_login_reward, format_streak_clause
from amc.fire_department import ingest_fire_spotted_announcement
from amc.police import is_police_vehicle, deactivate_police
from amc.utils import forward_to_discord
from amc.mod_server import (
    show_popup,
    teleport_player,
    get_player,
    get_player_last_vehicle,
    get_player_last_vehicle_parts,
    set_world_vehicle_decal,
    spawn_assets,
    spawn_garage,
    despawn_player_vehicle,
    despawn_by_tag,
    force_exit_vehicle,
    set_pinned_announcement,
)
from amc.mailbox import send_player_messages
from amc.utils import (
    delay,
)
from amc_finance.services import (
    player_donation,
)
from amc_finance.loans import (
    get_player_loan_balance,
    repay_loan_for_profit,
)
from amc.mod_detection import (
    detect_custom_parts,
    detect_incompatible_parts,
    POLICE_DUTY_WHITELIST,
)
from amc.player_tags import refresh_player_name, name_has_mod_tag
from amc.enums import VehicleKeyByLabel, VEHICLE_DATA
from amc.vehicles import spawn_registered_vehicle
import logging
from collections import deque
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from amc.discord_client import AMCDiscordBot

logger = logging.getLogger(__name__)

# Discord message queue for ordered, non-blocking forwarding
_discord_queue: deque[tuple[str, str, float]] = (
    deque()
)  # (channel_id, content, timestamp)
_discord_client_ref: "AMCDiscordBot | None" = None  # Store reference to Discord client

# Exclusive-progression tracking (Character.exclusive_progression).
# Keyed by player unique_id → set of level field_names already seen since the
# player's most recent Player Login line. The first occurrence of each level
# type after a login is the client's login snapshot (the game logs all 7 level
# types right after every login), so those events carry the login-time levels
# and are compared against the stored values; every later event for that type
# in the same session is an in-session change and only updates the table.
# Entries are reset on every login and removed once all 7 types are seen.
# Worker-local on purpose: losing it after a restart only skips one check
# (fail-open), the next login re-arms the state.
_login_level_types_seen: dict[int, set[str]] = {}

# Per-player serialization for login + level-changed processing.  arq runs up
# to max_jobs jobs concurrently, so two lines for the same player can complete
# out of log order; the lock re-imposes enqueue (log) order per player.  All
# state above is only correct under that order.  Worker-local: single-process
# asyncio only — scaling to multiple worker processes would need a shared
# (Redis) lock.  Never pruned: one Lock per unique_id is ~100 bytes and the
# player population is bounded; pruning between release and re-acquire would
# reintroduce the inversion race.
_player_level_locks: dict[int, asyncio.Lock] = {}

# ServerStarted forgiveness: any buffered burst lines from before a (re)start
# can arrive after it and must not be judged against stored levels, and a
# crash can eat level-gain lines entirely (legit gains then look like outside
# progression at the next login).  The FIRST login of each player after a
# ServerStarted line (or worker start) is therefore refresh-only: stored
# levels update, but no break judgment and no flag change.
_logins_since_restart: set[int] = set()
_unjudged_bursts: set[int] = set()


def _player_level_lock(player_id: int) -> asyncio.Lock:
    lock = _player_level_locks.get(player_id)
    if lock is None:
        lock = asyncio.Lock()
        _player_level_locks[player_id] = lock
    return lock

_LEVEL_FIELD_BY_TYPE = {
    "CL_Driver": "driver_level",
    "CL_Bus": "bus_level",
    "CL_Taxi": "taxi_level",
    "CL_Police": "police_level",
    "CL_Truck": "truck_level",
    "CL_Wrecker": "wrecker_level",
    "CL_Racer": "racer_level",
}

_ALL_LEVEL_FIELDS = tuple(_LEVEL_FIELD_BY_TYPE.values())


def _process_discord_queue():
    """Process Discord messages in FIFO order. Called from the arq event loop."""
    global _discord_client_ref
    if not _discord_client_ref or not _discord_client_ref.loop:
        return

    while _discord_queue:
        channel_id, content, _ts = _discord_queue.popleft()
        try:
            asyncio.run_coroutine_threadsafe(
                forward_to_discord(_discord_client_ref, channel_id, content),
                _discord_client_ref.loop,
            )
        except Exception as e:
            logger.exception(f"Discord forward failed: {e}")


def enqueue_discord_message(channel_id: str, content: str, timestamp):
    """Non-blocking enqueue for Discord messages."""
    _discord_queue.append((channel_id, content, timestamp))
    # Process immediately since we're using run_coroutine_threadsafe
    _process_discord_queue()


def enqueue_discord_review(channel_id: str, log_id: int, content: str, timestamp):
    """Enqueue a manual-review message WITH Rename/Whitelist buttons.

    The message is sent on the bot's event loop (run_coroutine_threadsafe) with a
    `NameReviewView` so button interactions dispatch back into the bot. The bot
    holds a reference to each view keyed by log id so callbacks stay alive.
    """
    if not _discord_client_ref or not _discord_client_ref.loop:
        logger.warning("discord_review: bot not ready, dropping review for log %s", log_id)
        return

    async def _send():
        try:
            from amc_cogs.name_review import send_review_message

            await send_review_message(
                _discord_client_ref, channel_id, log_id, content
            )
        except Exception:
            logger.exception("Discord review send failed for log %s", log_id)

    asyncio.run_coroutine_threadsafe(_send(), _discord_client_ref.loop)


def enqueue_discord_rename_audit(channel_id: str, log_id: int, content: str, timestamp):
    """Enqueue an auto-rename audit message WITH an Undo & Whitelist button.

    Analogous to `enqueue_discord_review` but for a COMPLETED auto-rename, so an
    admin can revert a false-positive rename (e.g. N17R0 -> NITRO) straight from
    the audit message. Sent with a `NameAutoRenameView` on the bot's event loop.
    """
    if not _discord_client_ref or not _discord_client_ref.loop:
        logger.warning(
            "discord_rename_audit: bot not ready, dropping audit for log %s", log_id
        )
        return

    async def _send():
        try:
            from amc_cogs.name_review import send_rename_audit_message

            await send_rename_audit_message(
                _discord_client_ref, channel_id, log_id, content
            )
        except Exception:
            logger.exception("Discord rename-audit send failed for log %s", log_id)

    asyncio.run_coroutine_threadsafe(_send(), _discord_client_ref.loop)


async def _show_police_popup(http_client_mod, character_guid, player_id):
    """Show police rules popup with a wanted list of online characters with active criminal records."""
    try:
        rules = """\
<Title>Police Rules</>
To begin your police shift, type <Highlight>/police</> in chat.
This will activate your [R] tag and enable police commands.

<Bold>Commands (while on duty)</>
- <Highlight>/police</> — End your shift

<Bold>Rules</>
- Active police may chase wanted criminals — they carry asterisks (*) in their name
- Ramming and spike strips are allowed against wanted criminals
- <Warning>No ramming or spike strips against non-criminals without consent</>
- No head-on collisions — this is a forbidden manoeuvre
- Communicate with other players before conducting chases

<Bold>Discord</>
Use <Highlight>/faction</> on Discord to join the Police faction and gain access to the police-only channel."""

        # Get online players from mod server API
        from amc.mod_server import get_players as get_players_mod

        scored_criminals = Character.objects.filter(
            criminal_score__gt=0
        ).order_by("-criminal_score")

        # Filter to online characters only
        online_players = await get_players_mod(http_client_mod)
        if online_players:
            online_guids = {
                p.get("CharacterGuid", "").upper()
                for p in online_players
                if p.get("CharacterGuid")
            }
            scored_criminals = scored_criminals.filter(guid__in=online_guids)

        wanted_lines = []
        async for criminal in scored_criminals:
            wanted_lines.append(
                f"- {criminal.name} — ${criminal.criminal_score:,} criminal score"
            )

        if wanted_lines:
            rules += "\n\n<Bold>Wanted List</>\n" + "\n".join(wanted_lines)

        await show_popup(
            http_client_mod, rules, character_guid=character_guid, player_id=player_id
        )
    except Exception as e:
        logger.exception(f"Failed to show police popup: {e}")


async def _welcome_new_player(http_client_mod, character, player):
    """Teleport a brand new player to the skydive point, with or without vehicle.

    The mod's teleport handler picks the path by pawn type: on foot it uses
    ServerTeleportCharacter; in a vehicle it moves the vehicle with the player
    (same as /tp2marker and the impound relocation). The old exit-first +
    no_vehicles flow raced the asynchronous ServerExitVehicle and was refused
    with 400 "Player is inside a vehicle" every time.
    """
    try:
        skydive_tp = await TeleportPoint.objects.aget(name__iexact="skydive")
        location = {
            "X": skydive_tp.location.x,
            "Y": skydive_tp.location.y,
            "Z": skydive_tp.location.z,
        }
        await teleport_player(
            http_client_mod,
            str(player.unique_id),
            location,
        )
        logger.info(f"Teleported new player {character.name} to skydive point")
    except TeleportPoint.DoesNotExist:
        logger.warning("'skydive' TeleportPoint not found — skipping teleport for new player")
    except Exception as e:
        logger.exception(f"Failed to teleport new player {character.name} to skydive: {e}")


async def _despawn_police_vehicle_for_criminal(http_client_mod, character, player, vehicle_name):
    """Despawn a police vehicle entered by a player with an active criminal record."""
    try:
        await force_exit_vehicle(http_client_mod, str(character.guid))
        await despawn_player_vehicle(http_client_mod, str(character.guid))
        await show_popup(
            http_client_mod,
            "You cannot use police vehicles while you have an active criminal record. The vehicle has been despawned.",
            character_guid=str(character.guid),
            player_id=str(player.unique_id),
        )
        logger.info(
            f"Despawned police vehicle '{vehicle_name}' for wanted criminal {character.name}"
        )
    except Exception as e:
        logger.exception(
            f"Failed to despawn police vehicle for criminal {character.name}: {e}"
        )


async def stamp_vehicle_game_id(character, vehicle_name, vehicle_game_id):
    """Record the 7-digit game-assigned vehicle id on the character's
    most-recently-registered CharacterVehicle row for that vehicle name.

    The small Net_VehicleId counter is recycled across vehicles and sessions,
    so (character, vehicle_id) alone can silently retarget to a different
    physical vehicle (a player buying the same model again gets a fresh
    Net_VehicleId that may collide with an older saved one). The 7-digit id
    from the bought/entered log lines is the only durable per-vehicle handle
    the game exposes — it reaches us only via log events, matched to the
    CharacterVehicle row by vehicle name. When the player owns several
    same-named vehicles we cannot tell them apart, so we stamp only the row
    most recently registered instead of every name match.
    """
    if not vehicle_game_id:
        return
    row = (
        await CharacterVehicle.objects.filter(
            character=character,
            config__VehicleName=vehicle_name,
        )
        .order_by("-id")
        .afirst()
    )
    if row is None:
        return
    row.vehicle_game_id = vehicle_game_id
    await row.asave(update_fields=["vehicle_game_id"])


async def on_vehicle_sold(character, vehicle_name, http_client_mod):
    """Auto-repay loan from vehicle sale proceeds (50% of vehicle cost)."""
    try:
        vehicle_key = VehicleKeyByLabel.get(vehicle_name)
        if not vehicle_key:
            logger.debug(
                f"Vehicle '{vehicle_name}' not in VehicleKeyByLabel, skipping sale repayment"
            )
            return

        vehicle_data = VEHICLE_DATA.get(vehicle_key)
        if not vehicle_data:
            logger.debug(
                f"Vehicle key '{vehicle_key}' not in VEHICLE_DATA, skipping sale repayment"
            )
            return

        sale_proceeds = vehicle_data["cost"] // 2
        if sale_proceeds <= 0:
            return

        # Eagerly load the player relation to avoid SynchronousOnlyOperation
        # when repay_loan_for_profit accesses character.player.unique_id
        character = await Character.objects.select_related("player").aget(
            pk=character.pk
        )

        loan_balance = await get_player_loan_balance(character)
        if loan_balance <= 0:
            return

        await repay_loan_for_profit(character, sale_proceeds, http_client_mod)
        logger.info(
            f"Auto loan repayment from vehicle sale: {character.name} sold {vehicle_name} (proceeds: {sale_proceeds})"
        )
    except Exception as e:
        logger.exception(
            f"Vehicle sale loan repayment failed for {character.name}: {e}"
        )


def get_welcome_message(
    player_name, is_new, last_online=None, login_streak=None, reward_amount=None
):
    """Build the login greeting.

    ``login_streak``/``reward_amount`` are set when a daily login reward was
    claimed on this login; the streak is then part of the announcement and the
    message is never suppressed (a quick relog on a new day still gets it).
    """
    streak_clause = ""
    if login_streak is not None and reward_amount:
        streak_clause = " " + format_streak_clause(login_streak, reward_amount)

    if is_new:
        return (
            f"Welcome {player_name}! Use /help to see the available commands on this server. Join the discord at aseanmotorclub.com. Have fun!{streak_clause}",
            True,
        )
    if not last_online:
        # Existing player but last_online not yet populated — generic greeting
        return f"Welcome back {player_name}!{streak_clause}", False
    sec_since_online = (timezone.now() - last_online).total_seconds()
    if sec_since_online > (3600 * 24 * 7):
        greeting = f"Long time no see! Welcome back {player_name}!"
    elif sec_since_online > 3600 or streak_clause:
        greeting = f"Welcome back {player_name}!"
    else:
        return None, False

    return f"{greeting}{streak_clause}", False


async def _previous_login_before(player, character, timestamp):
    """Account-wide most recent login strictly before ``timestamp``.

    The greeting is built after ``process_login_event`` has opened a status
    log for THIS login (starting at ``timestamp``), so reading the latest
    status log would always yield this login and the "> 1 hour" / "> 7 days"
    greeting branches could never fire. Ask for the session that started
    before the current login instead. ``character.last_online`` is only a
    fallback for characters whose sessions were never logged.
    """
    previous = await PlayerStatusLog.objects.filter(
        character__player_id=player.unique_id,
        timespan__startswith__lt=timestamp,
    ).aaggregate(last=Max("timespan__startswith"))
    return (previous or {}).get("last") or character.last_online


async def _resolve_guid_from_game_server(http_client, player_id, force_refresh=False):
    """Single attempt of resolve GUID from the game server player list (authoritative, cached).

    When force_refresh is True, bypasses the Redis cache so that a player who
    just logged in is visible even if the cache was populated moments before.
    """
    players = await get_players(http_client, force_refresh=force_refresh)
    if not players:
        return None
    for uid, pdata in players:
        if str(uid) == str(player_id):
            guid = pdata.get("character_guid")
            if guid and guid != Character.INVALID_GUID:
                # Native game API returns lowercase GUIDs; normalize to uppercase
                # to match the mod server convention and what's stored in the DB.
                return guid.upper()
    return None


async def _resolve_guid_for_login(http_client, http_client_mod, player_id, player_name, max_attempts=5):
    """Retry GUID resolution specifically for login events.

    Login log lines arrive before the game server has fully loaded the player,
    so the first (cached) attempt often misses them.  This method:
    1. Bypasses the cache on the first attempt.
    2. Retries up to *max_attempts* times with a short sleep between each.
    3. Falls back to the mod server if the game server keeps returning nothing.

    Returns (character_guid, player_info) — player_info may be None.
    """
    # Attempt 1: game server, cache-busting
    if http_client:
        try:
            guid = await _resolve_guid_from_game_server(http_client, player_id, force_refresh=True)
            if guid:
                return guid, None
        except Exception:
            logger.debug(f"Game server GUID lookup (force-refresh) failed for {player_name}")

    # Retry loop: alternate between game server (with cache) and mod server
    for i in range(max_attempts):
        await asyncio.sleep(min(0.5 + i * 0.3, 3))

        # Try game server (with cache, which may now contain the player)
        if http_client:
            try:
                guid = await _resolve_guid_from_game_server(http_client, player_id)
                if guid:
                    return guid, None
            except Exception:
                logger.debug(f"Game server GUID lookup retry {i+1} failed for {player_name}")

        # Try mod server
        if http_client_mod:
            try:
                player_info = await get_player(http_client_mod, player_id)
                if player_info:
                    guid = player_info.get("CharacterGuid")
                    if guid and guid != Character.INVALID_GUID:
                        return guid, player_info
            except Exception as e:
                logger.debug(f"Mod server GUID lookup retry {i+1} failed for {player_name}: {e}")

    logger.warning(
        f"GUID not resolved after {max_attempts} retries for login of {player_name} ({player_id})"
    )
    return None, None


async def aget_or_create_character(player_name, player_id, http_client_mod=None, http_client=None, character_guid=None):
    player_info = None

    # Only resolve GUID ourselves if the caller didn't already provide one
    # (e.g. login events pre-resolve with retries via _resolve_guid_for_login).
    if character_guid is None:
        # Try the native game server first — it's cached (1s TTL) and doesn't
        # touch the game thread, so it's the cheapest source for GUID resolution.
        if http_client:
            try:
                character_guid = await _resolve_guid_from_game_server(http_client, player_id)
            except Exception as e:
                logger.debug(f"Game server GUID lookup failed (non-blocking): {e}")

    # Fetch player_info from the game server — it now provides all fields
    # (bIsAdmin, Location, VehicleKey) that the command framework depends on.
    if http_client:
        try:
            player_info = await get_player_info(http_client, player_id)
            if player_info and not character_guid:
                character_guid = player_info.get("CharacterGuid")
                # Treat all-zeros GUID during early login as absent
                if character_guid == Character.INVALID_GUID:
                    character_guid = None
        except Exception as e:
            logger.debug(f"Game server player_info fetch failed (non-blocking): {e}")

    # Fallback to mod server for GUID only when game server is unavailable
    if not character_guid and http_client_mod:
        try:
            player_info_mod = await get_player(http_client_mod, player_id)
            if player_info_mod:
                character_guid = player_info_mod.get("CharacterGuid")
                if character_guid == Character.INVALID_GUID:
                    character_guid = None
                if not player_info:
                    player_info = player_info_mod
        except Exception as e:
            logger.debug(f"Mod server GUID lookup failed (non-blocking): {e}")

    (
        character,
        player,
        character_created,
        player_created,
    ) = await Character.objects.aget_or_create_character_player(
        player_name, player_id, character_guid
    )
    return (character, player, character_created, player_info)


async def _resolve_guid(http_client_mod, player_id, player_name, http_client=None, max_attempts=20):
    """Retry GUID resolution. Try game server first (authoritative), then mod server."""
    # Quick attempt: game server (cached, cheap)
    if http_client:
        try:
            guid = await _resolve_guid_from_game_server(http_client, player_id)
            if guid:
                return guid, None  # no player_info from this path
        except Exception:
            logger.debug(f"Game server GUID lookup failed for {player_name}, falling back to mod server")

    # Retry loop: mod server
    for i in range(max_attempts):
        try:
            player_info = await get_player(http_client_mod, player_id)
            if player_info:
                guid = player_info.get("CharacterGuid")
                if guid and guid != Character.INVALID_GUID:
                    return guid, player_info
            await asyncio.sleep(min(1 + i, 5))
        except Exception as e:
            logger.exception(
                f"Failed to fetch player info for {player_name} ({player_id}): {e}"
            )
            return None, None
    logger.warning(
        f"GUID not resolved after {max_attempts} attempts for {player_name} ({player_id})"
    )
    return None, None


NEWS_POPUP_DELAY_SECONDS = 10
NEWS_POPUP_THROTTLE_SECONDS = 24 * 60 * 60
# How far ahead a scheduled event (re)triggers the login popup.
EVENT_POPUP_HORIZON_DAYS = 3


def _news_popup_cache_key(character_guid):
    return f"news_popup_shown:{character_guid}"


async def _show_news_popup_after_delay(
    http_client_mod, news_items, events, character_guid, player_unique_id
):
    """Deliver the login news popup once the client has settled.

    The delay exists because the popup used to land while the client was
    still loading in — players closed it before reading a word. The throttle
    key is reserved by the caller BEFORE this task is scheduled, so a fast
    relogin cannot queue a second popup; it is released here when the send
    fails, so a failed delivery does not cost the player 24h of silence.
    """
    from amc.commands.news import format_news_popup

    key = _news_popup_cache_key(character_guid)
    try:
        await asyncio.sleep(NEWS_POPUP_DELAY_SECONDS)
        await show_popup(
            http_client_mod,
            format_news_popup(news_items, events),
            character_guid=character_guid,
            player_id=str(player_unique_id),
        )
    except Exception as e:  # noqa: BLE001 — any send failure must release the throttle
        logger.warning(f"News popup delivery failed for {character_guid}: {e}")
        await cache.adelete(key)


async def _announce_login_news(http_client_mod, character_guid, player_unique_id):
    """Show server news and upcoming events on login, once per 24 hours.

    The popup also fires when there is no news but an event starts within
    ``EVENT_POPUP_HORIZON_DAYS`` — the countdown is the reason a player who
    never reads news still wants this. No key is set when both lists are
    empty, so a player who logs in before the first item/event exists still
    sees it later.
    """
    news_items = await NewsItem.aget_active()
    events = await ScheduledEvent.aget_upcoming(within_days=EVENT_POPUP_HORIZON_DAYS)
    if not news_items and not events:
        return

    key = _news_popup_cache_key(character_guid)
    if await cache.aget(key):
        return
    await cache.aset(key, True, timeout=NEWS_POPUP_THROTTLE_SECONDS)
    asyncio.create_task(
        _show_news_popup_after_delay(
            http_client_mod, news_items, events, character_guid, player_unique_id
        )
    )


async def _login_guid_dependent_actions(
    character,
    player,
    player_name,
    player_id,
    http_client,
    http_client_mod,
    character_created,
):
    """Fire-and-forget: GUID-dependent login side-effects that must not block the arq worker."""
    try:
        character_guid, _ = await _resolve_guid(
            http_client_mod, player_id, player_name, http_client=http_client
        )
        if not character_guid:
            logger.warning(
                f"Skipping GUID-dependent login actions for {player_name} — GUID unresolved"
            )
            return

        # Persist GUID if newly resolved
        if not character.guid or character.guid != character_guid:
            character.guid = character_guid
            try:

                def _save_guid():
                    with transaction.atomic():
                        character.save(update_fields=["guid"])

                await sync_to_async(_save_guid, thread_sensitive=True)()
            except IntegrityError:
                # GUID already belongs to another character — that character
                # is the authoritative one (it has the real data). Switch to
                # it instead of stealing the GUID.
                existing = (
                    await Character.objects.filter(guid=character_guid)
                    .select_related("player")
                    .afirst()
                )
                if existing:
                    orphan_id = character.id
                    logger.info(
                        f"GUID {character_guid} already belongs to character "
                        f"{existing.id} ({existing.name}); switching from "
                        f"orphan character {orphan_id} ({character.name})"
                    )
                    # Reassign any rows already attached to the orphan
                    # (e.g. PlayerStatusLog from process_login_event) before
                    # deleting it so we don't lose data.
                    from amc.models import PlayerStatusLog

                    reassigned = await PlayerStatusLog.objects.filter(
                        character_id=orphan_id
                    ).aupdate(character_id=existing.id)
                    if reassigned:
                        logger.info(
                            f"Reassigned {reassigned} PlayerStatusLog rows "
                            f"from orphan {orphan_id} to character {existing.id}"
                        )
                    # Delete the orphan (CASCADE will remove other related rows)
                    await Character.objects.filter(id=orphan_id).adelete()
                    character = existing
                else:
                    # Edge case: the conflicting row vanished between the
                    # IntegrityError and our query — retry the save.
                    await character.arefresh_from_db()
                    character.guid = character_guid
                    await character.asave(update_fields=["guid"])

        # Fetch player_info from the game server (Location, VehicleKey, bIsAdmin, PlayerName)
        player_info = None
        if http_client:
            try:
                player_info = await get_player_info(http_client, player_id)
            except Exception as e:
                logger.debug(f"Game server player_info fetch failed (non-blocking): {e}")

        # --- Tag Enforcement ---
        # 1. Update the player's name based on current DB state
        await refresh_player_name(character, http_client_mod)

        # 1b. Re-assert the teleport lock (invisible flag): the mod's set is
        # memory-only and a game restart clears it. Effective = manual flag
        # OR active wanted OR on-duty police (replaces the old R name tag).
        from amc.no_teleport import sync_no_teleport

        await sync_no_teleport(character, http_client_mod)

        # 2. Check if they tried to login with unauthorized tags and warn them
        if player_info:
            player_display_name = player_info.get("PlayerName", "")

            # DOT tag check
            if (
                "DOT" in player_display_name
                and not await Team.objects.filter(tag="DOT", players=player).aexists()
            ):
                asyncio.create_task(
                    show_popup(
                        http_client_mod,
                        "You are not authorised to use the DOT tag. It has been removed from your name.",
                        character_guid=character_guid,
                        player_id=str(player.unique_id),
                    )
                )

            # GOV tag check (for expired/non-employees trying to use the tag)
            import re

            if (
                re.search(r"\[GOV\d*\]", player_display_name, re.IGNORECASE)
                and not character.is_gov_employee
            ):
                asyncio.create_task(
                    show_popup(
                        http_client_mod,
                        "The [GOV] tag is reserved for government employees. It has been removed from your name.",
                        character_guid=character_guid,
                        player_id=str(player.unique_id),
                    )
                )

        # --- Welcome popup for new players ---
        if character_created:
            asyncio.create_task(
                show_popup(
                    http_client_mod,
                    settings.WELCOME_TEXT,
                    character_guid=character_guid,
                    player_id=str(player.unique_id),
                )
            )
            # Teleport to skydive so new players start fresh (vehicle comes
            # along if they spawned inside one — tp2marker-style pawn-agnostic)
            asyncio.create_task(
                _welcome_new_player(http_client_mod, character, player)
            )

        # --- News popup (delayed + once per 24h per character) ---
        await _announce_login_news(
            http_client_mod, character_guid, player.unique_id
        )

        # --- New player / suspect teleport check ---
        if (
            (character_created or player.suspect)
            and player_info
            and player_info.get("Location") is not None
            and player_info.get("VehicleKey") != "None"
        ):
            loc_data = player_info.get("Location")
            if loc_data:
                location = Point(
                    **{axis.lower(): value for axis, value in loc_data.items()}
                )
                dps = DeliveryPoint.objects.filter(coord__isnull=False).only("coord")
                spawned_near_delivery_point = False
                async for dp in dps:
                    if location.distance(dp.coord) < 400:
                        spawned_near_delivery_point = True
                        break
            else:
                spawned_near_delivery_point = False

            if spawned_near_delivery_point:
                impound_location = {
                    "X": -289988 + random.randint(-60_00, 60_00),
                    "Y": 201790 + random.randint(-60_00, 60_00),
                    "Z": -21950,
                }
                await teleport_player(
                    http_client_mod,
                    player.unique_id,
                    impound_location,
                    no_vehicles=False,
                )
                asyncio.create_task(
                    announce(
                        f"{player_name}, you have been teleported since you spawned too close to a delivery point as a new player on the server.",
                        http_client,
                        color="FF0000",
                    )
                )
                player.suspect = True
                await player.asave(update_fields=["suspect"])
    except Exception as e:
        logger.exception(f"GUID-dependent login actions failed for {player_name}: {e}")


async def _deliver_pending_payouts_safe(player, http_client_mod) -> None:
    """Deliver queued bank -> wallet payouts for this player (login hook).

    Delivery targets the player's primary character's Checking Account — the
    same character the clawback was booked against. Never raises.
    """
    from amc.pending_payout import deliver_pending_wallet_payouts

    try:
        character = await Character.objects.filter(
            player_id=player.unique_id
        ).afirst()
        if character is not None:
            await deliver_pending_wallet_payouts(
                player, character, http_client_mod
            )
    except Exception:
        logger.exception(
            "Pending wallet payout delivery failed for %s", player.unique_id
        )


async def register_player_vehicles(session, character, player):
    try:
        await get_player_last_vehicle(session, str(character.guid))
        # TODO save to db?
    except Exception as e:
        logger.error(f"Failed to register player vehicles for {character.name}: {e}")


async def handle_player_vehicle_mod_check(
    character, player, session, action: PlayerVehicleLog.Action
):
    """Check modded parts when entering a vehicle, or remove MOD tag when exiting."""
    current_name = character.custom_name or character.name
    currently_has_mod = name_has_mod_tag(current_name)

    # When exiting, we just clear the [MODS] tag
    if action == PlayerVehicleLog.Action.EXITED:
        if currently_has_mod:
            await refresh_player_name(character, session, has_custom_parts=False)
        return

    # When entering, we must fetch their active vehicle to see if it has custom parts
    if action == PlayerVehicleLog.Action.ENTERED:
        try:
            last_vehicle, parts_data = await asyncio.gather(
                get_player_last_vehicle(session, str(character.guid)),
                get_player_last_vehicle_parts(
                    session, str(character.guid), complete=False
                ),
            )
        except Exception as e:
            logger.error(f"Failed to fetch vehicle parts for {character.name}: {e}")
            return

        main_vehicle = last_vehicle.get("vehicle")
        if not main_vehicle:
            # They entered a vehicle but endpoint returned empty?
            # Fallback: remove the tag
            if currently_has_mod:
                await refresh_player_name(character, session, has_custom_parts=False)
            return

        parts = parts_data.get("parts", [])
        # Whitelist police parts for officers on active duty
        whitelist = None
        is_on_duty = await PoliceSession.objects.filter(
            character=character, ended_at__isnull=True
        ).aexists()
        if is_on_duty:
            whitelist = POLICE_DUTY_WHITELIST
        custom_parts = detect_custom_parts(parts, whitelist=whitelist)
        incompatible_parts = detect_incompatible_parts(parts, main_vehicle["fullName"])

        should_have_mod = bool(custom_parts or incompatible_parts)
        if should_have_mod != currently_has_mod:
            await refresh_player_name(
                character,
                session,
                has_custom_parts=should_have_mod,
            )

        if is_on_duty and should_have_mod:
            await deactivate_police(character, None)
            asyncio.create_task(
                show_popup(
                    session,
                    "Your police session has been ended because you entered a vehicle with modded parts.",
                    character_guid=str(character.guid),
                    player_id=str(player.unique_id),
                )
            )


async def process_login_event(character_id, timestamp, host=""):
    """Open a play session, closing whatever was left open before it.

    The close is delegated to :func:`amc.sessions.close_open_sessions` so a
    dormant range is never stretched to ``timestamp`` — that is how the
    multi-week "sessions" in the play-time totals were produced. A range with
    no evidence for its end stays open (it contributes no duration) and is
    reported for the repair command instead.
    """
    from amc import sessions

    await sessions.close_open_sessions(character_id, timestamp, reason="login")

    # Idempotent for replayed/duplicated log lines: a row already starting at
    # this instant means the session is open, don't open a second one.
    already_open = await PlayerStatusLog.objects.filter(
        character_id=character_id, timespan__startswith=timestamp
    ).aexists()
    if already_open:
        return
    await PlayerStatusLog.objects.acreate(
        character_id=character_id,
        host=host or "",
        timespan=Range(timestamp, None, bounds="[)"),
    )


async def process_logout_event(character_id, timestamp):
    """Close the open session that contains ``timestamp``.

    Ranges whose start is implausibly far back are not closed at ``timestamp``
    (that converts a missing login line into a multi-day session); they are
    closed at the evidence-backed end or left open for the repair command.
    """
    from amc import sessions

    row = (
        await PlayerStatusLog.objects.filter(
            character_id=character_id,
            timespan__upper_inf=True,
            timespan__contains=timestamp,
        )
        .order_by("-timespan__startswith")
        .afirst()
    )
    if row is None:
        logger.error(
            "Logout for character %s at %s matched no open session — the login "
            "line was lost; run `manage.py repair_player_sessions --apply`",
            character_id,
            timestamp,
        )
        return

    start = row.timespan.lower
    end = await sessions.session_end(character_id, start, timestamp, row.host)
    if end is None:
        logger.error(
            "Refusing to close the session of character %s starting %s at %s: "
            "no evidence for its end",
            character_id,
            start,
            timestamp,
        )
        return
    await PlayerStatusLog.objects.filter(pk=row.pk).aupdate(
        timespan=Range(start, end, bounds="[)")
    )





_restart_spawn_tasks: set[asyncio.Task] = set()


async def _spawn_with_retry(make_coro, label, attempts=3, base_delay=2):
    """Await ``make_coro()`` with bounded exponential backoff.

    ``make_coro`` must produce a fresh coroutine on each call (a plain lambda
    works) so each attempt gets its own. When all attempts fail, log loudly
    and return ``None`` instead of raising — one broken item must not abort
    the remaining spawns in a restart batch.
    """
    for attempt in range(1, attempts + 1):
        try:
            return await make_coro()
        except Exception:  # noqa: BLE001
            if attempt == attempts:
                logger.exception("Failed to %s after %d attempts", label, attempts)
                return None
            wait = base_delay * 2 ** (attempt - 1)
            logger.warning(
                "%s failed (attempt %d/%d), retrying in %ss",
                label,
                attempt,
                attempts,
                wait,
            )
            await asyncio.sleep(wait)


def _track_restart_spawn(coro, seconds):
    """Create a delayed restart-spawn task with a retained reference.

    Bare ``asyncio.create_task`` results can be garbage-collected mid-flight
    when nothing references them; retaining refs until completion avoids that.
    """
    task = asyncio.create_task(delay(coro, seconds))
    _restart_spawn_tasks.add(task)
    task.add_done_callback(_restart_spawn_tasks.discard)
    return task


async def spawn_restarting_dealerships(http_client_mod):
    async for vd in VehicleDealership.objects.filter(spawn_on_restart=True):
        await _spawn_with_retry(
            lambda vd=vd: vd.spawn(http_client_mod),
            f"dealership {vd.vehicle_key}",
        )


async def spawn_display_vehicles(http_client_mod):
    async for v in CharacterVehicle.objects.select_related("character").filter(
        spawn_on_restart=True
    ):
        # Rental-marked rows re-materialize as rentals: rental tag + tags so
        # /unrental still despawns them by tag after a restart.
        if v.rental:
            await despawn_by_tag(http_client_mod, f"rental-{v.id}")
            await _spawn_with_retry(
                lambda v=v: spawn_registered_vehicle(
                    http_client_mod,
                    v,
                    tag="rental_vehicles",
                    tags=[f"rental-{v.id}"],
                    extra_data={"drivable": True},
                ),
                f"rental vehicle {v.id}",
            )
            await asyncio.sleep(0.5)
            continue

        extra_data = {}
        if v.character:
            extra_data = {
                "companyGuid": "1" * 32,
                "companyName": f"{v.character.name}'s Display",
                "drivable": v.rental,
            }
        tags = [f"display-{v.id}"]
        if v.character:
            tags.append(v.character.name)
        await _spawn_with_retry(
            lambda v=v, extra_data=extra_data, tags=tags: spawn_registered_vehicle(
                http_client_mod,
                v,
                tag="display_vehicles",
                extra_data=extra_data,
                tags=tags,
            ),
            f"display vehicle {v.id}",
        )
        await asyncio.sleep(0.5)


async def spawn_world_vehicle_decals(http_client_mod):
    async for v in CharacterVehicle.objects.filter(is_world_vehicle=True):
        await _spawn_with_retry(
            lambda v=v: set_world_vehicle_decal(
                http_client_mod,
                f"{v.config['VehicleName']}_C",
                customization=v.config["Customization"],
                decal=v.config["Decal"],
                parts=[{**p, "partKey": p["Key"]} for p in v.config["Parts"]],
            ),
            f"world vehicle {v.id}",
        )


async def spawn_restarting_garages(http_client_mod):
    async for g in Garage.objects.filter(spawn_on_restart=True):
        if not g.config:
            continue
        location = g.config.get("Location")
        rotation = g.config.get("Rotation")
        if not location:
            continue

        resp = await _spawn_with_retry(
            lambda g=g, location=location, rotation=rotation: spawn_garage(
                http_client_mod, location, rotation
            ),
            f"garage {g.id}",
        )
        if resp is None:
            # Spawn exhausted its retries; skip the tag update rather than
            # crashing on resp.get().
            continue
        tag = resp.get("tag")
        g.tag = tag
        await g.asave(update_fields=["tag"])


async def spawn_world_assets(http_client_mod):
    async for wt in WorldText.objects.filter():
        await _spawn_with_retry(
            lambda wt=wt: spawn_assets(http_client_mod, wt.generate_asset_data()),
            f"world text {wt.id}",
        )
    async for wo in WorldObject.objects.filter():
        await _spawn_with_retry(
            lambda wo=wo: spawn_assets(http_client_mod, [wo.generate_asset_data()]),
            f"world object {wo.id}",
        )


async def spawn_pinned_announcement(http_client_mod):
    """Re-set the pinned banner after a server start.

    The banner (GameState.Net_ServerConfig.PinnedAnnounce) is runtime-only —
    the game clears it on every boot, so it must be re-applied each start.
    Uses the mod's direct-write path (bogus playerId), so no online admin is
    required. Retried longer than the default because the mod returns 400
    until the game world has finished loading.
    """
    message = settings.PINNED_ANNOUNCEMENT
    if not message:
        return
    await _spawn_with_retry(
        lambda: set_pinned_announcement(http_client_mod, message),
        "set pinned announcement",
        attempts=5,
        base_delay=5,
    )


async def process_log_event(
    event: LogEvent, http_client=None, http_client_mod=None, ctx={}, hostname=""
):
    discord_client = ctx.get("discord_client")
    timestamp = event.timestamp
    is_current_event = ctx.get("startup_time") and timestamp > ctx.get("startup_time")

    forward_message = None

    match event:
        case PlayerChatMessageLogEvent(timestamp, player_name, player_id, message):
            (
                character,
                player,
                character_created,
                player_info,
            ) = await aget_or_create_character(player_name, player_id, http_client_mod, http_client)
            if not character:
                logger.warning(
                    f"Skipping chat event for {player_name} — character could not be resolved"
                )
                return
            await PlayerChatLog.objects.acreate(
                timestamp=timestamp,
                character=character,
                text=message,
                # Server-log chat events are the normal public channel.
                category=0,
            )

            from amc.command_framework import registry, CommandContext

            cmd_ctx = CommandContext(
                timestamp=timestamp,
                character=character,
                player=player,
                http_client=http_client,
                http_client_mod=http_client_mod,
                discord_client=discord_client,
                player_info=player_info or {},
                is_current_event=bool(is_current_event),
            )

            asyncio.create_task(registry.execute(message, cmd_ctx))

            if is_current_event:
                from amc.api.bot_events import emit_bot_event

                is_bot_command = message.startswith("/bot ")
                asyncio.create_task(
                    emit_bot_event(
                        {
                            "type": "chat_message",
                            "timestamp": timestamp.isoformat(),
                            "player_name": player_name,
                            "player_id": str(player_id),
                            "discord_id": player.discord_user_id if player else None,
                            "character_guid": str(character.guid)
                            if character and character.guid
                            else None,
                            "message": message[5:] if is_bot_command else message,
                            "is_bot_command": is_bot_command,
                        }
                    )
                )

            if (
                discord_client
                and ctx.get("startup_time")
                and timestamp > ctx.get("startup_time")
            ):
                forward_message = (
                    settings.DISCORD_GAME_CHAT_CHANNEL_ID,
                    f"**{player_name}:** {message}",
                )

        case AnnouncementLogEvent(timestamp, message):
            if (
                discord_client
                and ctx.get("startup_time")
                and timestamp > ctx.get("startup_time")
            ):
                forward_message = (
                    settings.DISCORD_GAME_CHAT_CHANNEL_ID,
                    f"📢 {message}",
                )

        case FireSpottedLogEvent(timestamp, _fire_id):
            try:
                await ingest_fire_spotted_announcement(timestamp)
            except Exception:
                logger.warning("fire announcement ingest failed", exc_info=True)

        case FireSpottedAnnouncementLogEvent(timestamp, place, _x, _y, _z):
            try:
                await ingest_fire_spotted_announcement(timestamp)
            except Exception:
                logger.warning("fire announcement ingest failed", exc_info=True)
            # These chat lines used to fall through to AnnouncementLogEvent
            # and get forwarded to the game-chat Discord channel; keep that.
            if (
                discord_client
                and ctx.get("startup_time")
                and timestamp > ctx.get("startup_time")
            ):
                forward_message = (
                    settings.DISCORD_GAME_CHAT_CHANNEL_ID,
                    f"📢 A large fire has been spotted! Near {place}",
                )

        case FireExtinguishedLogEvent(timestamp, _fire_id):
            # Parsed so it stops landing in UnknownLogEntry. The poller stays
            # the closer (it owns reward attribution); this line carries no
            # location and cannot attribute a responder on its own.
            pass

        case PlayerVehicleLogEvent(
            timestamp, player_name, player_id, vehicle_name, vehicle_id
        ):
            action = PlayerVehicleLog.action_for_event(event)
            character, player, *_ = await aget_or_create_character(
                player_name, player_id, http_client_mod, http_client
            )
            if not character:
                logger.warning(
                    f"Skipping vehicle event for {player_name} — character could not be resolved"
                )
                return
            await PlayerVehicleLog.objects.acreate(
                timestamp=timestamp,
                character=character,
                vehicle_game_id=vehicle_id,
                vehicle_name=vehicle_name,
                action=action,
            )
            if action in [
                PlayerVehicleLog.Action.BOUGHT,
                PlayerVehicleLog.Action.ENTERED,
            ]:
                await stamp_vehicle_game_id(character, vehicle_name, vehicle_id)
            if action == PlayerVehicleLog.Action.ENTERED:
                if is_police_vehicle(vehicle_name):
                    if character.criminal_score > 0:
                        asyncio.create_task(
                            _despawn_police_vehicle_for_criminal(
                                http_client_mod, character, player, vehicle_name
                            )
                        )
                    else:
                        asyncio.create_task(
                            _show_police_popup(
                                http_client_mod,
                                character_guid=character.guid,
                                player_id=str(player.unique_id),
                            )
                        )

            if action in [
                PlayerVehicleLog.Action.ENTERED,
                PlayerVehicleLog.Action.EXITED,
            ]:
                asyncio.create_task(
                    handle_player_vehicle_mod_check(
                        character, player, http_client_mod, action
                    )
                )
                from amc.guilds import handle_guild_session

                asyncio.create_task(
                    handle_guild_session(
                        character,
                        player,
                        http_client_mod,
                        action.label.upper(),
                        vehicle_name,
                    )
                )

            #  asyncio.create_task(delay(register_player_vehicles(http_client_mod, character, player), 5))
            if action == PlayerVehicleLog.Action.BOUGHT and vehicle_name == "Vulcan":
                await player_donation(2_250_000, character)
            if action == PlayerVehicleLog.Action.SOLD and is_current_event:
                asyncio.create_task(
                    on_vehicle_sold(character, vehicle_name, http_client_mod)
                )
            if (
                discord_client
                and ctx.get("startup_time")
                and timestamp > ctx.get("startup_time")
            ):
                forward_message = (
                    settings.DISCORD_VEHICLE_LOGS_CHANNEL_ID,
                    f"{player_name} ({player_id}) {action.label} vehicle: {vehicle_name} ({vehicle_id})",
                )

        case PlayerLoginLogEvent(timestamp, player_name, player_id):
            # Exclusive-progression: a fresh login means the following burst of
            # PlayerLevelChanged lines (the game logs all 7 level types right
            # after every login) carries the client's login-time levels —
            # reset the per-type "seen" tracker so those events are checked
            # against the stored levels (see the level-changed case below).
            # The reset happens under the per-player lock and before any await,
            # so no level event of this player can be processed before the
            # tracker is armed (the lock is uncontended here — fast path).
            async with _player_level_lock(player_id):
                stale_seen = _login_level_types_seen.get(player_id)
                if stale_seen:
                    # Previous burst never completed (crash-eaten lines, or a
                    # level type the game stopped emitting).  Surface the drift
                    # instead of silently re-classifying the next burst.
                    logger.info(
                        "Login burst for %s (%s) incomplete: %d/7 level types seen",
                        player_name,
                        player_id,
                        len(stale_seen),
                    )
                _login_level_types_seen[player_id] = set()
                # ServerStarted forgiveness: the first login of each player
                # after a server (re)start is refresh-only — buffered or
                # crash-eaten lines make judgment unreliable (see the
                # ServerStarted case below).  Re-derive per login so an
                # incomplete burst never extends the forgiveness to later
                # logins.
                if player_id not in _logins_since_restart:
                    _unjudged_bursts.add(player_id)
                else:
                    _unjudged_bursts.discard(player_id)
                _logins_since_restart.add(player_id)
            # For login events, resolve GUID with retries *before* creating the
            # character.  Login log lines arrive before the game server has fully
            # loaded the player, so the single-attempt lookup in
            # aget_or_create_character often returns None.  The retry loop
            # bypasses the cache on the first attempt and retries with short
            # sleeps, giving the game server time to populate the player data.
            login_guid, login_player_info = await _resolve_guid_for_login(
                http_client, http_client_mod, player_id, player_name,
            )

            # Race-safe new-player detection: check DB *before*
            # aget_or_create_character, because sibling log events
            # (vehicle-entered, level-changed) that arrive within
            # milliseconds of the login may create the Character row
            # concurrently, causing aget_or_create_character to return
            # character_created=False even for a genuinely new player.
            is_new_player = False
            if login_guid:
                is_new_player = not await Character.objects.filter(
                    guid=login_guid
                ).aexists()

            (
                character,
                player,
                character_created,
                player_info,
            ) = await aget_or_create_character(
                player_name, player_id, http_client_mod, http_client,
                character_guid=login_guid,
            )
            # Merge player_info from the login resolver if aget_or_create_character
            # didn't already obtain it from the mod server.
            if not player_info and login_player_info:
                player_info = login_player_info
            is_current_event = ctx.get("startup_time") and timestamp > ctx.get(
                "startup_time"
            )

            # Re-apply a persisted mute (account-level, survives restarts).
            # Fire-and-forget: login is never gated on the mute; the mod keeps
            # mutes in session RAM, so this restores them after every restart.
            if player is not None:
                from amc.mute import reapply_mute_on_login

                asyncio.create_task(reapply_mute_on_login(player, http_client_mod))
                # Deliver any queued bank -> wallet payout (moderation
                # clawback corrections) — fire-and-forget, login is never
                # gated on it. Balance-guarded; unpaid rows retry next login.
                asyncio.create_task(
                    _deliver_pending_payouts_safe(player, http_client_mod)
                )

            # --- Immediate actions (no GUID needed) ---
            if character:
                await process_login_event(character.id, timestamp, hostname)
                asyncio.create_task(send_player_messages(http_client_mod, player))
                # force=True: the game drops the modded display name on relog,
                # so the "already pushed" cache must not suppress the re-push.
                await refresh_player_name(character, http_client_mod, force=True)
                # Non-blocking auto-moderation of the display name (LLM judge)
                # — login is never gated on it; failures degrade to no-op.
                from amc.name_policy import run_name_moderation

                asyncio.create_task(
                    run_name_moderation(
                        character, player, http_client, http_client_mod
                    )
                )

            if is_current_event:
                # Welcome announcement in global chat (doesn't need GUID).
                # Greet with the effective display base name — an admin/LLM
                # forced_name overrides the player's chosen name across all
                # characters, so 'Welcome back' must reflect the renamed name,
                # not the raw chosen one. `refresh_player_name` (run above)
                # already resolved forced_name into the account; read it here.
                # Deterministic — no LLM gating on login.
                try:
                    welcome_name = player.forced_name or character.name
                    # Greeting uses the account's most recent login BEFORE this
                    # one: this login's status log is already open (see
                    # process_login_event above), so "latest login" would be
                    # now, and the character row's own last_online is stale for
                    # an old duplicate character (which would wrongly say
                    # "Long time no see").
                    greeting_last_online = await _previous_login_before(
                        player, character, timestamp
                    )
                    # Daily login reward (per Steam account, one per calendar
                    # day). Claim before building the greeting so the
                    # announcement can carry the streak.
                    login_reward = None
                    if character is not None and player is not None:
                        login_reward = await claim_daily_login_reward(
                            character, player, http_client_mod
                        )
                    # The claim above may have moved the streak (and therefore
                    # the L tag) — re-push the display name so today's login
                    # carries today's streak instead of the pre-claim value.
                    if login_reward is not None and character is not None:
                        await refresh_player_name(character, http_client_mod)
                    welcome_message, _is_new = get_welcome_message(
                        welcome_name,
                        is_new=is_new_player,
                        last_online=greeting_last_online,
                        login_streak=(
                            login_reward.streak if login_reward else None
                        ),
                        reward_amount=(
                            login_reward.amount if login_reward else None
                        ),
                    )
                    if welcome_message:
                        asyncio.create_task(
                            announce(welcome_message, http_client, delay=5)
                        )
                except Exception as e:
                    logger.exception(f"Failed to greet player: {e}")

                # Fire-and-forget: GUID-dependent actions (popup, tag checks, teleport)
                asyncio.create_task(
                    _login_guid_dependent_actions(
                        character,
                        player,
                        player_name,
                        player_id,
                        http_client,
                        http_client_mod,
                        is_new_player,
                    )
                )

                # Fire-and-forget: sync faction Discord role on login
                if discord_client and player.discord_user_id:
                    try:
                        membership = await FactionMembership.objects.aget(player=player)
                        guild = discord_client.get_guild(settings.DISCORD_GUILD_ID)
                        if guild:
                            member = guild.get_member(player.discord_user_id)
                            if member:
                                from amc_cogs.faction import sync_faction_discord_role

                                discord_client.loop.create_task(
                                    sync_faction_discord_role(
                                        guild, member, membership.faction
                                    )
                                )
                    except FactionMembership.DoesNotExist:
                        pass

            if (
                discord_client
                and ctx.get("startup_time")
                and timestamp > ctx.get("startup_time")
            ):
                forward_message = (
                    settings.DISCORD_GAME_CHAT_CHANNEL_ID,
                    f"**🟢 Player Login:** {player_name}",
                )

        case PlayerLogoutLogEvent(timestamp, player_name, player_id):
            character = (
                await Character.objects.with_last_login()
                .filter(
                    name=player_name, guid__isnull=False, player__unique_id=player_id
                )
                .order_by("-last_login")
                .afirst()
            )
            if character:
                await process_logout_event(character.id, timestamp)
                # End any active police session
                from amc.police import deactivate_police
                from amc.criminals import escalate_heat_on_logout

                await deactivate_police(character, None)
                # Auto-arrest if logging out near police while wanted
                await escalate_heat_on_logout(character, http_client, http_client_mod)
            if (
                discord_client
                and ctx.get("startup_time")
                and timestamp > ctx.get("startup_time")
            ):
                forward_message = (
                    settings.DISCORD_GAME_CHAT_CHANNEL_ID,
                    f"**🔴 Player Logout:** {player_name}",
                )

        case LegacyPlayerLogoutLogEvent(timestamp, player_name):
            character = await Character.objects.aget(
                Exists(
                    PlayerStatusLog.objects.filter(
                        character=OuterRef("pk"), timespan__upper_inf=True
                    )
                ),
                name=player_name,
            )
            await process_logout_event(character.id, timestamp)
            # End any active police session
            from amc.police import deactivate_police
            from amc.criminals import escalate_heat_on_logout

            await deactivate_police(character, None)
            # Auto-arrest if logging out near police while wanted
            await escalate_heat_on_logout(character, http_client, http_client_mod)

        case CompanyAddedLogEvent(
            timestamp, company_name, is_corp, owner_name, owner_id
        ) | CompanyRemovedLogEvent(
            timestamp, company_name, is_corp, owner_name, owner_id
        ):
            character, *_ = await aget_or_create_character(
                owner_name, owner_id, http_client_mod, http_client
            )
            if not character:
                logger.warning(
                    f"Skipping company event for {owner_name} — character could not be resolved"
                )
                return
            company, company_created = await Company.objects.aget_or_create(
                name=company_name,
                owner=character,
                is_corp=is_corp,
                defaults={"first_seen_at": timestamp},
            )
            if company_created and is_corp:
                # Announce license requirements
                pass

        case PlayerRestockedDepotLogEvent(timestamp, player_name, depot_name):
            # TODO: skip if no client
            player_id = None
            if http_client:
                players = await get_players(http_client)
                for p_id, p_data in players:
                    if player_name == p_data["name"]:
                        player_id = p_id
                        break
            if player_id is None:
                raise Exception("Player not found")

            character = (
                await Character.objects.select_related("player")
                .filter(name=player_name, player__unique_id=int(player_id))
                .alatest("status_logs__timespan__startswith")
            )
            await PlayerRestockDepotLog.objects.acreate(
                timestamp=timestamp,
                character=character,
                depot_name=depot_name,
            )
            # No payout here: the flat subsidy this branch used to pay is
            # replaced by the depot resupply ramp, paid from the mod's
            # ServerCargoArrived handover event (amc/handlers/depot_resupply.py).
            # Paying both would settle one handover twice, and this chat line
            # carries no depot GUID, no quantity and no fill, so it cannot tell
            # a handover from the owner pressing Restock. The row is still
            # written — the dashboard reads it (amc/api/routes.py).
            if (
                discord_client
                and ctx.get("startup_time")
                and timestamp > ctx.get("startup_time")
            ):
                forward_message = (
                    settings.DISCORD_GAME_CHAT_CHANNEL_ID,
                    f"**📦 Player Restocked Depot:** {player_name} (Depot: {depot_name})",
                )

        case PlayerCreatedCompanyLogEvent(timestamp, player_name, company_name):
            # Handled by CompanyAddedLogEvent, if created
            pass

        case PlayerLevelChangedLogEvent(
            timestamp, player_name, player_id, level_type, level_value
        ):
            field_name = _LEVEL_FIELD_BY_TYPE.get(level_type)
            if field_name is None:
                raise ValueError("Unknown level type")

            # Per-player serialization (C1 fix): arq completion order is not
            # log order, but burst classification and the stored-level updates
            # are only correct when this player's events process in log order.
            # The uncontended fast path doesn't yield, so an earlier-enqueued
            # event for this player always classifies first.
            async with _player_level_lock(player_id):
                # Prefer GUID-carrying rows, then the newest (H2): a transient
                # GUID-less duplicate with the same (player, name) can exist —
                # same idiom as the models layer.
                character = (
                    await Character.objects.filter(
                        name=player_name, player__unique_id=player_id
                    )
                    .order_by(F("guid").asc(nulls_last=True), "-id")
                    .afirst()
                )
                if character is None:
                    # Tagged display names ("[R] Name", "[*] Name") never match
                    # the stored name — fall back to the player's most recently
                    # active character so every level event still lands on a
                    # row.  NULL last_login (never-logged-in character) must
                    # sort LAST (C2): Postgres DESC puts NULLs first, which
                    # would route the event to a character that never played.
                    character = (
                        await Character.objects.with_last_login()
                        .filter(player__unique_id=player_id)
                        .order_by(F("last_login").desc(nulls_last=True))
                        .afirst()
                    )
                if character is None:
                    (
                        character,
                        _player,
                        _character_created,
                        _player_info,
                    ) = await aget_or_create_character(
                        player_name, player_id, http_client_mod, http_client
                    )
                if character is None:
                    logger.warning(
                        f"Skipping level event for {player_name} — character could not be resolved"
                    )
                    return

                # First occurrence of a level type after a login = the login
                # snapshot; later events in the same session are in-session
                # gains.  Bursts flagged in _unjudged_bursts (first login after
                # a server restart) refresh stored levels but are never judged.
                seen_types = _login_level_types_seen.get(player_id)
                at_login = seen_types is not None and field_name not in seen_types
                judged = player_id not in _unjudged_bursts
                if seen_types is not None:
                    seen_types.add(field_name)
                    if len(seen_types) >= len(_ALL_LEVEL_FIELDS):
                        _login_level_types_seen.pop(player_id, None)
                        _unjudged_bursts.discard(player_id)

                stored_level = getattr(character, field_name)
                if (
                    at_login
                    and judged
                    and character.exclusive_progression is True
                    and stored_level is not None
                    and level_value > stored_level
                ):
                    # Login snapshot above what this player's own observed
                    # sessions left behind — client-side progression means
                    # those levels were earned outside this server.
                    logger.warning(
                        f"Exclusive progression broken for {character.name} "
                        f"(unique_id={player_id}): {field_name} {stored_level} → "
                        f"{level_value} at login"
                    )
                    await Character.objects.filter(pk=character.pk).aupdate(
                        exclusive_progression=False
                    )
                    # Persist the break (H1): journald warnings are ephemeral —
                    # the flag needs an auditable who/when/old→new record.
                    await ExclusiveProgressionBreak.objects.acreate(
                        character=character,
                        level_field=field_name,
                        stored_level=stored_level,
                        seen_level=level_value,
                    )
                elif (
                    at_login
                    and judged
                    and character.exclusive_progression is True
                    and stored_level is not None
                    and level_value < stored_level
                ):
                    # Client save rolled back (restore/tamper) — not "leveled
                    # outside", so the flag survives.  Gated to tracked
                    # characters (M1): untracked veterans share the channel,
                    # and a rolled-back save there is routine.
                    logger.warning(
                        f"Level regression at login for {character.name} "
                        f"(unique_id={player_id}): {field_name} {stored_level} → "
                        f"{level_value}"
                    )

                # Every level event keeps the stored level current.
                await Character.objects.filter(pk=character.pk).aupdate(
                    **{field_name: level_value}
                )

                # Arm: a character whose entire level table is exactly all-1 is
                # a fresh account — every level it ever gains is observable
                # here.  Read-then-write on purpose (M2): racing an arming
                # update against a concurrent same-player break requires two
                # events for one player to interleave, which the per-player
                # lock prevents; don't "fix" this into a compare-and-swap.
                # Note arming lands one login late when the character row
                # didn't exist yet at GUID resolution (new player) — accepted.
                if at_login and character.exclusive_progression is None:
                    is_fresh_account = await Character.objects.filter(
                        pk=character.pk,
                        **{field: 1 for field in _ALL_LEVEL_FIELDS},
                    ).aexists()
                    if is_fresh_account:
                        logger.info(
                            f"Armed exclusive progression for new character "
                            f"{character.name} (unique_id={player_id})"
                        )
                        await Character.objects.filter(pk=character.pk).aupdate(
                            exclusive_progression=True
                        )

        case ServerStartedLogEvent(timestamp, _version):
            # Exclusive-progression: buffered burst lines from before the
            # restart may still be in flight, and a crash can eat level-gain
            # lines entirely.  Drop stale trackers and forgive the first login
            # of each player (refresh-only, no judgment) — see the
            # PlayerLevelChanged case.
            _login_level_types_seen.clear()
            _logins_since_restart.clear()
            _unjudged_bursts.clear()

            # Close any stale police sessions from before the restart
            await PoliceSession.objects.filter(ended_at__isnull=True).aupdate(
                ended_at=timezone.now()
            )
            logger.info("Closed stale police sessions on server start")

            # Close the play sessions this restart interrupted. Only sessions
            # that were plausibly live are closed, and only for this host —
            # a restart of the event server must not truncate sessions on the
            # main server. Stale open ranges are left to the repair command.
            from amc import sessions as session_integrity

            await session_integrity.close_sessions_on_restart(hostname, timestamp)

            # Staggered mod-API write batches. Each item retries transient
            # failures with backoff; a permanently failing item is logged and
            # skipped instead of aborting the rest of its batch.
            _track_restart_spawn(spawn_restarting_dealerships(http_client_mod), 15)
            _track_restart_spawn(spawn_world_assets(http_client_mod), 20)
            _track_restart_spawn(spawn_restarting_garages(http_client_mod), 25)
            _track_restart_spawn(spawn_pinned_announcement(http_client_mod), 30)
            _track_restart_spawn(spawn_world_vehicle_decals(http_client_mod), 30)
            _track_restart_spawn(spawn_display_vehicles(http_client_mod), 35)

        case UnknownLogEntry():
            logger.warning("Unknown log entry: %s", event)
        case SecurityAlertLogEvent():
            pass
        case _:
            pass

    if (
        forward_message
        and discord_client
        and ctx.get("startup_time")
        and timestamp > ctx.get("startup_time")
        and hostname == "asean-mt-server"
    ):
        channel_id, content = forward_message
        enqueue_discord_message(channel_id, content, timestamp)


async def process_log_line(ctx, line):
    log, event = parse_log_line(line)
    server_log, server_log_created = await ServerLog.objects.aget_or_create(
        timestamp=log.timestamp,
        hostname=log.hostname,
        tag=log.tag,
        text=log.content,
        log_path=log.log_path,
    )
    if not server_log_created and server_log.event_processed:
        return {"status": "duplicate", "timestamp": event.timestamp}

    # TODO rename context variable names
    # Separate main server and event server sessions
    match log.hostname:
        case "asean-mt-server":
            http_client = ctx.get("http_client")
            http_client_mod = ctx.get("http_client_mod")
        case "motortown-server-event":
            http_client = ctx.get("http_client_event")
            http_client_mod = ctx.get("http_client_event_mod")
        case _:
            http_client = ctx.get("http_client")
            http_client_mod = ctx.get("http_client_mod")

    await process_log_event(
        event,
        http_client=http_client,
        http_client_mod=http_client_mod,
        ctx=ctx,
        hostname=log.hostname,
    )

    server_log.event_processed = True
    await server_log.asave(update_fields=["event_processed"])

    return {"status": "created", "timestamp": event.timestamp}
