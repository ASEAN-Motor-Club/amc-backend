import discord
from django.test import TestCase
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import timedelta
from django.utils import timezone
from amc_cogs.leaderboard import LeaderboardCog
from amc.models import (
    Player,
    Character,
    Delivery,
    FireIncident,
    FireIncidentResponder,
    FireWeeklyResponse,
    PlayerVehicleLog,
    PlayerStatusLog,
    PlayerRestockDepotLog,
    Vehicle,
)
from amc.enums import CargoKey
from psycopg.types.range import Range


class LeaderboardCogTestCase(TestCase):
    def setUp(self):
        # Mock bot instance
        self.bot = MagicMock()
        self.bot.user = MagicMock()
        self.bot.user.id = 12345
        self.bot.wait_until_ready = AsyncMock()

        # Patch tasks.loop.start to avoid "no running event loop" error
        with patch("discord.ext.tasks.Loop.start"):
            self.cog = LeaderboardCog(self.bot)

    async def test_get_leaderboard_data_basic(self):
        """Test that get_leaderboard_data returns data without crashing"""
        now = timezone.now()

        # Setup data
        player = await Player.objects.acreate(unique_id=1, discord_user_id=101)
        char = await Character.objects.acreate(player=player, name="Leader")

        # 1. Revenue
        await Delivery.objects.acreate(
            timestamp=now - timedelta(hours=2),
            character=char,
            cargo_key=CargoKey.AppleBox,
            quantity=10,
            payment=1000,
            subsidy=500,
        )

        # 2. Vehicles
        vehicle = await Vehicle.objects.acreate(id=1, name="Cool Car")
        await PlayerVehicleLog.objects.acreate(
            timestamp=now - timedelta(hours=3),
            character=char,
            vehicle=vehicle,
            action=PlayerVehicleLog.Action.BOUGHT,
        )

        # 3. Active Time
        await PlayerStatusLog.objects.acreate(
            character=char,
            timespan=Range(
                lower=now - timedelta(hours=5), upper=now - timedelta(hours=4)
            ),
        )

        # 4. Restocks
        await PlayerRestockDepotLog.objects.acreate(
            timestamp=now - timedelta(hours=1), character=char, depot_name="Main Depot"
        )

        data = await self.cog.get_leaderboard_data(1)

        self.assertEqual(len(data["revenue"]), 1)
        self.assertEqual(data["revenue"][0]["name"], "Leader")
        self.assertEqual(data["revenue"][0]["value"], 1500)

        self.assertEqual(len(data["vehicles"]), 1)
        self.assertEqual(data["vehicles"][0]["value"], 1)

        self.assertEqual(len(data["active"]), 1)
        self.assertAlmostEqual(float(data["active"][0]["value"]), 1.0)

        self.assertEqual(len(data["restocks"]), 1)
        self.assertEqual(data["restocks"][0]["value"], 1)

    async def test_get_leaderboard_data_null_names(self):
        """Test that get_leaderboard_data handles NULL character names"""
        now = timezone.now()

        # Setup data with missing character name
        player = await Player.objects.acreate(unique_id=2, discord_user_id=102)
        char = await Character.objects.acreate(player=player, name="")  # Empty name

        await Delivery.objects.acreate(
            timestamp=now - timedelta(minutes=5),
            character=char,
            cargo_key=CargoKey.AppleBox,
            quantity=1,
            payment=100,
            subsidy=50,
        )

        data = await self.cog.get_leaderboard_data(1)
        self.assertEqual(data["revenue"][0]["name"], "Unknown")
        self.assertEqual(data["revenue"][0]["value"], 150)

    async def test_get_leaderboard_data_fires(self):
        """Credited responders appear on the Fires Responded board."""
        now = timezone.now()
        player = await Player.objects.acreate(unique_id=3, discord_user_id=103)
        char = await Character.objects.acreate(player=player, name="Firefighter")
        incident = await FireIncident.objects.acreate(
            fire_id=4242,
            x=0.0,
            y=0.0,
            z=0.0,
            peak_cells=10,
            first_seen=now - timedelta(hours=2),
            last_seen=now - timedelta(hours=1),
            closed_at=now - timedelta(hours=1),
            closed_reason="extinguished",
        )
        await FireIncidentResponder.objects.acreate(
            incident=incident,
            character=char,
            first_seen=now - timedelta(hours=2),
            last_seen=now - timedelta(hours=1),
            rewarded=True,
            spray_reported=True,
        )

        data = await self.cog.get_leaderboard_data(1)
        self.assertEqual(len(data["fires"]), 1)
        self.assertEqual(data["fires"][0]["name"], "Firefighter")
        self.assertEqual(data["fires"][0]["value"], 1)

    async def test_daily_fire_leaderboard_embed(self):
        """Daily notice carries the all-time board and this week's top."""
        from amc.fire_department import current_week_start
        from amc.models import PoliceWeeklyResponse

        player = await Player.objects.acreate(unique_id=4, discord_user_id=104)
        ace = await Character.objects.acreate(
            player=player,
            name="Ace",
            fire_responses=5,
            fire_cells_extinguished=5_000,
            police_responses=4,
        )
        await FireWeeklyResponse.objects.acreate(
            character=ace,
            week_start=current_week_start(),
            responses=3,
            cells=300,
        )
        await PoliceWeeklyResponse.objects.acreate(
            character=ace,
            week_start=current_week_start(),
            responses=2,
        )

        embed = await self.cog.build_fire_leaderboard_embed()
        self.assertIn("Civil Defense Leaderboard", embed.title)
        fields = {field.name: field.value for field in embed.fields}
        self.assertIn("1. **Ace** — 5 fires", fields["🏆 All-Time"])
        self.assertNotIn("FD", fields["🏆 All-Time"])
        self.assertIn("1. **Ace** — 3 fires", fields["📅 This Week"])
        self.assertIn(
            "Top 3 each week win 80,000 / 60,000 / 40,000; "
            "other responders get 10,000.",
            fields["📅 This Week"],
        )
        self.assertIn("1. **Ace** — 4 responses", fields["🚓 Police — All-Time"])
        self.assertIn("1. **Ace** — 2 responses", fields["🚓 Police — This Week"])
        self.assertIn(
            "Top 3 each week win 80,000 / 60,000 / 40,000; "
            "other responders get 10,000.",
            fields["🚓 Police — This Week"],
        )

    async def test_create_leaderboard_embeds(self):
        """Test that create_leaderboard_embeds doesn't crash"""
        embed, gov_file = await self.cog.create_leaderboard_embeds()
        self.assertIsInstance(embed, discord.Embed)
        self.assertIsInstance(embed.title, str)
        self.assertIn("🏆 ASEAN Motor Club Leaderboards", embed.title)
        # Gov card: None when there is no contribution data, a File otherwise
        # (avatar fetch fails on the mock bot and falls back to placeholders).
        self.assertTrue(gov_file is None or isinstance(gov_file, discord.File))
