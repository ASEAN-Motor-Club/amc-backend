"""Grant the "Firefighting" Discord role to credited fire responders.

The role doubles as a Discord onboarding specialisation option (members can
pick it themselves), so this sync only ever ADDS: every linked player whose
character has at least one credited fire response (``fire_responses > 0``)
holds it. Nobody is stripped of the role — a member who picked "Firefighting"
at onboarding keeps it even before their first credited response.

Stateless diff against the live Discord role membership (same shape as
``amc.active_role``), so the job self-heals with no DB record of who holds
the role.

Runs as an arq cron job (see amc_backend/worker.py). The Discord work must
execute on the bot's event loop — the client lives in a worker thread — so
the cron entry dispatches via run_coroutine_threadsafe.
"""

import asyncio
import logging

import discord
from django.conf import settings

from amc.models import Character

logger = logging.getLogger("amc.firefighter_role")

_SYNCED_REASON_ADD = "Firefighting role: credited fire response"


async def get_firefighter_discord_ids() -> set[int]:
    """Discord user IDs of linked players with a credited fire response."""
    rows = [
        row
        async for row in Character.objects.filter(
            fire_responses__gt=0, player__discord_user_id__isnull=False
        )
        .values_list("player__discord_user_id", flat=True)
        .distinct()
    ]
    return {int(row) for row in rows}


async def sync_firefighter_role(bot) -> dict:
    """Give the Firefighting role to credited responders who lack it.

    Must run on the bot's event loop (discord.py objects are not
    thread-safe). Returns a summary dict with skipped/added/missing plus the
    size of the eligible set. Add-only by design: the role is also a
    self-picked onboarding specialisation, so removing it would undo a
    member's own choice.
    """
    empty = {
        "skipped": True,
        "added": 0,
        "missing": 0,
        "firefighters": 0,
    }
    role_id = int(getattr(settings, "DISCORD_FIREFIGHTER_ROLE_ID", 0) or 0)
    if not role_id:
        logger.info(
            "Firefighting role sync: DISCORD_FIREFIGHTER_ROLE_ID not set — skipped"
        )
        return empty

    # Cast the guild id: discord.py's guild store is int-keyed, and the raw
    # os.environ value is a str (same trap documented in amc.active_role).
    guild = bot.get_guild(int(settings.DISCORD_GUILD_ID or 0))
    if guild is None:
        logger.warning(
            "Firefighting role sync: guild %s not found", settings.DISCORD_GUILD_ID
        )
        return empty
    role = guild.get_role(role_id)
    if role is None:
        logger.warning(
            "Firefighting role sync: role %s not found in guild %s",
            role_id,
            settings.DISCORD_GUILD_ID,
        )
        return empty

    firefighter_ids = await get_firefighter_discord_ids()
    to_add = sorted(firefighter_ids - {member.id for member in role.members})

    added = missing = 0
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
                logger.exception("Firefighting role sync: fetch_member(%s) failed", uid)
                continue
        try:
            await member.add_roles(role, reason=_SYNCED_REASON_ADD)
            added += 1
        except discord.Forbidden:
            logger.error(
                "Firefighting role sync: forbidden adding role to %s — check the "
                "bot's role sits above the Firefighting role",
                uid,
            )
        except discord.HTTPException:
            logger.exception("Firefighting role sync: failed to add role to %s", uid)

    summary = {
        "skipped": False,
        "added": added,
        "missing": missing,
        "firefighters": len(firefighter_ids),
    }
    logger.info("Firefighting role sync: %s", summary)
    return summary


async def firefighter_role_cron(ctx):
    """arq cron entry. The bot runs in a thread with its own loop — marshal
    the coroutine over (same cross-thread pattern as amc.active_role)."""
    client = ctx.get("discord_client")
    if client is None or not client.is_ready():
        logger.warning("Firefighting role sync skipped: Discord client not ready")
        return
    fut = asyncio.run_coroutine_threadsafe(sync_firefighter_role(client), client.loop)
    summary = await asyncio.wrap_future(fut)
    logger.info("Firefighting role cron done: %s", summary)
