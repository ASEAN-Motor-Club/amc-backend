"""Tests for the Fire Department ([AMC FD]) subsystem.

Covers the pure helpers (rank, tag, presence gate) and the money paths: the UBI
salary multiplier, the per-fire response reward, /respond claims, /fire board
and the spotting-announcement identity path.

Test-shape note: every DB fixture here is created INSIDE the coroutine with the
async ORM. A plain ``TestCase`` wraps sync writes in a transaction the async ORM
cannot see (it runs on its own connection in a worker thread), so sync fixtures
make ``_close_incident`` fail with "Save with update_fields did not affect any
rows" and make duty sessions invisible to the commands. Async writes commit
immediately, so they are visible everywhere — and therefore have to be deleted
by hand in ``tearDown``.
"""

import asyncio
import re
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from amc.fire_department import (
    FIRE_RESPONSE_DAILY_CAP,
    FIRE_STATUS_BEING_SPRAYED,
    FIRE_STATUS_BURNING,
    FIRE_STATUS_RESPONDING,
    FIRE_STATUS_SPOTTED,
    _close_incident,
    award_weekly_fire_responders,
    current_week_start,
    fire_incident_status,
    ingest_fire_spotted_announcement,
    is_eligible_for_reward,
    location_coords,
    normalize_fire_id,
    parse_fire_spotted_chat,
    parse_location,
    presence_radius,
)
from amc.models import (
    Character,
    FireDutySession,
    FireIncident,
    FireIncidentResponder,
    FirePlaceSample,
    FireWeeklyResponse,
    JobPostingConfig,
    Player,
    ServerLog,
)
from amc.player_tags import build_display_name, strip_all_tags
from amc_finance.models import BankPolicy

PLAYED_IDS = (8801, 8802, 8810, 8820, 8821, 8822)
TEST_GUIDS = (
    "ffee001122334455ffee001122334455",
    "aabb001122334455aabb001122334455",
    "1234aabbccdd00112233aabbccdd0011",
    "aabbccdd11223344aabbccdd11223300",
    "aabbccdd11223344aabbccdd11223301",
    "aabbccdd11223344aabbccdd11223302",
)


class FireHelpersTest(TestCase):
    def test_display_name_carries_amc_fd_only_on_duty(self):
        self.assertEqual(
            build_display_name("Aisyah", fire_duty=True), "[AMC FD] Aisyah"
        )
        self.assertEqual(build_display_name("Aisyah", fire_duty=False), "Aisyah")

    def test_amc_fd_sits_outside_the_compact_tag(self):
        name = build_display_name("Aisyah", police_level=2, fire_duty=True)
        self.assertEqual(name, "[AMC FD] [P2] Aisyah")

    def test_amc_fd_tag_is_stripped(self):
        self.assertEqual(strip_all_tags("[AMC FD] Aisyah"), "Aisyah")

    def test_fire_rank_ladder(self):
        from amc.fire_department import fire_rank, next_fire_rank

        self.assertIsNone(fire_rank(0))
        self.assertIsNone(fire_rank(49_999))
        self.assertEqual(fire_rank(50_000), "SGT")
        self.assertEqual(fire_rank(149_999), "SGT")
        self.assertEqual(fire_rank(150_000), "LT")
        self.assertEqual(fire_rank(300_000), "CPT")
        self.assertEqual(fire_rank(500_000), "CHIEF")
        self.assertEqual(fire_rank(9_000_000), "CHIEF")
        self.assertEqual(next_fire_rank(0), (50_000, "SGT"))
        self.assertEqual(next_fire_rank(50_000), (150_000, "LT"))
        self.assertIsNone(next_fire_rank(500_000))

    def test_rank_rides_inside_the_fire_badge_on_duty_only(self):
        self.assertEqual(
            build_display_name("Aisyah", fire_duty=True, fire_rank="SGT"),
            "[AMC FD SGT] Aisyah",
        )
        # Rank is earned but invisible off duty.
        self.assertEqual(
            build_display_name("Aisyah", fire_duty=False, fire_rank="SGT"), "Aisyah"
        )
        # Ranked badge sits outside the compact tag run.
        self.assertEqual(
            build_display_name("Aisyah", police_level=2, fire_duty=True, fire_rank="LT"),
            "[AMC FD LT] [P2] Aisyah",
        )
        self.assertEqual(strip_all_tags("[AMC FD SGT] Aisyah"), "Aisyah")

    def test_presence_radius_never_below_floor(self):
        self.assertEqual(presence_radius(0), 1_500.0)
        self.assertEqual(presence_radius(2_000), 4_000.0)

    def test_only_a_spray_report_credits_a_response(self):
        """Presence and /respond claims do not count — only a captured spray."""
        self.assertTrue(is_eligible_for_reward(0, 0, spray_reported=True))
        self.assertTrue(
            is_eligible_for_reward(120, 0, declared=True, spray_reported=True)
        )
        self.assertFalse(is_eligible_for_reward(120, 0, declared=True, observed=True))
        self.assertFalse(is_eligible_for_reward(120, 0, observed=True))

    def test_reward_eligibility(self):
        self.assertFalse(is_eligible_for_reward(10, 0))
        self.assertTrue(is_eligible_for_reward(0, 0, spray_reported=True))
        self.assertFalse(
            is_eligible_for_reward(0, 99, spray_reported=True)
        )
        self.assertFalse(
            is_eligible_for_reward(
                0, FIRE_RESPONSE_DAILY_CAP, spray_reported=True
            )
        )

    def test_parse_location(self):
        self.assertEqual(parse_location("X=1.5 Y=-2 Z=3"), (1.5, -2.0, 3.0))
        self.assertIsNone(parse_location(""))
        self.assertIsNone(parse_location("garbage"))


class FireDbTestCase(TestCase):
    """Async fixtures + explicit cleanup (see the module docstring)."""

    async def create_character(self, unique_id, guid, name="Aisyah", level=100):
        player = await Player.objects.acreate(unique_id=unique_id)
        return await Character.objects.acreate(
            player=player, name=name, guid=guid, driver_level=level
        )

    async def create_incident(self, fire_id=4242, peak_cells=80, x=0.0, y=0.0):
        now = timezone.now()
        return await FireIncident.objects.acreate(
            fire_id=fire_id,
            x=x,
            y=y,
            z=0.0,
            peak_cells=peak_cells,
            first_seen=now,
            last_seen=now,
        )

    def tearDown(self):
        # Cleanup must go through the async ORM too: the rows were written on
        # the async connection (committed), so a sync DELETE inside the test
        # transaction cannot see them and they leak into the next test.
        asyncio.run(self._cleanup())
        cache.clear()

    async def _cleanup(self):
        await FireIncident.objects.all().adelete()
        await FirePlaceSample.objects.all().adelete()
        await Character.objects.filter(guid__in=TEST_GUIDS).adelete()
        await Player.objects.filter(unique_id__in=PLAYED_IDS).adelete()


