import asyncio
import logging
import math
import os
from typing import Any, cast
import urllib.parse
import aiohttp
from yarl import URL
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

_NEG_SENTINEL = "__none__"


class GameApiError(RuntimeError):
    """The Host Web API rejected a request (bad password, disabled route, ...)."""


async def game_api_request(
    session, url, method="get", password="", params={}, timeout=15
):
    # Fall back to the configured Host Web API password.  0.7.20+ rejects every
    # request while the server-side password is empty, so callers that omit it
    # would otherwise silently get {"succeeded": false, "message": "Invalid
    # password"} for everything (that is exactly how /player/list broke).
    if not password:
        password = getattr(settings, "GAME_SERVER_API_PASSWORD", "")
    req_params = {"password": password, **params}
    params_str = urllib.parse.urlencode(
        req_params, quote_via=cast(Any, urllib.parse.quote)
    )
    try:
        fn = getattr(session, method)
    except AttributeError as e:
        print(f"Invalid method: {e}")
        raise e

    request_timeout = aiohttp.ClientTimeout(total=timeout)
    async with fn(
        URL(f"{url}?{params_str}", encoded=True), timeout=request_timeout
    ) as resp:
        resp_json = await resp.json()
        return resp_json


async def get_players(session, password="", force_refresh=False):
    cache_key = "game_online_players_list"
    if not force_refresh:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

    data = await game_api_request(session, "/player/list")
    if not data or "data" not in data:
        return []
    players = [
        (player["unique_id"], player)
        for player in data["data"].values()
        if player is not None
    ]
    cache.set(cache_key, players, timeout=1)
    return players


def _parse_location_string(loc_str):
    """Parse native game API location string (e.g. 'X=123.4 Y=567.8 Z=-910.1') into a dict."""
    result = {}
    for part in loc_str.split():
        axis, _, value = part.partition("=")
        result[axis] = float(value)
    return result


async def get_players_with_location(session):
    """Return player location data from the native game API.

    Returns a list of dicts with the same keys that monitor_locations expects:
      CharacterGuid, Location {x, y, z}, VehicleKey, UniqueID, PlayerName

    Uses the native /player/list endpoint (no game-thread pressure) with a 1s
    Redis cache, replacing the Lua mod server GET /players for location polling.
    """
    cache_key = "game_players_with_location"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    data = await game_api_request(session, "/player/list")
    if not data.get("succeeded") or "data" not in data:
        return []

    from amc.enums import VehicleKeyByLabel

    result = []
    for player in data["data"].values():
        if player is None:
            continue
        loc_str = player.get("location", "")
        if not loc_str:
            continue
        try:
            location = _parse_location_string(loc_str)
        except (ValueError, AttributeError):
            continue

        vehicle_info = player.get("vehicle")
        vehicle_name = vehicle_info["name"] if vehicle_info else None
        # Map display name → DB key; fall back to raw name for unlisted vehicles
        vehicle_key = VehicleKeyByLabel.get(vehicle_name, vehicle_name) if vehicle_name else "None"

        result.append({
            "CharacterGuid": player["character_guid"].upper(),
            "UniqueID": player["unique_id"],
            "PlayerName": player["name"],
            "Location": location,
            "VehicleKey": vehicle_key,
        })

    cache.set(cache_key, result, timeout=1)
    return result


_FALLBACK_SENTINEL = "__fallback__"


async def get_players_locations(session, use_cache: bool = True):
    """Fetch from /players/locations on the C++ mod management API.

    Returns None if the endpoint is unavailable (cached 30s to avoid retries).
    Returns a list of dicts with telemetry data when available.

    The 1s success cache exists for slower consumers; position streaming
    ticks faster than that TTL and must pass use_cache=False or it replays
    duplicate snapshots with fresh timestamps.
    """
    cache_key = "mod_players_locations"
    if use_cache:
        cached = cache.get(cache_key)
        if cached is not None:
            return None if cached == _FALLBACK_SENTINEL else cached

    try:
        async with session.get(
            "/players/locations",
            timeout=aiohttp.ClientTimeout(total=3),
        ) as resp:
            if resp.status == 404:
                cache.set(cache_key, _FALLBACK_SENTINEL, timeout=30)
                return None
            data = await resp.json()
    except (aiohttp.ClientError, asyncio.TimeoutError):
        cache.set(cache_key, _FALLBACK_SENTINEL, timeout=30)
        return None

    result = []
    for e in data.get("entries", []):
        loc = e.get("location", {})
        vel = e.get("velocity", {})
        vx, vy, vz = vel.get("x", 0), vel.get("y", 0), vel.get("z", 0)
        speed = math.sqrt(vx * vx + vy * vy + vz * vz)
        vehicle_key = e.get("vehicle_key", "") or None
        result.append(
            {
                "CharacterGuid": e["character_guid"].upper(),
                "Location": {"X": loc["x"], "Y": loc["y"], "Z": loc["z"]},
                "VehicleKey": vehicle_key,
                "Yaw": e.get("yaw", 0),
                "Speed": speed,
                "RPM": e.get("rpm", 0),
                "Gear": e.get("gear", 0),
                # Snapshot capture time from the C++ feed (wall-clock UTC
                # epoch ms at game-thread sample). Same value on every entry
                # of one response; consumers pick it off any entry.
                "TimestampMS": data.get("timestamp_ms", 0),
            }
        )
    cache.set(cache_key, result, timeout=1)
    return result


