"""Dashboard player/character profile and settings endpoints.

Endpoints: EP-12..EP-14, EP-19, EP-60, EP-61 (implemented), EP-76.
"""

from __future__ import annotations

import logging

import redis.asyncio as aioredis
from ninja import Query, Router, Schema

from amc.api.bot_events import _get_redis_url
from amc.api.dashboard_deps import (
    ErrorResponse,
    NotImplementedResponse,
    require_member,
)
from amc.api.dashboard_routes import _require_member
from amc.chat_translation import LANGUAGE_LABELS
from amc_backend.dashboard_auth import DashboardJWTBearer

logger = logging.getLogger(__name__)

dashboard_settings_router = Router(tags=["dashboard-settings"])

_STUB_RESPONSES = {
    403: ErrorResponse,
    404: ErrorResponse,
    501: NotImplementedResponse,
}


class SessionsResponse(Schema):
    character_guid: str | None = None
    sessions: list[dict] = []


class CharacterSheetResponse(Schema):
    character_guid: str | None = None
    name: str | None = None
    levels: dict = {}
    flags: dict = {}


class CharacterLocationResponse(Schema):
    character_guid: str | None = None
    x: float | None = None
    y: float | None = None
    z: float | None = None


class DeliveriesSummaryResponse(Schema):
    character_guid: str | None = None
    by_cargo: list[dict] = []
    by_day: list[dict] = []


class PlayerAccountResponse(Schema):
    language: str = "en-gb"
    characters: list[dict] = []


class CharacterRenameRequest(Schema):
    character_guid: str | None = None
    name: str = ""


class LanguagePatchRequest(Schema):
    language: str = "en-gb"


class LanguageResponse(Schema):
    language: str
    label: str


# Mirrors ``amc.commands.language.cmd_language`` exactly: the same aliases, the
# same stored forms. Keep the two maps in step if either grows.
_LANGUAGE_ALIASES: dict[str, str] = {
    "en": "en-gb",
    "en-gb": "en-gb",
    "id": "id",
    "indonesia": "id",
    "indonesian": "id",
    "zh": "zh-hans",
    "zh-hans": "zh-hans",
    "cn": "zh-hans",
    "chinese": "zh-hans",
}

# And the stored locale back to its display label. English and Chinese reuse
# the translation labels; Indonesian uses its native name.
_LANGUAGE_LABELS: dict[str, str] = {
    "en-gb": LANGUAGE_LABELS["en"],
    "id": "Bahasa Indonesia",
    "zh-hans": LANGUAGE_LABELS["zh-hans"],
}

# 10 writes per player per minute. A Redis counter like the SSE chat stream's
# pub/sub connection: same host settings, same benign-failure posture.
_LANGUAGE_RATE_LIMIT = 10
_LANGUAGE_RATE_WINDOW_S = 60


async def _language_rate_limited(player_id: int) -> bool:
    """Count this player's language writes in the current window.

    Fails open: a Redis outage must not block a harmless preference write.
    """
    try:
        client = aioredis.from_url(
            _get_redis_url(), socket_connect_timeout=0.5, socket_timeout=0.5
        )
        try:
            key = f"dashboard:language:rate:{player_id}"
            count = await client.incr(key)
            if count == 1:
                await client.expire(key, _LANGUAGE_RATE_WINDOW_S)
            return int(count) > _LANGUAGE_RATE_LIMIT
        finally:
            await client.aclose()
    except Exception:
        logger.warning("language rate-limit check skipped", exc_info=True)
        return False


def _language_payload(language: str | None) -> dict[str, str]:
    stored = language if language in _LANGUAGE_LABELS else "en-gb"
    return {"language": stored, "label": _LANGUAGE_LABELS[stored]}


class ActionStatusResponse(Schema):
    status: str


@dashboard_settings_router.get(
    "/sessions",
    response={200: SessionsResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="PlayerStatusLog sessions for the selected character (EP-12, stub)",
)
async def get_sessions(request, character_guid: str | None = Query(None)):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-12"}


@dashboard_settings_router.get(
    "/character",
    response={200: CharacterSheetResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Full character sheet: levels, flags, and totals (EP-13, stub)",
)
async def get_character(request, character_guid: str | None = Query(None)):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-13"}


@dashboard_settings_router.get(
    "/character/location",
    response={200: CharacterLocationResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Last known character coordinates and timestamp (EP-14, stub)",
)
async def get_character_location(request, character_guid: str | None = Query(None)):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-14"}


@dashboard_settings_router.get(
    "/deliveries/summary",
    response={200: DeliveriesSummaryResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Delivery SQL aggregates by cargo and day (EP-19, stub)",
)
async def get_deliveries_summary(request, character_guid: str | None = Query(None)):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-19"}


@dashboard_settings_router.post(
    "/character/rename",
    response={200: ActionStatusResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Rename character (EP-60, stub)",
)
async def rename_character(request, payload: CharacterRenameRequest | None = None):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-60"}


@dashboard_settings_router.get(
    "/settings",
    response={200: LanguageResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Current account language preference (EP-61 read)",
)
async def get_settings(request):
    user, error = await _require_member(request)
    if error or user is None:
        return 403, {"error": error or "not_member"}
    assert user.player is not None
    return 200, _language_payload(user.player.language)


@dashboard_settings_router.patch(
    "/settings/language",
    response={
        200: LanguageResponse,
        403: ErrorResponse,
        422: ErrorResponse,
        429: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Update preferred language (EP-61)",
)
async def patch_language(request, payload: LanguagePatchRequest | None = None):
    user, error = await _require_member(request)
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    if await _language_rate_limited(player.pk):
        return 429, {"error": "rate_limited"}

    requested = (payload.language if payload else "").strip().lower()
    stored = _LANGUAGE_ALIASES.get(requested)
    if stored is None:
        return 422, {"error": "invalid_language"}

    # Identity comes from the JWT-resolved player only; the body carries no id.
    player.language = stored
    await player.asave(update_fields=["language"])
    return 200, _language_payload(stored)


@dashboard_settings_router.get(
    "/player",
    response={200: PlayerAccountResponse, **_STUB_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Account settings, language, and characters (EP-76, stub)",
)
async def get_player_account(request):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}
    return 501, {"error": "not_implemented", "endpoint": "EP-76"}
