"""Dashboard AMC Radio endpoints (cross-host bridge to amc-peripheral radio API).

Endpoints: EP-77, EP-110..EP-113.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import aiohttp
from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from ninja import Router, Schema

from amc.api.dashboard_deps import (
    ErrorResponse,
    is_player_admin,
    require_admin,
    require_member,
    resolve_character,
)
from amc.api.dashboard_write_support import check_rate_limit, record_audit
from amc.models import Player, SongRequestLog
from amc_backend.dashboard_auth import DashboardJWTBearer

logger = logging.getLogger(__name__)

dashboard_radio_router = Router(tags=["dashboard-radio"])

RADIO_STATUS_TIMEOUT_S = 3.0
RADIO_ACTION_TIMEOUT_S = 50.0
RADIO_STATUS_CACHE_TTL_S = 5.0
MAX_QUERY_LENGTH = 200
MAX_RECENT_FALLBACK = 20

# Cache keyed by resolved base_url -> (payload, monotonic_ts)
_radio_status_cache: dict[str, tuple[dict[str, Any], float]] = {}


def clear_radio_cache() -> None:
    """Clear the in-process radio status cache (used on mutations and in tests)."""
    _radio_status_cache.clear()


class RadioRequestIn(Schema):
    character_guid: str | None = None
    query: str = ""


class RadioVoteRequest(Schema):
    character_guid: str | None = None
    vote: str = "like"


class NowPlayingOut(Schema):
    playing: bool = False
    song_title: str | None = None
    folder: str | None = None
    requester: str | None = None
    like_count: int = 0


class RadioRecentRequestOut(Schema):
    id: int | None = None
    song_title: str
    song_url: str | None = None
    requester_name: str | None = None
    requested_at: str | None = None


class RadioTopLikedOut(Schema):
    song_title: str
    song_url: str | None = None
    like_count: int = 0


class RadioUserRequestOut(Schema):
    id: int | None = None
    song_title: str
    song_url: str | None = None
    requester_name: str | None = None
    requested_at: str | None = None
    can_rerequest: bool = True
    blocked_reason: str | None = None


class RadioUserRequestsResponse(Schema):
    online: bool = False
    requests: list[RadioUserRequestOut] = []


class RadioPlaylistSummaryOut(Schema):
    id: int
    discord_id: str | None = None
    author_name: str | None = None
    name: str
    song_count: int = 0
    created_at: str | None = None


class RadioPlaylistsListResponse(Schema):
    online: bool = False
    my_playlists: list[RadioPlaylistSummaryOut] = []
    community_playlists: list[RadioPlaylistSummaryOut] = []
    play_cap: int = 10


class RadioPlaylistSongOut(Schema):
    id: int
    playlist_id: int
    song_query: str
    song_title: str
    position: int
    added_at: str | None = None


class RadioPlaylistDetailResponse(Schema):
    playlist: RadioPlaylistSummaryOut
    songs: list[RadioPlaylistSongOut] = []
    is_owner: bool = False
    play_cap: int = 10


class RadioPlaylistNameIn(Schema):
    name: str = ""


class RadioPlaylistSongIn(Schema):
    query: str = ""
    title: str | None = None


class RadioPlaylistReorderIn(Schema):
    song_id: int
    direction: str = "up"


class RadioPlaylistPlayIn(Schema):
    character_guid: str | None = None


class RadioPlaylistPlayResponse(Schema):
    ok: bool = True
    playlist: str
    total: int
    queued: int


class RadioPlaylistMutationResponse(Schema):
    ok: bool = True
    playlist: RadioPlaylistSummaryOut | None = None
    song: RadioPlaylistSongOut | None = None
    songs: list[RadioPlaylistSongOut] | None = None
    removed: int | None = None


class RadioQueuedSongOut(Schema):
    position: int = 1
    song_title: str
    song_url: str | None = None
    requester_name: str | None = None


class RadioStateResponse(Schema):
    online: bool = False
    now_playing: NowPlayingOut | None = None
    listeners: int = 0
    queued_songs: list[RadioQueuedSongOut] = []
    recent_requests: list[RadioRecentRequestOut] = []
    top_liked: list[RadioTopLikedOut] = []


class RadioRequestResponse(Schema):
    status: str
    title: str | None = None


class RadioVoteResponse(Schema):
    status: str
    song_title: str | None = None
    vote: str
    like_count: int = 0


class RadioSkipResponse(Schema):
    status: str


def _radio_config() -> tuple[str, str]:
    base_url = (getattr(settings, "RADIO_API_URL", "") or "").strip().rstrip("/")
    token = (getattr(settings, "RADIO_INTERNAL_TOKEN", "") or "").strip()
    return base_url, token


async def _call_radio_api(
    method: str,
    path: str,
    *,
    params: list[tuple[str, str]] | dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout_s: float = RADIO_ACTION_TIMEOUT_S,
) -> tuple[int, dict[str, Any]] | None:
    """Call the amc-peripheral internal radio API; return None on transport error."""
    base_url, token = _radio_config()
    if not base_url:
        return None
    headers = {"X-Internal-Token": token} if token else {}
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=timeout_s)
        ) as session:
            async with session.request(
                method,
                f"{base_url}{path}",
                headers=headers,
                params=params,
                json=json_body,
            ) as resp:
                data = await resp.json(content_type=None)
                if not isinstance(data, dict):
                    data = {}
                return resp.status, data
    except Exception:
        logger.warning("AMC Radio upstream request failed: %s %s", method, path, exc_info=True)
        return None


async def _recent_song_request_logs(limit: int = MAX_RECENT_FALLBACK) -> list[dict[str, Any]]:
    """Build fallback recent request entries from Django's SongRequestLog."""
    rows: list[dict[str, Any]] = []
    qs = (
        SongRequestLog.objects.select_related("character")
        .order_by("-timestamp")[:limit]
    )
    async for row in qs:
        rows.append(
            {
                "id": row.pk,
                "song_title": row.song,
                "song_url": None,
                "requester_name": row.character.name if row.character_id else "Unknown",
                "requested_at": row.timestamp.isoformat(),
            }
        )
    return rows