class FireRewardTest(FireDbTestCase):
    GUID = "ffee001122334455ffee001122334455"

    def tearDown(self):
        asyncio.run(self._reset_reward_policy())
        super().tearDown()

    async def _set_reward_policy(self, per_cell=50, floor=4_000, ceiling=40_000):
        policy, _ = await BankPolicy.objects.aget_or_create(pk=1)
        policy.fire_reward_per_cell = per_cell
        policy.fire_reward_floor = floor
        policy.fire_reward_ceiling = ceiling
        await policy.asave(
            update_fields=[
                "fire_reward_per_cell",
                "fire_reward_floor",
                "fire_reward_ceiling",
            ]
        )

    async def _reset_reward_policy(self):
        await self._set_reward_policy(0, 0, 0)

    async def _close(self, incident, now):
        await _close_incident(incident, {}, AsyncMock(), AsyncMock(), now)

    async def _character(self):
        return await self.create_character(8801, self.GUID)

    @patch("amc.fire_department.on_player_profit", new_callable=AsyncMock)
    @patch("amc.fire_department.transfer_money", new_callable=AsyncMock)
    @patch("amc.fire_department.send_fund_to_player_wallet", new_callable=AsyncMock)
    def test_completed_fire_pays_each_responder(
        self, mock_fund, mock_transfer, mock_profit
    ):
        async def body():
            await self._set_reward_policy()
            character = await self._character()
            incident = await self.create_incident()
            now = timezone.now()
            await FireIncidentResponder.objects.acreate(
                incident=incident,
                character=character,
                first_seen=now - timedelta(seconds=120),
                last_seen=now,
                observed=True,
                spray_reported=True,
            )
            await self._close(incident, now)
            return current_week_start(now)

        week_start = asyncio.run(body())

        mock_fund.assert_awaited_once()
        # 80 cells x 50/cell = 4,000, which is also the floor.
        self.assertEqual(mock_fund.await_args.args[0], 4_000)
        mock_transfer.assert_awaited_once()
        mock_profit.assert_awaited_once()

        incident = FireIncident.objects.get(fire_id=4242)
        responder = FireIncidentResponder.objects.get(incident=incident)
        character = Character.objects.get(guid=self.GUID)
        self.assertEqual(incident.closed_reason, "extinguished")
        self.assertEqual(incident.reward_total, 4_000)
        self.assertTrue(responder.rewarded)
        # Cells are credited for rank/identity even though pay is flat.
        self.assertEqual(character.fire_cells_extinguished, 80)
        # One fire = one response on the /fire leaderboard counter.
        self.assertEqual(character.fire_responses, 1)
        # ... and on the separate 1-week counter.
        weekly = FireWeeklyResponse.objects.get(
            character=character, week_start=week_start
        )
        self.assertEqual(weekly.responses, 1)
        self.assertEqual(weekly.cells, 80)

    @patch("amc.fire_department.refresh_player_name", new_callable=AsyncMock)
    @patch("amc.fire_department.send_fund_to_player_wallet", new_callable=AsyncMock)
    def test_rank_up_pushes_the_badge_while_on_duty(self, _mock_fund, mock_refresh):
        """Crossing a rank threshold re-pushes the name for an on-duty firefighter."""

        async def body():
            character = await self._character()
            await Character.objects.filter(pk=character.pk).aupdate(
                fire_cells_extinguished=49_950
            )
            character.fire_cells_extinguished = 49_950
            await FireDutySession.objects.acreate(character=character)
            incident = await self.create_incident(peak_cells=80)
            now = timezone.now()
            await FireIncidentResponder.objects.acreate(
                incident=incident,
                character=character,
                first_seen=now - timedelta(seconds=60),
                last_seen=now,
                spray_reported=True,
            )
            await self._close(incident, now)
            return await Character.objects.aget(pk=character.pk)

        character = asyncio.run(body())
        self.assertEqual(character.fire_cells_extinguished, 50_030)
        mock_refresh.assert_awaited_once()

    @patch("amc.fire_department.refresh_player_name", new_callable=AsyncMock)
    @patch("amc.fire_department.send_fund_to_player_wallet", new_callable=AsyncMock)
    def test_rank_up_does_not_push_off_duty(self, _mock_fund, mock_refresh):
        """Off duty there is no badge to update — no name push on promotion."""

        async def body():
            character = await self._character()
            await Character.objects.filter(pk=character.pk).aupdate(
                fire_cells_extinguished=49_950
            )
            character.fire_cells_extinguished = 49_950
            incident = await self.create_incident(peak_cells=80)
            now = timezone.now()
            await FireIncidentResponder.objects.acreate(
                incident=incident,
                character=character,
                first_seen=now - timedelta(seconds=60),
                last_seen=now,
                spray_reported=True,
            )
            await self._close(incident, now)

        asyncio.run(body())
        mock_refresh.assert_not_awaited()

    @patch("amc.fire_department.on_player_profit", new_callable=AsyncMock)
    @patch("amc.fire_department.transfer_money", new_callable=AsyncMock)
    @patch("amc.fire_department.send_fund_to_player_wallet", new_callable=AsyncMock)
    def test_response_reward_off_pays_nothing_but_still_counts(
        self, mock_fund, mock_transfer, _mock_profit
    ):
        """BankPolicy knobs at 0: no money moves, the response still counts."""

        async def body():
            character = await self._character()
            incident = await self.create_incident()
            now = timezone.now()
            await FireIncidentResponder.objects.acreate(
                incident=incident,
                character=character,
                first_seen=now,
                last_seen=now,
                observed=True,
                spray_reported=True,
            )
            await self._close(incident, now)

        asyncio.run(body())

        mock_fund.assert_not_awaited()
        mock_transfer.assert_not_awaited()
        incident = FireIncident.objects.get(fire_id=4242)
        self.assertEqual(incident.closed_reason, "extinguished")
        self.assertEqual(incident.reward_total, 0)
        character = Character.objects.get(guid=self.GUID)
        self.assertEqual(character.fire_responses, 1)
        self.assertEqual(character.fire_cells_extinguished, 80)

    @patch("amc.fire_department.on_player_profit", new_callable=AsyncMock)
    @patch("amc.fire_department.transfer_money", new_callable=AsyncMock)
    @patch("amc.fire_department.send_fund_to_player_wallet", new_callable=AsyncMock)
    def test_fire_nobody_attended_pays_nothing(
        self, mock_fund, mock_transfer, _mock_profit
    ):
        async def body():
            await self._character()
            incident = await self.create_incident()
            await self._close(incident, timezone.now())

        asyncio.run(body())

        mock_fund.assert_not_awaited()
        mock_transfer.assert_not_awaited()
        incident = FireIncident.objects.get(fire_id=4242)
        self.assertEqual(incident.closed_reason, "expired")
        self.assertEqual(incident.reward_total, 0)

    @patch("amc.fire_department.on_player_profit", new_callable=AsyncMock)
    @patch("amc.fire_department.transfer_money", new_callable=AsyncMock)
    @patch("amc.fire_department.send_fund_to_player_wallet", new_callable=AsyncMock)
    def test_drive_by_is_not_a_response(self, mock_fund, _t, _p):
        async def body():
            await self._set_reward_policy()
            character = await self._character()
            incident = await self.create_incident()
            now = timezone.now()
            await FireIncidentResponder.objects.acreate(
                incident=incident,
                character=character,
                first_seen=now - timedelta(seconds=5),
                last_seen=now,
                observed=True,
            )
            await self._close(incident, now)

        asyncio.run(body())

        mock_fund.assert_not_awaited()

    @patch("amc.fire_department.on_player_profit", new_callable=AsyncMock)
    @patch("amc.fire_department.transfer_money", new_callable=AsyncMock)
    @patch("amc.fire_department.send_fund_to_player_wallet", new_callable=AsyncMock)
    def test_already_rewarded_responder_is_not_paid_twice(self, mock_fund, _t, _p):
        async def body():
            await self._set_reward_policy()
            character = await self._character()
            incident = await self.create_incident()
            now = timezone.now()
            await FireIncidentResponder.objects.acreate(
                incident=incident,
                character=character,
                first_seen=now - timedelta(seconds=120),
                last_seen=now,
                observed=True,
                rewarded=True,
            )
            await self._close(incident, now)

        asyncio.run(body())

        mock_fund.assert_not_awaited()

    @patch("amc.fire_department.on_player_profit", new_callable=AsyncMock)
    @patch("amc.fire_department.transfer_money", new_callable=AsyncMock)
    @patch("amc.fire_department.send_fund_to_player_wallet", new_callable=AsyncMock)
    def test_game_named_sprayer_is_paid_with_no_presence(self, mock_fund, _t, _p):
        """The prod case: one poll of spray report, fire gone before the next.

        A fire can go from first spray to deleted in ~20 s, so the 30 s presence
        floor would refuse to pay real work. The game naming the sprayer is
        proof enough.
        """

        async def body():
            await self._set_reward_policy()
            character = await self._character()
            incident = await self.create_incident()
            now = timezone.now()
            await FireIncidentResponder.objects.acreate(
                incident=incident,
                character=character,
                first_seen=now,
                last_seen=now,
                observed=False,
                spray_reported=True,
            )
            await self._close(incident, now)

        asyncio.run(body())

        mock_fund.assert_awaited_once()
        self.assertEqual(
            FireIncident.objects.get(fire_id=4242).closed_reason, "extinguished"
        )

    @patch("amc.fire_department.on_player_profit", new_callable=AsyncMock)
    @patch("amc.fire_department.transfer_money", new_callable=AsyncMock)
    @patch("amc.fire_department.send_fund_to_player_wallet", new_callable=AsyncMock)
    def test_reward_runs_on_the_cell_curve(self, mock_fund, _t, _p):
        """50/cell, floor 4,000, ceiling 40,000 — real prod fire sizes."""

        async def body():
            await self._set_reward_policy()
            character = await self._character()
            for cells, expected in ((9, 4_000), (102, 5_100), (800, 40_000)):
                incident = await self.create_incident(
                    fire_id=4242 + cells, peak_cells=cells
                )
                await FireIncidentResponder.objects.acreate(
                    incident=incident,
                    character=character,
                    first_seen=timezone.now(),
                    last_seen=timezone.now(),
                    observed=True,
                    spray_reported=True,
                )
                mock_fund.reset_mock()
                await self._close(incident, timezone.now())
                mock_fund.assert_awaited_once()
                self.assertEqual(
                    mock_fund.await_args.args[0], expected, f"{cells} cells paid wrong"
                )

        asyncio.run(body())

    @patch("amc.fire_department.on_player_profit", new_callable=AsyncMock)
    @patch("amc.fire_department.transfer_money", new_callable=AsyncMock)
    @patch("amc.fire_department.send_fund_to_player_wallet", new_callable=AsyncMock)
    def test_declared_but_never_on_scene_is_not_a_response(self, mock_fund, _t, _p):
        """Typing /respond and driving away must not pay — nor mark it extinguished."""

        async def body():
            await self._set_reward_policy()
            character = await self._character()
            incident = await self.create_incident()
            now = timezone.now()
            await FireIncidentResponder.objects.acreate(
                incident=incident,
                character=character,
                first_seen=now,
                last_seen=now,
                declared=True,
                observed=False,
            )
            await self._close(incident, now)

        asyncio.run(body())

        mock_fund.assert_not_awaited()
        self.assertEqual(
            FireIncident.objects.get(fire_id=4242).closed_reason, "expired"
        )


