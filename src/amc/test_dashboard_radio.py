"""Tests for dashboard AMC Radio endpoints (EP-77, EP-110..EP-113)."""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from typing import Any, Self, cast
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web
from django.conf import settings
from django.utils import timezone
from ninja.testing import TestAsyncClient

from amc.api import dashboard_radio_routes
from amc.models import DashboardAuditLog, Player, SongRequestLog
from amc.test_dashboard_helpers import DashboardFixtures, signed_token


class FakeRadioApp:
    """Minimal loopback aiohttp mock for amc-peripheral's /api/internal/* bridge."""

    def __init__(self, *, expected_token: str = "radio-bridge-secret") -> None:
        self.expected_token = expected_token
        self.base_url: str | None = None
        self._runner: web.AppRunner | None = None
        self.status_calls: int = 0
        self.my_requests_queries: list[dict[str, Any]] = []
        self.my_requests_response: tuple[int, dict[str, Any]] = (
            200,
            {"requests": [], "recent_queue_size": 0},
        )
        self.queue_requests: list[dict[str, Any]] = []
        self.vote_requests: list[tuple[str, dict[str, Any]]] = []
        self.skip_calls: int = 0
        self.trending_calls: int = 0
        self.queue_response: tuple[int, dict[str, Any]] = (
            200,
            {"ok": True, "title": "Initial D - Running in the 90s"},
        )
        self.vote_response: tuple[int, dict[str, Any]] = (
            200,
            {"ok": True, "song_title": "Deja Vu", "like_count": 4},
        )
        self.status_code: int = 200

    def _authorized(self, request: web.Request) -> bool:
        return request.headers.get("X-Internal-Token") == self.expected_token

    async def __aenter__(self) -> Self:
        app = web.Application()
        app.router.add_get("/api/internal/status", self._status)
        app.router.add_get("/api/internal/my-requests", self._my_requests)
        app.router.add_post("/api/internal/queue", self._queue)
        app.router.add_post("/api/internal/like", self._like)
        app.router.add_post("/api/internal/dislike", self._dislike)
        app.router.add_post("/api/internal/skip", self._skip)
        app.router.add_post("/api/internal/queue-trending", self._trending)
        app.router.add_get("/api/internal/playlists/list", self._playlists_list)
        app.router.add_get("/api/internal/playlists/{playlist_id}", self._playlist_detail)
        app.router.add_post("/api/internal/playlists", self._playlist_create)
        app.router.add_patch("/api/internal/playlists/{playlist_id}", self._playlist_rename)
        app.router.add_delete("/api/internal/playlists/{playlist_id}", self._playlist_delete)
        app.router.add_post("/api/internal/playlists/{playlist_id}/songs", self._playlist_add_song)
        app.router.add_delete(
            "/api/internal/playlists/{playlist_id}/songs/{song_id}",
            self._playlist_remove_song,
        )
        app.router.add_post("/api/internal/playlists/{playlist_id}/reorder", self._playlist_reorder)
        app.router.add_post("/api/internal/playlists/{playlist_id}/clear", self._playlist_clear)
        app.router.add_post("/api/internal/playlists/{playlist_id}/play", self._playlist_play)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *exc_info) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    async def _status(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        self.status_calls += 1
        if self.status_code != 200:
            return web.json_response({"error": "upstream_error"}, status=self.status_code)
        return web.json_response(
            {
                "now_playing": {
                    "playing": True,
                    "song_title": "Deja Vu",
                    "folder": "requests",
                    "requester": "Alpha",
                    "like_count": 3,
                },
                "listeners": 12,
                "queued_songs": [
                    {
                        "position": 1,
                        "song_title": "Gas Gas Gas",
                        "song_url": "https://youtu.be/gas",
                        "requester_name": "Bravo",
                    }
                ],
                "recent_requests": [
                    {
                        "id": 1,
                        "song_title": "Deja Vu",
                        "song_url": "https://youtu.be/dejavu",
                        "requester_name": "Alpha",
                        "requested_at": "2026-12-06T10:00:00+00:00",
                    }
                ],
                "top_liked": [
                    {
                        "song_title": "Deja Vu",
                        "song_url": "https://youtu.be/dejavu",
                        "like_count": 3,
                    }
                ],
            }
        )

    async def _my_requests(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        self.my_requests_queries.append(
            {
                "discord_id": request.query.get("discord_id"),
                "requester_names": request.query.getall("requester_name", []),
                "limit": request.query.get("limit"),
            }
        )
        status, payload = self.my_requests_response
        return web.json_response(payload, status=status)

    async def _queue(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        body = await request.json()
        self.queue_requests.append(body)
        status, payload = self.queue_response
        return web.json_response(payload, status=status)

    async def _like(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        body = await request.json()
        self.vote_requests.append(("like", body))
        status, payload = self.vote_response
        return web.json_response(payload, status=status)

    async def _dislike(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        body = await request.json()
        self.vote_requests.append(("dislike", body))
        status, payload = self.vote_response
        return web.json_response(payload, status=status)

    async def _skip(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        self.skip_calls += 1
        return web.json_response({"ok": True})

    async def _trending(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        self.trending_calls += 1
        return web.json_response({"ok": True, "title": "Nightcall - Kavinsky"})

    async def _playlists_list(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        return web.json_response({
            "my_playlists": [
                {
                    "id": 1,
                    "discord_id": request.query.get("discord_id"),
                    "name": "night drive",
                    "song_count": 2,
                    "created_at": "2026-12-07T08:00:00+00:00",
                }
            ],
            "community_playlists": [
                {
                    "id": 2,
                    "discord_id": "999999",
                    "name": "touge classics",
                    "song_count": 5,
                    "created_at": "2026-12-06T08:00:00+00:00",
                }
            ],
            "play_cap": 10,
        })

    async def _playlist_detail(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        pid = int(request.match_info["playlist_id"])
        return web.json_response({
            "playlist": {
                "id": pid,
                "discord_id": request.query.get("discord_id"),
                "name": "night drive",
                "song_count": 1,
                "created_at": "2026-12-07T08:00:00+00:00",
            },
            "songs": [
                {
                    "id": 11,
                    "playlist_id": pid,
                    "song_query": "Nightcall",
                    "song_title": "Kavinsky - Nightcall",
                    "position": 1,
                    "added_at": "2026-12-07T08:05:00+00:00",
                }
            ],
            "is_owner": True,
            "play_cap": 10,
        })

    async def _playlist_create(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        body = await request.json()
        return web.json_response(
            {
                "ok": True,
                "playlist": {
                    "id": 3,
                    "discord_id": body["discord_id"],
                    "name": body["name"].lower(),
                    "song_count": 0,
                },
            },
            status=201,
        )

    async def _playlist_rename(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        body = await request.json()
        return web.json_response({
            "ok": True,
            "playlist": {
                "id": int(request.match_info["playlist_id"]),
                "discord_id": body["discord_id"],
                "name": body["name"].lower(),
                "song_count": 1,
            },
        })

    async def _playlist_delete(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        return web.json_response({"ok": True})

    async def _playlist_add_song(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        body = await request.json()
        pid = int(request.match_info["playlist_id"])
        song = {
            "id": 12,
            "playlist_id": pid,
            "song_query": body["query"],
            "song_title": body["title"],
            "position": 2,
        }
        return web.json_response({"ok": True, "song": song, "songs": [song]}, status=201)

    async def _playlist_remove_song(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        return web.json_response({"ok": True, "songs": []})

    async def _playlist_reorder(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        return web.json_response({"ok": True, "songs": []})

    async def _playlist_clear(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        return web.json_response({"ok": True, "removed": 1, "songs": []})

    async def _playlist_play(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        return web.json_response({"ok": True, "playlist": "night drive", "total": 2, "queued": 2})


@asynccontextmanager
async def fake_radio(**kwargs):
    async with FakeRadioApp(**kwargs) as fake:
        with (
            patch.object(settings, "RADIO_API_URL", fake.base_url),
            patch.object(settings, "RADIO_INTERNAL_TOKEN", fake.expected_token),
        ):
            yield fake


@contextmanager
def _client():
    router = dashboard_radio_routes.dashboard_radio_router
    prev_api = getattr(router, "api", None)
    try:
        yield TestAsyncClient(router)
    finally:
        router.api = prev_api


def _headers(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_radio_auth_gates():
    fixtures = DashboardFixtures()
    dashboard_radio_routes.clear_radio_cache()
    try:
        member = await fixtures.make_member(character_names=["DriverOne"])
        non_member_headers = _headers(signed_token(member, member=False))
        member_headers = _headers(signed_token(member, member=True))

        with _client() as client:
            for method, path in [
                ("get", "/radio"),
                ("get", "/radio/my-requests"),
                ("post", "/radio/request"),
                ("post", "/radio/vote"),
                ("post", "/radio/skip"),
                ("post", "/radio/queue-trending"),
            ]:
                unauth = await cast(Any, getattr(client, method))(path)
                assert unauth.status_code == 401

                not_member = await cast(Any, getattr(client, method))(
                    path, headers=non_member_headers
                )
                assert not_member.status_code == 403
                assert not_member.json() == {"error": "not_member"}

            # Non-admin members receive 404 on admin radio controls
            skip_resp = await cast(Any, client.post("/radio/skip", headers=member_headers))
            assert skip_resp.status_code == 404
            trend_resp = await cast(
                Any, client.post("/radio/queue-trending", headers=member_headers)
            )
            assert trend_resp.status_code == 404
    finally:
        dashboard_radio_routes.clear_radio_cache()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_get_radio_live_cached_and_degraded_fallback():
    fixtures = DashboardFixtures()
    dashboard_radio_routes.clear_radio_cache()
    try:
        player = await fixtures.make_member(character_names=["Alpha"])
        character = await player.characters.afirst()
        assert character is not None
        headers = _headers(signed_token(player, member=True))

        # Seed a fallback SongRequestLog row
        await SongRequestLog.objects.acreate(
            character=character,
            timestamp=timezone.now(),
            song="Fallback Eurobeat Track",
        )

        # 1. Live upstream + 5s cache hit
        async with fake_radio() as fake:
            with _client() as client:
                r1 = await cast(Any, client.get("/radio", headers=headers))
                r2 = await cast(Any, client.get("/radio", headers=headers))
            assert r1.status_code == 200
            data1 = r1.json()
            assert data1["online"] is True
            assert data1["listeners"] == 12
            assert data1["now_playing"]["song_title"] == "Deja Vu"
            assert data1["now_playing"]["like_count"] == 3
            assert data1["queued_songs"] == [
                {
                    "position": 1,
                    "song_title": "Gas Gas Gas",
                    "song_url": "https://youtu.be/gas",
                    "requester_name": "Bravo",
                }
            ]
            assert len(data1["recent_requests"]) == 1
            assert len(data1["top_liked"]) == 1
            assert r2.status_code == 200
            assert fake.status_calls == 1

        # 2. Unconfigured RADIO_API_URL -> online: False with SongRequestLog fallback
        dashboard_radio_routes.clear_radio_cache()
        with (
            patch.object(settings, "RADIO_API_URL", ""),
            patch.object(settings, "RADIO_INTERNAL_TOKEN", ""),
            _client() as client,
        ):
            degraded = await cast(Any, client.get("/radio", headers=headers))
        assert degraded.status_code == 200
        deg_data = degraded.json()
        assert deg_data["online"] is False
        assert deg_data["now_playing"] is None
        assert deg_data["listeners"] == 0
        assert deg_data["queued_songs"] == []
        assert any(
            row["song_title"] == "Fallback Eurobeat Track"
            and row["requester_name"] == "Alpha"
            for row in deg_data["recent_requests"]
        )

        # 3. Upstream 500 -> online: False fallback
        dashboard_radio_routes.clear_radio_cache()
        async with fake_radio() as fake:
            fake.status_code = 500
            with _client() as client:
                err_resp = await cast(Any, client.get("/radio", headers=headers))
            assert err_resp.status_code == 200
            assert err_resp.json()["online"] is False
    finally:
        dashboard_radio_routes.clear_radio_cache()
        await SongRequestLog.objects.filter(character__player=player).adelete()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_radio_request_validation_rate_limit_forwarding_and_audit():
    fixtures = DashboardFixtures()
    dashboard_radio_routes.clear_radio_cache()
    player = None
    try:
        player = await fixtures.make_member(character_names=["Takumi"])
        other = await fixtures.make_other_player()
        other_char = await other.characters.afirst()
        assert other_char is not None
        headers = _headers(signed_token(player, member=True))

        with (
            patch.object(
                dashboard_radio_routes, "check_rate_limit", AsyncMock(return_value=False)
            ),
            _client() as client,
        ):
            # Empty and >200 char queries -> 400
            bad_empty = await cast(
                Any, client.post("/radio/request", json={"query": "  "}, headers=headers)
            )
            assert bad_empty.status_code == 400
            assert bad_empty.json() == {"error": "invalid_query"}

            bad_long = await cast(
                Any,
                client.post(
                    "/radio/request", json={"query": "x" * 201}, headers=headers
                ),
            )
            assert bad_long.status_code == 400

            # Foreign character GUID -> 403
            foreign = await cast(
                Any,
                client.post(
                    "/radio/request",
                    json={"character_guid": other_char.guid, "query": "deja vu"},
                    headers=headers,
                ),
            )
            assert foreign.status_code == 403
            assert foreign.json() == {"error": "invalid_character"}

        # Rate-limited -> 429
        rate_mock = AsyncMock(return_value=True)
        with (
            patch.object(dashboard_radio_routes, "check_rate_limit", rate_mock),
            _client() as client,
        ):
            rl_resp = await cast(
                Any,
                client.post(
                    "/radio/request", json={"query": "gas gas gas"}, headers=headers
                ),
            )
        assert rl_resp.status_code == 429
        assert rl_resp.json() == {"error": "rate_limited"}
        rate_mock.assert_awaited_once_with("radio_request", player.pk, 3, 60)

        # Unconfigured RADIO_API_URL -> logs SongRequestLog + returns recorded
        with (
            patch.object(
                dashboard_radio_routes, "check_rate_limit", AsyncMock(return_value=False)
            ),
            patch.object(settings, "RADIO_API_URL", ""),
            _client() as client,
        ):
            rec_resp = await cast(
                Any,
                client.post(
                    "/radio/request", json={"query": "Space Boy"}, headers=headers
                ),
            )
        assert rec_resp.status_code == 200
        assert rec_resp.json()["status"] == "recorded"
        assert await SongRequestLog.objects.filter(
            character__player=player, song="Space Boy"
        ).aexists()

        # Live upstream queue forwarding + bypass_throttling for admin
        async with fake_radio() as fake:
            with (
                patch.object(
                    dashboard_radio_routes,
                    "check_rate_limit",
                    AsyncMock(return_value=False),
                ),
                _client() as client,
            ):
                ok_resp = await cast(
                    Any,
                    client.post(
                        "/radio/request",
                        json={"query": "running in the 90s"},
                        headers=headers,
                    ),
                )
            assert ok_resp.status_code == 200
            assert ok_resp.json() == {
                "status": "queued",
                "title": "Initial D - Running in the 90s",
            }
            assert len(fake.queue_requests) == 1
            assert fake.queue_requests[0] == {
                "query": "running in the 90s",
                "requester": "Takumi",
                "discord_id": str(player.discord_user_id),
                "bypass_throttling": False,
            }
            assert await DashboardAuditLog.objects.filter(
                actor_player=player, action="radio_request", outcome="ok"
            ).aexists()

            # Upstream throttle -> 429; upstream ban -> 400
            fake.queue_response = (
                400,
                {"error": "You have queued too many songs. Please wait a moment."},
            )
            with (
                patch.object(
                    dashboard_radio_routes,
                    "check_rate_limit",
                    AsyncMock(return_value=False),
                ),
                _client() as client,
            ):
                throt = await cast(
                    Any,
                    client.post(
                        "/radio/request", json={"query": "track 2"}, headers=headers
                    ),
                )
            assert throt.status_code == 429

            fake.queue_response = (400, {"error": "No, just no"})
            with (
                patch.object(
                    dashboard_radio_routes,
                    "check_rate_limit",
                    AsyncMock(return_value=False),
                ),
                _client() as client,
            ):
                banned = await cast(
                    Any,
                    client.post(
                        "/radio/request",
                        json={"query": "never gonna give you up"},
                        headers=headers,
                    ),
                )
            assert banned.status_code == 400
            assert banned.json() == {"error": "No, just no"}

            # Admin bypass_throttling=True
            await Player.objects.filter(pk=player.pk).aupdate(adminstrator=True)
            fake.queue_response = (200, {"ok": True, "title": "Admin Pick"})
            with (
                patch.object(
                    dashboard_radio_routes,
                    "check_rate_limit",
                    AsyncMock(return_value=False),
                ),
                _client() as client,
            ):
                adm_resp = await cast(
                    Any,
                    client.post(
                        "/radio/request", json={"query": "admin pick"}, headers=headers
                    ),
                )
            assert adm_resp.status_code == 200
            assert fake.queue_requests[-1]["bypass_throttling"] is True
    finally:
        dashboard_radio_routes.clear_radio_cache()
        if player is not None:
            await DashboardAuditLog.objects.filter(actor_player=player).adelete()
            await SongRequestLog.objects.filter(character__player=player).adelete()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_radio_vote_skip_and_queue_trending():
    fixtures = DashboardFixtures()
    dashboard_radio_routes.clear_radio_cache()
    player = None
    try:
        player = await fixtures.make_member(character_names=["Keisuke"])
        await Player.objects.filter(pk=player.pk).aupdate(adminstrator=True)
        headers = _headers(signed_token(player, member=True))

        async with fake_radio() as fake:
            with _client() as client:
                # Invalid vote -> 400
                bad_vote = await cast(
                    Any,
                    client.post(
                        "/radio/vote", json={"vote": "skip"}, headers=headers
                    ),
                )
                assert bad_vote.status_code == 400

                # Like & dislike
                like_resp = await cast(
                    Any,
                    client.post(
                        "/radio/vote", json={"vote": "like"}, headers=headers
                    ),
                )
                assert like_resp.status_code == 200
                assert like_resp.json()["vote"] == "like"
                assert like_resp.json()["like_count"] == 4

                dislike_resp = await cast(
                    Any,
                    client.post(
                        "/radio/vote", json={"vote": "dislike"}, headers=headers
                    ),
                )
                assert dislike_resp.status_code == 200
                assert fake.vote_requests == [
                    ("like", {"discord_id": str(player.discord_user_id)}),
                    ("dislike", {"discord_id": str(player.discord_user_id)}),
                ]

                # Admin skip & queue-trending
                skip_resp = await cast(Any, client.post("/radio/skip", headers=headers))
                assert skip_resp.status_code == 200
                assert skip_resp.json()["status"] == "skipped"
                assert fake.skip_calls == 1

                trend_resp = await cast(
                    Any, client.post("/radio/queue-trending", headers=headers)
                )
                assert trend_resp.status_code == 200
                assert trend_resp.json() == {
                    "status": "queued",
                    "title": "Nightcall - Kavinsky",
                }
                assert fake.trending_calls == 1

        assert await DashboardAuditLog.objects.filter(
            actor_player=player, action="radio_vote_like", outcome="ok"
        ).aexists()
        assert await DashboardAuditLog.objects.filter(
            actor_player=player, action="radio_skip", outcome="ok"
        ).aexists()
        assert await DashboardAuditLog.objects.filter(
            actor_player=player, action="radio_queue_trending", outcome="ok"
        ).aexists()
    finally:
        dashboard_radio_routes.clear_radio_cache()
        if player is not None:
            await DashboardAuditLog.objects.filter(actor_player=player).adelete()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_get_my_radio_requests_upstream_and_player_scoped_fallback():
    fixtures = DashboardFixtures()
    dashboard_radio_routes.clear_radio_cache()
    player = None
    other = None
    try:
        player = await fixtures.make_member(character_names=["Takumi", "Bunta"])
        other = await fixtures.make_other_player(character_names=["OtherRacer"])
        char = await player.characters.afirst()
        other_char = await other.characters.afirst()
        assert char is not None and other_char is not None

        await SongRequestLog.objects.acreate(
            character=char, timestamp=timezone.now(), song="My Logged Track"
        )
        await SongRequestLog.objects.acreate(
            character=other_char, timestamp=timezone.now(), song="Secret Other Track"
        )

        headers = _headers(signed_token(player, member=True))

        async with fake_radio() as fake:
            fake.my_requests_response = (
                200,
                {
                    "requests": [
                        {
                            "id": 10,
                            "song_title": "Deja Vu",
                            "song_url": "https://youtu.be/dejavu",
                            "requester_name": "Takumi",
                            "requested_at": "2026-12-07T08:00:00+00:00",
                            "can_rerequest": False,
                            "blocked_reason": "recently_queued",
                        },
                        {
                            "id": 9,
                            "song_title": "Night of Fire",
                            "song_url": "https://youtu.be/fire",
                            "requester_name": "Bunta",
                            "requested_at": "2026-12-01T08:00:00+00:00",
                            "can_rerequest": True,
                            "blocked_reason": None,
                        },
                    ],
                    "recent_queue_size": 1,
                },
            )
            with _client() as client:
                resp = await cast(Any, client.get("/radio/my-requests", headers=headers))
            assert resp.status_code == 200
            body = resp.json()
            assert body["online"] is True
            assert len(body["requests"]) == 2
            assert body["requests"][0]["can_rerequest"] is False
            assert body["requests"][0]["blocked_reason"] == "recently_queued"
            assert body["requests"][1]["can_rerequest"] is True

            assert len(fake.my_requests_queries) == 1
            q = fake.my_requests_queries[0]
            assert q["discord_id"] == str(player.discord_user_id)
            assert set(q["requester_names"]) == {"Takumi", "Bunta"}

        # Fallback when offline scopes strictly to the player's own SongRequestLog rows
        with (
            patch.object(settings, "RADIO_API_URL", ""),
            patch.object(settings, "RADIO_INTERNAL_TOKEN", ""),
            _client() as client,
        ):
            offline_resp = await cast(
                Any, client.get("/radio/my-requests", headers=headers)
            )
        assert offline_resp.status_code == 200
        offline_body = offline_resp.json()
        assert offline_body["online"] is False
        titles = [r["song_title"] for r in offline_body["requests"]]
        assert titles == ["My Logged Track"]
        assert offline_body["requests"][0]["can_rerequest"] is False
        assert offline_body["requests"][0]["blocked_reason"] == "radio_offline"
    finally:
        dashboard_radio_routes.clear_radio_cache()
        if player is not None:
            await SongRequestLog.objects.filter(character__player=player).adelete()
        if other is not None:
            await SongRequestLog.objects.filter(character__player=other).adelete()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_radio_playlists_crud_and_play():
    fixtures = DashboardFixtures()
    player = None
    try:
        player = await fixtures.make_member(character_names=["Takumi"])
        author = await fixtures.make_member(
            discord_user_id=999999,
            discord_name="Keisuke",
            character_names=["Keisuke"],
        )
        assert author is not None
        headers = _headers(signed_token(player, member=True))

        async with fake_radio():
            with _client() as client:
                list_resp = await cast(Any, client.get("/radio/playlists", headers=headers))
                assert list_resp.status_code == 200
                list_body = list_resp.json()
                assert list_body["online"] is True
                assert len(list_body["my_playlists"]) == 1
                assert len(list_body["community_playlists"]) == 1
                assert list_body["community_playlists"][0]["author_name"] == "Keisuke"

                detail_resp = await cast(Any, client.get("/radio/playlists/1", headers=headers))
                assert detail_resp.status_code == 200
                assert detail_resp.json()["songs"][0]["song_title"] == "Kavinsky - Nightcall"

                create_resp = await cast(
                    Any,
                    client.post("/radio/playlists", headers=headers, json={"name": "Drift Mix"}),
                )
                assert create_resp.status_code == 201
                assert create_resp.json()["playlist"]["name"] == "drift mix"

                add_resp = await cast(
                    Any,
                    client.post(
                        "/radio/playlists/1/songs",
                        headers=headers,
                        json={"query": "Deja Vu", "title": "Initial D - Deja Vu"},
                    ),
                )
                assert add_resp.status_code == 201
                assert add_resp.json()["song"]["song_title"] == "Initial D - Deja Vu"

                play_resp = await cast(
                    Any,
                    client.post("/radio/playlists/1/play", headers=headers, json={}),
                )
                assert play_resp.status_code == 200
                assert play_resp.json() == {
                    "ok": True,
                    "playlist": "night drive",
                    "total": 2,
                    "queued": 2,
                }
    finally:
        await fixtures.cleanup()
