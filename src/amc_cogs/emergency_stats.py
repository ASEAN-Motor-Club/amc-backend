"""Daily Rescue & Fire Department report.

Replaces the old "Daily Crime Report": one embedding posted to #general every
morning (02:10 UTC ≈ 09:10 +07) covering the previous 24 hours of emergency
service activity:

- 🚑 Rescue — rescues requested (`RescueRequest`) and rescues responded to
  (`RescueRequest.responders`).
- 🔥 Fire — fires extinguished by the `/fire/list` poller (`FireIncident` with
  `closed_reason="extinguished"`), cells extinguished, and the credited
  responders (`FireIncidentResponder.rewarded`) — the same set the weekly
  fire bonus and the fire leaderboard count.

Pure recognition: it reads prod rows, writes nothing.
"""

import logging
from datetime import UTC, timedelta
from datetime import time as dt_time

import discord
from discord.ext import commands, tasks
from django.conf import settings
from django.db.models import Count, Sum
from django.utils import timezone

from amc.models import Character, FireIncident, FireIncidentResponder, RescueRequest

logger = logging.getLogger(__name__)

REPORT_WINDOW = timedelta(days=1)
TOP_N = 5


class EmergencyStatsCog(commands.Cog):
    def __init__(self, bot, general_channel_id=settings.DISCORD_GENERAL_CHANNEL_ID):
        self.bot = bot
        self.general_channel_id = general_channel_id

    async def cog_load(self):
        self.daily_emergency_stats_task.start()

    @tasks.loop(time=dt_time(hour=2, minute=10, tzinfo=UTC))
    async def daily_emergency_stats_task(self):
        embed = await self.build_daily_emergency_stats_embed()
        general_channel = self.bot.get_channel(self.general_channel_id)
        if general_channel is None:
            return
        await general_channel.send(embed=embed)

    async def _character_names(self, player_ids) -> dict[int, str]:
        names: dict[int, str] = {}
        async for player_id, name in (
            Character.objects.filter(player_id__in=player_ids)
            .order_by("player_id", "id")
            .values_list("player_id", "name")
        ):
            # A player can own several characters; take the oldest one so the
            # report is deterministic.
            names.setdefault(player_id, name)
        return names

    async def build_daily_emergency_stats_embed(self) -> discord.Embed:
        now = timezone.now()
        start = now - REPORT_WINDOW
        yesterday = now - timedelta(days=1)

        embed = discord.Embed(
            title="🚑🔥 Daily Rescue & Fire Report",
            description=f"Generated for {yesterday.strftime('%A, %-d %B %Y')}",
            color=discord.Color.dark_teal(),
            timestamp=now,
        )

        embed.add_field(
            name="🚑 Rescue",
            value=await self._rescue_section(start, now),
            inline=False,
        )
        embed.add_field(
            name="🔥 Fire Department",
            value=await self._fire_section(start, now),
            inline=False,
        )
        return embed

    async def _rescue_section(self, start, now) -> str:
        rescue_qs = RescueRequest.objects.filter(
            timestamp__gte=start, timestamp__lte=now
        )
        rescue_count = await rescue_qs.acount()

        through = RescueRequest.responders.through
        responder_rows = [
            row
            async for row in through.objects.filter(
                rescuerequest__timestamp__gte=start,
                rescuerequest__timestamp__lte=now,
            )
            .values("player_id")
            .annotate(responses=Count("id"))
            .order_by("-responses", "player_id")
        ]
        names = await self._character_names(
            [row["player_id"] for row in responder_rows]
        )
        total_responses = sum(row["responses"] for row in responder_rows)
        rescuer_count = len(responder_rows)

        if not rescue_count and not responder_rows:
            return "No rescues requested."

        top_lines = "\n".join(
            f"**{names.get(row['player_id']) or 'Unknown'}:** {row['responses']} "
            f"rescue{'s' if row['responses'] != 1 else ''}"
            for row in responder_rows[:TOP_N]
        )
        header = (
            f"**{rescue_count}** rescue{'s' if rescue_count != 1 else ''} requested — "
            f"**{total_responses}** responded by **{rescuer_count}** "
            f"rescuer{'s' if rescuer_count != 1 else ''}"
        )
        return f"{header}\n\n{top_lines}" if top_lines else header

    async def _fire_section(self, start, now) -> str:
        fires_qs = FireIncident.objects.filter(
            closed_at__gte=start,
            closed_at__lte=now,
            closed_reason="extinguished",
        )
        fire_cells = [row async for row in fires_qs.values_list("peak_cells", flat=True)]
        fire_count = len(fire_cells)
        total_cells = sum(fire_cells or [])

        responder_rows = [
            row
            async for row in FireIncidentResponder.objects.filter(
                incident__closed_at__gte=start,
                incident__closed_at__lte=now,
                incident__closed_reason="extinguished",
                rewarded=True,
            )
            .values("character_id", "character__name")
            .annotate(
                fires=Count("incident_id", distinct=True),
                cells=Sum("incident__peak_cells"),
            )
            .order_by("-fires", "-cells", "character__name")
        ]
        total_responses = sum(row["fires"] for row in responder_rows)
        firefighter_count = len(responder_rows)

        if not fire_count and not responder_rows:
            return "No fires extinguished."

        top_lines = "\n".join(
            f"**{row['character__name'] or 'Unknown'}:** {row['fires']} "
            f"fire{'s' if row['fires'] != 1 else ''} "
            f"({row['cells'] or 0:,} cells)"
            for row in responder_rows[:TOP_N]
        )
        header = (
            f"**{fire_count}** fire{'s' if fire_count != 1 else ''} extinguished — "
            f"**{total_cells:,}** cells\n"
            f"**{total_responses}** credited responses by **{firefighter_count}** "
            f"firefighter{'s' if firefighter_count != 1 else ''}"
        )
        return f"{header}\n\n{top_lines}" if top_lines else header


async def setup(bot):
    await bot.add_cog(EmergencyStatsCog(bot))
