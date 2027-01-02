"""Tests for the Police Department response ledger + weekly bonus.

Same shape as ``test_fire_department.py``: DB fixtures are created inside the
coroutine with the async ORM and cleaned up explicitly in ``tearDown``.
"""

import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from django.test import TestCase
from django.utils import timezone

from amc.fire_department import current_week_start
from amc.models import (
    Character,
    Player,
    PolicePatrolLog,
    PolicePenaltyLog,
    PoliceResponse,
    PoliceSession,
    PoliceWeeklyResponse,
)
from amc.police_duty import (
    PATROL_DEDUPE_HOURS,
    award_weekly_police_responders,
    credit_police_response,
)
from amc_finance.models import BankPolicy

PLAYED_IDS = (8901, 8902, 8910, 8920)
TEST_GUIDS = (
    "ffee001122334455ffee001122334456",
    "aabb001122334455aabb001122334456",
    "1234aabbccdd00112233aabbccdd0012",
    "aabbccdd11223344aabbccdd11223303",
)


class PoliceDutyDbTestCase(TestCase):
    async def create_character(self, unique_id, guid, name="Officer", level=100):
        player = await Player.objects.acreate(unique_id=unique_id)
        return await Character.objects.acreate(
            player=player, name=name, guid=guid, driver_level=level
        )

    async def start_duty(self, character, started_at=None):
        session = await PoliceSession.objects.acreate(character=character)
        if started_at is not None:
            await PoliceSession.objects.filter(pk=session.pk).aupdate(
                started_at=started_at
            )
            session.started_at = started_at
        return session

    def tearDown(self):
        asyncio.run(self._cleanup())

    async def _cleanup(self):
        await PoliceResponse.objects.all().adelete()
        await PoliceWeeklyResponse.objects.all().adelete()
        await PolicePatrolLog.objects.all().adelete()
        await PolicePenaltyLog.objects.all().adelete()
        await PoliceSession.objects.all().adelete()
        await Character.objects.filter(guid__in=TEST_GUIDS).adelete()
        await Player.objects.filter(unique_id__in=PLAYED_IDS).adelete()


class PoliceResponseCreditTest(PoliceDutyDbTestCase):
    GUID = TEST_GUIDS[0]

    def test_off_duty_arrival_not_credited(self):
        async def body():
            character = await self.create_character(8901, self.GUID)
            credited = await credit_police_response(
                character,
                PoliceResponse.Kind.PATROL,
                patrol_point_id=7,
            )
            return credited, character

        credited, character = asyncio.run(body())
        self.assertFalse(credited)
        self.assertEqual(PoliceResponse.objects.count(), 0)
        character.refresh_from_db()
        self.assertEqual(character.police_responses, 0)

    def test_on_duty_patrol_arrival_credits_once(self):
        async def body():
            character = await self.create_character(8901, self.GUID)
            await self.start_duty(character)
            return await credit_police_response(
                character,
                PoliceResponse.Kind.PATROL,
                patrol_point_id=7,
                source_id=1,
            )

        self.assertTrue(asyncio.run(body()))
        self.assertEqual(PoliceResponse.objects.count(), 1)
        character = Character.objects.get(guid=self.GUID)
        self.assertEqual(character.police_responses, 1)
        week = PoliceWeeklyResponse.objects.get(character=character)
        self.assertEqual(week.responses, 1)
        self.assertEqual(week.week_start, current_week_start())

    def test_same_patrol_point_deduped_within_window(self):
        async def body():
            character = await self.create_character(8901, self.GUID)
            await self.start_duty(character)
            first = await credit_police_response(
                character, PoliceResponse.Kind.PATROL, patrol_point_id=7
            )
            second = await credit_police_response(
                character, PoliceResponse.Kind.PATROL, patrol_point_id=7
            )
            other_point = await credit_police_response(
                character, PoliceResponse.Kind.PATROL, patrol_point_id=8
            )
            return first, second, other_point

        first, second, other_point = asyncio.run(body())
        self.assertTrue(first)
        self.assertFalse(second)
        self.assertTrue(other_point)
        self.assertEqual(PoliceResponse.objects.count(), 2)

    def test_same_patrol_point_credits_again_after_window(self):
        async def body():
            character = await self.create_character(8901, self.GUID)
            now = timezone.now()
            await self.start_duty(character, started_at=now - timedelta(hours=48))
            first = await credit_police_response(
                character,
                PoliceResponse.Kind.PATROL,
                patrol_point_id=7,
                moment=now - timedelta(hours=PATROL_DEDUPE_HOURS + 1),
            )
            second = await credit_police_response(
                character,
                PoliceResponse.Kind.PATROL,
                patrol_point_id=7,
                moment=now,
            )
            return first, second

        first, second = asyncio.run(body())
        self.assertTrue(first)
        self.assertTrue(second)
        self.assertEqual(PoliceResponse.objects.count(), 2)

    def test_pullover_credits_each_time(self):
        async def body():
            character = await self.create_character(8901, self.GUID)
            await self.start_duty(character)
            a = await credit_police_response(
                character, PoliceResponse.Kind.PULLOVER, source_id=1
            )
            b = await credit_police_response(
                character, PoliceResponse.Kind.PULLOVER, source_id=2
            )
            return a, b

        a, b = asyncio.run(body())
        self.assertTrue(a)
        self.assertTrue(b)
        self.assertEqual(PoliceResponse.objects.count(), 2)
        character = Character.objects.get(guid=self.GUID)
        self.assertEqual(character.police_responses, 2)


