"""Tests for Dashboard Auth — Discord Activity + Steam Login."""

import asyncio
import time
from typing import Any, cast
from unittest.mock import patch

import jwt
from django.conf import settings
from django.test import TestCase
from ninja.testing import TestAsyncClient

from amc.api import auth_routes
from amc.api.auth_routes import auth_router
from amc.factories import PlayerFactory
from amc.test_dashboard_helpers import (
    OTHER_GUILD_ID,
    TEST_CLIENT_ID,
    TEST_GUILD_ID,
    DashboardFixtures,
    fake_discord,
    signed_token,
)
from amc_backend import dashboard_auth
from amc_backend.dashboard_auth import create_session_token
from asgiref.sync import sync_to_async


class DiscordTokenExchangeTest(TestCase):
    """Test POST /auth/discord/token"""

    def setUp(self):
        self.api_client = TestAsyncClient(auth_router)

    @patch("amc.api.auth_routes.discord_token_exchange")
    async def test_discord_exchange_verified_player(self, mock_exchange):
        """Discord user with verified Player gets session_token + player info."""
        player = await sync_to_async(PlayerFactory)(
            unique_id=1001, discord_user_id=123456789
        )
        discord_user = {
            "id": "123456789",
            "username": "testuser",
            "global_name": "Test User",
            "avatar": "abc123",
        }
        mock_exchange.return_value = (discord_user, player, True)

        response = await cast(
            Any,
            self.api_client.post(
                "/discord/token",
                json={"code": "test-auth-code"},
            ),
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("session_token", data)
        self.assertIsNotNone(data["player"])
        self.assertEqual(data["player"]["unique_id"], player.unique_id)
        self.assertEqual(data["discord_user"]["username"], "testuser")
        mock_exchange.assert_awaited_once_with("test-auth-code", None)

    @patch("amc.api.auth_routes.discord_token_exchange")
    async def test_discord_exchange_unverified_user(self, mock_exchange):
        """Discord user without matching Player gets token but no player info."""
        discord_user = {
            "id": "999999999",
            "username": "unverified_user",
            "global_name": None,
            "avatar": None,
        }
        mock_exchange.return_value = (discord_user, None, False)

        response = await cast(
            Any,
            self.api_client.post(
                "/discord/token",
                json={"code": "test-auth-code"},
            ),
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("session_token", data)
        self.assertIsNone(data.get("player"))

    @patch("amc.api.auth_routes.discord_token_exchange")
    async def test_discord_exchange_failed(self, mock_exchange):
        """Failed Discord token exchange returns 400."""
        mock_exchange.return_value = (None, None, False)

        response = await cast(
            Any,
            self.api_client.post(
                "/discord/token",
                json={"code": "bad-code"},
            ),
        )

        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertEqual(data["error"], "token_exchange_failed")


class SteamCallbackTest(TestCase):
    """Test GET /auth/steam/callback"""

    def setUp(self):
        self.api_client = TestAsyncClient(auth_router)

    @patch("amc.api.auth_routes.verify_steam_openid")
    async def test_steam_callback_valid_player(self, mock_verify):
        """Valid Steam OpenID with matching Player returns session_token."""
        player = await sync_to_async(PlayerFactory)(unique_id=76561198012345678)
        mock_verify.return_value = (76561198012345678, player)

        response = await cast(
            Any,
            self.api_client.get(
                "/steam/callback?"
                "openid.claimed_id=https://steamcommunity.com/openid/id/76561198012345678"
                "&openid.mode=id_res"
                "&openid.signed=signed,op_endpoint"
            ),
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("session_token", data)
        self.assertIsNotNone(data["player"])
        self.assertEqual(data["player"]["unique_id"], player.unique_id)

    @patch("amc.api.auth_routes.verify_steam_openid")
    async def test_steam_callback_unknown_player(self, mock_verify):
        """Valid Steam OpenID with no matching Player returns token but no player."""
        mock_verify.return_value = (99999999999999999, None)

        response = await cast(
            Any,
            self.api_client.get(
                "/steam/callback?"
                "openid.claimed_id=https://steamcommunity.com/openid/id/99999999999999999"
                "&openid.mode=id_res"
            ),
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("session_token", data)
        self.assertIsNone(data.get("player"))

    @patch("amc.api.auth_routes.verify_steam_openid")
    async def test_steam_callback_invalid(self, mock_verify):
        """Failed Steam validation returns 400."""
        mock_verify.return_value = (None, None)

        response = await cast(
            Any,
            self.api_client.get(
                "/steam/callback?"
                "openid.claimed_id=https://evil.com/id/12345"
                "&openid.mode=id_res"
            ),
        )

        self.assertEqual(response.status_code, 400)

    @patch("amc.api.auth_routes.verify_steam_openid")
    async def test_steam_callback_validation_failed(self, mock_verify):
        """Steam returning is_valid:false results in 400."""
        mock_verify.return_value = (None, None)

        response = await cast(
            Any,
            self.api_client.get(
                "/steam/callback?"
                "openid.claimed_id=https://steamcommunity.com/openid/id/76561198012345678"
                "&openid.mode=id_res"
            ),
        )

        self.assertEqual(response.status_code, 400)


class JWTValidationTest(TestCase):
    """Test JWT token creation and validation via /auth/me."""

    def setUp(self):
        self.api_client = TestAsyncClient(auth_router)

    async def test_valid_jwt_with_player(self):
        """Valid JWT with player returns player info."""
        player = await sync_to_async(PlayerFactory)(
            unique_id=2001, discord_user_id=111222333
        )
        token = create_session_token(
            player,
            "discord",
            discord_user={
                "id": "111222333",
                "username": "tester",
                "global_name": "Tester",
                "avatar": None,
            },
        )

        response = await cast(
            Any,
            self.api_client.get(
                "/me",
                headers={"Authorization": f"Bearer {token}"},
            ),
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["provider"], "discord")
        self.assertIsNotNone(data["player"])
        self.assertEqual(data["player"]["unique_id"], player.unique_id)
        self.assertEqual(data["discord_user"]["username"], "tester")

    async def test_valid_jwt_without_player(self):
        """Valid JWT with no player (unverified user) returns null player."""
        token = create_session_token(
            None,
            "discord",
            discord_user={
                "id": "999",
                "username": "noone",
                "global_name": None,
                "avatar": None,
            },
        )

        response = await cast(
            Any,
            self.api_client.get(
                "/me",
                headers={"Authorization": f"Bearer {token}"},
            ),
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIsNone(data["player"])

    async def test_expired_jwt(self):
        """Expired JWT returns 401."""
        payload = {
            "provider": "discord",
            "player_id": None,
            "exp": int(time.time()) - 3600,  # expired 1 hour ago
            "iat": int(time.time()) - 7200,
        }
        token = jwt.encode(payload, settings.SECRET_KEY, algorithm="HS256")

        response = await cast(
            Any,
            self.api_client.get(
                "/me",
                headers={"Authorization": f"Bearer {token}"},
            ),
        )

        self.assertEqual(response.status_code, 401)

    async def test_malformed_jwt(self):
        """Malformed JWT returns 401."""
        response = await cast(
            Any,
            self.api_client.get(
                "/me",
                headers={"Authorization": "Bearer not-a-real-jwt"},
            ),
        )

        self.assertEqual(response.status_code, 401)

    async def test_no_auth_header(self):
        """No auth header returns 401."""
        response = await cast(Any, self.api_client.get("/me"))
        self.assertEqual(response.status_code, 401)


class SteamLoginRedirectTest(TestCase):
    """Test GET /auth/steam/login"""

    def setUp(self):
        self.api_client = TestAsyncClient(auth_router)

    async def test_steam_login_returns_redirect_url(self):
        """Steam login endpoint returns a valid OpenID redirect URL."""
        callback = "https://dashboard.aseanmotorclub.com/auth/steam/callback"
        response = await cast(
            Any, self.api_client.get(f"/steam/login?callback_url={callback}")
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("redirect_url", data)
        self.assertIn("steamcommunity.com/openid/login", data["redirect_url"])
        self.assertIn("checkid_setup", data["redirect_url"])


class PrivacyTest(TestCase):
    """Ensure sensitive fields are never exposed through auth endpoints."""

    def setUp(self):
        self.api_client = TestAsyncClient(auth_router)

    async def test_me_does_not_expose_sensitive_fields(self):
        """GET /auth/me never exposes money, social_score, or raw discord_user_id."""
        player = await sync_to_async(PlayerFactory)(
            unique_id=3001, discord_user_id=444555666, social_score=42
        )
        token = create_session_token(player, "discord")

        response = await cast(
            Any,
            self.api_client.get(
                "/me",
                headers={"Authorization": f"Bearer {token}"},
            ),
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()

        # Player info should only contain safe fields
        player_data = data["player"]
        self.assertNotIn("discord_user_id", player_data)
        self.assertNotIn("money", player_data)
        self.assertNotIn("social_score", player_data)


class DashboardOAuthUnitTests(TestCase):
    """AUTH-U-01..06: redirect URI validation, guild claim, JWT and public config."""

    def setUp(self):
        self.api_client = TestAsyncClient(auth_routes.auth_router)
        self.fixtures = DashboardFixtures()

    def tearDown(self):
        asyncio.run(self.fixtures.cleanup())

    def test_default_activity_redirect_uri_unchanged(self):
        """AUTH-U-01: omitting redirect_uri keeps the old Activity URI."""
        asyncio.run(self._default_activity_uri())

    async def _default_activity_uri(self):
        # The Activity path is about the URI, not membership: give the fake
        # Discord app a guild that is NOT the configured one so the claim is
        # deterministically False (the configured guild would set it True).
        async with fake_discord(guild_ids=[OTHER_GUILD_ID]) as discord:
            result = await dashboard_auth.discord_token_exchange("code-default")
            self.assertEqual(len(result), 3)
            discord_user, player, is_member = result
            self.assertIsNotNone(discord_user)
            self.assertIsNone(player)
            self.assertIs(is_member, False)
            self.assertEqual(len(discord.token_requests), 1)
            self.assertEqual(
                discord.token_requests[0]["redirect_uri"],
                f"https://{TEST_CLIENT_ID}.discordsays.com",
            )

    def test_site_uri_accepted_when_byte_equal(self):
        """AUTH-U-02: the derived website callback is accepted verbatim."""
        asyncio.run(self._site_uri())

    async def _site_uri(self):
        async with fake_discord() as discord:
            callback = dashboard_auth.dashboard_redirect_uri()
            result = await dashboard_auth.discord_token_exchange("code-site", callback)
            self.assertIsNotNone(result[0])
            self.assertEqual(discord.token_requests[0]["redirect_uri"], callback)

    def test_foreign_uri_rejected(self):
        """AUTH-U-03: an unregistered URI is rejected before any Discord call."""
        asyncio.run(self._foreign_uri())

    async def _foreign_uri(self):
        async with fake_discord() as discord:
            result = await dashboard_auth.discord_token_exchange(
                "code-foreign", "https://elsewhere.example/callback"
            )
            self.assertEqual(result, (None, None, False))
            self.assertEqual(discord.token_requests, [])

    def test_member_true_only_for_configured_guild(self):
        """AUTH-U-04: membership follows the configured guild, not just a guild."""
        asyncio.run(self._guild_claim())

    async def _guild_claim(self):
        async with fake_discord(guild_ids=[TEST_GUILD_ID]) as discord:
            await self.fixtures.make_member(
                discord_user_id=int(discord.discord_user_id)
            )
            result = await dashboard_auth.discord_token_exchange(
                "code-member", dashboard_auth.dashboard_redirect_uri()
            )
            self.assertIs(result[2], True)

        async with fake_discord(guild_ids=[OTHER_GUILD_ID]) as other_discord:
            await self.fixtures.make_member(
                discord_user_id=int(other_discord.discord_user_id)
            )
            result = await dashboard_auth.discord_token_exchange(
                "code-nonmember", dashboard_auth.dashboard_redirect_uri()
            )
            self.assertIs(result[2], False)

    def test_jwt_carries_member_and_player_id(self):
        """AUTH-U-05: the signed token exposes member and player_id claims."""
        asyncio.run(self._token_claims())

    async def _token_claims(self):
        player = await self.fixtures.make_member()
        token = signed_token(
            player,
            member=True,
            discord_user={
                "id": str(player.discord_user_id),
                "username": "dashboard_tester",
            },
        )
        claims = jwt.decode(token, settings.SECRET_KEY, algorithms=["HS256"])
        self.assertTrue(claims["member"])
        self.assertEqual(claims["player_id"], player.unique_id)

    def test_public_config_advertises_callback(self):
        """AUTH-U-06: /auth/discord/config is public and query-string free."""
        asyncio.run(self._public_config())

    async def _public_config(self):
        with (
            patch.object(settings, "DASHBOARD_DISCORD_CLIENT_ID", TEST_CLIENT_ID),
            patch.object(settings, "DASHBOARD_PUBLIC_URL", "https://dashboard.example.test/"),
        ):
            response = await cast(
                Any, self.api_client.get("/discord/config")
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(
            data["redirect_uri"], "https://dashboard.example.test/auth/callback"
        )
        self.assertNotIn("?", data["redirect_uri"])
        self.assertEqual(data["scopes"], ["identify", "guilds"])
        self.assertEqual(data["client_id"], TEST_CLIENT_ID)


class DashboardExchangeIntegrationTests(TestCase):
    """AUTH-I-01: the full exchange through a real fake-Discord HTTP server."""

    def setUp(self):
        self.fixtures = DashboardFixtures()

    def tearDown(self):
        asyncio.run(self.fixtures.cleanup())

    def test_exchange_and_generic_failures(self):
        asyncio.run(self._exchange())

    async def _exchange(self):
        async with fake_discord() as discord:
            player = await self.fixtures.make_member(
                discord_user_id=int(discord.discord_user_id)
            )
            discord_user, linked_player, is_member = (
                await dashboard_auth.discord_token_exchange(
                    "good-code", dashboard_auth.dashboard_redirect_uri()
                )
            )
            self.assertEqual(discord_user["id"], discord.discord_user_id)
            self.assertEqual(linked_player.unique_id, player.unique_id)
            self.assertTrue(is_member)

        async with fake_discord(token_status=400):
            self.assertEqual(
                await dashboard_auth.discord_token_exchange("bad-code"),
                (None, None, False),
            )

        async with fake_discord(with_access_token=False):
            self.assertEqual(
                await dashboard_auth.discord_token_exchange("no-access-token"),
                (None, None, False),
            )

    def test_discord_user_cache_is_bounded(self):
        async def run():
            dashboard_auth._discord_user_cache.clear()
            try:
                async with fake_discord() as discord:
                    import aiohttp

                    async with aiohttp.ClientSession() as session:
                        for i in range(dashboard_auth._DISCORD_CACHE_MAX_ENTRIES + 10):
                            user = await dashboard_auth._fetch_discord_user(
                                session, f"tok-{i}"
                            )
                            self.assertIsNotNone(user)
                            self.assertEqual(user["id"], discord.discord_user_id)
                self.assertLessEqual(
                    len(dashboard_auth._discord_user_cache),
                    dashboard_auth._DISCORD_CACHE_MAX_ENTRIES,
                )
                self.assertNotIn("tok-0", dashboard_auth._discord_user_cache)
                self.assertIn(
                    f"tok-{dashboard_auth._DISCORD_CACHE_MAX_ENTRIES + 9}",
                    dashboard_auth._discord_user_cache,
                )
            finally:
                dashboard_auth._discord_user_cache.clear()

        asyncio.run(run())


class SteamOpenIDHardeningAndDiscordLinkTests(TestCase):
    """Phase 1 (Steam OpenID hardening + member gate) and Phase 2 (POST /auth/discord/link)."""

    def setUp(self):
        self.api_client = TestAsyncClient(auth_routes.auth_router)
        self.fixtures = DashboardFixtures()

    def tearDown(self):
        asyncio.run(self.fixtures.cleanup())

    async def _run_fake_steam(self, *, valid: bool = True, status: int = 200):
        from aiohttp import web

        captured: list[dict[str, str]] = []

        async def _handle(request: web.Request) -> web.Response:
            form = await request.post()
            captured.append({k: str(v) for k, v in form.items()})
            if status != 200:
                return web.Response(text="error", status=status)
            body = (
                "ns:http://specs.openid.net/auth/2.0\nis_valid:true\n"
                if valid
                else "ns:http://specs.openid.net/auth/2.0\nis_valid:false\n"
            )
            return web.Response(text=body, status=200)

        app = web.Application()
        app.router.add_post("/openid/login", _handle)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        return runner, f"http://127.0.0.1:{port}/openid/login", captured

    def test_steam_login_defaults_and_rejects_foreign_callback(self):
        async def run():
            with patch.object(
                settings, "DASHBOARD_PUBLIC_URL", "https://dashboard.example.test/"
            ):
                ok_resp = await cast(
                    Any, self.api_client.get("/steam/login?state=abc_123-XYZ")
                )
                self.assertEqual(ok_resp.status_code, 200)
                redirect_url = ok_resp.json()["redirect_url"]
                self.assertIn(
                    "openid.return_to=https%3A%2F%2Fdashboard.example.test%2Fauth%2Fsteam%2Fcallback%3Fstate%3Dabc_123-XYZ",
                    redirect_url,
                )
                self.assertIn(
                    "openid.realm=https%3A%2F%2Fdashboard.example.test%2F",
                    redirect_url,
                )

                bad_cb = await cast(
                    Any,
                    self.api_client.get(
                        "/steam/login?callback_url=https://evil.example/auth/steam/callback"
                    ),
                )
                self.assertEqual(bad_cb.status_code, 400)
                self.assertEqual(bad_cb.json()["error"], "invalid_callback_url")

                bad_state = await cast(
                    Any, self.api_client.get("/steam/login?state=bad!state")
                )
                self.assertEqual(bad_state.status_code, 400)
                self.assertEqual(bad_state.json()["error"], "invalid_state")

        asyncio.run(run())

    def test_verify_steam_openid_hardening(self):
        async def run():
            runner, steam_url, captured = await self._run_fake_steam(valid=True)
            try:
                claimed = "https://steamcommunity.com/openid/id/76561198012345678"
                base_params = {
                    "openid.mode": "id_res",
                    "openid.op_endpoint": steam_url,
                    "openid.return_to": "https://dashboard.example.test/auth/steam/callback?state=s1",
                    "openid.claimed_id": claimed,
                    "openid.identity": claimed,
                }
                with (
                    patch.object(dashboard_auth, "STEAM_OPENID_URL", steam_url),
                    patch.object(
                        settings, "DASHBOARD_PUBLIC_URL", "https://dashboard.example.test"
                    ),
                ):
                    player = await self.fixtures.make_player(
                        discord_user_id=None, discord_name=None
                    )
                    claimed = (
                        f"https://steamcommunity.com/openid/id/{player.unique_id}"
                    )
                    base_params = {
                        "openid.mode": "id_res",
                        "openid.op_endpoint": steam_url,
                        "openid.return_to": "https://dashboard.example.test/auth/steam/callback?state=s1",
                        "openid.claimed_id": claimed,
                        "openid.identity": claimed,
                    }
                    sid, resolved = await dashboard_auth.verify_steam_openid(base_params)
                    self.assertEqual(sid, player.unique_id)
                    self.assertIsNotNone(resolved)
                    self.assertEqual(resolved.unique_id, player.unique_id)
                    self.assertEqual(len(captured), 1)
                    self.assertEqual(captured[0]["openid.mode"], "check_authentication")

                    # Mismatched return_to is rejected before calling Steam
                    bad_rt = dict(base_params)
                    bad_rt["openid.return_to"] = "https://evil.example/auth/steam/callback"
                    self.assertEqual(
                        await dashboard_auth.verify_steam_openid(bad_rt),
                        (None, None),
                    )
                    # Identity != claimed_id is rejected
                    bad_id = dict(base_params)
                    bad_id["openid.identity"] = (
                        "https://steamcommunity.com/openid/id/76561198000000001"
                    )
                    self.assertEqual(
                        await dashboard_auth.verify_steam_openid(bad_id),
                        (None, None),
                    )
                    # Wrong op_endpoint is rejected
                    bad_ep = dict(base_params)
                    bad_ep["openid.op_endpoint"] = "https://evil.example/openid"
                    self.assertEqual(
                        await dashboard_auth.verify_steam_openid(bad_ep),
                        (None, None),
                    )
                    self.assertEqual(len(captured), 1)
            finally:
                await runner.cleanup()

            runner_bad, steam_url_bad, _ = await self._run_fake_steam(valid=False)
            try:
                with (
                    patch.object(dashboard_auth, "STEAM_OPENID_URL", steam_url_bad),
                    patch.object(
                        settings, "DASHBOARD_PUBLIC_URL", "https://dashboard.example.test"
                    ),
                ):
                    params = {
                        "openid.mode": "id_res",
                        "openid.op_endpoint": steam_url_bad,
                        "openid.return_to": "https://dashboard.example.test/auth/steam/callback",
                        "openid.claimed_id": "https://steamcommunity.com/openid/id/76561198012345678",
                        "openid.identity": "https://steamcommunity.com/openid/id/76561198012345678",
                    }
                    self.assertEqual(
                        await dashboard_auth.verify_steam_openid(params),
                        (None, None),
                    )
            finally:
                await runner_bad.cleanup()

        asyncio.run(run())

    def test_steam_callback_sets_member_claim_and_display_name(self):
        async def run():
            player = await self.fixtures.make_player(
                discord_user_id=None,
                discord_name=None,
                character_names=["Steam Racer"],
            )
            with patch(
                "amc.api.auth_routes.verify_steam_openid",
                return_value=(player.unique_id, player),
            ):
                resp = await cast(
                    Any,
                    self.api_client.get("/steam/callback?openid.mode=id_res"),
                )
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(body["steam_id"], player.unique_id)
            self.assertEqual(body["player"]["display_name"], "Steam Racer")
            self.assertFalse(body["player"]["verified"])
            claims = jwt.decode(
                body["session_token"], settings.SECRET_KEY, algorithms=["HS256"]
            )
            self.assertTrue(claims["member"])
            self.assertEqual(claims["provider"], "steam")
            self.assertEqual(claims["player_id"], player.unique_id)

            # Unknown player still gets non-member token with player=None
            with patch(
                "amc.api.auth_routes.verify_steam_openid",
                return_value=(76561198088888888, None),
            ):
                unknown_resp = await cast(
                    Any,
                    self.api_client.get("/steam/callback?openid.mode=id_res"),
                )
            self.assertEqual(unknown_resp.status_code, 200)
            unknown_claims = jwt.decode(
                unknown_resp.json()["session_token"],
                settings.SECRET_KEY,
                algorithms=["HS256"],
            )
            self.assertFalse(unknown_claims["member"])

        asyncio.run(run())

    def test_steam_only_player_accesses_dashboard_me(self):
        async def run():
            import importlib

            module = importlib.import_module("amc.api.dashboard_routes")
            dash_client = TestAsyncClient(module.dashboard_router)
            player = await self.fixtures.make_player(
                discord_user_id=None,
                discord_name=None,
                character_names=["Unverified Driver"],
            )
            token = create_session_token(
                player, "steam", steam_id=player.unique_id, member=True
            )
            resp = await cast(
                Any,
                dash_client.get("/me", headers={"Authorization": f"Bearer {token}"}),
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["player_id"], player.unique_id)
            self.assertFalse(resp.json()["verified"])

            # Never joined AMC -> player=None -> 403 not_linked
            unlinked_tok = create_session_token(
                None, "steam", steam_id=76561198066666666, member=False
            )
            unlinked_resp = await cast(
                Any,
                dash_client.get(
                    "/me", headers={"Authorization": f"Bearer {unlinked_tok}"}
                ),
            )
            self.assertEqual(unlinked_resp.status_code, 403)
            self.assertEqual(unlinked_resp.json(), {"error": "not_linked"})

        asyncio.run(run())

    def test_discord_link_endpoint_flows(self):
        async def run():
            from amc.models import DashboardAuditLog

            # Unauthenticated -> 401
            unauth = await cast(
                Any,
                self.api_client.post("/discord/link", json={"code": "abc"}),
            )
            self.assertEqual(unauth.status_code, 401)

            async with fake_discord() as discord:
                player = await self.fixtures.make_player(
                    discord_user_id=None,
                    discord_name=None,
                    character_names=["Linking Driver"],
                )
                steam_tok = create_session_token(
                    player, "steam", steam_id=player.unique_id, member=True
                )
                callback = dashboard_auth.dashboard_redirect_uri()

                # Happy path links Discord onto Steam player & returns refreshed JWT
                resp = await cast(
                    Any,
                    self.api_client.post(
                        "/discord/link",
                        json={"code": "good-link-code", "redirect_uri": callback},
                        headers={"Authorization": f"Bearer {steam_tok}"},
                    ),
                )
                self.assertEqual(resp.status_code, 200)
                data = resp.json()
                self.assertTrue(data["player"]["verified"])
                self.assertEqual(data["discord_user"]["id"], discord.discord_user_id)
                self.assertEqual(data["steam_id"], player.unique_id)

                await player.arefresh_from_db()
                self.assertEqual(player.discord_user_id, int(discord.discord_user_id))
                self.assertEqual(player.discord_name, "Dashboard Tester")

                audit_exists = await DashboardAuditLog.objects.filter(
                    actor_player=player, action="settings.link_discord"
                ).aexists()
                self.assertTrue(audit_exists)
                await DashboardAuditLog.objects.filter(actor_player=player).adelete()

                # Idempotent re-link of same Discord account succeeds
                relink = await cast(
                    Any,
                    self.api_client.post(
                        "/discord/link",
                        json={"code": "relink-code", "redirect_uri": callback},
                        headers={"Authorization": f"Bearer {steam_tok}"},
                    ),
                )
                self.assertEqual(relink.status_code, 200)
                await DashboardAuditLog.objects.filter(actor_player=player).adelete()

                # Another player trying to link the same Discord ID gets 409 discord_already_linked
                other_player = await self.fixtures.make_player(
                    discord_user_id=None,
                    discord_name=None,
                )
                other_tok = create_session_token(
                    other_player,
                    "steam",
                    steam_id=other_player.unique_id,
                    member=True,
                )
                conflict_discord = await cast(
                    Any,
                    self.api_client.post(
                        "/discord/link",
                        json={"code": "conflict-code", "redirect_uri": callback},
                        headers={"Authorization": f"Bearer {other_tok}"},
                    ),
                )
                self.assertEqual(conflict_discord.status_code, 409)
                self.assertEqual(
                    conflict_discord.json()["error"], "discord_already_linked"
                )

            # Linking a *different* Discord ID onto already-linked player -> 409 player_already_linked
            async with fake_discord() as second_discord:
                self.assertNotEqual(
                    int(second_discord.discord_user_id), player.discord_user_id
                )
                callback = dashboard_auth.dashboard_redirect_uri()
                conflict_player = await cast(
                    Any,
                    self.api_client.post(
                        "/discord/link",
                        json={"code": "second-discord", "redirect_uri": callback},
                        headers={"Authorization": f"Bearer {steam_tok}"},
                    ),
                )
                self.assertEqual(conflict_player.status_code, 409)
                self.assertEqual(
                    conflict_player.json()["error"], "player_already_linked"
                )

        asyncio.run(run())