def _is_throttle_error(status: int, error_msg: str) -> bool:
    if status == 429:
        return True
    lowered = error_msg.lower()
    return any(
        needle in lowered
        for needle in ("too many songs", "busy right now", "throttl", "rate limit")
    )


@dashboard_radio_router.get(
    "/radio",
    response={200: RadioStateResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Current AMC Radio track, queue, and listener state (EP-110)",
)
async def get_radio(request):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}

    base_url, _ = _radio_config()
    now_mono = time.monotonic()
    if base_url:
        cached = _radio_status_cache.get(base_url)
        if cached is not None and (now_mono - cached[1]) < RADIO_STATUS_CACHE_TTL_S:
            return 200, cached[0]

        upstream = await _call_radio_api(
            "GET", "/api/internal/status", timeout_s=RADIO_STATUS_TIMEOUT_S
        )
        if upstream is not None and upstream[0] == 200:
            data = upstream[1]
            raw_np = data.get("now_playing")
            now_playing = (
                {
                    "playing": bool(raw_np.get("playing", False)),
                    "song_title": raw_np.get("song_title"),
                    "folder": raw_np.get("folder"),
                    "requester": raw_np.get("requester"),
                    "like_count": int(raw_np.get("like_count") or 0),
                }
                if isinstance(raw_np, dict)
                else None
            )
            payload = {
                "online": True,
                "now_playing": now_playing,
                "listeners": int(data.get("listeners") or 0),
                "queued_songs": list(data.get("queued_songs") or []),
                "recent_requests": list(data.get("recent_requests") or []),
                "top_liked": list(data.get("top_liked") or []),
            }
            _radio_status_cache[base_url] = (payload, now_mono)
            return 200, payload

    fallback_requests = await _recent_song_request_logs()
    return 200, {
        "online": False,
        "now_playing": None,
        "listeners": 0,
        "queued_songs": [],
        "recent_requests": fallback_requests,
        "top_liked": [],
    }


