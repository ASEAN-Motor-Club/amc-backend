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
import json
import logging
from datetime import datetime, timezone

import redis.asyncio as aioredis
from django.http import JsonResponse, StreamingHttpResponse
from ninja import Query, Router, Schema

from amc.api.bot_events import BOT_EVENTS_CHANNEL, _get_redis_url
from amc.api.dashboard_routes import _require_member
from amc.chat_translation import resolve_target, translate_texts
from amc_backend.dashboard_auth import DashboardJWTBearer

logger = logging.getLogger(__name__)

dashboard_chat_router = Router(tags=["dashboard"])

MAX_HISTORY = 100
DEFAULT_HISTORY = 50
_STREAM_TTL_S = 12


class ChatMessageOut(Schema):
    id: int | None = None
    timestamp: datetime
    character_name: str
    text: str
    translated_text: str | None = None
    detected_language: str | None = None


class ChatHistoryResponse(Schema):
    messages: list[ChatMessageOut]
    target_language: str


class ErrorResponse(Schema):
    error: str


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


@dashboard_chat_router.get(
    "/chat",
    response={200: ChatHistoryResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Recent public in-game chat, translated for the viewer",
)
async def chat_history(
    request, limit: int = Query(DEFAULT_HISTORY, ge=1, le=MAX_HISTORY)
):
    user, error = await _require_member(request)
    if error:
        return 403, {"error": error}
    player = user.player
    assert player is not None

    from amc.models import PlayerChatLog

    target = resolve_target(player.language)
    rows = [
        row
        async for row in PlayerChatLog.objects.filter(category=0)
        .select_related("character")
        .order_by("-timestamp", "-id")[: limit * 2]
    ]
    rows = [row for row in rows if _is_public_chat(row.text)][:limit]
    rows.reverse()

    translations = await translate_texts([row.text for row in rows], target)
    messages = [
        {
            "id": row.id,
            "timestamp": row.timestamp,
            "character_name": row.character.name if row.character else "Unknown",
            "text": row.text,
            **_translated_fields(row.text, translations),
        }
        for row in rows
    ]
    return {"messages": messages, "target_language": target}


@dashboard_chat_router.get(
    "/chat/stream",
    auth=DashboardJWTBearer(),
    summary="Live public in-game chat stream (SSE)",
)
async def chat_stream(request):
    user, error = await _require_member(request)
    if error:
        return JsonResponse({"error": error}, status=403)
    player = user.player
    assert player is not None
    target = resolve_target(player.language)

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

                translations = await asyncio.wait_for(
                    translate_texts([text], target), timeout=_STREAM_TTL_S
                )
                payload = {
                    "id": None,
                    "timestamp": event.get("timestamp")
                    or datetime.now(timezone.utc).isoformat(),
                    "character_name": event.get("player_name") or "Unknown",
                    "text": text,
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
