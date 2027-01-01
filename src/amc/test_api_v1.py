"""Tests for V1 Public API endpoints."""

from datetime import datetime, timedelta
from decimal import Decimal
from typing import cast, Any

from asgiref.sync import sync_to_async
from django.contrib.gis.geos import Point
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from ninja.testing import TestAsyncClient

from amc.api.v1.routes import (
    economy_router,
    storage_router,
    characters_router,
    vehicles_router,
    supply_chain_router,
    server_router,
    police_router,
    rescue_router,
    fire_router,
    teleport_router,
)
from amc.factories import (
    CharacterFactory,
    PlayerFactory,
    CargoFactory,
    DeliveryFactory,
    DeliveryPointFactory,
    SupplyChainEventFactory,
    SupplyChainObjectiveFactory,
    SupplyChainContributionFactory,
)
from amc.models import (
    CharacterVehicle,
    DeliveryPointStorage,
    ServerStatus,
    PolicePatrolLog,
    PolicePenaltyLog,
    PoliceShiftLog,
    FireIncident,
    FirePlaceSample,
    FireWeeklyResponse,
    RescueRequest,
    TeleportPoint,
)
from amc.fire_department import current_week_start
from amc_finance.models import Account


# ═══════════════════════════════════════════════════════════════
# Phase 4: Economy
# ═══════════════════════════════════════════════════════════════