class FirePollerTest(FireDbTestCase):
    """monitor_fires creates incidents from /fire/list and closes them later."""

    GUID = "ffee001122334455ffee001122334455"

    async def _character(self):
        return await self.create_character(8801, self.GUID)

    def _ctx(self):
        return {"http_client": AsyncMock(), "http_client_mod": AsyncMock()}

    @patch("amc.fire_department.announce", new_callable=AsyncMock)
    @patch("amc.fire_department.get_players_with_location", new_callable=AsyncMock)
    @patch("amc.fire_department.game_api_request", new_callable=AsyncMock)
    def test_new_fire_is_tracked_then_closed_when_it_vanishes(
        self, mock_api, mock_players, mock_announce
    ):
        from amc.fire_department import monitor_fires

        mock_players.return_value = []
        mock_api.return_value = {
            "succeeded": True,
            "data": {
                "num_fires": 1,
                "fires": [
                    {
                        "fire_id": 4133727198,
                        "location": "X=-471144.795 Y=1088839.293 Z=-20050.030",
                        "num_cells": 12,
                        "fire_radius": 327.3,
                    }
                ],
            },
        }

        asyncio.run(monitor_fires(self._ctx()))

        incident = FireIncident.objects.get(fire_id=4133727198)
        self.assertIsNone(incident.closed_at)
        self.assertEqual(incident.peak_cells, 12)
        # No fire duty session => no recruitment announcement.
        mock_announce.assert_not_awaited()

        # Fire is gone from the next snapshot: nobody attended it.
        mock_api.return_value = {
            "succeeded": True,
            "data": {"num_fires": 0, "fires": []},
        }
        asyncio.run(monitor_fires(self._ctx()))

        incident.refresh_from_db()
        self.assertEqual(incident.closed_reason, "expired")

    @patch("amc.fire_department.announce", new_callable=AsyncMock)
    @patch("amc.fire_department.get_players_with_location", new_callable=AsyncMock)
    @patch("amc.fire_department.game_api_request", new_callable=AsyncMock)
    def test_shared_fire_id_becomes_one_incident_per_location(
        self, mock_api, mock_players, _mock_announce
    ):
        """Staging serves distinct fires under one shared fire_id.

        Keying on fire_id alone would collapse four fires into a single row and
        attribute every responder to the wrong one.
        """
        from amc.fire_department import monitor_fires

        mock_players.return_value = []
        mock_api.return_value = {
            "succeeded": True,
            "data": {
                "num_fires": 2,
                "fires": [
                    {
                        "fire_id": 4133727198,
                        "location": "X=-11658.072 Y=490920.782 Z=-5333.528",
                        "num_cells": 1,
                        "fire_radius": 294.2,
                    },
                    {
                        "fire_id": 4133727198,
                        "location": "X=129337.549 Y=-152043.223 Z=-20660.963",
                        "num_cells": 1,
                        "fire_radius": 321.6,
                    },
                ],
            },
        }

        asyncio.run(monitor_fires(self._ctx()))

        incidents = list(FireIncident.objects.all())
        self.assertEqual(len(incidents), 2)
        self.assertEqual(len({(round(i.x), round(i.y)) for i in incidents}), 2)

    @patch("amc.fire_department.announce", new_callable=AsyncMock)
    @patch("amc.fire_department.get_players_with_location", new_callable=AsyncMock)
    @patch("amc.fire_department.game_api_request", new_callable=AsyncMock)
    def test_spray_report_attributes_the_named_character(
        self, mock_api, mock_players, _mock_announce
    ):
        """The game naming a sprayer is the attribution signal of record.

        Nobody needs to be inside our presence radius — and in the prod capture
        the whole fire lived inside two polls, so presence never had a chance.
        """
        from amc.fire_department import monitor_fires

        async def body():
            character = await self._character()
            mock_players.return_value = []
            mock_api.return_value = {
                "succeeded": True,
                "data": {
                    "num_fires": 1,
                    "fires": [
                        {
                            "fire_id": 555,
                            "location": "X=0 Y=0 Z=0",
                            "num_cells": 40,
                            "fire_radius": 900.0,
                            "extinguish_started": True,
                            "num_extinguishing_players": 1,
                            "extinguishing_players": [
                                {
                                    "unique_id": "76561198039953945",
                                    "character_guid": self.GUID,
                                    # Names arrive wearing the AMC tag prefix.
                                    "character_name": "[G37L14] Aisyah",
                                }
                            ],
                        }
                    ],
                },
            }
            await monitor_fires(self._ctx())
            return character

        asyncio.run(body())

        incident = FireIncident.objects.get(fire_id=555)
        responder = FireIncidentResponder.objects.get(incident=incident)
        self.assertTrue(responder.spray_reported)
        self.assertEqual(responder.character.guid, self.GUID)

    @patch("amc.fire_department.announce", new_callable=AsyncMock)
    @patch("amc.fire_department.get_players_with_location", new_callable=AsyncMock)
    @patch("amc.fire_department.game_api_request", new_callable=AsyncMock)
    def test_first_spray_raises_one_game_chat_alarm(
        self, mock_api, mock_players, mock_announce
    ):
        """A fire reported as being sprayed raises one alarm line, once."""
        from amc.fire_department import monitor_fires

        async def body():
            await self._character()
            mock_players.return_value = []
            mock_api.return_value = {
                "succeeded": True,
                "data": {
                    "num_fires": 1,
                    "fires": [
                        {
                            "fire_id": 556,
                            "location": "X=0 Y=0 Z=0",
                            "num_cells": 40,
                            "fire_radius": 900.0,
                            "extinguish_started": True,
                            "num_extinguishing_players": 1,
                            "extinguishing_players": [
                                {
                                    "unique_id": "76561198039953945",
                                    "character_guid": self.GUID,
                                    "character_name": "[G37L14] Aisyah",
                                }
                            ],
                        }
                    ],
                },
            }
            # Two polls with the same sprayer: alarm only on the first.
            await monitor_fires(self._ctx())
            await monitor_fires(self._ctx())

        asyncio.run(body())

        incident = FireIncident.objects.get(fire_id=556)
        mock_announce.assert_awaited_once()
        args, kwargs = mock_announce.await_args
        message = args[0]
        self.assertIn("Firefighters required", message)
        self.assertIn("Aisyah", message)
        self.assertIn(f"Type /fire {incident.id} to respond.", message)
        self.assertIn("40 cells", message)
        self.assertEqual(kwargs.get("color"), "FF6B35")

    @patch("amc.fire_department.announce", new_callable=AsyncMock)
    @patch("amc.fire_department.get_players_with_location", new_callable=AsyncMock)
    @patch("amc.fire_department.game_api_request", new_callable=AsyncMock)
    def test_fire_that_reappears_after_restart_reuses_its_incident(
        self, mock_api, mock_players, mock_announce
    ):
        """A restart empties one /fire/list tick; the same fire must not mint
        a duplicate incident row or re-announce itself."""
        from amc.fire_department import monitor_fires

        snapshot = {
            "succeeded": True,
            "data": {
                "num_fires": 1,
                "fires": [
                    {
                        "fire_id": 777,
                        "location": "X=10 Y=20 Z=30",
                        "num_cells": 5,
                        "fire_radius": 300.0,
                    }
                ],
            },
        }
        empty = {"succeeded": True, "data": {"num_fires": 0, "fires": []}}

        async def body():
            character = await self._character()
            await FireDutySession.objects.acreate(character=character)
            mock_players.return_value = []
            # tick 1: fire appears (first poll is unprimed → no announce yet)
            mock_api.return_value = snapshot
            await monitor_fires(self._ctx())
            incident = await FireIncident.objects.aget(fire_id=777)
            # tick 2: server restart → empty snapshot → incident closed
            mock_api.return_value = empty
            await monitor_fires(self._ctx())
            await incident.arefresh_from_db()
            self.assertIsNotNone(incident.closed_at)
            # tick 3: same fire is back → same row reopened, no duplicate
            mock_api.return_value = snapshot
            await monitor_fires(self._ctx())
            await incident.arefresh_from_db()
            self.assertIsNone(incident.closed_at)
            self.assertEqual(incident.closed_reason, "")
            self.assertEqual(
                await FireIncident.objects.filter(fire_id=777).acount(), 1
            )

        asyncio.run(body())
        mock_announce.assert_not_awaited()

    @patch("amc.fire_department.announce", new_callable=AsyncMock)
    @patch("amc.fire_department.get_players_with_location", new_callable=AsyncMock)
    @patch("amc.fire_department.game_api_request", new_callable=AsyncMock)
    def test_incident_closed_long_ago_is_not_reused(
        self, mock_api, mock_players, _mock_announce
    ):
        """Past the reopen window a fire on the same spot is a new incident."""
        from amc.fire_department import monitor_fires

        async def body():
            now = timezone.now()
            await FireIncident.objects.acreate(
                fire_id=778,
                x=10.0,
                y=20.0,
                z=30.0,
                peak_cells=5,
                first_seen=now - timedelta(hours=2),
                last_seen=now - timedelta(hours=2),
                closed_at=now - timedelta(hours=2),
                closed_reason="extinguished",
            )
            mock_players.return_value = []
            mock_api.return_value = {
                "succeeded": True,
                "data": {
                    "num_fires": 1,
                    "fires": [
                        {
                            "fire_id": 778,
                            "location": "X=10 Y=20 Z=30",
                            "num_cells": 5,
                            "fire_radius": 300.0,
                        }
                    ],
                },
            }
            await monitor_fires(self._ctx())

        asyncio.run(body())
        self.assertEqual(FireIncident.objects.filter(fire_id=778).count(), 2)

    @patch("amc.fire_department.game_api_request", new_callable=AsyncMock)
    def test_api_failure_does_not_raise(self, mock_api):
        from amc.fire_department import monitor_fires

        mock_api.side_effect = Exception("boom")
        asyncio.run(monitor_fires(self._ctx()))  # must not raise