class PoliceHandlerWiringTest(PoliceDutyDbTestCase):
    GUID = TEST_GUIDS[1]

    def _event(self, data, timestamp=None):
        return {
            "timestamp": (timestamp or timezone.now()).timestamp(),
            "data": data,
        }

    def test_patrol_handler_credits_only_on_duty(self):
        from amc.handlers.police import handle_patrol_arrived

        async def body():
            character = await self.create_character(8902, self.GUID)
            player = character.player
            ctx = SimpleNamespace(http_client_mod=None, http_client=None)
            # off duty first
            await handle_patrol_arrived(
                self._event({"PatrolPointId": 3}), player, character, ctx
            )
            await self.start_duty(character)
            await handle_patrol_arrived(
                self._event({"PatrolPointId": 4}), player, character, ctx
            )

        asyncio.run(body())
        self.assertEqual(PolicePatrolLog.objects.count(), 2)
        self.assertEqual(PoliceResponse.objects.count(), 1)

    def test_pullover_handler_skips_warning_ai_and_off_duty(self):
        from amc.handlers.police import handle_police_penalty

        other_guid = TEST_GUIDS[2]

        async def body():
            officer = await self.create_character(8902, self.GUID, name="Officer")
            suspect = await self.create_character(8910, other_guid, name="Suspect")
            ctx = SimpleNamespace(
                http_client=None, http_client_mod=None, player_location=None
            )
            # warning-only never credits (early return)
            await handle_police_penalty(
                self._event(
                    {
                        "bWarningOnly": True,
                        "SuspectCharacter": {"CharacterGuid": other_guid},
                    }
                ),
                officer.player,
                officer,
                ctx,
            )
            # AI self-pullover (caller == suspect) never credits an officer
            await handle_police_penalty(
                self._event(
                    {
                        "bWarningOnly": False,
                        "SuspectCharacter": {"CharacterGuid": suspect.guid},
                    }
                ),
                suspect.player,
                suspect,
                ctx,
            )
            # off-duty human officer never credits
            await handle_police_penalty(
                self._event(
                    {
                        "bWarningOnly": False,
                        "SuspectCharacter": {"CharacterGuid": other_guid},
                    }
                ),
                officer.player,
                officer,
                ctx,
            )
            # on-duty human officer credits
            await self.start_duty(officer)
            await handle_police_penalty(
                self._event(
                    {
                        "bWarningOnly": False,
                        "SuspectCharacter": {"CharacterGuid": other_guid},
                    }
                ),
                officer.player,
                officer,
                ctx,
            )

        asyncio.run(body())
        self.assertEqual(PolicePenaltyLog.objects.count(), 4)
        self.assertEqual(PoliceResponse.objects.count(), 1)
        response = PoliceResponse.objects.first()
        self.assertEqual(response.kind, PoliceResponse.Kind.PULLOVER)


