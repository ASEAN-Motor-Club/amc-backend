"""Fire Department (``[AMC FD]``) — duty sessions, fire tracking, response pay.

**Modless by design.** Everything here reads the game's own Host Web API
(``/fire/list`` and ``/player/list``); there is no UE4SS hook, no pak, and no
dependance on a mod release. That is a deliberate constraint: the game credits
fire payouts straight to the player wallet where the backend cannot see them,
so AMC pays its own money instead of trying to mirror the game's number.

Two independent money paths:

1. **Salary** — an on-duty firefighter's UBI tick is multiplied by
   ``BankPolicy.fire_salary_multiplier`` (see ``amc.ubi``), exactly like
   on-duty police. Free toggle, no session cap.
2. **Weekly bonus** — the responders of the game-local week that just ended
   are paid ``BankPolicy.fire_weekly_bonus_1/2/3`` for rank 1-3 plus a flat
   ``fire_weekly_bonus_rest`` for every other responder.

A per-fire response reward curve (``fire_reward_per_cell`` / ``_floor`` /
``_ceiling``) also exists, but the club keeps all three at 0 (off): UBI while
on duty is the incentive. Responses still count toward rank, leaderboard and
the weekly counter while the reward is off.

Rank (``[AMC FD SGT]`` …) is a recognition-only badge earned on lifetime cells
extinguished; it shows in the display name only while on duty and pays nothing.

Attribution uses the game's own ``/fire/list`` report: ``extinguishing_players``
names who is spraying water, and presence at the scene is the fallback. A fire
that closes with nobody attended expired by itself and pays nothing.
"""

from __future__ import annotations

import logging
import math
import re
from datetime import timedelta

from asgiref.sync import sync_to_async
from django.core.cache import cache
from django.db.models import F
from django.utils import timezone

from amc.game_server import announce, game_api_request, get_players_with_location
from amc.mod_server import transfer_money
from amc.models import (
    Character,
    FireDutySession,
    FireIncident,
    FireIncidentResponder,
    FirePlaceSample,
    FireWeeklyResponse,
    ServerLog,
)
from amc.pipeline.profit import on_player_profit
from amc.player_tags import refresh_player_name
from amc_finance.models import BankPolicy
from amc_finance.services import send_fund_to_player_wallet

logger = logging.getLogger(__name__)

FIRE_DUTY_LABEL = "Fire Department Salary"
FIRE_REWARD_LABEL = "Fire Response Reward"
FIRE_WEEKLY_BONUS_LABEL = "Weekly Fire Response Bonus"

# Weekly leaderboard prize: the top 3 responders of the week that just ended
# are paid this (rank 1, 2, 3), and every other responder gets the flat rest
# bonus. BankPolicy values override; these are the fallbacks when the policy
# row is unreadable, mirroring fire_reward_amount.
FIRE_WEEKLY_BONUS_DEFAULTS = (80_000, 60_000, 40_000, 10_000)
FIRE_WEEKLY_PAYOUT_RANKS = 3

# Fire rank ladder — RECOGNITION ONLY, no pay. A rank is earned on lifetime
# cells extinguished (``Character.fire_cells_extinguished``) and shows on the
# display name only while on duty, as ``[AMC FD <RANK>]`` (see
# ``amc.player_tags``). Every named responder is credited the incident's
# peak cells, so a crew shares one fire's size rather than splitting it.
FIRE_RANK_THRESHOLDS: tuple[tuple[int, str], ...] = (
    (50_000, "SGT"),
    (150_000, "LT"),
    (300_000, "CPT"),
    (500_000, "CHIEF"),
)


def fire_rank(cells: int) -> str | None:
    """Fire Department rank earned at ``cells`` lifetime cells, or None."""
    earned = None
    for threshold, name in FIRE_RANK_THRESHOLDS:
        if cells >= threshold:
            earned = name
        else:
            break
    return earned


def next_fire_rank(cells: int) -> tuple[int, str] | None:
    """The next ``(threshold, rank)`` above ``cells``; None at the top."""
    for threshold, name in FIRE_RANK_THRESHOLDS:
        if cells < threshold:
            return threshold, name
    return None


def fire_duty_badge(rank: str | None) -> str:
    """On-duty display badge, e.g. ``[AMC FD SGT]`` (plain ``[AMC FD]`` at none)."""
    return f"[AMC FD {rank}]" if rank else "[AMC FD]"


# Poller cadence. One /fire/list + one /player/list per tick (both are cached
# for 1s upstream), so 30s costs nothing and still catches short engagements.
POLL_SECONDS = 30
# Cache flag: has the poller seen one snapshot yet (suppresses boot announcement burst).
PRIME_CACHE_KEY = "fire_poller_primed"

