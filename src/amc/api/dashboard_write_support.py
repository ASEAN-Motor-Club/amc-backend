"""Shared write-path support helpers for dashboard mutation routers (Waves 1-3).

Provides reusable async helpers for:
- Live character online verification (mod roster first, 60 s last_online fallback)
- Ownership + online gate before any mutation
- Safe audit logging to ``DashboardAuditLog``
- Atomic per-(player, key) idempotency claim and completion via ``DashboardIdempotencyKey``
- HMAC-SHA256 signed, expiring confirmation tokens keyed by ``settings.SECRET_KEY``
- Fail-open Redis fixed-window rate limiting
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
import uuid
from typing import Any

import aiohttp
import redis.asyncio as aioredis
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.utils import timezone

from amc.api.bot_events import _get_redis_url
from amc.api.dashboard_deps import resolve_character
from amc.api.player_positions_common import get_players_mod
from amc.models import DashboardAuditLog, DashboardIdempotencyKey

logger = logging.getLogger(__name__)

ONLINE_WINDOW_SECONDS = 60
MAX_CHARACTER_GUID_LENGTH = 64
MAX_IDEMPOTENCY_KEY_LENGTH = 255
_CONFIRM_TOKEN_DOMAIN = b"dashboard-confirm:"


async def is_character_online(
    character,
    *,
    session: aiohttp.ClientSession | None = None,
) -> bool:
    """Return True when ``character`` is live on the mod roster.

    Checks ``get_players_mod(use_cache=False)`` first. When the roster is
    unreachable or ``MOD_SERVER_API_URL`` is unset, falls back to the 60 s
    ``character.last_online`` window matching ``dashboard_bank_routes``.
    """
    roster = None
    try:
        if session is not None:
            roster = await get_players_mod(session, use_cache=False)
        else:
            mod_url = getattr(settings, "MOD_SERVER_API_URL", None)
            if mod_url:
                async with aiohttp.ClientSession(
                    base_url=mod_url,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as owned_session:
                    roster = await get_players_mod(owned_session, use_cache=False)
    except Exception:
        logger.warning(
            "Mod roster unavailable for dashboard online check", exc_info=True
        )
        roster = None

    if roster is not None:
        guid = (getattr(character, "guid", None) or "").upper()
        if not guid:
            return False
        for entry in roster:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("CharacterGuid") or "").upper() == guid:
                return True
        # Roster is authoritative when healthy: absent characters are offline.
        return False

    last_online = getattr(character, "last_online", None)
    return bool(
        last_online
        and (timezone.now() - last_online).total_seconds() <= ONLINE_WINDOW_SECONDS
    )


async def require_online_character(
    player,
    guid: str | None,
    *,
    session: aiohttp.ClientSession | None = None,
) -> tuple[Any | None, tuple[int, dict[str, str]] | None]:
    """Resolve an owned character and require it to be online before mutating.

    Returns ``(character, None)`` on success, or ``(None, (status, {"error": code}))``
    with ``403 invalid_character`` or ``409 offline``.
    """
    if guid is not None:
        stripped = guid.strip()
        if not stripped or len(stripped) > MAX_CHARACTER_GUID_LENGTH:
            return None, (403, {"error": "invalid_character"})
        character = await resolve_character(player, stripped)
    else:
        character = await resolve_character(player, None)

    if character is None:
        return None, (403, {"error": "invalid_character"})

    if not await is_character_online(character, session=session):
        return None, (409, {"error": "offline"})

    return character, None


def _extract_request_metadata(request) -> tuple[str, str]:
    """Extract (request_id, ip_hash) from a Django/Ninja request safely."""
    if request is None:
        return "", ""
    headers = getattr(request, "headers", None)
    meta = getattr(request, "META", None) or {}

    request_id = ""
    if headers is not None and hasattr(headers, "get"):
        request_id = str(headers.get("X-Request-Id") or "").strip()
    if not request_id and isinstance(meta, dict):
        request_id = str(meta.get("HTTP_X_REQUEST_ID") or "").strip()

    raw_ip = ""
    if headers is not None and hasattr(headers, "get"):
        xff = str(headers.get("X-Forwarded-For") or "").strip()
        if xff:
            raw_ip = xff.split(",")[0].strip()
    if not raw_ip and isinstance(meta, dict):
        xff = str(meta.get("HTTP_X_FORWARDED_FOR") or "").strip()
        if xff:
            raw_ip = xff.split(",")[0].strip()
        else:
            raw_ip = str(meta.get("REMOTE_ADDR") or "").strip()

    ip_hash = (
        hashlib.sha256(raw_ip.encode("utf-8")).hexdigest()[:64] if raw_ip else ""
    )
    return request_id[:64], ip_hash


async def record_audit(
    player,
    character,
    action: str,
    *,
    target_kind: str = "",
    target_id: str = "",
    outcome: str = "ok",
    detail: dict[str, Any] | None = None,
    idempotency_key: str = "",
    request=None,
) -> DashboardAuditLog | None:
    """Create a ``DashboardAuditLog`` row safely without propagating audit failures."""
    request_id, ip_hash = _extract_request_metadata(request)
    try:
        return await DashboardAuditLog.objects.acreate(
            actor_player=player,
            actor_character=character,
            action=str(action)[:100],
            target_kind=str(target_kind)[:64],
            target_id=str(target_id)[:128],
            request_id=request_id,
            idempotency_key=str(idempotency_key)[:255],
            outcome=str(outcome)[:32],
            detail=dict(detail) if detail is not None else {},
            ip_hash=ip_hash,
        )
    except Exception:
        logger.warning(
            "Failed to record dashboard audit log for action=%s", action, exc_info=True
        )
        return None


def hash_payload(payload: Any) -> str:
    """Return a deterministic SHA-256 hex digest for a JSON-serializable payload."""
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _claim_idempotency_sync(
    player, endpoint: str, key: str, payload_hash: str
) -> tuple[DashboardIdempotencyKey | None, tuple[int, dict[str, Any]] | None]:
    clean_key = (key or "").strip()
    if not clean_key:
        return None, (400, {"error": "idempotency_key_required"})
    if len(clean_key) > MAX_IDEMPOTENCY_KEY_LENGTH:
        return None, (400, {"error": "invalid_idempotency_key"})

    clean_endpoint = (endpoint or "")[:128]
    clean_hash = (payload_hash or "")[:64]

    try:
        with transaction.atomic():
            row = DashboardIdempotencyKey.objects.create(
                player=player,
                key=clean_key,
                endpoint=clean_endpoint,
                request_hash=clean_hash,
                response_code=0,
                response_body={},
            )
            return row, None
    except IntegrityError:
        existing = DashboardIdempotencyKey.objects.filter(
            player=player, key=clean_key
        ).first()
        if existing is None:
            return None, (409, {"error": "idempotency_in_progress"})
        if existing.endpoint != clean_endpoint or existing.request_hash != clean_hash:
            return None, (409, {"error": "idempotency_conflict"})
        if existing.response_code == 0:
            return None, (409, {"error": "idempotency_in_progress"})
        return None, (existing.response_code, existing.response_body)


async def claim_idempotency(
    player, endpoint: str, key: str, payload_hash: str
) -> tuple[DashboardIdempotencyKey | None, tuple[int, dict[str, Any]] | None]:
    """Atomically claim ``(player, key)`` for ``endpoint`` and ``payload_hash``.

    Returns ``(row, None)`` for a fresh claim. On duplicate keys:
    - Returns ``(None, (409, {"error": "idempotency_conflict"}))`` if the
      endpoint or payload hash differs.
    - Returns ``(None, (409, {"error": "idempotency_in_progress"}))`` if the
      initial request has not yet called ``complete_idempotency``.
    - Returns ``(None, (existing.response_code, existing.response_body))`` to
      replay a completed response.
    """
    return await sync_to_async(_claim_idempotency_sync, thread_sensitive=True)(
        player, endpoint, key, payload_hash
    )


async def complete_idempotency(
    row: DashboardIdempotencyKey,
    status_code: int,
    body: dict[str, Any],
) -> None:
    """Persist the completed response status and body on an idempotency row."""
    stored_code = int(status_code) if int(status_code) > 0 else 200
    stored_body = dict(body) if isinstance(body, dict) else {"value": body}
    await DashboardIdempotencyKey.objects.filter(pk=row.pk).aupdate(
        response_code=stored_code,
        response_body=stored_body,
    )
    row.response_code = stored_code
    row.response_body = stored_body


async def release_idempotency(row: DashboardIdempotencyKey | None) -> None:
    """Delete an incomplete (``response_code=0``) idempotency claim on unexpected errors."""
    if row is None:
        return
    try:
        await DashboardIdempotencyKey.objects.filter(
            pk=row.pk, response_code=0
        ).adelete()
    except Exception:
        logger.warning("Failed releasing idempotency claim pk=%s", row.pk, exc_info=True)


def _confirm_signature(encoded_payload: str) -> str:
    secret = settings.SECRET_KEY
    if not secret:
        raise ValueError("Django SECRET_KEY is not configured.")
    digest = hmac.new(
        secret.encode("utf-8"),
        _CONFIRM_TOKEN_DOMAIN + encoded_payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def sign_confirm_token(
    player_id: int,
    character_guid: str | None,
    action: str,
    amount: int,
    ttl_s: int = 300,
) -> str:
    """Sign a short-lived HMAC-SHA256 confirmation token bound to action context."""
    payload = {
        "p": int(player_id),
        "g": str(character_guid or ""),
        "a": str(action),
        "n": int(amount),
        "exp": time.time() + ttl_s,
        "jti": uuid.uuid4().hex[:16],
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    encoded = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"{encoded}.{_confirm_signature(encoded)}"


def _decode_confirm_token(
    token: str | None,
    player_id: int,
    character_guid: str | None,
    action: str,
    amount: int,
) -> dict[str, Any] | None:
    if not token or not isinstance(token, str) or "." not in token:
        return None
    encoded, sig = token.rsplit(".", 1)
    if not encoded or not sig:
        return None
    try:
        expected_sig = _confirm_signature(encoded)
        if not hmac.compare_digest(sig, expected_sig):
            return None
        padded = encoded + "=" * (-len(encoded) % 4)
        data = json.loads(
            base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        )
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    try:
        if float(data["exp"]) < time.time():
            return None
        if not (
            int(data["p"]) == int(player_id)
            and str(data["g"]) == str(character_guid or "")
            and str(data["a"]) == str(action)
            and int(data["n"]) == int(amount)
        ):
            return None
        return data
    except (KeyError, TypeError, ValueError):
        return None


def verify_confirm_token(
    token: str | None,
    player_id: int,
    character_guid: str | None,
    action: str,
    amount: int,
) -> bool:
    """Verify an HMAC-SHA256 confirmation token against expected context and expiry."""
    return _decode_confirm_token(token, player_id, character_guid, action, amount) is not None


async def consume_confirm_token(
    token: str | None,
    player_id: int,
    character_guid: str | None,
    action: str,
    amount: int,
) -> bool:
    """Verify and atomically mark a single-use confirmation token as consumed."""
    data = _decode_confirm_token(token, player_id, character_guid, action, amount)
    if data is None:
        return False
    jti = str(data.get("jti") or "")
    if not jti:
        return False
    remaining = max(1, int(float(data["exp"]) - time.time()) + 10)
    try:
        return bool(await cache.aadd(f"dash:confirm:used:{jti}", 1, timeout=remaining))
    except Exception:
        # Fallback if a cache backend lacks async aadd
        return bool(cache.add(f"dash:confirm:used:{jti}", 1, timeout=remaining))


async def check_rate_limit(
    bucket: str,
    actor_key: str | int,
    limit: int,
    window_s: int,
) -> bool:
    """Increment a Redis fixed-window counter; return True when rate-limited.

    Mirrors ``dashboard_settings_routes._language_rate_limited`` and fails open
    (returns ``False``) when Redis is unavailable.
    """
    if limit <= 0:
        return True
    try:
        client = aioredis.from_url(
            _get_redis_url(), socket_connect_timeout=0.5, socket_timeout=0.5
        )
        try:
            key = f"dashboard:rate:{bucket}:{actor_key}"
            count = await client.incr(key)
            if count == 1:
                await client.expire(key, window_s)
            return int(count) > limit
        finally:
            await client.aclose()
    except Exception:
        logger.warning(
            "Dashboard rate-limit check skipped for bucket=%s", bucket, exc_info=True
        )
        return False