class FireRespondCommandTest(FireDbTestCase):
    """Bare /respond claims the nearest open fire — no id typed."""

    GUID = "aabbccdd11223344aabbccdd11223300"

    def _ctx(self, character, location):
        from amc.command_framework import CommandContext

        ctx = MagicMock(spec=CommandContext)
        ctx.character = character
        ctx.player_info = {"Location": location} if location else {}
        ctx.reply = AsyncMock()
        ctx.announce = AsyncMock()
        ctx.http_client_mod = AsyncMock()
        return ctx

    def test_claims_the_nearest_fire(self):
        from amc.commands.fire import cmd_respond_fire

        async def body():
            character = await self.create_character(8820, self.GUID, name="Responder")
            far = await self.create_incident(fire_id=7, x=200_000.0)
            near = await self.create_incident(fire_id=8, x=10_000.0, y=5_000.0)

            await cmd_respond_fire(self._ctx(character, "X=0 Y=0 Z=0"))

            responder = await FireIncidentResponder.objects.aget(character=character)
            self.assertEqual(responder.incident_id, near.id)
            self.assertNotEqual(responder.incident_id, far.id)
            self.assertTrue(responder.declared)
            self.assertFalse(responder.observed)

        asyncio.run(body())

    def test_no_fire_in_range(self):
        from amc.commands.fire import cmd_respond_fire

        async def body():
            character = await self.create_character(8820, self.GUID, name="Responder")
            await self.create_incident(fire_id=9, x=2_000_000.0)  # 20 km away

            ctx = self._ctx(character, "X=0 Y=0 Z=0")
            await cmd_respond_fire(ctx)

            self.assertFalse(
                await FireIncidentResponder.objects.filter(
                    character=character
                ).aexists()
            )
            ctx.reply.assert_awaited()

        asyncio.run(body())


