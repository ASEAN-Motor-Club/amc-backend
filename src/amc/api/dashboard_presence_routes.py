"""Live in-game presence probe for the authenticated dashboard (EP-06).

Reads the live mod roster via ``amc.api.player_positions_common.get_players_mod``
(the same helper used by ``dashboard_bank_routes._is_character_online``) with a
15-second in-process cache. When the mod API is unreachable, degrades cleanly
to HTTP 200 with ``online: null`` instead of failing the page load.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime

import aiohttp
from django.conf import settings
from django.utils import timezone
from ninja import Query, Router, Schema

from amc.api.dashboard_deps import ErrorResponse, require_member, resolve_character
from amc.api.player_positions_common import get_players_mod
from amc.mod_server import FAST_TIMEOUT
from amc.models import PoliceSession
from amc_backend.dashboard_auth import DashboardJWTBearer

logger = logging.getLogger(__name__)

dashboard_presence_router = Router(tags=["dashboard"])

PRESENCE_CACHE_TTL = 15.0
_presence_cache: dict[tuple[int, str | None], tuple[dict, float]] = {}


def clear_presence_cache() -> None:
    """Clear the in-process presence cache (used in tests)."""
    _presence_cache.clear()


class PresenceResponse(Schema):
    online: bool | None = None
    character_guid_present: bool | None = None
    vehicle_present: bool | None = None
    on_duty: bool | None = None
    afk: bool | None = None
    checked_at: datetime


async def _fetch_mod_roster() -> list[dict] | None:
    """Fetch the live mod roster; return None if the mod API is unreachable."""
    base_url = getattr(settings, "MOD_SERVER_API_URL", None)
    if not base_url:
        return None
    try:
        async with aiohttp.ClientSession(
            base_url=base_url, timeout=FAST_TIMEOUT
        ) as session:
            roster = await get_players_mod(session, use_cache=False)
            return list(roster) if roster is not None else []
    except Exception:
        logger.warning("Mod roster unavailable for dashboard presence check", exc_info=True)
        return None


@dashboard_presence_router.get(
    "/presence",
    response={200: PresenceResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Live in-game presence probe (EP-06)",
)
async def presence(request, character_guid: str | None = Query(None)):
    """Return live online/vehicle/duty/AFK presence for the active character."""
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}

    player = user.player
    assert player is not None

    character = await resolve_character(player, character_guid)
    if character_guid is not None and character is None:
        return 403, {"error": "invalid_character"}

    cache_key = (player.unique_id, character.guid if character else None)
    now_mono = time.monotonic()
    cached = _presence_cache.get(cache_key)
    if cached is not None and (now_mono - cached[1]) < PRESENCE_CACHE_TTL:
        return cached[0]

    on_duty = (
        await PoliceSession.objects.filter(
            character=character, ended_at__isnull=True
        ).aexists()
        if character is not None
        else False
    )
    checked_at = timezone.now()
    roster = await _fetch_mod_roster()

    if roster is None:
        payload = {
            "online": None,
            "character_guid_present": None,
            "vehicle_present": None,
            "on_duty": on_duty,
            "afk": None,
            "checked_at": checked_at,
        }
    else:
        target_guid = (character.guid or "").upper() if character else ""
        matched: dict | None = None
        if target_guid:
            for entry in roster:
                if not isinstance(entry, dict):
                    continue
                if str(entry.get("CharacterGuid") or "").upper() == target_guid:
                    matched = entry
                    break

        if matched is not None:
            vehicle_key = str(matched.get("VehicleKey") or "").strip()
            vehicle_present = bool(vehicle_key and vehicle_key.lower() != "none")
            afk = bool(matched["bAFK"]) if "bAFK" in matched else None
            payload = {
                "online": True,
                "character_guid_present": True,
                "vehicle_present": vehicle_present,
                "on_duty": on_duty,
                "afk": afk,
                "checked_at": checked_at,
            }
        else:
            payload = {
                "online": False,
                "character_guid_present": False,
                "vehicle_present": False,
                "on_duty": on_duty,
                "afk": False,
                "checked_at": checked_at,
            }

    _presence_cache[cache_key] = (payload, now_mono)
    # Opportunistic eviction of stale entries
    if len(_presence_cache) > 512:
        expired = [
            k for k, (_, ts) in _presence_cache.items() if (now_mono - ts) >= PRESENCE_CACHE_TTL
        ]
        for k in expired:
            _presence_cache.pop(k, None)

    return payload
