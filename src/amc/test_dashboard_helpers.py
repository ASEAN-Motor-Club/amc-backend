"""Shared harness for the dashboard auth and API tests.

FakeDiscordApp is a real aiohttp.web server on loopback. aioresponses must not
be used inside a route test: it patches every ClientSession, including the test
client's own. Discord ids here are synthetic; nothing here reads real secrets.
"""

import random
import uuid
from contextlib import asynccontextmanager
from typing import Self
from unittest.mock import patch

from aiohttp import web
from asgiref.sync import sync_to_async
from django.conf import settings

from amc.factories import PlayerFactory
from amc.models import Character, Player
from amc_backend import dashboard_auth
from amc_backend.dashboard_auth import create_session_token

TEST_CLIENT_ID = "test-dashboard-client"
TEST_CLIENT_SECRET = "test-dashboard-secret"
TEST_GUILD_ID = "434343434343434343"
OTHER_GUILD_ID = "454545454545454545"
PUBLIC_URL = "https://dashboard.example.test"


def _unique_discord_id() -> str:
    return str(random.randint(1_000_000_000_000_000_000, 8_000_000_000_000_000_000))


class FakeDiscordApp:
    """Minimal Discord API: token exchange, /users/@me and /users/@me/guilds."""

    def __init__(
        self,
        *,
        discord_user_id: str | None = None,
        guild_ids: list[str] | None = None,
        token_status: int = 200,
        with_access_token: bool = True,
    ) -> None:
        self.discord_user_id = discord_user_id or _unique_discord_id()
        self.guild_ids = list(guild_ids) if guild_ids is not None else [TEST_GUILD_ID]
        self.token_status = token_status
        self.with_access_token = with_access_token
        self.token_requests: list[dict[str, str]] = []
        self.base_url: str | None = None
        self._runner: web.AppRunner | None = None

    async def __aenter__(self) -> Self:
        app = web.Application()
        app.router.add_post("/oauth2/token", self._token)
        app.router.add_get("/users/@me", self._me)
        app.router.add_get("/users/@me/guilds", self._guilds)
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

    async def _token(self, request: web.Request) -> web.Response:
        form = await request.post()
        self.token_requests.append({key: str(value) for key, value in form.items()})
        if self.token_status != 200:
            return web.json_response({"error": "invalid_grant"}, status=self.token_status)
        payload: dict[str, str | int] = {
            "token_type": "Bearer",
            "expires_in": 604800,
        }
        if self.with_access_token:
            payload["access_token"] = f"test-access-{uuid.uuid4().hex}"
        return web.json_response(payload)

    async def _me(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "id": self.discord_user_id,
                "username": "dashboard_tester",
                "global_name": "Dashboard Tester",
                "avatar": None,
            }
        )

    async def _guilds(self, request: web.Request) -> web.Response:
        return web.json_response(
            [{"id": guild_id, "name": "Club"} for guild_id in self.guild_ids]
        )


def patch_discord(monkeypatch, fake: FakeDiscordApp) -> None:
    """Point the auth module at a fake Discord server (pytest-style tests)."""
    monkeypatch.setattr(dashboard_auth, "DISCORD_API", fake.base_url)


@asynccontextmanager
async def fake_discord(**kwargs):
    """TestCase-friendly fake Discord plus all settings the exchange reads."""
    async with FakeDiscordApp(**kwargs) as fake:
        with (
            patch.object(dashboard_auth, "DISCORD_API", fake.base_url),
            patch.object(settings, "DASHBOARD_DISCORD_CLIENT_ID", TEST_CLIENT_ID),
            patch.object(settings, "DASHBOARD_DISCORD_CLIENT_SECRET", TEST_CLIENT_SECRET),
            patch.object(settings, "DASHBOARD_GUILD_ID", TEST_GUILD_ID),
            patch.object(settings, "DASHBOARD_PUBLIC_URL", PUBLIC_URL),
        ):
            yield fake


def signed_token(
    player: Player | None = None,
    *,
    provider: str = "discord",
    discord_user: dict | None = None,
    member: bool = False,
) -> str:
    """Sign a token with the deployed helper, never a hand-built JWT."""
    return create_session_token(
        player, provider, discord_user=discord_user, member=member
    )


class DashboardFixtures:
    """Tracked fixture PKs; async ORM writes commit outside TestCase rollback."""

    def __init__(self) -> None:
        self.tracked_players: list[int] = []
        self.tracked_characters: list[int] = []

    async def make_player(
        self,
        *,
        discord_user_id: int | None = None,
        discord_name: str | None = "Dashboard Tester",
        character_names: tuple[str, ...] | list[str] = (),
    ) -> Player:
        player = await sync_to_async(PlayerFactory)(
            unique_id=random.randint(9_400_000_000, 9_999_999_999),
            discord_user_id=discord_user_id,
            discord_name=discord_name,
            characters=None,
        )
        self.tracked_players.append(player.pk)
        for name in character_names:
            character = await Character.objects.acreate(
                player=player,
                guid=uuid.uuid4().hex[:12].upper(),
                name=name,
            )
            self.tracked_characters.append(character.pk)
        return player

    async def make_member(self, **kwargs) -> Player:
        kwargs.setdefault("discord_user_id", int(_unique_discord_id()))
        kwargs.setdefault("character_names", ["Alpha", "Beta"])
        return await self.make_player(**kwargs)

    async def make_other_player(self, **kwargs) -> Player:
        kwargs.setdefault("discord_user_id", int(_unique_discord_id()))
        kwargs.setdefault("discord_name", "Other Tester")
        kwargs.setdefault("character_names", ["Canary"])
        return await self.make_player(**kwargs)

    async def cleanup(self) -> None:
        if self.tracked_characters:
            await Character.objects.filter(pk__in=self.tracked_characters).adelete()
        if self.tracked_players:
            await Player.objects.filter(pk__in=self.tracked_players).adelete()
        self.tracked_characters.clear()
        self.tracked_players.clear()


@asynccontextmanager
async def isolated_finance_state():
    """Snapshot and restore global finance/config rows around async DB tests."""
    from amc.models import JobPostingConfig
    from amc_finance.models import Account, BankPolicy, JournalEntry, LedgerEntry

    orig_accounts = {row.pk: row.balance async for row in Account.objects.all()}
    orig_journals = {
        pk async for pk in JournalEntry.objects.values_list("pk", flat=True)
    }
    orig_ledger = {pk async for pk in LedgerEntry.objects.values_list("pk", flat=True)}
    orig_job_cfg = await JobPostingConfig.objects.filter(pk=1).afirst()
    orig_policy = await BankPolicy.objects.filter(pk=1).afirst()
    orig_policy_vals = (
        {
            "daily_interest_rate": orig_policy.daily_interest_rate,
            "gov_salary_multiplier": orig_policy.gov_salary_multiplier,
            "wealth_tax_multiplier": orig_policy.wealth_tax_multiplier,
        }
        if orig_policy is not None
        else None
    )
    try:
        yield
    finally:
        await LedgerEntry.objects.exclude(pk__in=orig_ledger).adelete()
        await JournalEntry.objects.exclude(pk__in=orig_journals).adelete()
        await Account.objects.exclude(pk__in=orig_accounts.keys()).adelete()
        for pk, bal in orig_accounts.items():
            await Account.objects.filter(pk=pk).aupdate(balance=bal)
        if orig_job_cfg is None:
            await JobPostingConfig.objects.filter(pk=1).adelete()
        if orig_policy_vals is None:
            await BankPolicy.objects.filter(pk=1).adelete()
        else:
            await BankPolicy.objects.filter(pk=1).aupdate(**orig_policy_vals)