class FireSalaryUbiTest(FireDbTestCase):
    """The on-duty multiplier rides the existing UBI tick, like police."""

    GUID = "aabb001122334455aabb001122334455"

    def tearDown(self):
        # handout_ubi creates the JobPostingConfig singleton on its own
        # connection, where it survives the test transaction and would make an
        # "empty table" assertion in another module fail with a duplicate key.
        asyncio.run(self._reset_policy())
        super().tearDown()

    async def _reset_policy(self):
        await JobPostingConfig.objects.all().adelete()
        policy = await BankPolicy.objects.filter(pk=1).afirst()
        if policy:
            policy.fire_salary_multiplier = 2
            policy.gov_salary_multiplier = 2
            await policy.asave(
                update_fields=["fire_salary_multiplier", "gov_salary_multiplier"]
            )

    @patch("amc.ubi.get_activity_multiplier", new_callable=AsyncMock, return_value=1.0)
    @patch("amc.ubi.calculate_treasury_multiplier", return_value=1.0)
    @patch("amc.ubi.on_player_profit", new_callable=AsyncMock)
    @patch("amc.ubi.transfer_money", new_callable=AsyncMock)
    @patch("amc.ubi.send_fund_to_player_wallet", new_callable=AsyncMock)
    @patch("amc.ubi.get_players", new_callable=AsyncMock)
    @patch("amc.ubi.get_treasury_fund_balance", new_callable=AsyncMock)
    @patch(
        "amc.ubi.CharacterLocation.batch_get_character_activity",
        new_callable=AsyncMock,
    )
    def test_on_duty_firefighter_earns_fire_department_salary(
        self,
        mock_activity,
        mock_treasury,
        mock_players,
        mock_fund,
        _mock_transfer,
        _mock_profit,
        _mock_scale,
        _mock_activity_scale,
    ):
        from amc.ubi import ACTIVE_GRANT_AMOUNT, handout_ubi

        async def body():
            character = await self.create_character(8802, self.GUID, name="Bakar")
            character.driver_level = 400
            await character.asave(update_fields=["driver_level"])
            await FireDutySession.objects.acreate(character=character)

            policy, _created = await BankPolicy.objects.aget_or_create(pk=1)
            policy.gov_salary_multiplier = 2
            policy.fire_salary_multiplier = 3
            await policy.asave(
                update_fields=["gov_salary_multiplier", "fire_salary_multiplier"]
            )

            mock_treasury.return_value = 10_000_000
            mock_players.return_value = [
                (str(character.player_id), {"character_guid": character.guid})
            ]
            mock_activity.return_value = {character.id: (True, True)}

            await handout_ubi(
                {"http_client": AsyncMock(), "http_client_mod": AsyncMock()}
            )

        asyncio.run(body())

        mock_fund.assert_awaited_once()
        amount, _character, label = mock_fund.await_args.args
        self.assertEqual(label, "Fire Department Salary")
        self.assertEqual(amount, ACTIVE_GRANT_AMOUNT * 3)


class FireSpottingAnnouncementTest(FireDbTestCase):
    """Spotting announcement mints the AMC fire id (precedence 1)."""

    SIGNED_ID = -1173125547
    UNSIGNED_ID = 3121841749
    X, Y, Z = 307931.66, 1111911.30, -20902.95

    def setUp(self):
        super().setUp()
        self.ts = timezone.now().replace(microsecond=0)

    def tearDown(self):
        super().tearDown()
        asyncio.run(ServerLog.objects.all().adelete())

    async def _seed_log(self, text):
        await ServerLog.objects.acreate(
            timestamp=self.ts,
            hostname="amc-peripheral",
            tag="mt-server",
            log_path="/log",
            text=text,
        )

    async def _seed_pair(self, place="Ara"):
        await self._seed_log(f"Large fire spotted. Fire={self.SIGNED_ID}")
        await self._seed_log(
            f"[CHAT] A large fire has been spotted! Near {place} "
            '<mt_link target="WorldMapLocation" '
            f'value="{self.X},{self.Y},{self.Z},100000.00" '
            'closeChatBox="1">(Open Map)</>'
        )

    def test_pair_mints_incident_with_announcement_precedence(self):
        async def body():
            await self._seed_pair()
            incident = await ingest_fire_spotted_announcement(self.ts)
            assert incident is not None
            self.assertEqual(incident.fire_id, self.UNSIGNED_ID)
            self.assertEqual(incident.place, "Ara")
            self.assertEqual(incident.first_source, "announcement")
            self.assertEqual(incident.spotted_at, self.ts)
            self.assertAlmostEqual(incident.x, self.X)
            self.assertAlmostEqual(incident.z, self.Z)
            self.assertEqual(await FireIncident.objects.acount(), 1)

        asyncio.run(body())

    def test_incomplete_pair_mints_nothing(self):
        async def body():
            await self._seed_log(
                "[CHAT] A large fire has been spotted! Near Ara "
                '<mt_link target="WorldMapLocation" '
                'value="1.0,2.0,3.0,100000.00" closeChatBox="1">'
                "(Open Map)</>"
            )
            self.assertIsNone(await ingest_fire_spotted_announcement(self.ts))
            self.assertEqual(await FireIncident.objects.acount(), 0)

        asyncio.run(body())

    def test_existing_poll_incident_gets_annotated_not_duplicated(self):
        async def body():
            existing = await FireIncident.objects.acreate(
                fire_id=self.UNSIGNED_ID,
                x=self.X,
                y=self.Y,
                z=self.Z,
                peak_cells=120,
                first_seen=self.ts - timedelta(minutes=5),
                last_seen=self.ts,
                first_source="poll",
            )
            await self._seed_pair()
            incident = await ingest_fire_spotted_announcement(self.ts)
            assert incident is not None
            self.assertEqual(incident.pk, existing.pk)
            self.assertEqual(incident.first_source, "poll")
            self.assertEqual(incident.place, "Ara")
            self.assertEqual(incident.spotted_at, self.ts)
            self.assertEqual(await FireIncident.objects.acount(), 1)

        asyncio.run(body())

    def test_signed_log_id_normalizes_to_api_uint(self):
        self.assertEqual(normalize_fire_id(self.SIGNED_ID), self.UNSIGNED_ID)
        self.assertEqual(normalize_fire_id(1123306248), 1123306248)

    def test_parse_fire_spotted_chat_extracts_place_and_coords(self):
        parsed = parse_fire_spotted_chat(
            "[CHAT] A large fire has been spotted! Near Ara "
            '<mt_link target="WorldMapLocation" '
            'value="307931.66,1111911.30,-20902.95,100000.00" '
            'closeChatBox="1">(Open Map)</>'
        )
        assert parsed is not None
        self.assertEqual(parsed[0], "Ara")
        self.assertEqual(parsed[1], (307931.66, 1111911.30, -20902.95))
        self.assertIsNone(parse_fire_spotted_chat("hello"))