async def get_admins(session, password=""):
    """Fetch the current admin list from the game server.

    Returns a set of unique_id strings.  Cached for 60s since admin
    changes are infrequent.
    """
    cache_key = "game_admin_list"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        data = await game_api_request(session, "/player/role/list", params={"role": "admin"})
    except Exception:
        logger.warning("Failed to fetch admin list from game server", exc_info=True)
        return set()

    admin_set = set()
    if data and (data.get("succeeded") or "data" in data):
        admin_dict = data.get("data", {}).get("admin", {})
        for entry in admin_dict.values():
            if entry and entry.get("unique_id"):
                admin_set.add(entry["unique_id"])

    cache.set(cache_key, admin_set, timeout=60)
    return admin_set


async def get_player_info(session, unique_id, password="", force_refresh=False):
    """Return normalized player info from the native game API.

    The returned dict mirrors the shape of ``mod_server.get_player``:
      CharacterGuid, PlayerName, Location, VehicleKey, bIsAdmin, unique_id

    Cached with a 2s TTL to avoid hammering the game server.
    """
    cache_key = f"game_player_info:{unique_id}"
    if not force_refresh:
        cached = cache.get(cache_key)
        if cached is not None:
            return None if cached == _NEG_SENTINEL else cached

    data = await game_api_request(session, "/player/list")
    if not data or not (data.get("succeeded") or "data" in data):
        return None

    player = None
    for p in data.get("data", {}).values():
        if p is not None and str(p.get("unique_id")) == str(unique_id):
            player = p
            break

    if player is None:
        cache.set(cache_key, _NEG_SENTINEL, timeout=2)
        return None

    from amc.enums import VehicleKeyByLabel

    loc_str = player.get("location", "")
    location = _parse_location_string(loc_str) if loc_str else None

    vehicle_info = player.get("vehicle")
    vehicle_name = vehicle_info["name"] if vehicle_info else None
    vehicle_key = VehicleKeyByLabel.get(vehicle_name, vehicle_name) if vehicle_name else "None"

    admin_set = await get_admins(session, password=password)
    result = {
        "CharacterGuid": player["character_guid"].upper(),
        "PlayerName": player["name"],
        "Location": location,
        "VehicleKey": vehicle_key,
        "bIsAdmin": player["unique_id"] in admin_set,
        "unique_id": player["unique_id"],
    }

    cache.set(cache_key, result, timeout=2)
    return result


async def is_player_online(player_id, session, password=""):
    players = await get_players(session, password)
    player_ids = {str(player_id) for player_id, _ in players}
    return str(player_id) in player_ids


async def announcement_request(
    message, session, password="", type="message", color=None
):
    # The game rejects /chat with succeeded=false "Invalid password" when
    # the request carries no credential — with the HostWebAPI password
    # enforcement an empty password makes EVERY broadcast silently die
    # (HTTP 200, nothing renders). Operators set the real password via
    # GAME_SERVER_API_PASSWORD; the empty default keeps hosts without a
    # configured password unchanged.
    password = password or os.environ.get("GAME_SERVER_API_PASSWORD", "")
    params = {"message": message}
    if type:
        params["type"] = type
    if color is not None:
        params["color"] = color
    resp = await game_api_request(session, "/chat", method="post", params=params)
    # A 200 with succeeded=false is a REJECTION, not a delivery — log it or
    # the channel dies silently (2026-09-29: /chat password enforcement
    # killed every illegal-race announcement with zero journal evidence).
    if isinstance(resp, dict) and resp.get("succeeded") is False:
        logger.warning(
            "game API /chat rejected the request: %s", resp.get("message")
        )
    return resp