# Presence radius: fires report `fire_radius` in game units (~1 cm each).
# Players park outside the burning area and spray inwards, so widen it.
PRESENCE_RADIUS_MULTIPLIER = 2.0
PRESENCE_MIN_UNITS = 1_500.0
# Two open incidents only count as the same fire if they are this close (or
# within the fire's own radius) — fire centres drift as cells burn down.
MATCH_LOCATION_UNITS = 1_000.0

# How far away a /respond declaration will look for a fire to claim (5 km).
FIRE_DECLARE_RADIUS_UNITS = 500_000.0

# Presence alone never counts: only a captured spray report credits a response.
# Bound the treasury exposure of someone idling in a fire truck all day.
FIRE_RESPONSE_DAILY_CAP = 10
# How long an untracked incident may stay open before the poller gives up on it.
INCIDENT_MAX_AGE_HOURS = 6
# A game-server restart makes /fire/list briefly come back empty; the poller
# closes the open incidents, then the same fires reappear on the next tick.
# A fire closed this recently is the SAME incident, not a new one: reopen it
# (same AMC id, no duplicate row, no second "fire spotted" announcement).
INCIDENT_REOPEN_WINDOW_MINUTES = 15


async def is_fire_duty(character) -> bool:
    """True when the character has an open fire duty session."""
    return await FireDutySession.objects.filter(
        character=character, ended_at__isnull=True
    ).aexists()


async def get_active_fire_duty_character_ids() -> set[int]:
    """Character ids currently on fire duty — one query for the UBI tick."""
    return {
        character_id
        async for character_id in FireDutySession.objects.filter(
            ended_at__isnull=True
        ).values_list("character_id", flat=True)
    }


async def get_active_fire_duty_count() -> int:
    return await FireDutySession.objects.filter(ended_at__isnull=True).acount()


async def activate_fire_duty(character, session):
    """Start a fire duty session and refresh the display tag."""
    await FireDutySession.objects.filter(
        character=character, ended_at__isnull=True
    ).aupdate(ended_at=timezone.now())

    await FireDutySession.objects.acreate(character=character)
    await refresh_player_name(character, session)


async def deactivate_fire_duty(character, session):
    """End the open fire duty session and drop the display tag."""
    await FireDutySession.objects.filter(
        character=character, ended_at__isnull=True
    ).aupdate(ended_at=timezone.now())

    await refresh_player_name(character, session)


async def get_fire_salary_multiplier():
    return await sync_to_async(BankPolicy.get_fire_salary_multiplier)()


def location_coords(location) -> tuple[float, float, float] | None:
    """Coords from either Location shape a command context can carry.

    The native API and the mod's /players return ``{"X": .., "Y": .., "Z": ..}``
    (see ``game_server._parse_location_string``); older callers pass the raw
    ``"X=.. Y=.. Z=.."`` string. Accept both.
    """
    if not location:
        return None
    if isinstance(location, dict):
        try:
            return (float(location["X"]), float(location["Y"]), float(location["Z"]))
        except (KeyError, TypeError, ValueError):
            return None
    return parse_location(location)


# The coordinate→place lookup trusts the nearest announcement sample only
# within this radius. Announcement samples cover the whole map and beyond the
# last one the answer is a guess; a wrong place name is worse than none.
FIRE_PLACE_MAX_DISTANCE_UNITS = 300_000.0  # 3 km


async def place_for_coords(x, y, z) -> str:
    """Nearest place name the game itself has announced near these coords.

    The poller only receives coordinates — the game's own "Near <place>"
    wording comes from the spotting announcement — so the nearest
    FirePlaceSample stands in for it on fires that were never announced.
    Returns "" when nothing is within FIRE_PLACE_MAX_DISTANCE_UNITS.
    """
    if x is None or y is None or z is None:
        return ""
    nearest = await (
        FirePlaceSample.objects.annotate(
            dist=(
                (F("x") - x) * (F("x") - x)
                + (F("y") - y) * (F("y") - y)
                + (F("z") - z) * (F("z") - z)
            )
        )
        .filter(dist__lte=FIRE_PLACE_MAX_DISTANCE_UNITS**2)
        .order_by("dist")
        .afirst()
    )
    return nearest.place if nearest is not None else ""


async def record_place_sample(place: str, location) -> None:
    """Remember one announcement's (place, coordinates) pair for future lookups."""
    if not place or location is None:
        return
    x, y, z = (round(float(value)) for value in location)
    await FirePlaceSample.objects.aget_or_create(place=place, x=x, y=y, z=z)