class FireBoardCommandTest(FireDbTestCase):
    """`/fire` shows the active-fire board; `/fire <id>` claims that fire."""

    GUID = "aabbccdd11223344aabbccdd11223300"

    def _ctx(self, character, location=None):
        from amc.command_framework import CommandContext

        ctx = MagicMock(spec=CommandContext)
        ctx.character = character
        ctx.player_info = {"Location": location} if location else {}
        ctx.reply = AsyncMock()
        ctx.announce = AsyncMock()
        ctx.http_client_mod = AsyncMock()
        return ctx

    def test_board_lists_fires_with_status_size_and_id(self):
        from amc.commands.fire import cmd_fire

        async def body():
            character = await self.create_character(8820, self.GUID, name="Responder")
            near = await self.create_incident(
                fire_id=7, peak_cells=120, x=10_000.0
            )
            far = await self.create_incident(
                fire_id=8, peak_cells=500, x=2_000_000.0
            )
            far.place = "Ara"
            far.spotted_at = timezone.now()
            await far.asave(update_fields=["place", "spotted_at"])
            ctx = self._ctx(character, {"X": 0.0, "Y": 0.0, "Z": 0.0})
            await cmd_fire(ctx)
            return ctx.reply.await_args.args[0], near, far

        text, near, far = asyncio.run(body())
        self.assertIn(f"#{near.id}", text)
        self.assertIn(f"#{far.id}", text)
        self.assertIn("120 cells", text)
        self.assertIn("500 cells", text)
        self.assertIn("Ara", text)
        self.assertIn("Burning", text)
        self.assertIn("Spotted", text)
        self.assertIn("/fire", text)
        # Nearest fire is listed first (the player is at the origin).
        self.assertLess(text.index(f"#{near.id}"), text.index(f"#{far.id}"))

    def test_board_with_no_fires(self):
        from amc.commands.fire import cmd_fire

        async def body():
            character = await self.create_character(8820, self.GUID, name="Responder")
            ctx = self._ctx(character)
            await cmd_fire(ctx)
            return ctx.reply.await_args.args[0]

        text = asyncio.run(body())
        self.assertIn("No fires burning", text)

    def test_fire_id_claims_that_incident(self):
        from amc.commands.fire import cmd_fire

        async def body():
            character = await self.create_character(8820, self.GUID, name="Responder")
            target = await self.create_incident(
                fire_id=7, peak_cells=30, x=500_000.0
            )
            await self.create_incident(fire_id=8, peak_cells=30, x=0.0)
            ctx = self._ctx(character, {"X": 0.0, "Y": 0.0, "Z": 0.0})
            await cmd_fire(ctx, target.id)
            responder = await FireIncidentResponder.objects.aget(character=character)
            return responder, target, ctx

        responder, target, ctx = asyncio.run(body())
        self.assertEqual(responder.incident_id, target.id)
        self.assertTrue(responder.declared)
        ctx.reply.assert_awaited()

    def test_unknown_or_closed_fire_id_replies_error(self):
        from amc.commands.fire import cmd_fire

        async def body():
            character = await self.create_character(8820, self.GUID, name="Responder")
            closed = await self.create_incident(fire_id=7, peak_cells=30)
            closed.closed_at = timezone.now()
            await closed.asave(update_fields=["closed_at"])
            ctx = self._ctx(character, {"X": 0.0, "Y": 0.0, "Z": 0.0})
            await cmd_fire(ctx, closed.id)
            return ctx.reply.await_args.args[0]

        text = asyncio.run(body())
        self.assertIn("No active fire", text)

    def test_status_precedence(self):
        from types import SimpleNamespace

        incident = SimpleNamespace(spotted_at=None)
        self.assertEqual(fire_incident_status(incident), FIRE_STATUS_BURNING)
        incident.spotted_at = timezone.now()
        self.assertEqual(fire_incident_status(incident), FIRE_STATUS_SPOTTED)

        declared = SimpleNamespace(declared=True, observed=False, spray_reported=False)
        observed = SimpleNamespace(declared=False, observed=True, spray_reported=False)
        sprayer = SimpleNamespace(declared=False, observed=False, spray_reported=True)
        self.assertEqual(
            fire_incident_status(incident, [declared]), FIRE_STATUS_RESPONDING
        )
        self.assertEqual(
            fire_incident_status(incident, [observed]), FIRE_STATUS_RESPONDING
        )
        self.assertEqual(
            fire_incident_status(incident, [declared, sprayer]),
            FIRE_STATUS_BEING_SPRAYED,
        )

    def test_location_coords_accepts_dict_and_string(self):
        self.assertEqual(location_coords({"X": 1, "Y": 2, "Z": 3}), (1.0, 2.0, 3.0))
        self.assertEqual(location_coords("X=1 Y=2 Z=3"), (1.0, 2.0, 3.0))
        self.assertIsNone(location_coords(None))
        self.assertIsNone(location_coords({"X": 1}))

    def test_board_includes_leaderboard_and_weekly_top(self):
        from amc.commands.fire import cmd_fire

        async def body():
            ace = await self.create_character(
                8801, "ffee001122334455ffee001122334455", name="Ace"
            )
            rookie = await self.create_character(
                8802, "aabb001122334455aabb001122334455", name="Rookie"
            )
            await Character.objects.filter(pk=ace.pk).aupdate(
                fire_responses=5, fire_cells_extinguished=5_000
            )
            await Character.objects.filter(pk=rookie.pk).aupdate(
                fire_responses=2, fire_cells_extinguished=500
            )
            await FireWeeklyResponse.objects.acreate(
                character=ace,
                week_start=current_week_start(),
                responses=3,
                cells=300,
            )
            ctx = self._ctx(ace)
            await cmd_fire(ctx)
            return ctx.reply.await_args.args[0]

        text = asyncio.run(body())
        self.assertIn("Fire Leaderboard", text)
        self.assertLess(text.index("Ace"), text.index("Rookie"))
        self.assertIn("5 fire", text)
        self.assertIn("Rookie — <Bold>2</> fires", text)
        self.assertNotIn("(FD", text)
        self.assertIn("Your record: 5 fires responded", text)
        self.assertIn("This Week", text)
        self.assertIn("1. Ace — <Bold>3</> fires", text)

    def test_board_without_records_omits_leaderboard(self):
        from amc.commands.fire import cmd_fire

        async def body():
            character = await self.create_character(
                8801, "ffee001122334455ffee001122334455", name="Ace"
            )
            ctx = self._ctx(character)
            await cmd_fire(ctx)
            return ctx.reply.await_args.args[0]

        text = asyncio.run(body())
        self.assertIn("No fires burning right now.", text)
        self.assertNotIn("Fire Leaderboard", text)

    def test_board_shows_place_for_fire_without_announcement(self):
        from amc.commands.fire import cmd_fire

        async def body():
            character = await self.create_character(8820, self.GUID, name="Responder")
            await FirePlaceSample.objects.acreate(
                place="Gapa", x=10_000.0, y=0.0, z=0.0
            )
            incident = await self.create_incident(
                fire_id=7, peak_cells=120, x=10_000.0
            )
            ctx = self._ctx(character, {"X": 0.0, "Y": 0.0, "Z": 0.0})
            await cmd_fire(ctx)
            return ctx.reply.await_args.args[0], incident

        text, incident = asyncio.run(body())
        self.assertIn(f"#{incident.id}", text)
        self.assertIn("Near Gapa", text)

    def test_board_prefers_the_announced_place_over_the_sample(self):
        from amc.commands.fire import cmd_fire

        async def body():
            character = await self.create_character(8820, self.GUID, name="Responder")
            await FirePlaceSample.objects.acreate(
                place="Gapa", x=10_000.0, y=0.0, z=0.0
            )
            incident = await self.create_incident(
                fire_id=7, peak_cells=120, x=10_000.0
            )
            incident.place = "Ara"
            await incident.asave(update_fields=["place"])
            ctx = self._ctx(character)
            await cmd_fire(ctx)
            return ctx.reply.await_args.args[0]

        text = asyncio.run(body())
        self.assertIn("Near Ara", text)
        self.assertNotIn("Near Gapa", text)

    def test_place_lookup_ignores_distant_samples(self):
        from amc.fire_department import place_for_coords

        async def body():
            await FirePlaceSample.objects.acreate(
                place="Gapa", x=0.0, y=0.0, z=0.0
            )
            near = await place_for_coords(100.0, 100.0, 0.0)
            far = await place_for_coords(900_000.0, 0.0, 0.0)
            return near, far

        near, far = asyncio.run(body())
        self.assertEqual(near, "Gapa")
        self.assertEqual(far, "")

    def test_board_shows_fire_duty_state_and_benefits(self):
        from amc.commands.fire import cmd_fire

        async def body():
            character = await self.create_character(8820, self.GUID, name="Responder")
            ctx = self._ctx(character)
            await cmd_fire(ctx)
            off = ctx.reply.await_args.args[0]
            await FireDutySession.objects.acreate(character=character)
            await cmd_fire(ctx)
            on = ctx.reply.await_args.args[0]
            return off, on

        off, on = asyncio.run(body())
        self.assertIn("Fire Duty", off)
        self.assertIn("You are off duty.", off)
        self.assertIn("UBI", off)
        self.assertNotIn("Response reward", off)
        self.assertIn("Type /fireduty to go on duty.", off)
        self.assertIn("Spawn engine: /firetruck (on duty only)", off)
        self.assertIn("You are on duty ([AMC FD]).", on)
        self.assertIn("Type /fireduty to go off duty.", on)
        self.assertIn("Spawn engine: /firetruck", on)
        self.assertNotIn("(on duty only)", on)

    def test_board_puts_fire_duty_above_active_fires(self):
        from amc.commands.fire import cmd_fire

        async def body():
            character = await self.create_character(8820, self.GUID, name="Responder")
            incident = await self.create_incident(
                fire_id=7, peak_cells=120, x=10_000.0
            )
            ctx = self._ctx(character, {"X": 0.0, "Y": 0.0, "Z": 0.0})
            await cmd_fire(ctx)
            return ctx.reply.await_args.args[0], incident.id

        text, incident_id = asyncio.run(body())
        self.assertLess(text.index("Fire Duty"), text.index("Active Fires"))
        self.assertLess(text.index("Active Fires"), text.index(f"#{incident_id}"))

    def test_duty_confirmation_shows_rank_badge_and_next_milestone(self):
        """Ranks are recognition only: /fireduty shows the badge and next milestone."""
        from amc.commands.fire import cmd_fireduty

        async def body():
            character = await self.create_character(8820, self.GUID, name="Responder")
            await Character.objects.filter(pk=character.pk).aupdate(
                fire_cells_extinguished=60_000
            )
            character.fire_cells_extinguished = 60_000
            ctx = self._ctx(character)
            await cmd_fireduty(ctx)
            return ctx.reply.await_args.args[0], ctx.announce.await_args.args[0]

        text, announcement = asyncio.run(body())
        self.assertIn("Cells extinguished: 60,000", text)
        self.assertIn("[AMC FD SGT]", text)
        self.assertIn("Rank: SGT — next LT at 150,000 cells", text)
        self.assertIn("[AMC FD SGT]", announcement)

    def test_duty_confirmation_without_rank_points_at_first_milestone(self):
        from amc.commands.fire import cmd_fireduty

        async def body():
            character = await self.create_character(8820, self.GUID, name="Responder")
            await Character.objects.filter(pk=character.pk).aupdate(
                fire_cells_extinguished=1_086
            )
            character.fire_cells_extinguished = 1_086
            ctx = self._ctx(character)
            await cmd_fireduty(ctx)
            return ctx.reply.await_args.args[0]

        text = asyncio.run(body())
        self.assertIn("Cells extinguished: 1,086", text)
        self.assertIn("Next rank: SGT at 50,000 cells", text)
        self.assertNotIn("Rank: SGT", text)
        self.assertNotIn("FD2", text)

    def test_board_badge_carries_the_earned_rank_on_duty(self):
        from amc.commands.fire import cmd_fire

        async def body():
            character = await self.create_character(8820, self.GUID, name="Responder")
            await Character.objects.filter(pk=character.pk).aupdate(
                fire_cells_extinguished=300_000
            )
            character.fire_cells_extinguished = 300_000
            await FireDutySession.objects.acreate(character=character)
            ctx = self._ctx(character)
            await cmd_fire(ctx)
            return ctx.reply.await_args.args[0]

        text = asyncio.run(body())
        self.assertIn("You are on duty ([AMC FD CPT]).", text)

    def test_board_lists_players_spraying_each_fire(self):
        """Water-spray detection names who is on which fire; presence alone does not."""

        from amc.commands.fire import cmd_fire

        async def body():
            character = await self.create_character(8820, self.GUID, name="Responder")
            sprayer = await self.create_character(
                8821, "aabbccdd11223344aabbccdd11223301", name="Yuyou"
            )
            watcher = await self.create_character(
                8822, "aabbccdd11223344aabbccdd11223302", name="Bystander"
            )
            incident = await self.create_incident(
                fire_id=7, peak_cells=120, x=10_000.0
            )
            now = timezone.now()
            await FireIncidentResponder.objects.acreate(
                incident=incident,
                character=sprayer,
                first_seen=now,
                last_seen=now,
                observed=True,
                spray_reported=True,
            )
            await FireIncidentResponder.objects.acreate(
                incident=incident,
                character=watcher,
                first_seen=now,
                last_seen=now,
                observed=True,
            )
            ctx = self._ctx(character, {"X": 0.0, "Y": 0.0, "Z": 0.0})
            await cmd_fire(ctx)
            return ctx.reply.await_args.args[0]

        text = asyncio.run(body())
        self.assertIn("Spraying: Yuyou", text)
        self.assertNotIn("Bystander", text)

    def test_board_intro_explains_respond_and_duty(self):
        from amc.commands.fire import cmd_fire

        async def body():
            character = await self.create_character(8820, self.GUID, name="Responder")
            await self.create_incident(fire_id=7, peak_cells=120, x=10_000.0)
            ctx = self._ctx(character, {"X": 0.0, "Y": 0.0, "Z": 0.0})
            await cmd_fire(ctx)
            return ctx.reply.await_args.args[0]

        text = asyncio.run(body())
        self.assertIn("Fire Department", text)
        self.assertIn("/fire <id>", text)
        self.assertIn("/fireduty", text)
        self.assertIn("0.1 km away", text)

    def test_board_markup_never_nests_tags(self):
        """Game popup markup cannot nest: every <Tag> must close with </>."""
        from amc.commands.fire import cmd_fire

        async def body():
            character = await self.create_character(8820, self.GUID, name="Responder")
            await Character.objects.filter(pk=character.pk).aupdate(
                fire_responses=3, fire_cells_extinguished=3_000
            )
            await FireWeeklyResponse.objects.acreate(
                character=character,
                week_start=current_week_start(),
                responses=2,
                cells=200,
            )
            await self.create_incident(fire_id=7, peak_cells=120, x=10_000.0)
            ctx = self._ctx(character, {"X": 0.0, "Y": 0.0, "Z": 0.0})
            await cmd_fire(ctx)
            return ctx.reply.await_args.args[0]

        text = asyncio.run(body())
        tag = re.compile(
            r"<(?:Title|Bold|Small|Highlight|Money|Secondary|Warning|Announce)>|</>"
        )
        for line in text.splitlines():
            opened = False
            for token in tag.findall(line):
                if token == "</>":
                    opened = False
                else:
                    self.assertFalse(opened, f"nested tag on line: {line}")
                    opened = True
            self.assertFalse(opened, f"unclosed tag on line: {line}")


