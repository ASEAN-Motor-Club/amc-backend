"""Live in-game chat for the authenticated dashboard.

Read-only: recent public chat history plus an SSE stream of new messages.
Identity comes only from the dashboard JWT; the viewer's ``Player.language``
selects the translation target.

Only ``PlayerChatLog.category == 0`` (normal/public chat) is exposed. The mod
routes muted players' messages to the Company/Proximity channels, which are
stored with non-zero categories and must never appear here.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone

import aiohttp
import redis.asyncio as aioredis
from django.conf import settings
from django.db import IntegrityError
from django.http import JsonResponse, StreamingHttpResponse
from django.utils import timezone as dj_timezone
from ninja import Query, Router, Schema

from amc.api.bot_events import BOT_EVENTS_CHANNEL, _get_redis_url, emit_bot_event
from amc.api.dashboard_deps import resolve_character
from amc.api.dashboard_routes import _require_member
from amc.api.player_positions_common import get_players_mod
from amc.chat_translation import (
    DISCORD_SYNCED_TARGETS,
    ChatTargetOrOff,
    cache_precomputed_translations,
    load_cached_for_text,
    resolve_chat_target,
    resolve_target,
    translate_texts,
)
from amc.game_server import announce
from amc.models import DashboardChatSend, DashboardIdempotencyKey
from amc.mod_server import send_message_as_player
from amc.mute import is_muted
from amc_backend.dashboard_auth import DashboardJWTBearer

logger = logging.getLogger(__name__)

dashboard_chat_router = Router(tags=["dashboard"])

MAX_HISTORY = 100
DEFAULT_HISTORY = 50
_STREAM_TTL_S = 12

# --- Write path policy -------------------------------------------------------
MAX_TEXT_LENGTH = 200
MAX_KEY_LENGTH = 200
# Batch translation uses a 15 s budget; a player waiting on a send does not.
TRANSLATION_BUDGET_S = 3.5
# A Host API call that hangs must fail fast rather than hold the request open.
_HOST_TIMEOUT = aiohttp.ClientTimeout(total=10)

PREVIEW_RATE_LIMIT = 20
PREVIEW_WINDOW_S = 60
SEND_RATE_LIMIT_MINUTE = 6
SEND_RATE_LIMIT_HOUR = 60
MINUTE_WINDOW_S = 60
HOUR_WINDOW_S = 3600
DUPLICATE_WINDOW_S = 10
CHAT_SEND_ENDPOINT = "chat.send"

_ANNOUNCE_COLOR = "FFFFFF"

# Zero-width and bidi-control characters are invisible, so they are stripped
# rather than turned into spaces; everything else in the C0/C1 control range
# collapses like whitespace.
_ZERO_WIDTH_RE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

# In-process sliding window for preview: preview writes nothing to the DB, so
# there is no ledger to count. Restarting the process resets the window.
_preview_hits: dict[int, list[float]] = {}


class ChatMessageOut(Schema):
    id: int | None = None
    timestamp: datetime
    character_name: str
    text: str
    translated_text: str | None = None
    detected_language: str | None = None
    source: str = "game"


class DiscordChatMessageIn(Schema):
    discord_message_id: int
    channel_id: int
    author_name: str
    discord_user_id: int | None = None
    timestamp: datetime | None = None


class ChatIngestTranslationIn(Schema):
    text: str
    translations: dict[str, str] = {}
    source_language: str = ""
    model: str = ""
    discord_message: DiscordChatMessageIn | None = None


class ChatIngestTranslationOut(Schema):
    ok: bool = True
    cached_count: int = 0
    discord_saved: bool = False


class CachedTranslationsOut(Schema):
    translations: dict[str, str] = {}


_translation_waiters: dict[str, set[asyncio.Event]] = {}


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def _notify_translation_ready(text: str) -> None:
    src_hash = _text_hash(text)
    waiters = _translation_waiters.get(src_hash)
    if not waiters:
        return
    for ev in list(waiters):
        ev.set()


async def _wait_for_translation(text: str, timeout_s: float = 1.5) -> None:
    src_hash = _text_hash(text)
    ev = asyncio.Event()
    waiters = _translation_waiters.setdefault(src_hash, set())
    waiters.add(ev)
    try:
        await asyncio.wait_for(ev.wait(), timeout=timeout_s)
    except asyncio.TimeoutError:
        pass
    finally:
        waiters.discard(ev)
        if not waiters:
            _translation_waiters.pop(src_hash, None)


class ChatHistoryResponse(Schema):
    messages: list[ChatMessageOut]
    target_language: str
    has_pending_translations: bool = False


class ErrorResponse(Schema):
    error: str


class RateLimitResponse(Schema):
    error: str = "rate_limited"
    retry_after_s: int


class ChatPreviewRequest(Schema):
    text: str
    # Optional viewer-selected target; the player's stored locale is not used
    # here so the preview always shows what the composer is set to.
    language: ChatTargetOrOff | None = None


class ChatPreviewResponse(Schema):
    text: str
    translated_text: str
    target: str
    translated: bool


class ChatSendRequest(Schema):
    text: str
    # Client-generated submission id. Used as the idempotency key when the
    # request carries no Idempotency-Key header, so a retried POST delivers once.
    client_id: str
    target_language: ChatTargetOrOff | None = None


class ChatSendResponse(Schema):
    message: ChatMessageOut
    delivered_as: str
    translated: bool
    target_language: str = "en"
    latency_ms: int
    # True when the live roster read failed, so the call fell back to announce
    # without knowing whether the character was online.
    roster_stale: bool = False


# --- text normalisation ------------------------------------------------------


def _normalise_text(raw: str | None) -> str:
    """NFKC, strip invisible/control characters, collapse whitespace, trim."""
    text = unicodedata.normalize("NFKC", raw or "")
    text = _ZERO_WIDTH_RE.sub("", text)
    text = _CONTROL_RE.sub(" ", text)
    return " ".join(text.split())


def _validate_text(text: str) -> str | None:
    """Return the error code for a normalised line, or None when it is valid."""
    if not text:
        return "invalid_text"
    # Leading "/" is an in-game command; the dashboard is not a command console.
    if text.startswith("/"):
        return "invalid_text"
    if len(text) > MAX_TEXT_LENGTH:
        return "text_too_long"
    return None


# --- rate limiting -----------------------------------------------------------


def _preview_retry_after(player_id: int) -> int | None:
    """Record one preview hit; return seconds to wait when over 20/min."""
    now = time.monotonic()
    hits = [
        stamp
        for stamp in _preview_hits.get(player_id, [])
        if now - stamp < PREVIEW_WINDOW_S
    ]
    if len(hits) >= PREVIEW_RATE_LIMIT:
        _preview_hits[player_id] = hits
        return max(1, math.ceil(PREVIEW_WINDOW_S - (now - hits[0])))
    hits.append(now)
    _preview_hits[player_id] = hits
    # Keep the map bounded; a busy dashboard has at most a few hundred senders.
    if len(_preview_hits) > 512:
        for key in [
            k
            for k, v in _preview_hits.items()
            if not v or now - v[-1] >= PREVIEW_WINDOW_S
        ]:
            _preview_hits.pop(key, None)
    return None


def clear_preview_rate_limit() -> None:
    """Drop the preview windows (tests)."""
    _preview_hits.clear()


async def _send_retry_after(player) -> int | None:
    """Send-side windows, counted from the audit ledger (per player, 6/min, 60/h)."""
    now = dj_timezone.now()
    stamps = [
        stamp
        async for stamp in DashboardChatSend.objects.filter(
            player=player, created_at__gte=now - timedelta(seconds=HOUR_WINDOW_S)
        )
        .order_by("created_at")
        .values_list("created_at", flat=True)
    ]
    if len(stamps) >= SEND_RATE_LIMIT_HOUR:
        return max(1, math.ceil(HOUR_WINDOW_S - (now - stamps[0]).total_seconds()))
    minute = [
        stamp for stamp in stamps if (now - stamp).total_seconds() < MINUTE_WINDOW_S
    ]
    if len(minute) >= SEND_RATE_LIMIT_MINUTE:
        return max(1, math.ceil(MINUTE_WINDOW_S - (now - minute[0]).total_seconds()))
    return None


# --- translation -------------------------------------------------------------


async def _translate(text: str, target: str) -> tuple[str, str, bool]:
    """Translate ``text``, never raising: (sent_text, source_language, translated).

    The send path gets its own 3.5 s budget; a slow or dead translator must not
    block a message the player already asked to send, so failure degrades to
    sending the text exactly as typed.
    """
    try:
        result = await asyncio.wait_for(
            translate_texts([text], target), timeout=TRANSLATION_BUDGET_S
        )
    except Exception:
        logger.warning("Chat translation failed; sending as typed", exc_info=True)
        return text, "", False

    entry = result.get(text)
    if entry is None or not entry.translated:
        return text, (entry.source_language if entry else ""), False
    return entry.text, entry.source_language, True


# --- delivery ----------------------------------------------------------------


async def _roster_character_online(mod_session, character) -> tuple[bool, bool]:
    """Is this CHARACTER on the live roster? (online, roster_stale).

    Deliberately duplicated from ``dashboard_bank_routes._is_character_online``
    rather than imported: that helper collapses "roster read failed" into the
    60 s ``last_online`` fallback and answers a plain bool, while chat needs to
    tell those apart (roster down -> announce + roster_stale, never a false
    "offline"). The GUID-matching rule is identical: only the character counts,
    because a UniqueID is the account and is shared by sibling characters.
    """
    try:
        roster = await get_players_mod(mod_session, use_cache=False)
    except Exception:
        logger.warning("Mod roster unavailable for chat send", exc_info=True)
        return False, True

    guid = (character.guid or "").upper()
    for entry in roster or []:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("CharacterGuid") or "").upper() == guid:
            return True, False
    return False, False


async def _deliver(
    mod_session, game_session, character, player, sent_text
) -> tuple[str, bool]:
    """Mirror the Discord bridge: player controller when online, else announce."""
    online, roster_stale = await _roster_character_online(mod_session, character)
    if online:
        await send_message_as_player(mod_session, sent_text, player.unique_id)
        return DashboardChatSend.DeliveredAs.PLAYER.value, roster_stale
    await announce(
        f"{character.name}: {sent_text}", game_session, color=_ANNOUNCE_COLOR
    )
    return DashboardChatSend.DeliveredAs.ANNOUNCE.value, roster_stale


# --- idempotency -------------------------------------------------------------


def _body_hash(
    text: str,
    client_id: str,
    character_guid: str | None,
    target_language: str = "en",
) -> str:
    raw = json.dumps(
        {
            "text": text,
            "client_id": client_id,
            "character_guid": character_guid or "",
            "target_language": target_language,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _encode_response(body: dict) -> dict:
    """JSON-safe copy for DashboardIdempotencyKey.response_body."""
    encoded = dict(body)
    message = dict(encoded.get("message") or {})
    timestamp = message.get("timestamp")
    if isinstance(timestamp, datetime):
        message["timestamp"] = timestamp.isoformat()
    encoded["message"] = message
    return encoded


def _decode_response(body: dict) -> dict:
    decoded = dict(body)
    message = dict(decoded.get("message") or {})
    timestamp = message.get("timestamp")
    if isinstance(timestamp, str):
        try:
            message["timestamp"] = datetime.fromisoformat(timestamp)
        except ValueError:
            message["timestamp"] = datetime.now(timezone.utc)
    decoded["message"] = message
    return decoded


def _is_public_chat(text: str) -> bool:
    """Hide command traffic; the page is a conversation feed, not a log."""
    return bool(text.strip()) and not text.lstrip().startswith("/")


def _translated_fields(text: str, translations: dict) -> dict:
    translation = translations.get(text.strip())
    if translation is None or not translation.translated:
        return {"translated_text": None, "detected_language": None}
    return {
        "translated_text": translation.text,
        "detected_language": translation.source_language or None,
    }


def _effective_read_target(player, target: str | None) -> str:
    """Resolve explicit ?target= override (allowing ``off``) or fall back to player.language."""
    if isinstance(target, str) and target.strip():
        return resolve_chat_target(target)
    return resolve_target(player.language)


def _verify_internal_token(request) -> bool:
    expected = (getattr(settings, "RADIO_INTERNAL_TOKEN", "") or "").strip()
    if not expected:
        return False
    provided = (request.headers.get("X-Internal-Token") or "").strip()
    return bool(provided) and hmac.compare_digest(provided, expected)


@dashboard_chat_router.get(
    "/chat/cached-translations",
    response={200: CachedTranslationsOut, 401: ErrorResponse},
    summary="Read pre-cached translations for a line (internal bot bridge)",
)
async def get_cached_translations(request, text: str = Query("")):
    if not _verify_internal_token(request):
        return 401, {"error": "unauthorized"}
    cleaned = _normalise_text(text)
    return 200, {"translations": await load_cached_for_text(cleaned)}


@dashboard_chat_router.post(
    "/chat/ingest-translation",
    response={200: ChatIngestTranslationOut, 401: ErrorResponse},
    summary="Ingest Discord TranslationCog translations and language-channel messages",
)
async def ingest_chat_translation(request, payload: ChatIngestTranslationIn):
    if not _verify_internal_token(request):
        return 401, {"error": "unauthorized"}

    from amc.models import DiscordChatMessage

    cleaned_text = _normalise_text(payload.text)
    cached_count = await cache_precomputed_translations(
        cleaned_text,
        payload.translations,
        source_language=payload.source_language,
        model=payload.model,
    )
    _notify_translation_ready(cleaned_text)

    discord_saved = False
    dm = payload.discord_message
    if dm is not None and _is_public_chat(cleaned_text):
        ts = dm.timestamp or datetime.now(timezone.utc)
        author = _normalise_text(dm.author_name)[:128] or "Discord User"
        norm_source_lang = (
            resolve_chat_target(payload.source_language)
            if payload.source_language and payload.source_language.strip()
            else ""
        )
        if norm_source_lang == "off":
            norm_source_lang = ""
        _, created = await DiscordChatMessage.objects.aget_or_create(
            discord_message_id=dm.discord_message_id,
            defaults={
                "channel_id": dm.channel_id,
                "source_language": norm_source_lang[:16],
                "author_name": author,
                "discord_user_id": dm.discord_user_id,
                "text": cleaned_text,
                "timestamp": ts,
            },
        )
        discord_saved = created
        if created:
            await emit_bot_event(
                {
                    "type": "chat_message",
                    "source": "discord",
                    "source_language": norm_source_lang or None,
                    "timestamp": ts.isoformat(),
                    "player_name": author,
                    "discord_id": str(dm.discord_user_id) if dm.discord_user_id else None,
                    "message": cleaned_text,
                    "is_bot_command": False,
                }
            )

    return 200, {
        "ok": True,
        "cached_count": cached_count,
        "discord_saved": discord_saved,
    }


@dashboard_chat_router.get(
    "/chat",
    response={200: ChatHistoryResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Recent public in-game and Discord translation-channel chat",
)
async def chat_history(
    request,
    limit: int = Query(DEFAULT_HISTORY, ge=1, le=MAX_HISTORY),
    target: str | None = Query(None),
    cached_only: bool = Query(False),
):
    user, error = await _require_member(request)
    if error:
        return 403, {"error": error}
    player = user.player
    assert player is not None

    from amc.models import DiscordChatMessage, PlayerChatLog

    effective_target = _effective_read_target(player, target)
    game_rows = [
        (
            row.timestamp,
            row.id,
            row.character.name if row.character else "Unknown",
            row.text,
            "game",
        )
        async for row in PlayerChatLog.objects.filter(category=0)
        .select_related("character")
        .order_by("-timestamp", "-id")[: limit * 2]
        if _is_public_chat(row.text)
    ]
    discord_rows = [
        (
            row.timestamp,
            row.id,
            row.author_name,
            row.text,
            "discord",
        )
        async for row in DiscordChatMessage.objects.order_by("-timestamp", "-id")[: limit * 2]
        if _is_public_chat(row.text)
    ]
    combined = sorted(
        [*game_rows, *discord_rows],
        key=lambda item: (item[0], item[1]),
        reverse=True,
    )[:limit]
    combined.reverse()

    translations = (
        {}
        if effective_target == "off"
        else await translate_texts(
            [item[3] for item in combined], effective_target, cached_only=cached_only
        )
    )
    has_pending = bool(
        cached_only
        and effective_target != "off"
        and any(item[3].strip() and item[3].strip() not in translations for item in combined)
    )
    messages = [
        {
            "id": item[1],
            "timestamp": item[0],
            "character_name": item[2],
            "text": item[3],
            "source": item[4],
            **_translated_fields(item[3], translations),
        }
        for item in combined
    ]
    return {
        "messages": messages,
        "target_language": effective_target,
        "has_pending_translations": has_pending,
    }


@dashboard_chat_router.get(
    "/chat/stream",
    auth=DashboardJWTBearer(),
    summary="Live public in-game chat stream (SSE)",
)
async def chat_stream(request, target: str | None = Query(None)):
    user, error = await _require_member(request)
    if error:
        return JsonResponse({"error": error}, status=403)
    player = user.player
    assert player is not None
    effective_target = _effective_read_target(player, target)

    async def event_stream():
        redis_client = aioredis.from_url(_get_redis_url())
        pubsub = redis_client.pubsub()
        await pubsub.subscribe(BOT_EVENTS_CHANNEL)
        try:
            while True:
                try:
                    message = await asyncio.wait_for(
                        pubsub.get_message(
                            ignore_subscribe_messages=True, timeout=_STREAM_TTL_S
                        ),
                        timeout=_STREAM_TTL_S + 5,
                    )
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                if not message or message["type"] != "message":
                    yield ": keep-alive\n\n"
                    continue

                data = message["data"]
                if isinstance(data, bytes):
                    data = data.decode()
                try:
                    event = json.loads(data)
                except (TypeError, ValueError):
                    continue
                if event.get("type") != "chat_message":
                    continue

                text = str(event.get("message", ""))
                if not _is_public_chat(text):
                    continue

                if effective_target == "off":
                    translations = {}
                else:
                    try:
                        translations = await translate_texts(
                            [text], effective_target, cached_only=True
                        )
                        if (
                            text.strip() not in translations
                            and effective_target in DISCORD_SYNCED_TARGETS
                            and event.get("source") != "discord"
                        ):
                            await _wait_for_translation(text, timeout_s=1.5)
                            translations = await translate_texts(
                                [text], effective_target, cached_only=True
                            )
                        if text.strip() not in translations:
                            translations = await asyncio.wait_for(
                                translate_texts([text], effective_target),
                                timeout=_STREAM_TTL_S,
                            )
                    except Exception:
                        logger.warning(
                            "Chat stream translation failed; sending raw text",
                            exc_info=True,
                        )
                        translations = {}
                payload = {
                    "id": None,
                    "timestamp": event.get("timestamp")
                    or datetime.now(timezone.utc).isoformat(),
                    "character_name": event.get("player_name") or "Unknown",
                    "text": text,
                    "source": event.get("source") or "game",
                    **_translated_fields(text, translations),
                }
                yield f"data: {json.dumps(payload)}\n\n"
        finally:
            try:
                await pubsub.unsubscribe(BOT_EVENTS_CHANNEL)
            finally:
                await pubsub.aclose()
                await redis_client.aclose()

    response = StreamingHttpResponse(event_stream(), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response


@dashboard_chat_router.post(
    "/chat/preview",
    response={
        200: ChatPreviewResponse,
        403: ErrorResponse,
        422: ErrorResponse,
        429: RateLimitResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Translate a draft line without sending it",
)
async def chat_preview(request, payload: ChatPreviewRequest):
    """Preview what the translated line would look like. Never delivers."""
    user, error = await _require_member(request)
    if error:
        return 403, {"error": error}
    player = user.player
    assert player is not None

    retry_after = _preview_retry_after(player.unique_id)
    if retry_after is not None:
        return 429, {"error": "rate_limited", "retry_after_s": retry_after}

    text = _normalise_text(payload.text)
    invalid = _validate_text(text)
    if invalid:
        return 422, {"error": invalid}

    target = resolve_chat_target(payload.language or "en")
    if target == "off":
        return {
            "text": text,
            "translated_text": text,
            "target": "off",
            "translated": False,
        }
    translated_text, _source, translated = await _translate(text, target)
    return {
        "text": text,
        "translated_text": translated_text,
        "target": target,
        "translated": translated,
    }


@dashboard_chat_router.post(
    "/chat",
    response={
        200: ChatSendResponse,
        400: ErrorResponse,
        403: ErrorResponse,
        409: ErrorResponse,
        422: ErrorResponse,
        429: RateLimitResponse,
        503: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Send a dashboard line to the game's public chat",
)
async def chat_send(
    request,
    payload: ChatSendRequest,
    character_guid: str | None = Query(None),
):
    """Deliver one line as the signed-in member's own character.

    Policy (mirrors the Discord bridge in ``amc_cogs.chat``): linked player whose
    character is on the live roster -> player-controller send; otherwise the
    server announce fallback. The Japanese/Indonesian original is NEVER sent:
    the English canonical line is what reaches the game.
    """
    started = time.monotonic()

    user, error = await _require_member(request)
    if error:
        return 403, {"error": error}
    player = user.player
    assert player is not None

    # Ownership is verified server-side; an explicit unknown GUID is a 403, not
    # a silent fallback to another character on the same account.
    character = await resolve_character(player, character_guid)
    if character is None:
        return 403, {"error": "invalid_character"}

    raw_key = (request.headers.get("Idempotency-Key") or "").strip()
    client_id = (payload.client_id or "").strip()
    if not raw_key and not client_id:
        return 400, {"error": "invalid_client_id"}
    key = raw_key or f"client:{client_id}"
    if len(key) > MAX_KEY_LENGTH:
        return 400, {"error": "invalid_idempotency_key"}

    target = resolve_chat_target(payload.target_language or "en")
    body_hash = _body_hash(payload.text, client_id, character.guid, target)
    try:
        pending = await DashboardIdempotencyKey.objects.acreate(
            player=player,
            key=key,
            endpoint=CHAT_SEND_ENDPOINT,
            request_hash=body_hash,
            response_code=0,
            response_body={},
        )
    except IntegrityError:
        existing = await DashboardIdempotencyKey.objects.filter(
            player=player, key=key
        ).afirst()
        if existing is None:
            return 409, {"error": "chat_in_progress"}
        if existing.request_hash and existing.request_hash != body_hash:
            return 409, {"error": "idempotency_conflict"}
        if existing.response_code == 0:
            return 409, {"error": "chat_in_progress"}
        return existing.response_code, _decode_response(existing.response_body)

    async def _release_pending() -> None:
        await DashboardIdempotencyKey.objects.filter(
            pk=pending.pk, response_code=0
        ).adelete()

    delivered = False
    try:
        text = _normalise_text(payload.text)
        invalid = _validate_text(text)
        if invalid:
            await _release_pending()
            return (422 if invalid == "text_too_long" else 400), {"error": invalid}

        # Byte-identical repeat from the same player inside the window: a double
        # click or a retry that lost its idempotency key.
        duplicate = await DashboardChatSend.objects.filter(
            player=player,
            original_text=text,
            created_at__gte=dj_timezone.now() - timedelta(seconds=DUPLICATE_WINDOW_S),
        ).aexists()
        if duplicate:
            await _release_pending()
            return 409, {"error": "duplicate_message"}

        if is_muted(player):
            await _release_pending()
            return 403, {"error": "muted"}

        retry_after = await _send_retry_after(player)
        if retry_after is not None:
            await _release_pending()
            return 429, {"error": "rate_limited", "retry_after_s": retry_after}

        if target == "off":
            sent_text, source_language, translated = text, "", False
        else:
            sent_text, source_language, translated = await _translate(text, target)

        mod_url = getattr(settings, "MOD_SERVER_API_URL", None)
        game_url = getattr(settings, "GAME_SERVER_API_URL", None)
        if not mod_url or not game_url:
            logger.error("Chat send attempted with no Host API configured")
            await _release_pending()
            return 503, {"error": "chat_unavailable"}

        try:
            async with (
                aiohttp.ClientSession(
                    base_url=mod_url, timeout=_HOST_TIMEOUT
                ) as mod_session,
                aiohttp.ClientSession(
                    base_url=game_url, timeout=_HOST_TIMEOUT
                ) as game_session,
            ):
                delivered_as, roster_stale = await _deliver(
                    mod_session, game_session, character, player, sent_text
                )
                delivered = True
        except Exception:
            # Translation failure never lands here (it degrades to untranslated);
            # this is the Host API itself being down.
            logger.exception("Dashboard chat delivery failed for %s", character.guid)
            await _release_pending()
            return 503, {"error": "chat_unavailable"}
    except BaseException:
        if not delivered:
            await _release_pending()
        raise

    latency_ms = int((time.monotonic() - started) * 1000)
    audit = await DashboardChatSend.objects.acreate(
        player=player,
        character_guid=character.guid or "",
        original_text=text,
        sent_text=sent_text,
        source_language=(source_language or "")[:16],
        delivered_as=delivered_as,
        translated=translated,
        model=settings.CHAT_TRANSLATION_MODEL if translated else "",
        latency_ms=latency_ms,
    )

    body = {
        "message": {
            "id": audit.pk,
            "timestamp": audit.created_at,
            "character_name": character.name,
            "text": text,
            "translated_text": sent_text if translated else None,
            "detected_language": (source_language or None),
        },
        "delivered_as": str(delivered_as),
        "translated": translated,
        "target_language": target,
        "latency_ms": latency_ms,
        "roster_stale": roster_stale,
    }

    await DashboardIdempotencyKey.objects.filter(
        pk=pending.pk, response_code=0
    ).aupdate(
        response_code=200,
        response_body=_encode_response(body),
    )

    return 200, body
