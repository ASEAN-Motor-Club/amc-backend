"""Tests for the daily Rescue & Fire report cog.

Test-shape note (same as ``amc.test_fire_department``): fixtures are created
INSIDE the coroutine with the async ORM, so they commit on their own
connection; they are deleted explicitly in ``tearDown``. Test methods are sync
and wrap their body in ``asyncio.run`` — an async ``TestCase`` method is not
awaited under this suite's pytest config and silently passes.
"""

import asyncio
from datetime import timedelta
from types import SimpleNamespace

from django.test import TestCase
from django.utils import timezone

from amc.models import (
    Character,
    FireIncident,
    FireIncidentResponder,
    Player,
    RescueRequest,
)
from amc_cogs.emergency_stats import EmergencyStatsCog

PLAYER_IDS = (8810, 8811, 8812)
GUIDS = ("emergency-stats-0", "emergency-stats-1", "emergency-stats-2")


async def _make_character(idx: int, name: str):
    player = await Player.objects.acreate(unique_id=PLAYER_IDS[idx])
    character = await Character.objects.acreate(
        player=player, name=name, guid=GUIDS[idx]
    )
    return player, character


async def _make_incident(
    fire_id: int,
    peak_cells: int,
    *,
    closed_reason: str = "extinguished",
    age_hours: float = 0.0,
):
    now = timezone.now()
    return await FireIncident.objects.acreate(
        fire_id=fire_id,
        x=0.0,
        y=0.0,
        z=0.0,
        peak_cells=peak_cells,
        first_seen=now - timedelta(hours=1),
        last_seen=now,
        closed_at=now - timedelta(hours=age_hours),
        closed_reason=closed_reason,
    )


class EmergencyStatsReportTest(TestCase):
    async def _cleanup(self):
        await FireIncident.objects.all().adelete()
        await RescueRequest.objects.all().adelete()
        await Character.objects.filter(guid__in=GUIDS).adelete()
        await Player.objects.filter(unique_id__in=PLAYER_IDS).adelete()

    def tearDown(self):
        asyncio.run(self._cleanup())

    def test_rescue_section_counts_window_and_top_responders(self):
        cog = EmergencyStatsCog(bot=None)

        async def body():
            p1, c1 = await _make_character(0, "RescuerOne")
            p2, c2 = await _make_character(1, "RescuerTwo")

            r1 = await RescueRequest.objects.acreate(character=c1)
            await r1.responders.aadd(p1, p2)
            r2 = await RescueRequest.objects.acreate(character=c2)
            await r2.responders.aadd(p1)

            # Older than the 24h window — excluded.
            old = await RescueRequest.objects.acreate(character=c1)
            await RescueRequest.objects.filter(pk=old.pk).aupdate(
                timestamp=timezone.now() - timedelta(days=2)
            )
            await old.responders.aadd(p1)

            return await cog.build_daily_emergency_stats_embed()

        embed = asyncio.run(body())
        field = next(f for f in embed.fields if f.name.startswith("🚑"))
        self.assertIn("**2** rescues requested", field.value)
        self.assertIn("**3** responded by **2** rescuers", field.value)
        self.assertIn("**RescuerOne:** 2 rescues", field.value)
        self.assertIn("**RescuerTwo:** 1 rescue", field.value)

    def test_fire_section_counts_only_extinguished_rewarded_in_window(self):
        cog = EmergencyStatsCog(bot=None)

        async def body():
            _, fighter = await _make_character(0, "FireFighter")
            _, bystander = await _make_character(1, "Bystander")
            now = timezone.now()

            # Extinguished inside the window, one credited + one not.
            live = await _make_incident(9101, 800)
            await FireIncidentResponder.objects.acreate(
                incident=live,
                character=fighter,
                first_seen=now - timedelta(minutes=10),
                last_seen=now,
                rewarded=True,
                spray_reported=True,
            )
            await FireIncidentResponder.objects.acreate(
                incident=live,
                character=bystander,
                first_seen=now - timedelta(minutes=10),
                last_seen=now,
                rewarded=False,
                observed=True,
            )
            # Expired without attendance — excluded.
            expired = await _make_incident(9102, 999, closed_reason="expired")
            await FireIncidentResponder.objects.acreate(
                incident=expired,
                character=fighter,
                first_seen=now - timedelta(minutes=10),
                last_seen=now,
                rewarded=True,
                spray_reported=True,
            )
            # Extinguished two days ago — outside the window.
            old = await _make_incident(9103, 555, age_hours=48)
            await FireIncidentResponder.objects.acreate(
                incident=old,
                character=fighter,
                first_seen=now - timedelta(minutes=10),
                last_seen=now,
                rewarded=True,
                spray_reported=True,
            )
            return await cog.build_daily_emergency_stats_embed()

        embed = asyncio.run(body())
        field = next(f for f in embed.fields if f.name.startswith("🔥"))
        self.assertIn("**1** fire extinguished", field.value)
        self.assertIn("**800** cells", field.value)
        self.assertIn("**1** credited responses by **1** firefighter", field.value)
        self.assertIn("**FireFighter:** 1 fire (800 cells)", field.value)
        self.assertNotIn("Bystander", field.value)

    def test_empty_report_shows_placeholders(self):
        cog = EmergencyStatsCog(bot=None)

        embed = asyncio.run(cog.build_daily_emergency_stats_embed())

        rescue_field = next(f for f in embed.fields if f.name.startswith("🚑"))
        fire_field = next(f for f in embed.fields if f.name.startswith("🔥"))
        self.assertEqual(rescue_field.value, "No rescues requested.")
        self.assertEqual(fire_field.value, "No fires extinguished.")

    def test_task_posts_embed_to_general_channel(self):
        class FakeChannel:
            def __init__(self):
                self.sent = []

            async def send(self, **kwargs):
                self.sent.append(kwargs)

        channel = FakeChannel()
        bot = SimpleNamespace(get_channel=lambda _cid: channel)
        cog = EmergencyStatsCog(bot=bot, general_channel_id=1234)

        asyncio.run(cog.daily_emergency_stats_task.coro(cog))

        self.assertEqual(len(channel.sent), 1)
        embed = channel.sent[0]["embed"]
        self.assertIn("Rescue & Fire", embed.title)

    def test_task_skips_when_general_channel_missing(self):
        bot = SimpleNamespace(get_channel=lambda _cid: None)
        cog = EmergencyStatsCog(bot=bot, general_channel_id=1234)

        # Must not raise when the channel is gone.
        asyncio.run(cog.daily_emergency_stats_task.coro(cog))