class PoliceWeeklyAwardTest(PoliceDutyDbTestCase):
    @patch("amc.police_duty.on_player_profit", new_callable=AsyncMock)
    @patch("amc.police_duty.transfer_money", new_callable=AsyncMock)
    @patch("amc.police_duty.send_fund_to_player_wallet", new_callable=AsyncMock)
    def test_awards_top_three_and_rest_idempotently(
        self, mock_fund, mock_transfer, _mock_profit
    ):
        async def body():
            chars = [
                await self.create_character(uid, guid, name=f"Officer{i}")
                for i, (uid, guid) in enumerate(zip(PLAYED_IDS, TEST_GUIDS))
            ]
            last_week = date(2026, 1, 5)
            for character, count in zip(chars, [5, 4, 3, 1]):
                await PoliceWeeklyResponse.objects.acreate(
                    character=character, week_start=last_week, responses=count
                )
            now = timezone.make_aware(datetime(2026, 1, 12, 0, 6))
            first = await award_weekly_police_responders(
                now=now, http_client=AsyncMock(), http_client_mod=AsyncMock()
            )
            second = await award_weekly_police_responders(
                now=now, http_client=AsyncMock(), http_client_mod=AsyncMock()
            )
            return first, second, chars

        first, second, chars = asyncio.run(body())
        self.assertEqual(
            [(c.name, rank, amount) for c, rank, amount in first],
            [
                ("Officer0", 1, 80_000),
                ("Officer1", 2, 60_000),
                ("Officer2", 3, 40_000),
                ("Officer3", 4, 10_000),
            ],
        )
        self.assertEqual(second, [])
        self.assertEqual(mock_fund.await_count, 4)
        self.assertEqual(mock_transfer.await_count, 4)

    @patch("amc.police_duty.on_player_profit", new_callable=AsyncMock)
    @patch("amc.police_duty.transfer_money", new_callable=AsyncMock)
    @patch("amc.police_duty.send_fund_to_player_wallet", new_callable=AsyncMock)
    def test_zero_bonus_disables_payment(self, mock_fund, mock_transfer, _mock_profit):
        async def body():
            character = await self.create_character(8920, TEST_GUIDS[0])
            await PoliceWeeklyResponse.objects.acreate(
                character=character, week_start=date(2026, 1, 5), responses=2
            )
            policy, _ = await BankPolicy.objects.aget_or_create(pk=1)
            original = policy.police_weekly_bonus_1
            policy.police_weekly_bonus_1 = 0
            await policy.asave(update_fields=["police_weekly_bonus_1"])
            try:
                now = timezone.make_aware(datetime(2026, 1, 12, 0, 6))
                paid = await award_weekly_police_responders(
                    now=now, http_client=AsyncMock(), http_client_mod=AsyncMock()
                )
            finally:
                # BankPolicy is a singleton row shared by every test — restore it.
                await BankPolicy.objects.filter(pk=1).aupdate(
                    police_weekly_bonus_1=original
                )
            return paid

        paid = asyncio.run(body())
        self.assertEqual(paid, [])
        self.assertEqual(mock_fund.await_count, 0)
        self.assertEqual(mock_transfer.await_count, 0)


class PolicePatrolBoardCommandTest(PoliceDutyDbTestCase):
    GUID = TEST_GUIDS[1]

    def _ctx(self, character=None):
        from amc.command_framework import CommandContext

        ctx = MagicMock(spec=CommandContext)
        ctx.character = character
        ctx.player_info = {}
        ctx.reply = AsyncMock()
        ctx.announce = AsyncMock()
        ctx.http_client_mod = AsyncMock()
        return ctx

    def test_patrol_board_renders(self):
        from amc.commands.police import cmd_patrol

        async def body():
            character = await self.create_character(8902, self.GUID, name="Officer")
            await self.start_duty(character)
            character.police_responses = 1
            await character.asave(update_fields=["police_responses"])
            await PoliceResponse.objects.acreate(
                character=character,
                kind=PoliceResponse.Kind.PATROL,
                patrol_point_id=1,
            )
            await PoliceWeeklyResponse.objects.acreate(
                character=character,
                week_start=current_week_start(),
                responses=3,
            )
            ctx = self._ctx(character)
            await cmd_patrol(ctx)
            return ctx.reply.await_args.args[0]

        text = asyncio.run(body())
        self.assertIn("Police Department", text)
        self.assertIn("Officer", text)
        self.assertIn("/police", text)