async def declare_fire_response(incident, character):
    """Mark ``character`` as a declared responder for one incident."""
    now = timezone.now()
    responder, created = await FireIncidentResponder.objects.aget_or_create(
        incident=incident,
        character=character,
        defaults={"first_seen": now, "last_seen": now, "declared": True},
    )
    if not created and not responder.declared:
        responder.declared = True
        await responder.asave(update_fields=["declared"])
    return responder


async def respond_to_fire(character, incident_id: int):
    """Declare a response to a specific open incident by its AMC id (pk)."""
    incident = await FireIncident.objects.filter(
        pk=incident_id, closed_at__isnull=True
    ).afirst()
    if incident is None:
        return None
    await declare_fire_response(incident, character)
    return incident


async def respond_to_nearest_fire(character, location):
    """Declare a response to the fire nearest the player.

    Returns ``(incident, distance_units)``. The incident is None when there is
    nothing open within FIRE_DECLARE_RADIUS_UNITS. The player types no id:
    the nearest incident to their own position is claimed (the ``/fire <id>``
    command claims by AMC incident id instead).
    """
    coords = location_coords(location)
    if coords is None:
        return None, None

    nearest = None
    nearest_distance = None
    async for incident in FireIncident.objects.filter(closed_at__isnull=True):
        distance = _distance((incident.x, incident.y, incident.z), coords)
        if nearest_distance is None or distance < nearest_distance:
            nearest, nearest_distance = incident, distance

    if (
        nearest is None
        or nearest_distance is None
        or nearest_distance > FIRE_DECLARE_RADIUS_UNITS
    ):
        return None, nearest_distance

    await declare_fire_response(nearest, character)
    return nearest, nearest_distance


FIRE_STATUS_BURNING = "burning"
FIRE_STATUS_SPOTTED = "spotted"
FIRE_STATUS_RESPONDING = "responding"
FIRE_STATUS_BEING_SPRAYED = "being_sprayed"


def fire_incident_status(incident, responders=()) -> str:
    """Most-advanced known state of an open fire, for the ``/fire`` list.

    Ordered by strength of evidence: the game naming a sprayer beats a
    declaration/observation, which beats a spotting announcement, which beats
    "only known from the /fire/list poll".
    """
    responders = list(responders)
    if any(getattr(r, "spray_reported", False) for r in responders):
        return FIRE_STATUS_BEING_SPRAYED
    if any(
        getattr(r, "declared", False) or getattr(r, "observed", False)
        for r in responders
    ):
        return FIRE_STATUS_RESPONDING
    if incident.spotted_at is not None:
        return FIRE_STATUS_SPOTTED
    return FIRE_STATUS_BURNING


def presence_radius(fire_radius: float) -> float:
    """Radius (game units) within which a player counts as responding."""
    return max(float(fire_radius or 0) * PRESENCE_RADIUS_MULTIPLIER, PRESENCE_MIN_UNITS)


def is_eligible_for_reward(
    presence_seconds: float,
    rewarded_today: int,
    *,
    declared: bool = False,
    observed: bool = True,
    spray_reported: bool = False,
    daily_cap: int | None = None,
) -> bool:
    """Pure gate for crediting a fire response — kept standalone so it is testable.

    Only ``spray_reported`` qualifies: the game itself listed the character in
    the fire's ``extinguishing_players``. Standing near a fire, a long stay, or
    a ``/fire <id>`` declaration earns nothing — the operator's rule is that
    only players who actually sprayed count (duty state is irrelevant, on
    purpose: volunteers).
    """
    cap = FIRE_RESPONSE_DAILY_CAP if daily_cap is None else daily_cap
    if cap and rewarded_today >= cap:
        return False
    return bool(spray_reported)


async def fire_reward_amount(cells: int) -> int:
    """Club payout for one completed fire of ``cells`` peak size.

    Linear in cells between a floor and a ceiling, so a 9-cell bin fire and an
    800-cell blaze do not earn the same. Fire size on prod is measured at
    9-800 cells, a ~90x range that no flat rate covers honestly.

    Returns 0 when the club has the response reward switched off (all three
    BankPolicy knobs at 0) — nothing is paid, the response still counts.
    """
    try:
        policy = await sync_to_async(BankPolicy.load)()
        per_cell = policy.fire_reward_per_cell
        floor = policy.fire_reward_floor
        ceiling = policy.fire_reward_ceiling
    except Exception:
        logger.warning(
            "fire poller: BankPolicy unreadable, using defaults", exc_info=True
        )
        per_cell, floor, ceiling = 0, 0, 0
    return max(floor, min(cells * per_cell, ceiling))


