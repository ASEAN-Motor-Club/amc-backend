"""Daily sync of the "Active" Discord role.

Active means either:

* a linked player (Player.discord_user_id set) whose most recent character
  login — MAX(lower(PlayerStatusLog.timespan)) over all their characters, the
  Player-level lift of CharacterQuerySet.with_last_login — is within
  ACTIVE_WINDOW_DAYS, or
* a guild member who posted at least one message in the last
  ACTIVE_WINDOW_DAYS (read straight off the channel history each run, so no
  extra table is needed and the set self-heals like the login half).

Everyone else holding the role loses it. Stateless diff against the live
Discord role membership, so the job self-heals (no DB record of who has the
role).

Runs as an arq cron job (see amc_backend/worker.py). The Discord work must
execute on the bot's event loop — the client lives in a worker thread — so
the cron entry dispatches via run_coroutine_threadsafe (same cross-thread
pattern as amc/tasks.py's message queue).
"""

import asyncio
import logging
from datetime import timedelta

import discord
from django.conf import settings
from django.utils import timezone

from amc.models import Player

logger = logging.getLogger("amc.active_role")

ACTIVE_WINDOW_DAYS = 30

# Wall-clock budget for the channel-history sweep. The nightly cron must
# finish well inside its slot, so a slow/rate-limited night degrades to a
# partial chatter set (logins still count) instead of hanging the job.
CHATTER_CRAWL_BUDGET_SECONDS = 600


async def get_active_discord_ids(window_days: int = ACTIVE_WINDOW_DAYS) -> set[int]:
    """Discord user IDs of linked players with a login inside the window."""
    cutoff = timezone.now() - timedelta(days=window_days)
    rows = [
        row
        async for row in Player.objects.filter(
            discord_user_id__isnull=False,
            characters__status_logs__timespan__startswith__gte=cutoff,
        )
        .values_list("discord_user_id", flat=True)
        .distinct()
    ]
    return set(rows)


async def get_recent_chatter_ids(
    guild,
    window_days: int = ACTIVE_WINDOW_DAYS,
    budget_seconds: int = CHATTER_CRAWL_BUDGET_SECONDS,
) -> set[int]:
    """Discord user IDs of guild members who posted inside the window.

    Reads each readable channel's history back to the cutoff, so it needs no
    gateway listener and no extra table. Bots are ignored; archived threads
    are not swept (they are outside the live conversation surface and the
    bulk of a month's posting sits in visible channels and active threads).
    """
    cutoff = timezone.now() - timedelta(days=window_days)
    me = guild.me
    if me is None:
        logger.warning("Active role sync: guild member cache has no self entry")
        return set()

    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget_seconds
    ids: set[int] = set()
    skipped = 0

    channels = list(guild.text_channels) + list(getattr(guild, "threads", []) or [])
    for channel in channels:
        if loop.time() > deadline:
            logger.warning(
                "Active role sync: chatter sweep hit its %ss budget after %s "
                "channels — chatter set is partial for this run",
                budget_seconds,
                len(channels) - skipped,
            )
            break
        try:
            if not channel.permissions_for(me).read_message_history:
                skipped += 1
                continue
            async for message in channel.history(limit=None, after=cutoff):
                if not message.author.bot:
                    ids.add(message.author.id)
        except discord.Forbidden:
            skipped += 1
        except discord.HTTPException:
            logger.exception(
                "Active role sync: history read failed for channel %s", channel.id
            )

    logger.info(
        "Active role sync: %s chatters in the last %s days (%s channels skipped)",
        len(ids),
        window_days,
        skipped,
    )
    return ids


def compute_role_changes(
    active_ids: set[int], member_ids_with_role: set[int]
) -> tuple[list[int], list[int]]:
    """Deterministic (to_add, to_remove) lists, sorted for stable logs/tests."""
    return sorted(active_ids - member_ids_with_role), sorted(
        member_ids_with_role - active_ids
    )