class FireWeeklyAwardTest(FireDbTestCase):
    """Separate 1-week counter -> weekly top-3 bonus payout."""

    GUID = "ffee001122334455ffee001122334455"

    def test_weekly_counter_accumulates_per_week(self):
        from amc.fire_department import _credit_weekly_response

        async def body():
            character = await self.create_character(8801, self.GUID)
            week = date(2026, 1, 5)
            await _credit_weekly_response(character, week, 60)
            await _credit_weekly_response(character, week, 40)
            await _credit_weekly_response(character, date(2026, 1, 12), 90)
            return character

        character = asyncio.run(body())
        first = FireWeeklyResponse.objects.get(
            character=character, week_start=date(2026, 1, 5)
        )
        second = FireWeeklyResponse.objects.get(
            character=character, week_start=date(2026, 1, 12)
        )
        self.assertEqual(first.responses, 2)
        self.assertEqual(first.cells, 100)
        self.assertEqual(second.responses, 1)
        self.assertEqual(second.cells, 90)

    @patch("amc.fire_department.on_player_profit", new_callable=AsyncMock)
    @patch("amc.fire_department.transfer_money", new_callable=AsyncMock)
    @patch("amc.fire_department.send_fund_to_player_wallet", new_callable=AsyncMock)
    def test_awards_top_three_for_last_week(self, mock_fund, mock_transfer, _mock_profit):
        async def body():
            chars = [
                await self.create_character(
                    uid, guid, name=f"Firefighter{i}"
                )
                for i, (uid, guid) in enumerate(zip(PLAYED_IDS, TEST_GUIDS))
            ]
            last_week = date(2026, 1, 5)
            for char, count in zip(chars, [5, 4, 3, 1]):
                await FireWeeklyResponse.objects.acreate(
                    character=char,
                    week_start=last_week,
                    responses=count,
                    cells=count * 100,
                )
            # Current week must not be paid early.
            await FireWeeklyResponse.objects.acreate(
                character=chars[0],
                week_start=date(2026, 1, 12),
                responses=9,
            )
            now = timezone.make_aware(datetime(2026, 1, 12, 0, 5))
            paid = await award_weekly_fire_responders(
                now=now,
                http_client=AsyncMock(),
                http_client_mod=AsyncMock(),
            )
            return paid, chars

        paid, chars = asyncio.run(body())
        self.assertEqual(
            [(character.name, rank, amount) for character, rank, amount in paid],
            [
                ("Firefighter0", 1, 80_000),
                ("Firefighter1", 2, 60_000),
                ("Firefighter2", 3, 40_000),
                ("Firefighter3", 4, 10_000),
            ],
        )
        self.assertEqual(mock_fund.await_count, 4)
        self.assertEqual(mock_transfer.await_count, 4)

        last_week = date(2026, 1, 5)
        top = FireWeeklyResponse.objects.get(
            character=chars[0], week_start=last_week
        )
        self.assertEqual(top.awarded_rank, 1)
        self.assertEqual(top.awarded_amount, 80_000)
        fourth = FireWeeklyResponse.objects.get(
            character=chars[3], week_start=last_week
        )
        self.assertEqual(fourth.awarded_rank, 4)
        self.assertEqual(fourth.awarded_amount, 10_000)
        current = FireWeeklyResponse.objects.get(
            character=chars[0], week_start=date(2026, 1, 12)
        )
        self.assertIsNone(current.awarded_rank)

    @patch("amc.fire_department.on_player_profit", new_callable=AsyncMock)
    @patch("amc.fire_department.transfer_money", new_callable=AsyncMock)
    @patch("amc.fire_department.send_fund_to_player_wallet", new_callable=AsyncMock)
    def test_rest_bonus_zero_pays_only_top_three(
        self, mock_fund, _mock_transfer, _mock_profit
    ):
        """Rest bonus 0 switches the participation payout off."""
        async def body():
            chars = [
                await self.create_character(uid, guid, name=f"Firefighter{i}")
                for i, (uid, guid) in enumerate(zip(PLAYED_IDS[:4], TEST_GUIDS[:4]))
            ]
            for char, count in zip(chars, [5, 4, 3, 1]):
                await FireWeeklyResponse.objects.acreate(
                    character=char,
                    week_start=date(2026, 1, 5),
                    responses=count,
                    cells=count * 100,
                )
            policy, _ = await BankPolicy.objects.aget_or_create(pk=1)
            policy.fire_weekly_bonus_rest = 0
            await policy.asave(update_fields=["fire_weekly_bonus_rest"])
            try:
                paid = await award_weekly_fire_responders(
                    now=timezone.make_aware(datetime(2026, 1, 12, 0, 5)),
                    http_client=AsyncMock(),
                    http_client_mod=AsyncMock(),
                )
            finally:
                policy.fire_weekly_bonus_rest = 10_000
                await policy.asave(update_fields=["fire_weekly_bonus_rest"])
            return paid, chars

        paid, chars = asyncio.run(body())
        self.assertEqual([rank for _character, rank, _amount in paid], [1, 2, 3])
        fourth = FireWeeklyResponse.objects.get(
            character=chars[3], week_start=date(2026, 1, 5)
        )
        self.assertIsNone(fourth.awarded_rank)

    @patch("amc.fire_department.on_player_profit", new_callable=AsyncMock)
    @patch("amc.fire_department.transfer_money", new_callable=AsyncMock)
    @patch("amc.fire_department.send_fund_to_player_wallet", new_callable=AsyncMock)
    def test_award_is_idempotent(self, mock_fund, _mock_transfer, _mock_profit):
        async def body():
            character = await self.create_character(8801, self.GUID)
            await FireWeeklyResponse.objects.acreate(
                character=character,
                week_start=date(2026, 1, 5),
                responses=4,
                cells=400,
            )
            now = timezone.make_aware(datetime(2026, 1, 12, 0, 5))
            first = await award_weekly_fire_responders(
                now=now, http_client=AsyncMock(), http_client_mod=AsyncMock()
            )
            second = await award_weekly_fire_responders(
                now=now, http_client=AsyncMock(), http_client_mod=AsyncMock()
            )
            return first, second

        first, second = asyncio.run(body())
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        self.assertEqual(mock_fund.await_count, 1)