class EconomyOverviewAPITest(TestCase):
    def setUp(self):
        self.api_client = TestAsyncClient(economy_router)

    async def test_overview_empty(self):
        """Economy overview returns zeroes when no data exists."""
        response = await cast(Any, self.api_client.get("/overview/"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["treasury_balance"], 0.0)
        self.assertEqual(data["total_donations_all_time"], 0.0)
        self.assertEqual(data["total_subsidy_spend_all_time"], 0.0)
        self.assertEqual(data["active_loan_count"], 0)
        self.assertEqual(data["npl_count"], 0)

    async def test_overview_with_treasury(self):
        """Economy overview reflects treasury balance."""
        await Account.objects.acreate(
            account_type=Account.AccountType.ASSET,
            book=Account.Book.GOVERNMENT,
            character=None,
            name="Treasury Fund",
            balance=Decimal("5000000"),
        )
        response = await cast(Any, self.api_client.get("/overview/"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["treasury_balance"], 5000000.0)

    async def test_overview_privacy(self):
        """Economy overview does not expose per-character data."""
        response = await cast(Any, self.api_client.get("/overview/"))
        data = response.json()
        # Should only have aggregate fields
        self.assertNotIn("accounts", data)
        self.assertNotIn("characters", data)
        self.assertNotIn("player", data)


class NPLLoansAPITest(TestCase):
    def setUp(self):
        self.api_client = TestAsyncClient(economy_router)

    async def test_npl_empty(self):
        """NPL list is empty when no loans exist."""
        response = await cast(Any, self.api_client.get("/npl/"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    async def test_npl_with_overdue_loan(self):
        """NPL list includes characters with overdue loans."""
        character = await sync_to_async(CharacterFactory)()
        await Account.objects.acreate(
            account_type=Account.AccountType.ASSET,
            book=Account.Book.BANK,
            character=character,
            name=f"Loan #{character.id}",
            balance=Decimal("1000000"),  # Above NPL_MIN_BALANCE (500k)
        )
        response = await cast(Any, self.api_client.get("/npl/"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertGreaterEqual(len(data), 1)
        npl = data[0]
        self.assertEqual(npl["character_name"], character.name)
        self.assertGreater(npl["loan_balance"], 0)
        # Privacy check: no discord ID, no money
        self.assertNotIn("discord_user_id", npl)
        self.assertNotIn("money", npl)


class DonationsLeaderboardAPITest(TestCase):
    def setUp(self):
        self.api_client = TestAsyncClient(economy_router)

    async def test_empty_leaderboard(self):
        response = await cast(Any, self.api_client.get("/donations/leaderboard/"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    async def test_leaderboard_with_donors(self):
        await sync_to_async(CharacterFactory)(total_donations=100000)
        await sync_to_async(CharacterFactory)(total_donations=50000)
        response = await cast(Any, self.api_client.get("/donations/leaderboard/"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertGreaterEqual(len(data), 2)


# ═══════════════════════════════════════════════════════════════
# Phase 4: Storage
# ═══════════════════════════════════════════════════════════════


class DeliveryPointStorageAPITest(TestCase):
    def setUp(self):
        self.api_client = TestAsyncClient(storage_router)

    async def test_single_point_storage(self):
        dp = await sync_to_async(DeliveryPointFactory)()
        cargo = await sync_to_async(CargoFactory)(key="C::Stone", label="Stone")
        await DeliveryPointStorage.objects.acreate(
            delivery_point=dp,
            kind=DeliveryPointStorage.Kind.INPUT,
            cargo_key="C::Stone",
            cargo=cargo,
            amount=50,
            capacity=100,
        )
        response = await cast(Any, self.api_client.get(f"/{dp.guid}/storage/"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["cargo_key"], "C::Stone")
        self.assertEqual(data[0]["amount"], 50)
        self.assertEqual(data[0]["capacity"], 100)

    async def test_bulk_storage(self):
        dp = await sync_to_async(DeliveryPointFactory)()
        cargo = await sync_to_async(CargoFactory)(key="C::Wood", label="Wood")
        await DeliveryPointStorage.objects.acreate(
            delivery_point=dp,
            kind=DeliveryPointStorage.Kind.OUTPUT,
            cargo_key="C::Wood",
            cargo=cargo,
            amount=30,
        )
        response = await cast(Any, self.api_client.get("/storage/"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertGreaterEqual(len(data), 1)


# ═══════════════════════════════════════════════════════════════
# Phase 4: Characters
# ═══════════════════════════════════════════════════════════════


class CharacterProfileAPITest(TestCase):
    def setUp(self):
        self.api_client = TestAsyncClient(characters_router)

    async def test_profile(self):
        character = await sync_to_async(CharacterFactory)()
        response = await cast(Any, self.api_client.get(f"/{character.id}/profile/"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["id"], character.id)
        self.assertEqual(data["name"], character.name)
        self.assertIn("credit_score_tier", data)
        self.assertIn("is_government_employee", data)
        self.assertIn("total_donations", data)

    async def test_profile_privacy(self):
        """Profile must NOT expose private fields."""
        character = await sync_to_async(CharacterFactory)()
        response = await cast(Any, self.api_client.get(f"/{character.id}/profile/"))
        data = response.json()
        self.assertNotIn("money", data)
        self.assertNotIn("social_score", data)
        self.assertNotIn("discord_user_id", data)
        self.assertNotIn("credit_score", data)  # raw score hidden, tier exposed
        self.assertNotIn("bank_balance", data)


class CharacterVehiclesAPITest(TestCase):
    def setUp(self):
        self.api_client = TestAsyncClient(characters_router)

    async def test_vehicles_empty(self):
        character = await sync_to_async(CharacterFactory)()
        response = await cast(Any, self.api_client.get(f"/{character.id}/vehicles/"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    async def test_vehicles_with_data(self):
        character = await sync_to_async(CharacterFactory)()
        await CharacterVehicle.objects.acreate(
            character=character,
            vehicle_id=1,
            alias="My Tuscan",
            config={"VehicleName": "Tuscan"},
            for_sale=True,
            rental=False,
        )
        response = await cast(Any, self.api_client.get(f"/{character.id}/vehicles/"))
        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["alias"], "My Tuscan")
        self.assertEqual(data[0]["vehicle_name"], "Tuscan")
        self.assertTrue(data[0]["for_sale"])


class CharacterDeliveriesAPITest(TestCase):
    def setUp(self):
        self.api_client = TestAsyncClient(characters_router)

    async def test_deliveries(self):
        character = await sync_to_async(CharacterFactory)()
        await sync_to_async(DeliveryFactory)(
            character=character,
            timestamp=timezone.now(),
            cargo_key="SmallBox",
            quantity=10,
            payment=5000,
        )
        response = await cast(Any, self.api_client.get(f"/{character.id}/deliveries/"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["cargo_key"], "SmallBox")
        # Privacy: payment should NOT be in response
        self.assertNotIn("payment", data[0])
        self.assertNotIn("subsidy", data[0])


# ═══════════════════════════════════════════════════════════════
# Phase 4: Vehicles
# ═══════════════════════════════════════════════════════════════


class VehicleCatalogAPITest(TestCase):
    def setUp(self):
        self.api_client = TestAsyncClient(vehicles_router)

    async def test_catalog(self):
        response = await cast(Any, self.api_client.get("/catalog/"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertGreater(len(data), 10)
        first = data[0]
        self.assertIn("key", first)
        self.assertIn("label", first)
        self.assertIn("cost", first)

    async def test_enums(self):
        response = await cast(Any, self.api_client.get("/enums/"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("vehicles", data)
        self.assertIn("cargos", data)
        self.assertGreater(len(data["vehicles"]), 10)
        self.assertGreater(len(data["cargos"]), 10)


# ═══════════════════════════════════════════════════════════════
# Phase 5: Supply Chain Events
# ═══════════════════════════════════════════════════════════════


class SupplyChainEventsAPITest(TestCase):
    def setUp(self):
        self.api_client = TestAsyncClient(supply_chain_router)

    async def test_list_events(self):
        event = await sync_to_async(SupplyChainEventFactory)()
        response = await cast(Any, self.api_client.get("/"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertGreaterEqual(len(data), 1)
        self.assertEqual(data[0]["name"], event.name)

    async def test_event_detail(self):
        event = await sync_to_async(SupplyChainEventFactory)()
        cargo = await sync_to_async(CargoFactory)(key="C::Test", label="Test Cargo")
        obj = await sync_to_async(SupplyChainObjectiveFactory)(
            event=event, is_primary=True
        )
        await obj.cargos.aadd(cargo)

        response = await cast(Any, self.api_client.get(f"/{event.id}/"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["name"], event.name)
        self.assertEqual(len(data["objectives"]), 1)
        self.assertTrue(data["objectives"][0]["is_primary"])

    async def test_leaderboard(self):
        event = await sync_to_async(SupplyChainEventFactory)()
        obj = await sync_to_async(SupplyChainObjectiveFactory)(event=event)
        await sync_to_async(SupplyChainContributionFactory)(objective=obj, quantity=100)
        response = await cast(Any, self.api_client.get(f"/{event.id}/leaderboard/"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["total_quantity"], 100)


# ═══════════════════════════════════════════════════════════════
# Phase 6: Server Status
# ═══════════════════════════════════════════════════════════════


class ServerStatusAPITest(TestCase):
    def setUp(self):
        cache.clear()
        self.api_client = TestAsyncClient(server_router)

    def tearDown(self):
        cache.clear()

    async def test_status_empty(self):
        """Returns 204 when no status data exists."""
        response = await cast(Any, self.api_client.get("/status/"))
        self.assertEqual(response.status_code, 204)

    async def test_status_latest(self):
        await ServerStatus.objects.acreate(
            num_players=15, fps=60, used_memory=2_000_000_000
        )
        response = await cast(Any, self.api_client.get("/status/"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["num_players"], 15)
        self.assertEqual(data["fps"], 60)

    async def test_status_history(self):
        for i in range(3):
            await ServerStatus.objects.acreate(
                num_players=10 + i, fps=60, used_memory=1_000_000_000
            )
        response = await cast(Any, self.api_client.get("/status/history/"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 3)

    async def test_status_latest_cached(self):
        await ServerStatus.objects.acreate(
            num_players=10, fps=55, used_memory=1_500_000_000
        )
        resp1 = await cast(Any, self.api_client.get("/status/"))
        self.assertEqual(resp1.status_code, 200)
        self.assertEqual(resp1.json()["num_players"], 10)

        await ServerStatus.objects.acreate(
            num_players=42, fps=60, used_memory=2_000_000_000
        )
        resp2 = await cast(Any, self.api_client.get("/status/"))
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp2.json()["num_players"], 10)

        await cache.aclear()
        resp3 = await cast(Any, self.api_client.get("/status/"))
        self.assertEqual(resp3.status_code, 200)
        self.assertEqual(resp3.json()["num_players"], 42)

    async def test_status_history_downsampling(self):
        now = timezone.now()
        # Create 10 rows spanning 70 hours so > limit=5 triggers time-bucketed downsampling
        hours_ago = [70, 68, 55, 52, 40, 38, 25, 22, 5, 1]
        for idx, h in enumerate(hours_ago):
            row = await ServerStatus.objects.acreate(
                num_players=10 + idx,
                fps=50 + idx,
                used_memory=1_000_000_000 + idx * 1000,
                fd_total=100 + idx,
                fd_max_num=200 + idx,
            )
            await ServerStatus.objects.filter(pk=row.pk).aupdate(
                timestamp=now - timedelta(hours=h)
            )

        response = await cast(
            Any, self.api_client.get("/status/history/?hours=72&limit=5")
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertGreater(len(data), 1)
        self.assertLessEqual(len(data), 5)

        timestamps = [datetime.fromisoformat(item["timestamp"]) for item in data]
        # Descending order
        self.assertEqual(timestamps, sorted(timestamps, reverse=True))
        # Spans across the full 72h window (not just the last 48 minutes)
        self.assertGreater(timestamps[0], now - timedelta(hours=12))
        self.assertLess(timestamps[-1], now - timedelta(hours=48))
        self.assertIsNotNone(data[0]["fd_total"])
        self.assertIsNotNone(data[0]["fd_max_num"])


# ═══════════════════════════════════════════════════════════════
# Phase 6: Police & Rescue
# ═══════════════════════════════════════════════════════════════


class PoliceStatsAPITest(TestCase):
    def setUp(self):
        self.api_client = TestAsyncClient(police_router)

    async def test_stats_empty(self):
        response = await cast(Any, self.api_client.get("/stats/"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["total_patrols"], 0)
        self.assertEqual(data["total_penalties"], 0)
        self.assertEqual(data["active_shifts"], 0)

    async def test_stats_with_data(self):
        player = await sync_to_async(PlayerFactory)()
        now = timezone.now()
        await PolicePatrolLog.objects.acreate(
            timestamp=now, player=player, patrol_point_id=1
        )
        await PolicePenaltyLog.objects.acreate(
            timestamp=now, player=player, warning_only=False
        )
        await PoliceShiftLog.objects.acreate(
            timestamp=now, player=player, action=PoliceShiftLog.Action.START
        )
        response = await cast(Any, self.api_client.get("/stats/"))
        data = response.json()
        self.assertEqual(data["total_patrols"], 1)
        self.assertEqual(data["total_penalties"], 1)
        self.assertEqual(data["active_shifts"], 1)

    async def test_stats_privacy(self):
        """Police stats should not expose player names."""
        response = await cast(Any, self.api_client.get("/stats/"))
        data = response.json()
        self.assertNotIn("player", data)
        self.assertNotIn("player_name", data)


class RescueAPITest(TestCase):
    def setUp(self):
        self.api_client = TestAsyncClient(rescue_router)

    async def test_recent_empty(self):
        response = await cast(Any, self.api_client.get("/recent/"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    async def test_recent_with_data(self):
        character = await sync_to_async(CharacterFactory)()
        await RescueRequest.objects.acreate(
            character=character,
            message="Need help!",
            location=Point(100, 200, 300),
        )
        response = await cast(Any, self.api_client.get("/recent/"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["message"], "Need help!")
        self.assertEqual(data[0]["responder_count"], 0)
        self.assertIsNotNone(data[0]["location"])
        # Privacy: no character or player names
        self.assertNotIn("character_name", data[0])
        self.assertNotIn("player", data[0])


class ActiveRescuesAPITest(TestCase):
    """The map's live rescue layer: only recent requests, and never a name."""

    def setUp(self):
        self.api_client = TestAsyncClient(rescue_router)

    async def test_active_empty(self):
        response = await cast(Any, self.api_client.get("/active/"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    async def test_active_window_excludes_old_requests(self):
        character = await sync_to_async(CharacterFactory)()
        fresh = await RescueRequest.objects.acreate(
            character=character,
            message="Stuck on the hill",
            location=Point(100, 200, 300),
        )
        stale = await RescueRequest.objects.acreate(
            character=character,
            message="Old request",
            location=Point(400, 500, 600),
        )
        await RescueRequest.objects.filter(pk=stale.pk).aupdate(
            timestamp=timezone.now() - timedelta(minutes=30)
        )

        response = await cast(Any, self.api_client.get("/active/"))
        data = response.json()
        ids = [row["id"] for row in data]
        self.assertIn(fresh.id, ids)
        self.assertNotIn(stale.id, ids)

        row = next(r for r in data if r["id"] == fresh.id)
        self.assertEqual(row["message"], "Stuck on the hill")
        self.assertEqual(row["location"], {"x": 100.0, "y": 200.0, "z": 300.0})
        self.assertEqual(row["responder_count"], 0)
        # Privacy: no character or player identity leaves the endpoint.
        self.assertNotIn("character", row)
        self.assertNotIn("player", row)

    async def test_responder_count(self):
        character = await sync_to_async(CharacterFactory)()
        responder = await sync_to_async(PlayerFactory)()
        request_row = await RescueRequest.objects.acreate(
            character=character,
            message="Need a tow",
            location=Point(10, 20, 30),
        )
        await request_row.responders.aadd(responder)

        response = await cast(Any, self.api_client.get("/active/"))
        data = response.json()
        row = next(r for r in data if r["id"] == request_row.id)
        self.assertEqual(row["responder_count"], 1)


class ActiveFiresAPITest(TestCase):
    """The map's live fire layer: open, recently-seen fires with a place."""

    def setUp(self):
        self.api_client = TestAsyncClient(fire_router)

    async def _fire(self, **overrides):
        now = timezone.now()
        fields = {
            "fire_id": 4133727198,
            "x": 1000.0,
            "y": 2000.0,
            "z": 30.0,
            "peak_cells": 42,
            "first_seen": now,
            "last_seen": now,
        }
        fields.update(overrides)
        return await FireIncident.objects.acreate(**fields)

    async def test_active_empty(self):
        response = await cast(Any, self.api_client.get("/active/"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    async def test_open_fire_reports_cells_and_announced_place(self):
        fire = await self._fire(place="Gwangjin", peak_cells=940)
        response = await cast(Any, self.api_client.get("/active/"))
        data = response.json()
        row = next(r for r in data if r["id"] == fire.id)
        self.assertEqual(row["place"], "Gwangjin")
        self.assertEqual(row["cells"], 940)
        self.assertEqual(row["x"], 1000.0)
        self.assertEqual(row["y"], 2000.0)
        self.assertEqual(row["z"], 30.0)
        self.assertEqual(row["first_seen"], fire.first_seen.isoformat())

    async def test_place_falls_back_to_nearest_sample(self):
        await FirePlaceSample.objects.acreate(place="Gapa", x=1000.0, y=2000.0, z=30.0)
        await FirePlaceSample.objects.acreate(
            place="Seongsan", x=900000.0, y=900000.0, z=0.0
        )
        fire = await self._fire(place="")
        response = await cast(Any, self.api_client.get("/active/"))
        data = response.json()
        row = next(r for r in data if r["id"] == fire.id)
        self.assertEqual(row["place"], "Gapa")

    async def test_place_is_empty_beyond_the_sample_range(self):
        # A sample further away than the 3 km lookup radius is not a guess.
        await FirePlaceSample.objects.acreate(
            place="Faraway", x=1000.0 + 3_000_001.0, y=2000.0, z=30.0
        )
        fire = await self._fire(place="")
        response = await cast(Any, self.api_client.get("/active/"))
        data = response.json()
        row = next(r for r in data if r["id"] == fire.id)
        self.assertEqual(row["place"], "")

    async def test_closed_and_stale_fires_are_excluded(self):
        now = timezone.now()
        open_fire = await self._fire(peak_cells=900)
        closed_fire = await self._fire(
            closed_at=now, closed_reason="extinguished", peak_cells=500
        )
        stale_fire = await self._fire(
            last_seen=now - timedelta(minutes=90), peak_cells=700
        )

        response = await cast(Any, self.api_client.get("/active/"))
        ids = [row["id"] for row in response.json()]
        self.assertIn(open_fire.id, ids)
        self.assertNotIn(closed_fire.id, ids)
        self.assertNotIn(stale_fire.id, ids)

    async def test_biggest_fire_first(self):
        small = await self._fire(peak_cells=10)
        big = await self._fire(peak_cells=800)

        response = await cast(Any, self.api_client.get("/active/"))
        data = response.json()
        cells = [row["cells"] for row in data if row["id"] in (small.id, big.id)]
        self.assertEqual(cells, [800, 10])


# ═══════════════════════════════════════════════════════════════
# Phase 6: Teleport Points
# ═══════════════════════════════════════════════════════════════


class TeleportPointsAPITest(TestCase):
    def setUp(self):
        self.api_client = TestAsyncClient(teleport_router)

    async def test_empty(self):
        response = await cast(Any, self.api_client.get("/"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    async def test_public_points_only(self):
        await TeleportPoint.objects.acreate(
            name="Airport",
            location=Point(100, 200, 300),
            character=None,
        )
        character = await sync_to_async(CharacterFactory)()
        await TeleportPoint.objects.acreate(
            name="MyHome",
            location=Point(400, 500, 600),
            character=character,
        )
        response = await cast(Any, self.api_client.get("/"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["name"], "Airport")
        self.assertEqual(data[0]["x"], 100.0)
        self.assertEqual(data[0]["y"], 200.0)
        self.assertEqual(data[0]["z"], 300.0)

    async def test_multiple_public_points(self):
        await TeleportPoint.objects.acreate(
            name="Airport",
            location=Point(100, 200, 300),
            character=None,
        )
        await TeleportPoint.objects.acreate(
            name="Harbor",
            location=Point(400, 500, 600),
            character=None,
        )
        response = await cast(Any, self.api_client.get("/"))
        data = response.json()
        self.assertEqual(len(data), 2)
        names = {p["name"] for p in data}
        self.assertIn("Airport", names)
        self.assertIn("Harbor", names)

    async def test_privacy_no_character_fields(self):
        await TeleportPoint.objects.acreate(
            name="Station",
            location=Point(10, 20, 30),
            character=None,
        )
        response = await cast(Any, self.api_client.get("/"))
        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertNotIn("character", data[0])
        self.assertNotIn("character_id", data[0])


class RescueLeaderboardAPITest(TestCase):
    """Rescue responder board: newest per-player name, self-responses skipped."""

    def setUp(self):
        self.api_client = TestAsyncClient(rescue_router)

    async def test_leaderboard_empty(self):
        response = await cast(Any, self.api_client.get("/leaderboard/"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["week_start"], current_week_start().isoformat())
        self.assertEqual(data["week"], [])
        self.assertEqual(data["all_time"], [])

    async def test_leaderboard_counts_and_skips_self_responses(self):
        requester = await sync_to_async(CharacterFactory)(name="Requester")
        alice = await sync_to_async(CharacterFactory)(name="Alice")
        bob = await sync_to_async(CharacterFactory)(name="Bob")

        first = await RescueRequest.objects.acreate(character=requester, message="a")
        for player in (alice.player, bob.player, requester.player):
            await first.responders.aadd(player)
        second = await RescueRequest.objects.acreate(character=requester, message="b")
        await second.responders.aadd(alice.player)

        response = await cast(Any, self.api_client.get("/leaderboard/"))
        data = response.json()
        self.assertEqual(
            data["all_time"],
            [{"name": "Alice", "count": 2}, {"name": "Bob", "count": 1}],
        )
        self.assertEqual(data["week"], data["all_time"])

    async def test_leaderboard_week_excludes_older_responses(self):
        requester = await sync_to_async(CharacterFactory)(name="Requester")
        alice = await sync_to_async(CharacterFactory)(name="Alice")
        old = await RescueRequest.objects.acreate(character=requester, message="old")
        await old.responders.aadd(alice.player)
        await RescueRequest.objects.filter(pk=old.pk).aupdate(
            timestamp=timezone.now() - timedelta(days=8)
        )
        fresh = await RescueRequest.objects.acreate(character=requester, message="new")
        await fresh.responders.aadd(alice.player)

        response = await cast(Any, self.api_client.get("/leaderboard/"))
        data = response.json()
        self.assertEqual(data["week"], [{"name": "Alice", "count": 1}])
        self.assertEqual(data["all_time"], [{"name": "Alice", "count": 2}])

    async def test_leaderboard_uses_latest_character_name(self):
        requester = await sync_to_async(CharacterFactory)(name="Requester")
        old_character = await sync_to_async(CharacterFactory)(name="OldName")
        await sync_to_async(CharacterFactory)(
            player=old_character.player, name="NewName"
        )
        request_row = await RescueRequest.objects.acreate(
            character=requester, message="rename"
        )
        await request_row.responders.aadd(old_character.player)

        response = await cast(Any, self.api_client.get("/leaderboard/"))
        data = response.json()
        self.assertEqual(data["all_time"], [{"name": "NewName", "count": 1}])


class FireLeaderboardAPITest(TestCase):
    """Fire responder board: weekly bucket, lifetime ranking, FD rank ladder."""

    def setUp(self):
        self.api_client = TestAsyncClient(fire_router)

    async def test_leaderboard_empty(self):
        response = await cast(Any, self.api_client.get("/leaderboard/"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["week_start"], current_week_start().isoformat())
        self.assertEqual(data["week"], [])
        self.assertEqual(data["all_time"], [])
        self.assertEqual(
            data["ladder"],
            [
                {"rank": "SGT", "threshold": 50_000, "holders": []},
                {"rank": "LT", "threshold": 150_000, "holders": []},
                {"rank": "CPT", "threshold": 300_000, "holders": []},
                {"rank": "CHIEF", "threshold": 500_000, "holders": []},
            ],
        )
        self.assertIsNone(data["next_promotion"])

    async def test_leaderboard_orders_ranks_and_ladder(self):
        week = current_week_start()
        veteran = await sync_to_async(CharacterFactory)(
            name="Veteran", fire_responses=12, fire_cells_extinguished=320_000
        )
        rookie = await sync_to_async(CharacterFactory)(
            name="Rookie", fire_responses=3, fire_cells_extinguished=50_000
        )
        await FireWeeklyResponse.objects.acreate(
            character=rookie, week_start=week, responses=4, cells=800
        )
        await FireWeeklyResponse.objects.acreate(
            character=veteran, week_start=week, responses=1, cells=200
        )
        # A row from last week must not leak into this week's board.
        await FireWeeklyResponse.objects.acreate(
            character=veteran,
            week_start=week - timedelta(days=7),
            responses=99,
            cells=9999,
        )

        response = await cast(Any, self.api_client.get("/leaderboard/"))
        data = response.json()
        self.assertEqual(
            data["week"],
            [
                {"name": "Rookie", "responses": 4, "cells": 800, "rank": "SGT"},
                {"name": "Veteran", "responses": 1, "cells": 200, "rank": "CPT"},
            ],
        )
        self.assertEqual(
            [
                (row["name"], row["responses"], row["cells"], row["rank"])
                for row in data["all_time"]
            ],
            [
                ("Veteran", 12, 320_000, "CPT"),
                ("Rookie", 3, 50_000, "SGT"),
            ],
        )
        rungs = {rung["rank"]: rung["holders"] for rung in data["ladder"]}
        self.assertEqual(rungs["SGT"], ["Rookie"])
        self.assertEqual(rungs["CPT"], ["Veteran"])
        self.assertEqual(rungs["CHIEF"], [])
        self.assertEqual(
            data["next_promotion"],
            {
                "name": "Veteran",
                "cells": 320_000,
                "rank": "CHIEF",
                "threshold": 500_000,
            },
        )