async def announce(
    message: str,
    session,
    password="",
    clear_banner=True,
    type="message",
    color="FFFF00",
    delay=0,
):
    if delay > 0:
        await asyncio.sleep(delay)
    message_sanitized = message.strip().replace("\n", " ")
    try:
        await announcement_request(
            message_sanitized, session, password, type=type, color=color
        )
        if type == "announce" and clear_banner:
            await announcement_request(" ", session, password)
    except Exception as e:
        print(f"Error sending message: {e}")
        raise e


async def get_deliverypoints(session, password=""):
    return await game_api_request(session, "/delivery/sites")


async def get_world(session, password=""):
    return await game_api_request(
        session, "https://server.aseanmotorclub.com/api/world/"
    )


async def kick_player(unique_id, session):
    params = {
        "unique_id": unique_id,
    }
    return await game_api_request(session, "/player/kick", method="post", params=params)


async def ban_player(session, unique_id, hours=None, reason=None):
    params = {
        "unique_id": unique_id,
    }
    if hours:
        params["hours"] = hours
    if reason:
        params["reason"] = reason
    return await game_api_request(session, "/player/ban", method="post", params=params)


async def unban_player(session, unique_id):
    params = {"unique_id": unique_id}
    return await game_api_request(session, "/player/unban", method="post", params=params)


async def get_banned_players(session):
    """Return the game server's ban list as a list of entry dicts.

    Entries look like ``{"name", "unique_id", "reason", "left_time_seconds"}``;
    ``left_time_seconds == 0`` means permanent. Raises ``GameApiError`` when the
    server rejects the request (wrong/absent password, API disabled) so callers
    can tell "no bans" apart from "could not ask".
    """
    data = await game_api_request(session, "/player/banlist")
    if not isinstance(data, dict) or not data.get("succeeded"):
        message = data.get("message") if isinstance(data, dict) else None
        raise GameApiError(message or "ban list request failed")
    entries = data.get("data") or {}
    if isinstance(entries, dict):
        return [entry for entry in entries.values() if entry]
    return [entry for entry in entries if entry]


async def get_banned_player_ids(session):
    return {
        str(entry.get("unique_id"))
        for entry in await get_banned_players(session)
        if entry.get("unique_id")
    }


async def add_player_role(session, unique_id, role):
    params = {"unique_id": unique_id, "role": role}
    return await game_api_request(
        session, "/player/role/add", method="post", params=params
    )


async def remove_player_role(session, unique_id, role):
    params = {"unique_id": unique_id, "role": role}
    return await game_api_request(
        session, "/player/role/remove", method="post", params=params
    )


TRADE_SNAPSHOT_CACHE_KEY = "game_trade_snapshot"


def get_cached_trade_snapshot() -> tuple[str, dict | None]:
    """Read-only Redis view of the trade snapshot for request handlers.

    Returns (status, snapshot) where status is 'ok' | 'unavailable' | 'empty'.
    Never calls the game server.
    """
    cached = cache.get(TRADE_SNAPSHOT_CACHE_KEY)
    if cached is None:
        return "empty", None
    if cached == _FALLBACK_SENTINEL:
        return "unavailable", None
    return "ok", cached


async def get_trade_snapshot(session) -> dict | None:
    """Cached view of the game's global trade state. None = unavailable/failed."""
    status, cached = get_cached_trade_snapshot()
    if status != "empty":
        return cached

    try:
        balance = await game_api_request(session, "/town/trade/balance")
        history = await game_api_request(session, "/town/trade/history")
        if not balance.get("succeeded") or not history.get("succeeded"):
            raise ValueError("trade API rejected request")
        total = history["data"].get("total_last_7days", {})
        result = {
            "balance": float(balance["data"].get("balance", 0)),
            "max_balance": float(balance["data"].get("effective_max_balance", 0)),
            "export_count": int(total.get("export_count", 0)),
            "export_amount": float(total.get("export_amount", 0)),
            "import_count": int(total.get("import_count", 0)),
            "import_amount": float(total.get("import_amount", 0)),
            "balance_delta_policy": float(total.get("balance_delta_policy", 0)),
            "balance_delta_total": float(total.get("balance_delta_total", 0)),
        }
    except Exception:  # noqa: BLE001 - trade API must never break the worker tick
        logger.error("game trade API unavailable", exc_info=True)
        cache.set(TRADE_SNAPSHOT_CACHE_KEY, _FALLBACK_SENTINEL, timeout=60)
        return None

    cache.set(TRADE_SNAPSHOT_CACHE_KEY, result, timeout=60)
    return result