@dashboard_radio_router.get(
    "/radio/my-requests",
    response={200: RadioUserRequestsResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Authenticated player's previous AMC Radio requests with re-request eligibility",
)
async def get_my_radio_requests(request):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    base_url, _ = _radio_config()
    if base_url:
        discord_id = str(player.discord_user_id or player.unique_id)
        char_names = list(
            dict.fromkeys(
                [
                    name
                    async for name in player.characters.values_list("name", flat=True)
                    if name and name.strip()
                ]
            )
        )
        params: list[tuple[str, str]] = [("limit", "30"), ("discord_id", discord_id)]
        params.extend(("requester_name", name) for name in char_names)

        upstream = await _call_radio_api(
            "GET",
            "/api/internal/my-requests",
            params=params,
            timeout_s=RADIO_STATUS_TIMEOUT_S,
        )
        if upstream is not None and upstream[0] == 200:
            raw_rows = upstream[1].get("requests")
            rows: list[dict[str, Any]] = []
            if isinstance(raw_rows, list):
                for item in raw_rows:
                    if not isinstance(item, dict):
                        continue
                    title = str(item.get("song_title") or "").strip()
                    if not title:
                        continue
                    rows.append(
                        {
                            "id": item.get("id"),
                            "song_title": title,
                            "song_url": item.get("song_url"),
                            "requester_name": item.get("requester_name"),
                            "requested_at": item.get("requested_at"),
                            "can_rerequest": bool(item.get("can_rerequest", True)),
                            "blocked_reason": item.get("blocked_reason"),
                        }
                    )
            return 200, {"online": True, "requests": rows}

    fallback_rows: list[dict[str, Any]] = []
    qs = (
        SongRequestLog.objects.filter(character__player=player)
        .select_related("character")
        .order_by("-timestamp")[:30]
    )
    async for row in qs:
        fallback_rows.append(
            {
                "id": row.pk,
                "song_title": row.song,
                "song_url": None,
                "requester_name": row.character.name if row.character_id else None,
                "requested_at": row.timestamp.isoformat(),
                "can_rerequest": False,
                "blocked_reason": "radio_offline",
            }
        )
    return 200, {"online": False, "requests": fallback_rows}


@dashboard_radio_router.post(
    "/radio/request",
    response={
        200: RadioRequestResponse,
        400: ErrorResponse,
        403: ErrorResponse,
        429: ErrorResponse,
        502: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Submit an AMC Radio song request (EP-77)",
)
async def radio_request(request, payload: RadioRequestIn | None = None):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    raw_guid = (
        payload.character_guid.strip()
        if payload and payload.character_guid is not None
        else None
    )
    character = await resolve_character(player, raw_guid)
    if character is None or (raw_guid is not None and not raw_guid):
        return 403, {"error": "invalid_character"}

    query = (payload.query if payload else "").strip()
    if not query or len(query) > MAX_QUERY_LENGTH:
        await record_audit(
            player,
            character,
            "radio_request",
            target_kind="radio",
            outcome="invalid_query",
            request=request,
        )
        return 400, {"error": "invalid_query"}

    if await check_rate_limit("radio_request", player.pk, 3, 60):
        await record_audit(
            player,
            character,
            "radio_request",
            target_kind="radio",
            target_id=query[:128],
            outcome="rate_limited",
            detail={"query": query},
            request=request,
        )
        return 429, {"error": "rate_limited"}

    base_url, _ = _radio_config()
    if not base_url:
        await SongRequestLog.objects.acreate(
            timestamp=timezone.now(),
            character=character,
            song=query,
        )
        await record_audit(
            player,
            character,
            "radio_request",
            target_kind="radio",
            target_id=query[:128],
            outcome="recorded",
            detail={"query": query},
            request=request,
        )
        return 200, {"status": "recorded", "title": query}

    upstream = await _call_radio_api(
        "POST",
        "/api/internal/queue",
        json_body={
            "query": query,
            "requester": character.name,
            "discord_id": str(player.discord_user_id or player.unique_id),
            "bypass_throttling": is_player_admin(player),
        },
        timeout_s=RADIO_ACTION_TIMEOUT_S,
    )
    if upstream is None:
        await record_audit(
            player,
            character,
            "radio_request",
            target_kind="radio",
            target_id=query[:128],
            outcome="error",
            detail={"query": query, "error": "radio_unavailable"},
            request=request,
        )
        return 502, {"error": "radio_unavailable"}

    status_code, data = upstream
    if status_code == 200:
        title = str(data.get("title") or query)
        await SongRequestLog.objects.acreate(
            timestamp=timezone.now(),
            character=character,
            song=title,
        )
        clear_radio_cache()
        await record_audit(
            player,
            character,
            "radio_request",
            target_kind="radio",
            target_id=title[:128],
            outcome="ok",
            detail={"query": query, "title": title},
            request=request,
        )
        return 200, {"status": "queued", "title": title}

    if status_code in (400, 429):
        err_msg = str(data.get("error") or "request_rejected")
        mapped_status = 429 if _is_throttle_error(status_code, err_msg) else 400
        await record_audit(
            player,
            character,
            "radio_request",
            target_kind="radio",
            target_id=query[:128],
            outcome="rate_limited" if mapped_status == 429 else "rejected",
            detail={"query": query, "error": err_msg},
            request=request,
        )
        return mapped_status, {"error": err_msg}

    await record_audit(
        player,
        character,
        "radio_request",
        target_kind="radio",
        target_id=query[:128],
        outcome="error",
        detail={"query": query, "upstream_status": status_code},
        request=request,
    )
    return 502, {"error": "radio_unavailable"}


@dashboard_radio_router.post(
    "/radio/vote",
    response={
        200: RadioVoteResponse,
        400: ErrorResponse,
        403: ErrorResponse,
        502: ErrorResponse,
        503: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Vote on the current AMC Radio track (EP-111)",
)
async def radio_vote(request, payload: RadioVoteRequest | None = None):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    raw_guid = payload.character_guid.strip() if payload and payload.character_guid else None
    character = await resolve_character(player, raw_guid)
    if raw_guid is not None and character is None:
        return 403, {"error": "invalid_character"}

    vote = (payload.vote if payload else "").strip().lower()
    if vote not in ("like", "dislike"):
        await record_audit(
            player,
            character,
            "radio_vote",
            target_kind="radio",
            outcome="invalid_vote",
            request=request,
        )
        return 400, {"error": "invalid_vote"}

    base_url, _ = _radio_config()
    if not base_url:
        await record_audit(
            player,
            character,
            f"radio_vote_{vote}",
            target_kind="radio",
            outcome="radio_unavailable",
            detail={"vote": vote},
            request=request,
        )
        return 503, {"error": "radio_unavailable"}

    upstream = await _call_radio_api(
        "POST",
        f"/api/internal/{vote}",
        json_body={"discord_id": str(player.discord_user_id or player.unique_id)},
        timeout_s=RADIO_STATUS_TIMEOUT_S + 2.0,
    )
    if upstream is None:
        await record_audit(
            player,
            character,
            f"radio_vote_{vote}",
            target_kind="radio",
            outcome="error",
            detail={"vote": vote},
            request=request,
        )
        return 502, {"error": "radio_unavailable"}

    status_code, data = upstream
    if status_code == 200:
        song_title = data.get("song_title")
        like_count = data.get("like_count")
        clear_radio_cache()
        await record_audit(
            player,
            character,
            f"radio_vote_{vote}",
            target_kind="radio",
            target_id=str(song_title or "")[:128],
            outcome="ok",
            detail={"vote": vote, "song_title": song_title},
            request=request,
        )
        return 200, {
            "status": "ok",
            "vote": vote,
            "song_title": song_title,
            "like_count": int(like_count) if like_count is not None else None,
        }

    if status_code == 400:
        err_msg = str(data.get("error") or "vote_failed")
        await record_audit(
            player,
            character,
            f"radio_vote_{vote}",
            target_kind="radio",
            outcome="rejected",
            detail={"vote": vote, "error": err_msg},
            request=request,
        )
        return 400, {"error": err_msg}

    await record_audit(
        player,
        character,
        f"radio_vote_{vote}",
        target_kind="radio",
        outcome="error",
        detail={"vote": vote, "status_code": status_code},
        request=request,
    )
    return 502, {"error": "radio_unavailable"}


@dashboard_radio_router.post(
    "/radio/skip",
    response={
        200: RadioSkipResponse,
        403: ErrorResponse,
        404: ErrorResponse,
        502: ErrorResponse,
        503: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Admin skip current AMC Radio track (EP-112)",
)
async def radio_skip(request):
    user, err = require_admin(getattr(request, "auth", None))
    if err or user is None:
        return err
    player = user.player
    assert player is not None
    character = await resolve_character(player, None)

    base_url, _ = _radio_config()
    if not base_url:
        await record_audit(
            player,
            character,
            "radio_skip",
            target_kind="radio",
            outcome="radio_unavailable",
            request=request,
        )
        return 503, {"error": "radio_unavailable"}

    upstream = await _call_radio_api(
        "POST", "/api/internal/skip", timeout_s=RADIO_STATUS_TIMEOUT_S + 2.0
    )
    if upstream is None or upstream[0] != 200:
        await record_audit(
            player,
            character,
            "radio_skip",
            target_kind="radio",
            outcome="error",
            request=request,
        )
        return 502, {"error": "radio_unavailable"}

    clear_radio_cache()
    await record_audit(
        player,
        character,
        "radio_skip",
        target_kind="radio",
        outcome="ok",
        request=request,
    )
    return 200, {"status": "skipped"}


@dashboard_radio_router.post(
    "/radio/queue-trending",
    response={
        200: RadioRequestResponse,
        400: ErrorResponse,
        403: ErrorResponse,
        404: ErrorResponse,
        502: ErrorResponse,
        503: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Admin queue trending tracks on AMC Radio (EP-113)",
)
async def radio_queue_trending(request):
    user, err = require_admin(getattr(request, "auth", None))
    if err or user is None:
        return err
    player = user.player
    assert player is not None
    character = await resolve_character(player, None)

    base_url, _ = _radio_config()
    if not base_url:
        await record_audit(
            player,
            character,
            "radio_queue_trending",
            target_kind="radio",
            outcome="radio_unavailable",
            request=request,
        )
        return 503, {"error": "radio_unavailable"}

    upstream = await _call_radio_api(
        "POST", "/api/internal/queue-trending", timeout_s=RADIO_ACTION_TIMEOUT_S
    )
    if upstream is None:
        await record_audit(
            player,
            character,
            "radio_queue_trending",
            target_kind="radio",
            outcome="error",
            request=request,
        )
        return 502, {"error": "radio_unavailable"}

    status_code, data = upstream
    if status_code == 200:
        title = data.get("title")
        clear_radio_cache()
        await record_audit(
            player,
            character,
            "radio_queue_trending",
            target_kind="radio",
            target_id=str(title or "")[:128],
            outcome="ok",
            detail={"title": title},
            request=request,
        )
        return 200, {"status": "queued", "title": title}

    if status_code == 400:
        err_msg = str(data.get("error") or "queue_trending_failed")
        await record_audit(
            player,
            character,
            "radio_queue_trending",
            target_kind="radio",
            outcome="rejected",
            detail={"error": err_msg},
            request=request,
        )
        return 400, {"error": err_msg}

    await record_audit(
        player,
        character,
        "radio_queue_trending",
        target_kind="radio",
        outcome="error",
        detail={"status_code": status_code},
        request=request,
    )
    return 502, {"error": "radio_unavailable"}


def _player_discord_id(player: Any) -> str:
    return str(player.discord_user_id or player.unique_id)


async def _attach_playlist_authors(
    playlists: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Resolve `author_name` from Player (discord_name or first character name)."""
    raw_ids: set[int] = set()
    for item in playlists:
        raw = str(item.get("discord_id") or "").strip()
        if raw.isdigit():
            raw_ids.add(int(raw))
    if not raw_ids:
        return playlists

    name_by_id: dict[str, str] = {}
    qs = Player.objects.filter(
        Q(discord_user_id__in=raw_ids) | Q(unique_id__in=raw_ids)
    ).prefetch_related("characters")
    async for player in qs:
        display = (player.discord_name or "").strip()
        if not display:
            first_char = next(iter(player.characters.all()), None)
            if first_char is not None:
                display = (first_char.name or "").strip()
        if not display:
            continue
        if player.discord_user_id is not None:
            name_by_id[str(player.discord_user_id)] = display
        name_by_id.setdefault(str(player.unique_id), display)

    return [
        {
            **item,
            "author_name": name_by_id.get(str(item.get("discord_id") or "").strip())
            or item.get("author_name"),
        }
        for item in playlists
    ]


async def _forward_playlist_call(
    method: str,
    path: str,
    *,
    params: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    base_url, _ = _radio_config()
    if not base_url:
        return 503, {"error": "radio_unavailable"}
    upstream = await _call_radio_api(
        method,
        path,
        params=params,
        json_body=json_body,
        timeout_s=RADIO_STATUS_TIMEOUT_S + 2.0,
    )
    if upstream is None:
        return 502, {"error": "radio_unavailable"}
    status_code, data = upstream
    if status_code in (200, 201):
        return status_code, data
    if status_code in (400, 403, 404, 409):
        return status_code, {"error": str(data.get("error") or "playlist_error")}
    return 502, {"error": "radio_unavailable"}


@dashboard_radio_router.get(
    "/radio/playlists",
    response={200: RadioPlaylistsListResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="List player's playlists and community playlists on AMC Radio",
)
async def get_radio_playlists(request):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "forbidden"}
    discord_id = _player_discord_id(user.player)
    status_code, data = await _forward_playlist_call(
        "GET",
        "/api/internal/playlists/list",
        params={"discord_id": discord_id},
    )
    if status_code == 200:
        my_playlists = await _attach_playlist_authors(list(data.get("my_playlists") or []))
        community_playlists = await _attach_playlist_authors(
            list(data.get("community_playlists") or [])
        )
        return 200, {
            "online": True,
            "my_playlists": my_playlists,
            "community_playlists": community_playlists,
            "play_cap": int(data.get("play_cap") or 10),
        }
    return 200, {
        "online": False,
        "my_playlists": [],
        "community_playlists": [],
        "play_cap": 10,
    }


@dashboard_radio_router.get(
    "/radio/playlists/{playlist_id}",
    response={
        200: RadioPlaylistDetailResponse,
        400: ErrorResponse,
        403: ErrorResponse,
        404: ErrorResponse,
        502: ErrorResponse,
        503: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Get a playlist and its ordered tracks",
)
async def get_radio_playlist_detail(request, playlist_id: int):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "forbidden"}
    discord_id = _player_discord_id(user.player)
    status_code, data = await _forward_playlist_call(
        "GET",
        f"/api/internal/playlists/{playlist_id}",
        params={"discord_id": discord_id},
    )
    if status_code == 200 and isinstance(data.get("playlist"), dict):
        enriched = await _attach_playlist_authors([data["playlist"]])
        data = {**data, "playlist": enriched[0]}
    return status_code, data


@dashboard_radio_router.post(
    "/radio/playlists",
    response={
        201: RadioPlaylistMutationResponse,
        400: ErrorResponse,
        403: ErrorResponse,
        409: ErrorResponse,
        502: ErrorResponse,
        503: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Create a new AMC Radio playlist",
)
async def create_radio_playlist(request, payload: RadioPlaylistNameIn | None = None):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "forbidden"}
    name = (payload.name if payload else "").strip()
    if not name or len(name) > 80:
        return 400, {"error": "invalid_name"}
    return await _forward_playlist_call(
        "POST",
        "/api/internal/playlists",
        json_body={"discord_id": _player_discord_id(user.player), "name": name},
    )


@dashboard_radio_router.patch(
    "/radio/playlists/{playlist_id}",
    response={
        200: RadioPlaylistMutationResponse,
        400: ErrorResponse,
        403: ErrorResponse,
        404: ErrorResponse,
        409: ErrorResponse,
        502: ErrorResponse,
        503: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Rename an owned AMC Radio playlist",
)
async def rename_radio_playlist(
    request, playlist_id: int, payload: RadioPlaylistNameIn | None = None
):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "forbidden"}
    name = (payload.name if payload else "").strip()
    if not name or len(name) > 80:
        return 400, {"error": "invalid_name"}
    return await _forward_playlist_call(
        "PATCH",
        f"/api/internal/playlists/{playlist_id}",
        json_body={"discord_id": _player_discord_id(user.player), "name": name},
    )


@dashboard_radio_router.delete(
    "/radio/playlists/{playlist_id}",
    response={
        200: RadioPlaylistMutationResponse,
        400: ErrorResponse,
        403: ErrorResponse,
        404: ErrorResponse,
        502: ErrorResponse,
        503: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Delete an owned AMC Radio playlist",
)
async def delete_radio_playlist(request, playlist_id: int):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "forbidden"}
    return await _forward_playlist_call(
        "DELETE",
        f"/api/internal/playlists/{playlist_id}",
        json_body={"discord_id": _player_discord_id(user.player)},
    )


@dashboard_radio_router.post(
    "/radio/playlists/{playlist_id}/songs",
    response={
        201: RadioPlaylistMutationResponse,
        400: ErrorResponse,
        403: ErrorResponse,
        404: ErrorResponse,
        502: ErrorResponse,
        503: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Add a song to an owned AMC Radio playlist",
)
async def add_radio_playlist_song(
    request, playlist_id: int, payload: RadioPlaylistSongIn | None = None
):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "forbidden"}
    query = (payload.query if payload else "").strip()
    title = (payload.title if payload and payload.title else query).strip()
    if not query or len(query) > MAX_QUERY_LENGTH:
        return 400, {"error": "invalid_query"}
    return await _forward_playlist_call(
        "POST",
        f"/api/internal/playlists/{playlist_id}/songs",
        json_body={
            "discord_id": _player_discord_id(user.player),
            "query": query,
            "title": title[:MAX_QUERY_LENGTH],
        },
    )


@dashboard_radio_router.delete(
    "/radio/playlists/{playlist_id}/songs/{song_id}",
    response={
        200: RadioPlaylistMutationResponse,
        400: ErrorResponse,
        403: ErrorResponse,
        404: ErrorResponse,
        502: ErrorResponse,
        503: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Remove a song from an owned AMC Radio playlist",
)
async def remove_radio_playlist_song(request, playlist_id: int, song_id: int):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "forbidden"}
    return await _forward_playlist_call(
        "DELETE",
        f"/api/internal/playlists/{playlist_id}/songs/{song_id}",
        json_body={"discord_id": _player_discord_id(user.player)},
    )


@dashboard_radio_router.post(
    "/radio/playlists/{playlist_id}/reorder",
    response={
        200: RadioPlaylistMutationResponse,
        400: ErrorResponse,
        403: ErrorResponse,
        404: ErrorResponse,
        502: ErrorResponse,
        503: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Reorder a song up or down in an owned AMC Radio playlist",
)
async def reorder_radio_playlist_song(
    request, playlist_id: int, payload: RadioPlaylistReorderIn | None = None
):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "forbidden"}
    if payload is None or payload.direction.strip().lower() not in ("up", "down"):
        return 400, {"error": "invalid_reorder_params"}
    return await _forward_playlist_call(
        "POST",
        f"/api/internal/playlists/{playlist_id}/reorder",
        json_body={
            "discord_id": _player_discord_id(user.player),
            "song_id": payload.song_id,
            "direction": payload.direction.strip().lower(),
        },
    )


@dashboard_radio_router.post(
    "/radio/playlists/{playlist_id}/clear",
    response={
        200: RadioPlaylistMutationResponse,
        400: ErrorResponse,
        403: ErrorResponse,
        404: ErrorResponse,
        502: ErrorResponse,
        503: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Clear all songs from an owned AMC Radio playlist",
)
async def clear_radio_playlist(request, playlist_id: int):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "forbidden"}
    return await _forward_playlist_call(
        "POST",
        f"/api/internal/playlists/{playlist_id}/clear",
        json_body={"discord_id": _player_discord_id(user.player)},
    )


@dashboard_radio_router.post(
    "/radio/playlists/{playlist_id}/play",
    response={
        200: RadioPlaylistPlayResponse,
        400: ErrorResponse,
        403: ErrorResponse,
        404: ErrorResponse,
        429: ErrorResponse,
        502: ErrorResponse,
        503: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Queue tracks from an AMC Radio playlist",
)
async def play_radio_playlist(
    request, playlist_id: int, payload: RadioPlaylistPlayIn | None = None
):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "forbidden"}
    player = user.player
    assert player is not None
    character = await resolve_character(player, payload.character_guid if payload else None)
    if character is None:
        return 404, {"error": "character_not_found"}

    if await check_rate_limit("radio_playlist_play", player.pk, 3, 60):
        return 429, {"error": "rate_limited"}

    status_code, data = await _forward_playlist_call(
        "POST",
        f"/api/internal/playlists/{playlist_id}/play",
        json_body={
            "requester": character.name,
            "discord_id": _player_discord_id(player),
        },
    )
    if status_code == 200:
        clear_radio_cache()
        await record_audit(
            player,
            character,
            "radio_playlist_play",
            target_kind="radio",
            target_id=str(playlist_id),
            outcome="ok",
            detail={"playlist": data.get("playlist"), "queued": data.get("queued")},
            request=request,
        )
    return status_code, data