def parse_location(location: str | None) -> tuple[float, float, float] | None:
    """Parse the game API's ``"X=1.0 Y=2.0 Z=3.0"`` location string."""
    if not location:
        return None
    values: dict[str, float] = {}
    for part in str(location).split():
        axis, _, value = part.partition("=")
        try:
            values[axis.strip()] = float(value)
        except ValueError:
            return None
    if not {"X", "Y", "Z"} <= set(values):
        return None
    return values["X"], values["Y"], values["Z"]


def _distance(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


# ----------------------------------------------------- spotting announcement

FIRE_SOURCE_POLL = "poll"
FIRE_SOURCE_ANNOUNCEMENT = "announcement"
FIRE_SPOT_LINE_PREFIX = "Large fire spotted. Fire="
FIRE_SPOT_CHAT_PREFIX = "[CHAT] A large fire has been spotted!"

_FIRE_ID_RE = re.compile(r"Fire=(-?\d+)")
_FIRE_SPOT_CHAT_RE = re.compile(
    r'\[CHAT\] A large fire has been spotted! Near (?P<place>.+?) '
    r'<mt_link target="WorldMapLocation" '
    r'value="(?P<x>-?[\d.]+),(?P<y>-?[\d.]+),(?P<z>-?[\d.]+),'
)


def normalize_fire_id(value: int) -> int:
    """Game log lines print fire ids signed; /fire/list serves them unsigned."""
    return int(value) & 0xFFFFFFFF


def parse_fire_spotted_chat(
    text: str,
) -> tuple[str, tuple[float, float, float]] | None:
    """Pull the place name and world coordinates out of the spotting chat line."""
    match = _FIRE_SPOT_CHAT_RE.search(text or "")
    if match is None:
        return None
    return (
        match.group("place").strip(),
        (
            float(match.group("x")),
            float(match.group("y")),
            float(match.group("z")),
        ),
    )


async def ingest_fire_spotted_announcement(timestamp) -> FireIncident | None:
    """Create or annotate an incident from the game's spotting announcement.

    ID precedence: the announcement pair outranks the /fire/list poll. It is
    two ServerLog lines at the same timestamp — ``Large fire spotted.
    Fire=<id>`` (game id, signed) and ``[CHAT] A large fire has been spotted!
    Near <place> <mt_link value="X,Y,Z,...">`` (place + coordinates). When a
    fire is announced before the poller has seen it, this mints the AMC fire
    id (the row's primary key) and the poller matches it later by (fire_id,
    proximity) as usual. Whichever half arrives second completes the pair,
    so both log-event handlers may call this.
    """
    stamped = ServerLog.objects.filter(timestamp=timestamp)
    id_row = await stamped.filter(text__startswith=FIRE_SPOT_LINE_PREFIX).afirst()
    chat_row = await stamped.filter(text__startswith=FIRE_SPOT_CHAT_PREFIX).afirst()
    if id_row is None or chat_row is None:
        return None
    id_match = _FIRE_ID_RE.search(id_row.text)
    parsed = parse_fire_spotted_chat(chat_row.text)
    if id_match is None or parsed is None:
        return None
    fire_id = normalize_fire_id(int(id_match.group(1)))
    place, location = parsed
    await record_place_sample(place, location)

    candidates = [
        incident
        async for incident in FireIncident.objects.filter(
            fire_id=fire_id, closed_at__isnull=True
        )
    ]
    incident = _match_incident(candidates, location, 0)
    if incident is None:
        return await FireIncident.objects.acreate(
            fire_id=fire_id,
            x=location[0],
            y=location[1],
            z=location[2],
            peak_cells=0,
            first_seen=timestamp,
            last_seen=timestamp,
            first_source=FIRE_SOURCE_ANNOUNCEMENT,
            place=place,
            spotted_at=timestamp,
        )
    update = []
    if incident.spotted_at is None:
        incident.spotted_at = timestamp
        update.append("spotted_at")
    if not incident.place:
        incident.place = place
        update.append("place")
    if update:
        await incident.asave(update_fields=update)
    return incident


# ---------------------------------------------------------------- poller


async def monitor_fires(ctx):
    """Cron: track live fires, attribute responders, pay completed ones.

    Read-only against the game; every write is a backend row or a wallet
    transfer funded by the treasury. Any HTTP failure skips the tick rather
    than raising into the worker.
    """
    http_client = ctx.get("http_client")
    http_client_mod = ctx.get("http_client_mod")
    if http_client is None:
        return

    try:
        payload = await game_api_request(http_client, "/fire/list")
    except Exception:
        logger.warning("fire poller: /fire/list failed", exc_info=True)
        return

    data = (payload or {}).get("data") or {}
    fires = data.get("fires") or []
    now = timezone.now()
    seen: set[int] = set()

    # Fire identity is NOT the fire_id alone. Staging was observed serving four
    # distinct fires that all reported fire_id 4133727198 with different
    # locations, so keying on it alone collapses four fires into one row.
    # Match on (fire_id, nearby location) instead.
    open_incidents = [
        incident
        async for incident in FireIncident.objects.filter(closed_at__isnull=True)
    ]
    by_fire_id: dict[int, list] = {}
    for incident in open_incidents:
        by_fire_id.setdefault(incident.fire_id, []).append(incident)

    # Skip announcements on the first poll after a worker start: every fire
    # already burning in the world looks "new" then, and a 4-fire burst of
    # "fire spotted" chat on every deploy is noise, not signal.
    primed = bool(await cache.aget(PRIME_CACHE_KEY))
    if not primed:
        await cache.aset(PRIME_CACHE_KEY, True, timeout=None)

    for fire in fires:
        parsed = _read_fire(fire)
        if parsed is None:
            continue
        fire_id, cells, radius, location = parsed

        candidates = by_fire_id.get(fire_id, [])
        incident = _match_incident(candidates, location, radius)
        if incident is None:
            incident = await _reopen_recent_incident(fire_id, location, radius, now)
            if incident is not None:
                by_fire_id.setdefault(fire_id, []).append(incident)
        if incident is None:
            incident = await FireIncident.objects.acreate(
                fire_id=fire_id,
                x=location[0],
                y=location[1],
                z=location[2],
                peak_cells=cells,
                first_seen=now,
                last_seen=now,
            )
            by_fire_id.setdefault(fire_id, []).append(incident)
            await _announce_new_fire(cells, http_client, primed)
        else:
            incident.last_seen = now
            update = ["last_seen"]
            if cells > incident.peak_cells:
                incident.peak_cells = cells
                update.append("peak_cells")
            await incident.asave(update_fields=update)
        seen.add(incident.id)

        try:
            await _track_responders(
                incident, radius, location, http_client, now, _read_sprayers(fire)
            )
        except Exception:
            logger.warning("fire poller: responder tracking failed", exc_info=True)

    await _close_vanished(seen, ctx, http_client, http_client_mod, now)


async def _reopen_recent_incident(fire_id, location, radius, now):
    """Reuse the incident a fire had before a restart closed it.

    A game-server restart serves one or two empty /fire/list ticks; the poller
    closes every open incident and the same fires come back right after. The
    closed row (same fire_id, same spot, closed within the reopen window) is
    that fire, not a new one: clear the close and keep the same AMC id, so no
    duplicate row and no second "fire spotted" announcement.
    """
    horizon = now - timedelta(minutes=INCIDENT_REOPEN_WINDOW_MINUTES)
    closed = [
        incident
        async for incident in FireIncident.objects.filter(
            fire_id=fire_id, closed_at__gte=horizon
        ).order_by("-closed_at")
    ]
    incident = _match_incident(closed, location, radius)
    if incident is None:
        return None
    incident.closed_at = None
    incident.closed_reason = ""
    incident.last_seen = now
    await incident.asave(update_fields=["closed_at", "closed_reason", "last_seen"])
    return incident


def _match_incident(candidates, location, radius):
    """Pick the open incident that is this fire: same fire_id AND nearby.

    Staging serves several distinct fires under one shared fire_id, so the id
    alone would merge them. The nearest same-id incident within the fire's own
    radius (never below MATCH_LOCATION_UNITS) wins.
    """
    limit = max(float(radius or 0), MATCH_LOCATION_UNITS)
    best = None
    best_distance = None
    for incident in candidates:
        distance = _distance((incident.x, incident.y, incident.z), location)
        if distance <= limit and (best_distance is None or distance < best_distance):
            best, best_distance = incident, distance
    return best


def _read_fire(
    fire: dict,
) -> tuple[int, int, float, tuple[float, float, float]] | None:
    try:
        fire_id = int(fire["fire_id"])
        cells = int(fire.get("num_cells") or 0)
        radius = float(fire.get("fire_radius") or 0)
    except (KeyError, TypeError, ValueError):
        return None
    location = parse_location(fire.get("location"))
    if location is None:
        return None
    return fire_id, cells, radius, location


def _read_sprayers(fire: dict) -> list[dict]:
    """Characters the game says are spraying this fire, keyed by guid.

    The payload carries unique_id, character_guid and character_name. The name
    is display-only — it comes back wearing the player's AMC tags
    (``[G37L14] yuyou``) and can change mid-session — so attribution keys on
    the guid and falls back to the numeric unique_id.
    """
    out = []
    for entry in fire.get("extinguishing_players") or []:
        if not isinstance(entry, dict):
            continue
        guid = (entry.get("character_guid") or "").strip().upper()
        unique_id = str(entry.get("unique_id") or "").strip()
        if not guid and not unique_id:
            continue
        out.append(
            {"guid": guid, "unique_id": unique_id, "name": entry.get("character_name")}
        )
    return out


async def _announce_new_fire(cells, http_client, primed: bool):
    """Announce a fresh fire only when someone is actually on fire duty.

    Without this the announcement is pure chat noise; with it, it is the whole
    recruitment engine — nobody sees a fire spawn otherwise.
    """
    if not primed:
        return
    try:
        if not await FireDutySession.objects.filter(ended_at__isnull=True).aexists():
            return
        size = "Large" if cells >= 50 else "Small"
        # No coordinates in the text: the game draws fires on the player map,
        # and raw game units (1 unit ~ 1 cm) mean nothing to a player reading
        # chat. The announcement's job is "a fire exists, look at your map".
        await announce(
            f"🔥 {size} fire spotted ({cells} cells)! "
            f"Fire crew, check your map and respond.",
            http_client,
            color="FF6B35",
        )
    except Exception:
        logger.warning("fire poller: announce failed", exc_info=True)


async def _announce_spray_start(incident, character_name, http_client):
    """Game-chat alarm the first time a fire is reported as being sprayed.

    One line per incident: the fire is real and somebody is already fighting
    it, so anyone nearby should come help. Deliberately not gated on fire duty
    or on the poller's primed flag — an alarm is not recruitment — and the
    persisted ``spray_reported`` responder rows keep it to once per incident
    across worker restarts.
    """
    try:
        place = incident.place or await place_for_coords(
            incident.x, incident.y, incident.z
        )
        where = f" near {place}" if place else ""
        await announce(
            f"🚨 ALARM: Firefighters required! {character_name} is spraying a fire"
            f"{where} ({incident.peak_cells:,} cells). "
            f"Type /fire {incident.id} to respond.",
            http_client,
            color="FF6B35",
        )
    except Exception:
        logger.warning("fire poller: spray alarm failed", exc_info=True)


async def _mark_responder(incident, character, now, *, spray_reported=False):
    """Upsert one responder row, never downgrading what was already known."""
    responder = await FireIncidentResponder.objects.filter(
        incident=incident, character=character
    ).afirst()
    if responder is None:
        await FireIncidentResponder.objects.acreate(
            incident=incident,
            character=character,
            first_seen=now,
            last_seen=now,
            observed=True,
            spray_reported=spray_reported,
        )
        return
    responder.last_seen = now
    update = ["last_seen"]
    if not responder.observed:
        responder.observed = True
        update.append("observed")
    if spray_reported and not responder.spray_reported:
        responder.spray_reported = True
        update.append("spray_reported")
    await responder.asave(update_fields=update)


async def _track_responders(
    incident, radius, location, http_client, now, sprayers=None
):
    """Attribute responders to an incident.

    Two independent signals, in order of trust:

    * ``sprayers`` — the game's own ``extinguishing_players`` list. This is
      exact: it names the character (guid + unique_id) the server saw spraying,
      and it is the only signal that survives a fire that dies inside one poll.
    * presence — anyone within ``presence_radius`` of the fire. Kept as the
      fallback for a fire that closed without ever reporting a spray, and for
      a player who was on scene but whose spray the poller never sampled.
    """
    sprayers = sprayers or []
    players = await get_players_with_location(http_client) or []

    limit = presence_radius(radius)
    guids = [
        p["CharacterGuid"]
        for p in players
        if "CharacterGuid" in p and p.get("Location")
    ]
    guids += [s["guid"] for s in sprayers if s.get("guid")]
    if not guids:
        return

    # The Host API upper-cases character guids; the DB column's case has never
    # been pinned down by a test, so match case-insensitively by widening the
    # IN list rather than betting on one casing.
    wanted = {g.upper() for g in guids} | {g.lower() for g in guids}
    characters = {
        c.guid.upper(): c
        async for c in Character.objects.select_related("player").filter(
            guid__in=wanted
        )
    }
    by_unique_id = {}
    missing_ids = [s["unique_id"] for s in sprayers if s.get("unique_id")]
    if missing_ids:
        async for c in Character.objects.select_related("player").filter(
            player__unique_id__in=missing_ids
        ):
            by_unique_id[str(c.player.unique_id)] = c

    # The game naming a sprayer beats anything we can infer from distance.
    alarm = bool(sprayers) and not await FireIncidentResponder.objects.filter(
        incident=incident, spray_reported=True
    ).aexists()
    for sprayer in sprayers:
        character = characters.get(sprayer.get("guid") or "") or by_unique_id.get(
            sprayer.get("unique_id") or ""
        )
        if character is None:
            logger.info(
                "fire poller: sprayer %s has no Character row", sprayer.get("name")
            )
            continue
        await _mark_responder(incident, character, now, spray_reported=True)
        if alarm:
            alarm = False
            await _announce_spray_start(incident, character.name, http_client)

    if not players:
        return

    for player in players:
        guid = (player.get("CharacterGuid") or "").upper()
        character = characters.get(guid)
        player_location = player.get("Location")
        if character is None or not player_location:
            continue
        # get_players_with_location yields X/Y/Z; accept lower-case too so a
        # future parser change cannot silently kill attribution.
        try:
            coords = (
                float(player_location.get("x", player_location["X"])),
                float(player_location.get("y", player_location["Y"])),
                float(player_location.get("z", player_location["Z"])),
            )
        except (KeyError, TypeError, ValueError):
            continue
        if _distance(coords, location) > limit:
            continue

        await _mark_responder(incident, character, now)


async def _close_vanished(seen, ctx, http_client, http_client_mod, now):
    horizon = now - timedelta(hours=INCIDENT_MAX_AGE_HOURS)
    # Materialise before closing: the loop writes closed_at, which is part of
    # the filter, and mutating a live async iterator's result set is undefined.
    open_incidents = [
        incident
        async for incident in FireIncident.objects.filter(
            closed_at__isnull=True, last_seen__gte=horizon
        )
    ]
    for incident in open_incidents:
        if incident.id in seen:
            continue
        await _close_incident(incident, ctx, http_client, http_client_mod, now)


async def _push_fire_rank_up(character, previous_cells: int, session):
    """Refresh the badge when a credited fire promotes the rank.

    The rank only shows while on duty, so an on-duty promotion would stay
    invisible until the firefighter re-toggles unless the name is re-pushed.
    """
    if not session:
        return
    cells = character.fire_cells_extinguished
    if not isinstance(cells, int):
        return
    if fire_rank(cells) == fire_rank(previous_cells):
        return
    try:
        if await is_fire_duty(character):
            await refresh_player_name(character, session)
    except Exception:
        logger.warning(
            "fire rank name refresh failed for %s", character.name, exc_info=True
        )


async def _close_incident(incident, ctx, http_client, http_client_mod, now):
    responders = [
        row
        async for row in FireIncidentResponder.objects.filter(
            incident=incident
        ).select_related("character__player")
    ]

    # A /respond declaration without anyone ever on scene is not an extinguish:
    # somebody typed a command and drove away. A spray report from the game is
    # proof on its own, so it classifies the fire as extinguished even if the
    # sprayer was never sampled inside our radius.
    attended = any(r.observed or r.spray_reported for r in responders)
    if not attended:
        incident.closed_at = now
        incident.closed_reason = "expired"
        await incident.asave(update_fields=["closed_at", "closed_reason"])
        return

    incident.closed_at = now
    incident.closed_reason = "extinguished"
    await incident.asave(update_fields=["closed_at", "closed_reason"])

    # One fire, one size, one payout — every responder gets the same amount.
    # Splitting it would punish the crew play this whole feature exists for.
    reward = await fire_reward_amount(incident.peak_cells)
    paid_total = 0
    for responder in responders:
        if responder.rewarded:
            continue
        character = responder.character
        presence = (responder.last_seen - responder.first_seen).total_seconds()
        rewarded_today = await FireIncidentResponder.objects.filter(
            character=character,
            rewarded=True,
            incident__closed_at__gte=now - timedelta(days=1),
        ).acount()
        if not is_eligible_for_reward(
            presence,
            rewarded_today,
            declared=responder.declared,
            observed=responder.observed,
            spray_reported=responder.spray_reported,
            daily_cap=FIRE_RESPONSE_DAILY_CAP if reward > 0 else 0,
        ):
            continue

        if reward > 0:
            try:
                await send_fund_to_player_wallet(reward, character, FIRE_REWARD_LABEL)
                await transfer_money(
                    http_client_mod,
                    reward,
                    FIRE_REWARD_LABEL,
                    str(character.player.unique_id),
                )
                await on_player_profit(
                    character,
                    0,
                    reward,
                    http_client_mod,
                    http_client=http_client,
                )
            except Exception:
                logger.warning(
                    "fire reward failed for %s", character.name, exc_info=True
                )
                continue

        responder.rewarded = True
        await responder.asave(update_fields=["rewarded"])
        previous_cells = character.fire_cells_extinguished
        if not isinstance(previous_cells, int):
            previous_cells = 0
        character.fire_cells_extinguished = (
            F("fire_cells_extinguished") + incident.peak_cells
        )
        character.fire_responses = F("fire_responses") + 1
        await character.asave(
            update_fields=["fire_cells_extinguished", "fire_responses"]
        )
        # F() leaves an expression on the instance; put the real total back —
        # the rank check below reads it.
        character.fire_cells_extinguished = previous_cells + incident.peak_cells
        await _credit_weekly_response(
            character, current_week_start(now), incident.peak_cells
        )
        await _push_fire_rank_up(character, previous_cells, http_client_mod)
        paid_total += reward

    if paid_total:
        incident.reward_total = paid_total
        await incident.asave(update_fields=["reward_total"])


def current_week_start(moment=None):
    """Monday of the game-local (Asia/Bangkok) week containing ``moment``."""
    local_date = timezone.localtime(moment or timezone.now()).date()
    return local_date - timedelta(days=local_date.weekday())


async def _credit_weekly_response(character, week_start, cells: int):
    """Bump the separate 1-week counter for one credited fire response."""
    row, created = await FireWeeklyResponse.objects.aget_or_create(
        character=character,
        week_start=week_start,
        defaults={"responses": 1, "cells": cells},
    )
    if created:
        return row
    await FireWeeklyResponse.objects.filter(pk=row.pk).aupdate(
        responses=F("responses") + 1,
        cells=F("cells") + cells,
    )
    return row


async def get_fire_weekly_bonuses() -> tuple[int, int, int, int]:
    """(rank1, rank2, rank3, every-other-responder) weekly bonus amounts."""
    try:
        policy = await sync_to_async(BankPolicy.load)()
        return (
            policy.fire_weekly_bonus_1,
            policy.fire_weekly_bonus_2,
            policy.fire_weekly_bonus_3,
            policy.fire_weekly_bonus_rest,
        )
    except Exception:
        logger.warning(
            "fire weekly: BankPolicy unreadable, using defaults", exc_info=True
        )
        return FIRE_WEEKLY_BONUS_DEFAULTS


async def award_weekly_fire_responders(
    now=None, http_client=None, http_client_mod=None
):
    """Pay last week's responders: top 3 by rank, flat bonus for the rest.

    The week is the previous game-local Mon–Sun bucket; rows already carrying
    an awarded_rank are skipped, so a retried cron can never pay twice.
    Returns ``[(character, rank, amount), ...]`` for the calls that succeeded.
    """
    now = now or timezone.now()
    week_start = current_week_start(now) - timedelta(days=7)
    rows = [
        row
        async for row in FireWeeklyResponse.objects.filter(
            week_start=week_start,
            responses__gt=0,
            awarded_rank__isnull=True,
        )
        .select_related("character__player")
        .order_by("-responses", "-cells", "character_id")
    ]
    if not rows:
        return []

    bonuses = await get_fire_weekly_bonuses()
    paid = []
    for rank, row in enumerate(rows, start=1):
        amount = (
            bonuses[rank - 1] if rank <= FIRE_WEEKLY_PAYOUT_RANKS else bonuses[-1]
        )
        if amount <= 0:
            continue
        character = row.character
        try:
            await send_fund_to_player_wallet(amount, character, FIRE_WEEKLY_BONUS_LABEL)
            await transfer_money(
                http_client_mod,
                amount,
                FIRE_WEEKLY_BONUS_LABEL,
                str(character.player.unique_id),
            )
            await on_player_profit(
                character, 0, amount, http_client_mod, http_client=http_client
            )
        except Exception:
            logger.warning(
                "fire weekly bonus failed for %s", character.name, exc_info=True
            )
            continue

        row.awarded_rank = rank
        row.awarded_amount = amount
        await row.asave(update_fields=["awarded_rank", "awarded_amount"])
        paid.append((character, rank, amount))
    return paid


async def reward_weekly_fire_responders(ctx):
    """Cron entry: award the previous week's fire responders.

    Runs daily just after local midnight; only the previous complete week is
    eligible and awarded rows are skipped, so the first run of a new week pays
    and the rest of the week's runs no-op (and a missed Monday self-heals).
    """
    paid = await award_weekly_fire_responders(
        http_client=ctx.get("http_client"),
        http_client_mod=ctx.get("http_client_mod"),
    )
    if not paid:
        return
    logger.info(
        "fire weekly: paid %s",
        ", ".join(f"#{rank} {character.name} ({amount})" for character, rank, amount in paid),
    )
    http_client = ctx.get("http_client")
    if http_client is None:
        return
    try:
        top = [p for p in paid if p[1] <= FIRE_WEEKLY_PAYOUT_RANKS]
        others = len(paid) - len(top)
        message = (
            "🔥 Weekly Fire Response top 3: "
            + ", ".join(f"#{rank} {character.name}" for character, rank, _ in top)
        )
        if others:
            message += f" (+{others} more responders)"
        await announce(
            message,
            http_client,
        )
    except Exception:
        logger.warning("fire weekly: announce failed", exc_info=True)
