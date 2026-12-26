"""Tests for the Firefighting Discord role grant (amc.firefighter_role)."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from amc.firefighter_role import get_firefighter_discord_ids, sync_firefighter_role
from amc.models import Character, Player

# ---------------------------------------------------------------------------
# NOTE: async-ORM writes (acreate) run on a threadpool connection OUTSIDE
# pytest-django's per-test transaction, so rows leak between tests in this
# suite. Every DB test deletes its own players in a try/finally — Player
# deletion cascades to characters (same convention as test_active_role).
# ---------------------------------------------------------------------------


async def _cleanup_players(*unique_ids: int) -> None:
    await Player.objects.filter(unique_id__in=list(unique_ids)).adelete()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_get_firefighter_discord_ids():
    try:
        p1 = await Player.objects.acreate(unique_id=101, discord_user_id=1101)
        await Character.objects.acreate(player=p1, name="c101", fire_responses=2)

        # multi-character player: one responding character is enough
        p2 = await Player.objects.acreate(unique_id=102, discord_user_id=1102)
        await Character.objects.acreate(player=p2, name="c102", fire_responses=0)
        await Character.objects.acreate(player=p2, name="c102-alt", fire_responses=1)

        # zero responses → not a firefighter
        p3 = await Player.objects.acreate(unique_id=103, discord_user_id=1103)
        await Character.objects.acreate(player=p3, name="c103", fire_responses=0)

        # responder without a linked Discord account → no role target
        p4 = await Player.objects.acreate(unique_id=104)
        await Character.objects.acreate(player=p4, name="c104", fire_responses=3)

        result = await get_firefighter_discord_ids()
        assert {1101, 1102} <= result
        assert 1103 not in result
    finally:
        await _cleanup_players(101, 102, 103, 104)


def _member(uid: int) -> MagicMock:
    m = MagicMock()
    m.id = uid
    m.add_roles = AsyncMock()
    m.remove_roles = AsyncMock()
    return m


def _bot(role_members, guild_members):
    role = MagicMock()
    role.members = role_members
    guild = MagicMock()
    guild.get_role.return_value = role
    guild.get_member = lambda uid: next((m for m in guild_members if m.id == uid), None)
    import discord

    guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(), "x"))
    bot = MagicMock()
    bot.get_guild.return_value = guild
    return bot, guild, role


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_sync_adds_credited_responders_only(settings):
    settings.DISCORD_FIREFIGHTER_ROLE_ID = 777
    settings.DISCORD_GUILD_ID = 42

    try:
        firefighter = await Player.objects.acreate(unique_id=201, discord_user_id=201)
        await Character.objects.acreate(
            player=firefighter, name="c201", fire_responses=1
        )
        await Player.objects.acreate(unique_id=202, discord_user_id=202)

        picked_member = _member(202)  # holds the role (onboarding pick), no response
        firefighter_member = _member(201)  # credited, no role yet
        bot, _guild, _role = _bot(
            role_members=[picked_member],
            guild_members=[firefighter_member, picked_member],
        )

        summary = await sync_firefighter_role(bot)

        firefighter_member.add_roles.assert_awaited_once()
        # Add-only: a member who picked the role at onboarding keeps it.
        picked_member.remove_roles.assert_not_awaited()
        assert summary["skipped"] is False
        assert summary["added"] >= 1
    finally:
        await _cleanup_players(201, 202)


@pytest.mark.asyncio
async def test_sync_skips_when_role_id_unset(settings):
    settings.DISCORD_FIREFIGHTER_ROLE_ID = 0
    bot, _guild, _role = _bot(role_members=[], guild_members=[])
    summary = await sync_firefighter_role(bot)
    assert summary == {
        "skipped": True,
        "added": 0,
        "missing": 0,
        "firefighters": 0,
    }
    bot.get_guild.assert_not_called()


@pytest.mark.asyncio
async def test_sync_skips_when_role_not_found(settings):
    settings.DISCORD_FIREFIGHTER_ROLE_ID = 777
    settings.DISCORD_GUILD_ID = 42
    bot, guild, _role = _bot(role_members=[], guild_members=[])
    guild.get_role.return_value = None
    summary = await sync_firefighter_role(bot)
    assert summary["skipped"] is True


@pytest.mark.asyncio
async def test_sync_casts_guild_id_to_int(settings):
    settings.DISCORD_FIREFIGHTER_ROLE_ID = 777
    settings.DISCORD_GUILD_ID = "1535855262739603526"  # str, as env vars arrive
    bot, guild, _role = _bot(role_members=[], guild_members=[])
    guild.get_role.return_value = None  # early-return: no DB touch needed

    summary = await sync_firefighter_role(bot)

    bot.get_guild.assert_called_once_with(1535855262739603526)
    assert summary["skipped"] is True


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_sync_counts_missing_member_without_raising(settings):
    import discord

    settings.DISCORD_FIREFIGHTER_ROLE_ID = 777
    settings.DISCORD_GUILD_ID = 42

    try:
        player = await Player.objects.acreate(unique_id=301, discord_user_id=301)
        await Character.objects.acreate(player=player, name="c301", fire_responses=1)

        bot, guild, _role = _bot(role_members=[], guild_members=[])
        guild.get_member = lambda uid: None
        guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(), "x"))

        summary = await sync_firefighter_role(bot)
        assert summary["skipped"] is False
        assert summary["missing"] >= 1
    finally:
        await _cleanup_players(301)