_SYNCED_REASON_ADD = "Active role: logged in or posted within 30 days"
_SYNCED_REASON_REMOVE = "Active role: no login or Discord message in 30+ days"


async def sync_active_role(bot) -> dict:
    """Sync the Active role against the DB-derived active set.

    Must run on the bot's event loop (discord.py objects are not
    thread-safe). Returns a summary dict with skipped/added/removed/missing
    plus the size of each activity source (logins/chatters).
    """
    empty = {
        "skipped": True,
        "added": 0,
        "removed": 0,
        "missing": 0,
        "logins": 0,
        "chatters": 0,
    }
    role_id = int(getattr(settings, "DISCORD_ACTIVE_ROLE_ID", 0) or 0)
    if not role_id:
        logger.info("Active role sync: DISCORD_ACTIVE_ROLE_ID not set — skipped")
        return empty

    # discord.py's guild store is int-keyed (state.py:302) — a str from
    # os.environ would look up None forever. Cast defensively here rather
    # than in settings.py: casting the setting globally would activate the
    # other latent get_guild(settings.DISCORD_GUILD_ID) call sites
    # (tasks.py faction role sync) as a side effect.
    guild = bot.get_guild(int(settings.DISCORD_GUILD_ID or 0))
    if guild is None:
        logger.warning(
            "Active role sync: guild %s not found", settings.DISCORD_GUILD_ID
        )
        return empty
    role = guild.get_role(role_id)
    if role is None:
        logger.warning(
            "Active role sync: role %s not found in guild %s",
            role_id,
            settings.DISCORD_GUILD_ID,
        )
        return empty

    login_ids = await get_active_discord_ids()
    chatter_ids = await get_recent_chatter_ids(guild)
    active_ids = login_ids | chatter_ids
    to_add, to_remove = compute_role_changes(active_ids, {m.id for m in role.members})

    added = removed = missing = 0
    for uid in to_add:
        member = guild.get_member(uid)
        if member is None:
            # Not in the member cache (joined recently, or left the guild).
            # One API fetch as fallback before giving up for this run.
            try:
                member = await guild.fetch_member(uid)
            except discord.NotFound:
                missing += 1
                continue
            except discord.HTTPException:
                logger.exception("Active role sync: fetch_member(%s) failed", uid)
                continue
        try:
            await member.add_roles(role, reason=_SYNCED_REASON_ADD)
            added += 1
        except discord.Forbidden:
            logger.error(
                "Active role sync: forbidden adding role to %s — check the "
                "bot's role sits above the Active role",
                uid,
            )
        except discord.HTTPException:
            logger.exception("Active role sync: failed to add role to %s", uid)

    for uid in to_remove:
        member = guild.get_member(uid)
        if member is None:
            # role.members comes from the same cache; should not happen
            continue
        try:
            await member.remove_roles(role, reason=_SYNCED_REASON_REMOVE)
            removed += 1
        except discord.Forbidden:
            # Includes the guild owner: Discord forbids role edits on the
            # owner regardless of the bot's permissions.
            logger.error(
                "Active role sync: forbidden removing role from %s — check "
                "role hierarchy (guild owners can never be modified)",
                uid,
            )
        except discord.HTTPException:
            logger.exception("Active role sync: failed to remove role from %s", uid)

    summary = {
        "skipped": False,
        "added": added,
        "removed": removed,
        "missing": missing,
        "logins": len(login_ids),
        "chatters": len(chatter_ids),
    }
    logger.info("Active role sync: %s", summary)
    return summary


async def active_role_cron(ctx):
    """arq cron entry. The bot runs in a thread with its own loop — marshal
    the coroutine over (same cross-thread pattern as amc/tasks.py)."""
    client = ctx.get("discord_client")
    if client is None or not client.is_ready():
        logger.warning("Active role sync skipped: Discord client not ready")
        return
    fut = asyncio.run_coroutine_threadsafe(sync_active_role(client), client.loop)
    summary = await asyncio.wrap_future(fut)
    logger.info("Active role cron done: %s", summary)
