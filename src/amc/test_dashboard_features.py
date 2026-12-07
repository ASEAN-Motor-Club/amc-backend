"""Dashboard feature endpoints: integration and pure-logic tests.

Async ORM writes commit outside TestCase rollback, so every fixture PK is
tracked and deleted children-first in tearDown. Tests are sync ``def`` that
drive one ``asyncio.run`` coroutine each (strict pytest-asyncio safe).
"""

import asyncio
import importlib
from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from typing import Any, cast
from unittest.mock import patch
from uuid import uuid4

from django.contrib.gis.geos import Point
from django.test import TestCase
from django.utils import timezone
from ninja.testing import TestAsyncClient

from amc.api.dashboard_routes import (
    BANGKOK,
    MAX_DAYS,
    MAX_LIMIT,
    WEB_PANEL,
    _clamp,
    _month_keys,
)
from amc.enums import CargoKey
from amc.login_reward import MAX_REWARD, reward_amount_for_streak
from amc.models import (
    Cargo,
    Character,
    Delivery,
    DeliveryJob,
    DeliveryPoint,
    GovContributionLog,
)
from amc.player_tags import LOGIN_STREAK_TAG_MIN
from amc.test_dashboard_helpers import DashboardFixtures, signed_token
from amc_finance.models import Account, BankPolicy, JournalEntry, LedgerEntry

MODULE = importlib.import_module("amc.api.dashboard_routes")
MUTATING_COMMANDS = {
    "/withdraw",
    "/donate",
    "/loan",
    "/repay_loan",
    "/set_saving_rate",
    "/tp",
    "/tpa",
}


class FeatureFixtures(DashboardFixtures):
    """Tracks every row the async tests write, including child rows."""

    def __init__(self) -> None:
        super().__init__()
        self.deliveries: list[int] = []
        self.jobs: list[int] = []
        self.gov_logs: list[int] = []
        self.points: list[str] = []
        self.accounts: list[int] = []
        self.journals: list[int] = []
        self.ledger: list[int] = []
        self.bank_policy_rate: Decimal | None = None

    async def add_delivery(self, **kwargs) -> Delivery:
        row = await Delivery.objects.acreate(**kwargs)
        self.deliveries.append(row.pk)
        return row

    async def add_job(self, **kwargs) -> DeliveryJob:
        row = await DeliveryJob.objects.acreate(**kwargs)
        self.jobs.append(row.pk)
        return row

    async def add_gov_log(self, **kwargs) -> GovContributionLog:
        row = await GovContributionLog.objects.acreate(**kwargs)
        self.gov_logs.append(row.pk)
        return row

    async def add_point(self, name: str) -> DeliveryPoint:
        point = await DeliveryPoint.objects.acreate(
            guid=uuid4().hex[:16], name=name, coord=Point(0, 0, 0, srid=3857)
        )
        self.points.append(point.guid)
        return point

    async def add_account(self, character, balance: int) -> Account:
        account = await Account.objects.acreate(
            character=character,
            book=Account.Book.BANK,
            account_type=Account.AccountType.LIABILITY,
            name="Checking Account",
            balance=Decimal(balance),
        )
        self.accounts.append(account.pk)
        return account

    async def add_ledger(
        self,
        account,
        description: str,
        amount: int,
        *,
        entry_date: date | None = None,
        created_at: datetime | None = None,
    ) -> JournalEntry:
        journal = await JournalEntry.objects.acreate(
            date=entry_date or date.today(), description=description
        )
        if created_at is not None:
            await JournalEntry.objects.filter(pk=journal.pk).aupdate(
                created_at=created_at
            )
        self.journals.append(journal.pk)
        entry = await LedgerEntry.objects.acreate(
            journal_entry=journal,
            account=account,
            credit=Decimal(amount) if amount > 0 else Decimal(0),
            debit=Decimal(-amount) if amount < 0 else Decimal(0),
        )
        self.ledger.append(entry.pk)
        return journal

    async def set_bank_rate(self, rate: str) -> None:
        policy, _ = await BankPolicy.objects.aupdate_or_create(
            pk=1, defaults={"daily_interest_rate": Decimal(rate)}
        )
        self.bank_policy_rate = policy.daily_interest_rate

    async def cleanup(self) -> None:
        # Children before parents; bank helpers may create accounts we did not
        # explicitly track, so sweep the tracked characters' accounts too.
        if self.ledger:
            await LedgerEntry.objects.filter(pk__in=self.ledger).adelete()
        if self.journals:
            await JournalEntry.objects.filter(pk__in=self.journals).adelete()
        if self.deliveries:
            await Delivery.objects.filter(pk__in=self.deliveries).adelete()
        if self.gov_logs:
            await GovContributionLog.objects.filter(pk__in=self.gov_logs).adelete()
        if self.jobs:
            await DeliveryJob.objects.filter(pk__in=self.jobs).adelete()
        if self.points:
            await DeliveryPoint.objects.filter(guid__in=self.points).adelete()
        account_ids = set(self.accounts)
        if self.tracked_characters:
            account_ids.update(
                [
                    row["id"]
                    async for row in Account.objects.filter(
                        character_id__in=self.tracked_characters
                    ).values("id")
                ]
            )
        if account_ids:
            await Account.objects.filter(pk__in=account_ids).adelete()
        if self.bank_policy_rate is not None:
            await BankPolicy.objects.filter(pk=1).aupdate(
                daily_interest_rate=Decimal("0.022")
            )
        await super().cleanup()


class DashboardFeatureTests(TestCase):
    """BANK-I / DEL-I / JOB-I / GOV-I / OVW-I / CMD-I endpoint contracts."""

    def setUp(self) -> None:
        self.client = TestAsyncClient(MODULE.dashboard_router)
        self.fixtures = FeatureFixtures()

    def tearDown(self) -> None:
        asyncio.run(self.fixtures.cleanup())

    async def _get(self, path: str, player, *, member: bool = True):
        token = signed_token(
            player,
            member=member,
            discord_user={"id": str(player.discord_user_id), "username": "tester"},
        )
        return await cast(
            Any, self.client.get(path, headers={"Authorization": f"Bearer {token}"})
        )

    async def _member(self, names=("Alpha", "Beta")):
        return await self.fixtures.make_member(character_names=list(names))

    async def _other(self, names=("Canary",)):
        return await self.fixtures.make_other_player(character_names=list(names))

    # --- Character resolution --------------------------------------------

    def test_ch_api_00_resolve_character_ownership_and_fallback(self):
        """CH-API-00/CH-ID-01: only own GUIDs resolve; None -> lowest-id GUID char."""
        own, foreign, unknown, fallback, alpha_guid, beta_guid = asyncio.run(
            self._resolve_character_body()
        )
        self.assertEqual(own.guid, beta_guid)
        self.assertIsNone(foreign)
        self.assertIsNone(unknown)
        self.assertEqual(fallback.guid, alpha_guid)

    async def _resolve_character_body(self):
        player = await self._member()
        other = await self._other()
        alpha = await Character.objects.aget(player=player, name="Alpha")
        beta = await Character.objects.aget(player=player, name="Beta")
        canary = await Character.objects.aget(player=other, name="Canary")
        resolve = MODULE._resolve_character_by_guid
        return (
            await resolve(player, beta.guid),
            await resolve(player, canary.guid),
            await resolve(player, "NO-SUCH-GUID"),
            await resolve(player, None),
            alpha.guid,
            beta.guid,
        )

    # --- Bank -------------------------------------------------------------

    def test_bank_own_balance_and_ledger(self):
        """BANK-U-01/02 + BANK-I-01: values come from the shared helpers."""
        response = asyncio.run(self._bank_body())
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["balance"], 12345)
        self.assertEqual(data["ledger"][0]["description"], "Recent credit")
        self.assertEqual(data["ledger"][0]["amount"], 100)
        self.assertEqual(data["ledger"][1]["amount"], -50)
        self.assertEqual(data["credit_label"], "Good")
        self.assertLessEqual(len(data["ledger"]), 10)

    async def _bank_body(self):
        player = await self._member()
        character = await Character.objects.aget(player=player, name="Alpha")
        account = await self.fixtures.add_account(character, 12345)
        await self.fixtures.add_ledger(account, "Older debit", -50)
        await self.fixtures.add_ledger(account, "Recent credit", 100)
        character.credit_score = 120
        await character.asave(update_fields=["credit_score"])
        from amc_finance.loans import get_credit_score_label

        self.assertEqual(get_credit_score_label(120), "Good")
        return await self._get("/bank", player)

    def test_bank_includes_repayment_rate_and_reject_ubi(self):
        """W0: /bank exposes repayment_rate and reject_ubi defaults and values."""
        default_resp, updated_resp = asyncio.run(self._bank_repayment_ubi_body())
        self.assertEqual(default_resp.status_code, 200)
        default_data = default_resp.json()
        self.assertEqual(default_data["repayment_rate"], 0.0)
        self.assertFalse(default_data["reject_ubi"])

        self.assertEqual(updated_resp.status_code, 200)
        updated_data = updated_resp.json()
        self.assertAlmostEqual(updated_data["repayment_rate"], 0.25)
        self.assertTrue(updated_data["reject_ubi"])

    async def _bank_repayment_ubi_body(self):
        from decimal import Decimal

        player = await self._member()
        character = await Character.objects.aget(player=player, name="Alpha")
        default_resp = await self._get(
            f"/bank?character_guid={character.guid}", player
        )
        character.loan_repayment_rate = Decimal("0.25")
        character.reject_ubi = True
        await character.asave(update_fields=["loan_repayment_rate", "reject_ubi"])
        updated_resp = await self._get(
            f"/bank?character_guid={character.guid}", player
        )
        return default_resp, updated_resp

    def test_bank_other_players_ledger_absent(self):
        """BANK-I-02: another player's ledger rows never reach this response."""
        response = asyncio.run(self._bank_other_body())
        data = response.json()
        self.assertEqual(response.status_code, 200)
        descriptions = [row["description"] for row in data["ledger"]]
        self.assertIn("Own credit", descriptions)
        self.assertNotIn("Canary secret", descriptions)

    async def _bank_other_body(self):
        player = await self._member()
        other = await self._other()
        own_char = await Character.objects.aget(player=player, name="Alpha")
        other_char = await Character.objects.aget(player=other, name="Canary")
        own_account = await self.fixtures.add_account(own_char, 500)
        other_account = await self.fixtures.add_account(other_char, 99999)
        await self.fixtures.add_ledger(own_account, "Own credit", 10)
        await self.fixtures.add_ledger(other_account, "Canary secret", 99999)
        return await self._get("/bank", player)

    def test_bank_npl_null_when_no_loan(self):
        """BANK-U-03: no qualifying loan account means no NPL block."""
        response = asyncio.run(self._bank_npl_body())
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["npl"])

    async def _bank_npl_body(self):
        player = await self._member()
        char = await Character.objects.aget(player=player, name="Alpha")
        await self.fixtures.add_account(char, 100)
        return await self._get("/bank", player)

    def test_bank_interest_rate_is_live_policy(self):
        """BANK-I-03: the value is read from BankPolicy, never 2.2% copy."""
        response = asyncio.run(self._bank_rate_body())
        self.assertEqual(response.status_code, 200)
        self.assertAlmostEqual(response.json()["interest_rate"], 0.037)

    async def _bank_rate_body(self):
        player = await self._member()
        await self.fixtures.set_bank_rate("0.037000")
        return await self._get("/bank", player)

    def test_bank_guard_denies_non_member(self):
        """BANK-I-04: the shared guard protects every new endpoint."""
        response = asyncio.run(self._bank_guard_body())
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {"error": "not_member"})

    async def _bank_guard_body(self):
        player = await self._member()
        return await self._get("/bank", player, member=False)

    def test_ch_api_01_bank_selects_second_character(self):
        """CH-API-01/CH-ID-01: an explicit own GUID swaps bank values and context."""
        response, beta_guid = asyncio.run(self._bank_second_character_body())
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["character_guid"], beta_guid)
        self.assertEqual(data["character_name"], "Beta")
        self.assertEqual(data["balance"], 22222)
        self.assertEqual(data["credit_score"], 120)
        descriptions = [row["description"] for row in data["ledger"]]
        self.assertIn("Beta ledger", descriptions)
        self.assertNotIn("Alpha canary", descriptions)

    async def _bank_second_character_body(self):
        player = await self._member()
        alpha = await Character.objects.aget(player=player, name="Alpha")
        beta = await Character.objects.aget(player=player, name="Beta")
        alpha_account = await self.fixtures.add_account(alpha, 111)
        beta_account = await self.fixtures.add_account(beta, 22222)
        await self.fixtures.add_ledger(alpha_account, "Alpha canary", 111)
        await self.fixtures.add_ledger(beta_account, "Beta ledger", 22222)
        alpha.credit_score = 50
        await alpha.asave(update_fields=["credit_score"])
        beta.credit_score = 120
        await beta.asave(update_fields=["credit_score"])
        response = await self._get(f"/bank?character_guid={beta.guid}", player)
        return response, beta.guid

    def test_ch_api_02_bank_rejects_foreign_and_unknown_character(self):
        """CH-API-02/CH-ID-01: foreign/unknown GUIDs are 403; own has no canary."""
        foreign, unknown, own = asyncio.run(self._bank_invalid_character_body())
        for response in (foreign, unknown):
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json(), {"error": "invalid_character"})
        self.assertEqual(own.status_code, 200)
        self.assertNotIn("Canary secret", str(own.json()))

    async def _bank_invalid_character_body(self):
        player = await self._member()
        other = await self._other()
        canary = await Character.objects.aget(player=other, name="Canary")
        own_char = await Character.objects.aget(player=player, name="Alpha")
        account = await self.fixtures.add_account(own_char, 500)
        await self.fixtures.add_ledger(account, "Own credit", 10)
        foreign = await self._get(f"/bank?character_guid={canary.guid}", player)
        unknown = await self._get("/bank?character_guid=NO-SUCH-GUID", player)
        own = await self._get(f"/bank?character_guid={own_char.guid}", player)
        return foreign, unknown, own

    # --- Deliveries -------------------------------------------------------

    def test_deliveries_scoped_and_labeled(self):
        """DEL-I-01 + DEL-U-03: only own rows; raw cargo_key never exposed."""
        response = asyncio.run(self._deliveries_body())
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["totals"]["count"], 2)
        self.assertEqual(data["totals"]["payment"], 300)
        self.assertEqual(data["totals"]["subsidy"], 20)
        self.assertEqual(data["totals"]["quantity"], 7)
        self.assertEqual(len(data["deliveries"]), 2)
        self.assertIsInstance(data["deliveries"][0]["id"], int)
        self.assertEqual(data["deliveries"][0]["cargo"], "Small Box")
        self.assertEqual(data["deliveries"][0]["character"], "Alpha")
        self.assertEqual(data["deliveries"][0]["sender"], "Depot A")
        self.assertEqual(data["deliveries"][0]["destination"], "Depot B")
        self.assertEqual(data["deliveries"][0]["job_name"], "Haul")
        serialized = str(data)
        self.assertNotIn("Canary", serialized)
        self.assertNotIn("Carrots", serialized)
        self.assertNotIn('"cargo": "SmallBox"', serialized)
        self.assertNotIn('"cargo": "CarrotBox"', serialized)

    async def _deliveries_body(self):
        player = await self._member()
        other = await self._other()
        char = await Character.objects.aget(player=player, name="Alpha")
        other_char = await Character.objects.aget(player=other, name="Canary")
        sender = await self.fixtures.add_point("Depot A")
        destination = await self.fixtures.add_point("Depot B")
        job = await self.fixtures.add_job(
            name="Haul",
            quantity_requested=10,
            quantity_fulfilled=0,
            expired_at=timezone.now() + timedelta(days=1),
        )
        await self.fixtures.add_delivery(
            timestamp=timezone.now() - timedelta(hours=1),
            character=char,
            cargo_key=CargoKey.SmallBox,
            quantity=3,
            payment=100,
            subsidy=10,
            rp_mode=True,
            sender_point=sender,
            destination_point=destination,
            job=job,
        )
        await self.fixtures.add_delivery(
            timestamp=timezone.now() - timedelta(hours=2),
            character=char,
            cargo_key=CargoKey.SmallBox,
            quantity=4,
            payment=200,
            subsidy=10,
        )
        await self.fixtures.add_delivery(
            timestamp=timezone.now(),
            character=other_char,
            cargo_key=CargoKey.CarrotBox,
            quantity=99,
            payment=99999,
            subsidy=99999,
        )
        return await self._get("/deliveries?days=30&limit=50", player)

    def test_deliveries_window_and_empty(self):
        """DEL-I-02: cutoff excludes stale rows; empty windows return zero totals."""
        response, empty = asyncio.run(self._deliveries_window_body())
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["totals"]["count"], 1)
        self.assertEqual(data["deliveries"][0]["quantity"], 2)
        self.assertEqual(empty.status_code, 200)
        self.assertEqual(
            empty.json()["totals"],
            {"count": 0, "payment": 0, "subsidy": 0, "quantity": 0},
        )
        self.assertEqual(empty.json()["deliveries"], [])

    async def _deliveries_window_body(self):
        player = await self._member()
        char = await Character.objects.aget(player=player, name="Alpha")
        await self.fixtures.add_delivery(
            timestamp=timezone.now() - timedelta(days=2),
            character=char,
            cargo_key=CargoKey.SmallBox,
            quantity=2,
            payment=20,
        )
        await self.fixtures.add_delivery(
            timestamp=timezone.now() - timedelta(days=10),
            character=char,
            cargo_key=CargoKey.SmallBox,
            quantity=99,
            payment=9999,
        )
        recent = await self._get("/deliveries?days=7", player)
        empty = await self._get("/deliveries?days=1", player)
        return recent, empty

    def test_deliveries_clamp(self):
        """DEL-U-01 + DEL-I-03: out-of-range params are clamped, not scraped."""
        unit = (
            _clamp(0, 1, MAX_DAYS),
            _clamp(9999, 1, MAX_DAYS),
            _clamp(-5, 1, MAX_LIMIT),
            _clamp(9999, 1, MAX_LIMIT),
        )
        self.assertEqual(unit, (1, MAX_DAYS, 1, MAX_LIMIT))
        response = asyncio.run(self._deliveries_cap_body())
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["days"], MAX_DAYS)
        self.assertEqual(data["limit"], MAX_LIMIT)

    async def _deliveries_cap_body(self):
        player = await self._member()
        return await self._get("/deliveries?days=9999&limit=9999", player)

    def test_ch_api_03_deliveries_scoped_to_selected_character(self):
        """CH-API-03: only the selected character's rows and totals appear."""
        response, foreign, beta_guid = asyncio.run(self._deliveries_character_body())
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["character_guid"], beta_guid)
        self.assertEqual(data["character_name"], "Beta")
        self.assertEqual(
            data["totals"],
            {"count": 1, "payment": 777, "subsidy": 7, "quantity": 4},
        )
        self.assertEqual(len(data["deliveries"]), 1)
        self.assertEqual(data["deliveries"][0]["cargo"], "Small Box")
        self.assertNotIn("Carrots", str(data))
        self.assertEqual(foreign.status_code, 403)
        self.assertEqual(foreign.json(), {"error": "invalid_character"})

    async def _deliveries_character_body(self):
        player = await self._member()
        alpha = await Character.objects.aget(player=player, name="Alpha")
        beta = await Character.objects.aget(player=player, name="Beta")
        other = await self._other()
        canary = await Character.objects.aget(player=other, name="Canary")
        await self.fixtures.add_delivery(
            timestamp=timezone.now(),
            character=alpha,
            cargo_key=CargoKey.CarrotBox,
            quantity=2,
            payment=111,
            subsidy=1,
        )
        await self.fixtures.add_delivery(
            timestamp=timezone.now(),
            character=beta,
            cargo_key=CargoKey.SmallBox,
            quantity=4,
            payment=777,
            subsidy=7,
        )
        response = await self._get(f"/deliveries?character_guid={beta.guid}", player)
        foreign = await self._get(f"/deliveries?character_guid={canary.guid}", player)
        return response, foreign, beta.guid

    # --- Jobs -------------------------------------------------------------

    def test_jobs_active_filter_and_real_multiplier(self):
        """JOB-U-01/02: expired and full jobs excluded; bonus field is real."""
        response = asyncio.run(self._jobs_active_body())
        self.assertEqual(response.status_code, 200)
        active = response.json()["active"]
        names = [row["name"] for row in active]
        self.assertIn("Open job", names)
        self.assertNotIn("Expired job", names)
        self.assertNotIn("Full job", names)
        row = next(row for row in active if row["name"] == "Open job")
        self.assertEqual(row["bonus_multiplier"], 0.25)
        self.assertFalse(row["fulfilled"])
        self.assertEqual(row["quantity_requested"], 10)
        self.assertEqual(row["quantity_fulfilled"], 2)
        self.assertEqual(row["source_points"], ["Depot A"])
        self.assertEqual(row["destination_points"], ["Depot B"])
        self.assertEqual(row["cargos"], ["Small Box"])

    async def _jobs_active_body(self):
        player = await self._member()
        source = await self.fixtures.add_point("Depot A")
        destination = await self.fixtures.add_point("Depot B")
        cargo = (
            await Cargo.objects.aget(key=CargoKey.SmallBox)
            if await Cargo.objects.filter(key=CargoKey.SmallBox).aexists()
            else None
        )
        job = await self.fixtures.add_job(
            name="Open job",
            quantity_requested=10,
            quantity_fulfilled=2,
            expired_at=timezone.now() + timedelta(days=1),
            completion_bonus=500,
            bonus_multiplier=0.25,
            description="A live haul",
        )
        await job.source_points.aadd(source)
        await job.destination_points.aadd(destination)
        if cargo is not None:
            await job.cargos.aadd(cargo)
        await self.fixtures.add_job(
            name="Expired job",
            quantity_requested=10,
            expired_at=timezone.now() - timedelta(days=1),
        )
        await self.fixtures.add_job(
            name="Full job",
            quantity_requested=5,
            quantity_fulfilled=5,
            expired_at=timezone.now() + timedelta(days=1),
        )
        return await self._get("/jobs", player)

    def test_jobs_active_includes_active_workers_and_contributors(self):
        """GET /jobs returns both active_workers in transit and cumulative contributors."""
        asyncio.run(self._jobs_workers_and_contributors_body())

    async def _jobs_workers_and_contributors_body(self):
        from amc.models import DeliveryActivityLog

        player_a = await self._member()
        char_a = await Character.objects.aget(player=player_a, name="Alpha")
        player_b = await self._member()
        char_b = await Character.objects.aget(player=player_b, name="Alpha")
        char_b.name = "Beta"
        await char_b.asave(update_fields=["name"])

        now = timezone.now()
        job = await self.fixtures.add_job(
            name="Crude Oil Delivery",
            quantity_requested=100,
            quantity_fulfilled=15,
            expired_at=now + timedelta(days=1),
        )
        await self.fixtures.add_delivery(
            timestamp=now - timedelta(minutes=20),
            character=char_a,
            cargo_key=CargoKey.SmallBox,
            quantity=10,
            payment=1000,
            subsidy=0,
            job=job,
        )
        await self.fixtures.add_delivery(
            timestamp=now - timedelta(minutes=10),
            character=char_b,
            cargo_key=CargoKey.SmallBox,
            quantity=5,
            payment=500,
            subsidy=0,
            job=job,
        )
        log = await DeliveryActivityLog.objects.acreate(
            timestamp=now - timedelta(minutes=2),
            kind="accepted",
            player=player_b,
            character=char_b,
            delivery_id=987654,
            job=job,
        )
        try:
            response = await self._get("/jobs", player_a)
            self.assertEqual(response.status_code, 200)
            active = {row["id"]: row for row in response.json()["active"]}
            row = active[job.id]
            self.assertEqual(row["active_workers"], ["Beta"])
            self.assertEqual(row["in_transit_count"], 1)
            self.assertEqual(
                row["contributors"],
                [
                    {"character_name": "Alpha", "quantity": 10},
                    {"character_name": "Beta", "quantity": 5},
                ],
            )
        finally:
            await DeliveryActivityLog.objects.filter(pk=log.pk).adelete()

    def test_jobs_history_two_players_share_one_job(self):
        """JOB-U-03 + JOB-I-01: each member sees only their own contributions."""
        mine, theirs = asyncio.run(self._jobs_history_body())
        self.assertEqual(mine.status_code, 200)
        self.assertEqual(theirs.status_code, 200)
        own = mine.json()["history"]
        other = theirs.json()["history"]
        self.assertEqual(len(own), 1)
        self.assertEqual(len(other), 1)
        self.assertEqual(own[0]["fulfilled"], 3)
        self.assertEqual(own[0]["payment"], 30)
        self.assertEqual(own[0]["subsidy"], 3)
        self.assertEqual(other[0]["fulfilled"], 7)
        self.assertEqual(other[0]["payment"], 70)
        self.assertEqual(other[0]["subsidy"], 7)

    def test_jobs_history_sql_group_by_aggregates_multiple_deliveries(self):
        """Multiple deliveries on one job aggregate cleanly via SQL GROUP BY."""
        response = asyncio.run(self._jobs_multi_delivery_body())
        self.assertEqual(response.status_code, 200)
        history = response.json()["history"]
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["name"], "Newer job")
        self.assertEqual(history[0]["fulfilled"], 6)
        self.assertEqual(history[0]["payment"], 600)
        self.assertEqual(history[0]["subsidy"], 60)
        self.assertEqual(history[0]["completion_bonus"], 150)
        self.assertEqual(history[0]["bonus_multiplier"], 0.4)
        self.assertEqual(history[1]["name"], "Older job")

    async def _jobs_multi_delivery_body(self):
        player = await self._member()
        char = await Character.objects.aget(player=player, name="Alpha")
        now = timezone.now()
        older = await self.fixtures.add_job(
            name="Older job",
            quantity_requested=50,
            expired_at=now + timedelta(days=1),
            completion_bonus=50,
            bonus_multiplier=0.1,
        )
        newer = await self.fixtures.add_job(
            name="Newer job",
            quantity_requested=50,
            expired_at=now + timedelta(days=1),
            completion_bonus=150,
            bonus_multiplier=0.4,
        )
        await self.fixtures.add_delivery(
            timestamp=now - timedelta(hours=3),
            character=char,
            cargo_key=CargoKey.SmallBox,
            quantity=1,
            payment=100,
            subsidy=10,
            job=older,
        )
        await self.fixtures.add_delivery(
            timestamp=now - timedelta(hours=2),
            character=char,
            cargo_key=CargoKey.SmallBox,
            quantity=2,
            payment=200,
            subsidy=20,
            job=newer,
        )
        await self.fixtures.add_delivery(
            timestamp=now - timedelta(hours=1),
            character=char,
            cargo_key=CargoKey.SmallBox,
            quantity=4,
            payment=400,
            subsidy=40,
            job=newer,
        )
        return await self._get("/jobs", player)

    async def _jobs_history_body(self):
        player = await self._member()
        other = await self._other()
        char = await Character.objects.aget(player=player, name="Alpha")
        other_char = await Character.objects.aget(player=other, name="Canary")
        job = await self.fixtures.add_job(
            name="Shared",
            quantity_requested=100,
            expired_at=timezone.now() + timedelta(days=1),
            bonus_multiplier=0.5,
        )
        await self.fixtures.add_delivery(
            timestamp=timezone.now(),
            character=char,
            cargo_key=CargoKey.SmallBox,
            quantity=3,
            payment=30,
            subsidy=3,
            job=job,
        )
        await self.fixtures.add_delivery(
            timestamp=timezone.now(),
            character=other_char,
            cargo_key=CargoKey.SmallBox,
            quantity=7,
            payment=70,
            subsidy=7,
            job=job,
        )
        return await self._get("/jobs", player), await self._get("/jobs", other)

    def test_jobs_active_uses_prefetch(self):
        """JOB-I-02: the active list prefetches its M2Ms in one call."""
        count = asyncio.run(self._jobs_prefetch_body())
        self.assertEqual(count, 1)

    async def _jobs_prefetch_body(self):
        player = await self._member()
        calls: list[tuple] = []
        from django.db.models.query import QuerySet

        original = QuerySet.prefetch_related

        def counting(self, *args, **kwargs):
            if self.model is DeliveryJob:
                calls.append(args)
            return original(self, *args, **kwargs)

        with patch.object(QuerySet, "prefetch_related", counting):
            await self._get("/jobs", player)
        if calls:
            self.assertEqual(
                set(calls[0]),
                {"source_points", "destination_points", "cargos"},
            )
        return len(calls)

    def test_ch_api_04_jobs_history_scoped_to_selected_character(self):
        """CH-API-04: history is per-character; active jobs stay server-wide."""
        response, foreign, beta_guid = asyncio.run(self._jobs_character_body())
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["character_guid"], beta_guid)
        self.assertEqual(data["character_name"], "Beta")
        self.assertEqual(len(data["history"]), 1)
        self.assertEqual(data["history"][0]["fulfilled"], 4)
        self.assertEqual(data["history"][0]["payment"], 777)
        self.assertIn("Shared job", [row["name"] for row in data["active"]])
        self.assertEqual(foreign.status_code, 403)
        self.assertEqual(foreign.json(), {"error": "invalid_character"})

    async def _jobs_character_body(self):
        player = await self._member()
        alpha = await Character.objects.aget(player=player, name="Alpha")
        beta = await Character.objects.aget(player=player, name="Beta")
        other = await self._other()
        canary = await Character.objects.aget(player=other, name="Canary")
        job = await self.fixtures.add_job(
            name="Shared job",
            quantity_requested=100,
            expired_at=timezone.now() + timedelta(days=1),
        )
        await self.fixtures.add_delivery(
            timestamp=timezone.now(),
            character=alpha,
            cargo_key=CargoKey.SmallBox,
            quantity=2,
            payment=111,
            job=job,
        )
        await self.fixtures.add_delivery(
            timestamp=timezone.now(),
            character=beta,
            cargo_key=CargoKey.SmallBox,
            quantity=4,
            payment=777,
            job=job,
        )
        response = await self._get(f"/jobs?character_guid={beta.guid}", player)
        foreign = await self._get(f"/jobs?character_guid={canary.guid}", player)
        return response, foreign, beta.guid

    # --- Gov --------------------------------------------------------------

    def test_gov_level_ignores_stale_stored_level(self):
        """GOV-U-01 + GOV-I-03: expiry resets stored level, contributions persist."""
        response = asyncio.run(self._gov_level_body())
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["is_employee"])
        self.assertEqual(data["contributions"], 1_000_000)
        self.assertEqual(data["level"], 3)

    async def _gov_level_body(self):
        player = await self._member()
        char = await Character.objects.aget(player=player, name="Alpha")
        char.gov_employee_contributions = 1_000_000
        char.gov_employee_level = 0  # stale: expiry resets it
        char.gov_employee_until = timezone.now() + timedelta(hours=12)
        await char.asave(
            update_fields=[
                "gov_employee_contributions",
                "gov_employee_level",
                "gov_employee_until",
            ]
        )
        return await self._get("/gov", player)

    def test_gov_inactive_is_200(self):
        """GOV-U-03: no role is a valid state, not a 404."""
        response = asyncio.run(self._gov_inactive_body())
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["is_employee"])

    async def _gov_inactive_body(self):
        player = await self._member()
        return await self._get("/gov", player)

    def test_gov_bangkok_month_bucketing(self):
        """GOV-U-02 + GOV-I-01/02: Bangkok months, own rows only.

        The window is the trailing 12 Bangkok months from *now*, so the probe
        timestamps are derived from the current month instead of hard-coded:
        a fixed date silently drops out of the window once 12 months pass and
        the test then fails for reasons unrelated to month bucketing.
        """
        current = timezone.now().astimezone(BANGKOK)
        # 00:30 BKK on the 1st of the current Bangkok month.
        boundary = datetime(current.year, current.month, 1, 0, 30, tzinfo=BANGKOK)
        # 17:00 BKK on the last day of the previous Bangkok month.
        previous_month = (boundary - timedelta(days=1)).replace(
            hour=17, minute=0, second=0, microsecond=0
        )
        current_key = boundary.strftime("%Y-%m")
        previous_key = previous_month.strftime("%Y-%m")
        self.assertEqual(_month_keys(boundary)[-1], current_key)
        response = asyncio.run(self._gov_month_body(boundary, previous_month))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        buckets = {row["month"]: row["contribution"] for row in data["monthly"]}
        self.assertEqual(buckets.get(current_key), 200)
        self.assertEqual(buckets.get(previous_key), 50)
        self.assertEqual(data["contributions"], 250)
        self.assertEqual(len(data["monthly"]), 12)
        self.assertNotIn(999999, [row["contribution"] for row in data["recent"]])

    async def _gov_month_body(self, boundary, previous_month):
        player = await self._member()
        other = await self._other()
        char = await Character.objects.aget(player=player, name="Alpha")
        other_char = await Character.objects.aget(player=other, name="Canary")
        char.gov_employee_contributions = 250
        await char.asave(update_fields=["gov_employee_contributions"])
        await self.fixtures.add_gov_log(
            character=char, contribution=200, timestamp=boundary
        )
        await self.fixtures.add_gov_log(
            character=char, contribution=50, timestamp=previous_month
        )
        await self.fixtures.add_gov_log(
            character=other_char, contribution=999999, timestamp=previous_month
        )
        return await self._get("/gov", player)

    def test_ch_api_05_gov_scoped_to_selected_character(self):
        """CH-API-05: an employee character and a non-employee stay separate."""
        beta, alpha, foreign, alpha_guid, beta_guid = asyncio.run(
            self._gov_character_body()
        )
        beta_data = beta.json()
        self.assertEqual(beta.status_code, 200)
        self.assertEqual(beta_data["character_guid"], beta_guid)
        self.assertEqual(beta_data["character_name"], "Beta")
        self.assertFalse(beta_data["is_employee"])
        self.assertEqual(beta_data["contributions"], 0)
        self.assertEqual(len(beta_data["monthly"]), 12)
        self.assertTrue(all(row["contribution"] == 0 for row in beta_data["monthly"]))
        self.assertEqual(beta_data["recent"], [])
        alpha_data = alpha.json()
        self.assertEqual(alpha.status_code, 200)
        self.assertEqual(alpha_data["character_guid"], alpha_guid)
        self.assertTrue(alpha_data["is_employee"])
        self.assertEqual(alpha_data["contributions"], 100)
        self.assertEqual(foreign.status_code, 403)
        self.assertEqual(foreign.json(), {"error": "invalid_character"})

    async def _gov_character_body(self):
        player = await self._member()
        alpha = await Character.objects.aget(player=player, name="Alpha")
        beta = await Character.objects.aget(player=player, name="Beta")
        other = await self._other()
        canary = await Character.objects.aget(player=other, name="Canary")
        alpha.gov_employee_until = timezone.now() + timedelta(days=1)
        alpha.gov_employee_contributions = 100
        await alpha.asave(
            update_fields=["gov_employee_until", "gov_employee_contributions"]
        )
        await self.fixtures.add_gov_log(
            character=alpha, contribution=100, timestamp=timezone.now()
        )
        beta_response = await self._get(f"/gov?character_guid={beta.guid}", player)
        alpha_response = await self._get(f"/gov?character_guid={alpha.guid}", player)
        foreign = await self._get(f"/gov?character_guid={canary.guid}", player)
        return beta_response, alpha_response, foreign, alpha.guid, beta.guid

    # --- Summary and commands ---------------------------------------------

    def test_summary_counts_are_player_scoped(self):
        """OVW-U-01 + OVW-I-01: no cross-player counts."""
        response = asyncio.run(self._summary_body())
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["characters"], 2)
        self.assertEqual(data["deliveries_30d"], 2)
        self.assertTrue(data["is_gov_employee"])
        self.assertGreaterEqual(data["active_jobs"], 1)

    async def _summary_body(self):
        player = await self._member()
        other = await self._other()
        char = await Character.objects.aget(player=player, name="Alpha")
        other_char = await Character.objects.aget(player=other, name="Canary")
        char.gov_employee_until = timezone.now() + timedelta(hours=1)
        await char.asave(update_fields=["gov_employee_until"])
        for days_ago in (1, 2):
            await self.fixtures.add_delivery(
                timestamp=timezone.now() - timedelta(days=days_ago),
                character=char,
                cargo_key=CargoKey.SmallBox,
                quantity=1,
                payment=10,
            )
        await self.fixtures.add_delivery(
            timestamp=timezone.now() - timedelta(days=40),
            character=char,
            cargo_key=CargoKey.SmallBox,
            quantity=1,
            payment=10,
        )
        for _ in range(5):
            await self.fixtures.add_delivery(
                timestamp=timezone.now(),
                character=other_char,
                cargo_key=CargoKey.CarrotBox,
                quantity=99,
                payment=9999,
            )
        await self.fixtures.add_job(
            name="Summary active",
            quantity_requested=10,
            expired_at=timezone.now() + timedelta(days=1),
        )
        return await self._get("/summary", player)

    async def _add_loan_account(self, character, balance: int) -> None:
        account = await Account.objects.acreate(
            character=character,
            book=Account.Book.BANK,
            account_type=Account.AccountType.ASSET,
            name=f"Loan #{character.pk}",
            balance=Decimal(balance),
        )
        self.fixtures.accounts.append(account.pk)

    def test_ch_api_06_summary_values_are_character_scoped(self):
        """CH-API-06: counts stay player-level; amounts follow the selection."""
        response, foreign, beta_guid = asyncio.run(self._summary_character_body())
        data = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(data["characters"], 2)
        self.assertEqual(data["deliveries_30d"], 2)
        self.assertEqual(data["loan_balance"], 5000)
        self.assertTrue(data["is_gov_employee"])
        self.assertEqual(data["character_guid"], beta_guid)
        self.assertEqual(data["character_name"], "Beta")
        self.assertEqual(foreign.status_code, 403)
        self.assertEqual(foreign.json(), {"error": "invalid_character"})

    async def _summary_character_body(self):
        player = await self._member()
        alpha = await Character.objects.aget(player=player, name="Alpha")
        beta = await Character.objects.aget(player=player, name="Beta")
        other = await self._other()
        canary = await Character.objects.aget(player=other, name="Canary")
        beta.gov_employee_until = timezone.now() + timedelta(days=1)
        await beta.asave(update_fields=["gov_employee_until"])
        await self._add_loan_account(alpha, 100)
        await self._add_loan_account(beta, 5000)
        await self.fixtures.add_delivery(
            timestamp=timezone.now(),
            character=alpha,
            cargo_key=CargoKey.SmallBox,
            quantity=1,
            payment=10,
        )
        for _ in range(2):
            await self.fixtures.add_delivery(
                timestamp=timezone.now(),
                character=beta,
                cargo_key=CargoKey.SmallBox,
                quantity=1,
                payment=10,
            )
        await self.fixtures.add_delivery(
            timestamp=timezone.now() - timedelta(days=40),
            character=beta,
            cargo_key=CargoKey.SmallBox,
            quantity=1,
            payment=10,
        )
        response = await self._get(f"/summary?character_guid={beta.guid}", player)
        foreign = await self._get(f"/summary?character_guid={canary.guid}", player)
        return response, foreign, beta.guid

    def test_ch_api_07_summary_omission_falls_back_to_primary(self):
        """CH-API-07/CH-ID-01: an omitted GUID picks the lowest-id GUID char."""
        response, alpha_guid = asyncio.run(self._summary_fallback_body())
        data = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(data["characters"], 2)
        self.assertEqual(data["deliveries_30d"], 1)
        self.assertEqual(data["loan_balance"], 100)
        self.assertFalse(data["is_gov_employee"])
        self.assertEqual(data["character_guid"], alpha_guid)
        self.assertEqual(data["character_name"], "Alpha")

    async def _summary_fallback_body(self):
        player = await self._member()
        alpha = await Character.objects.aget(player=player, name="Alpha")
        beta = await Character.objects.aget(player=player, name="Beta")
        beta.gov_employee_until = timezone.now() + timedelta(days=1)
        await beta.asave(update_fields=["gov_employee_until"])
        await self._add_loan_account(alpha, 100)
        await self._add_loan_account(beta, 5000)
        await self.fixtures.add_delivery(
            timestamp=timezone.now(),
            character=alpha,
            cargo_key=CargoKey.SmallBox,
            quantity=1,
            payment=10,
        )
        for _ in range(3):
            await self.fixtures.add_delivery(
                timestamp=timezone.now(),
                character=beta,
                cargo_key=CargoKey.SmallBox,
                quantity=1,
                payment=10,
            )
        return await self._get("/summary", player), alpha.guid

    def test_web_panel_map_has_only_read_only_commands(self):
        """CMD-U-01: no mutating command can advertise a web badge."""
        self.assertTrue(WEB_PANEL)
        self.assertFalse(set(WEB_PANEL) & MUTATING_COMMANDS)
        self.assertTrue(
            all(
                value.startswith("/") and not value.startswith("/dashboard/")
                for value in WEB_PANEL.values()
            )
        )

    def test_commands_shape_matches_registry(self):
        """CMD-U-02 + CMD-I-01: registry fields, honest badges, deprecated flag."""
        response = asyncio.run(self._commands_body())
        self.assertEqual(response.status_code, 200)
        rows = {row["command"]: row for row in response.json()["commands"]}
        self.assertIn("/bank", rows)
        self.assertEqual(rows["/bank"]["webPanel"], "/bank")
        self.assertIn("/jobs", rows)
        self.assertEqual(rows["/jobs"]["webPanel"], "/jobs")
        self.assertIn("/withdraw", rows)
        self.assertIsNone(rows["/withdraw"]["webPanel"])
        for row in rows.values():
            self.assertEqual(
                set(row),
                {
                    "command",
                    "aliases",
                    "description",
                    "category",
                    "deprecated",
                    "webPanel",
                },
            )
            if row["webPanel"] is not None:
                self.assertNotIn(row["command"], MUTATING_COMMANDS)

    async def _commands_body(self):
        player = await self._member()
        return await self._get("/commands", player)

    # --- CH-ID-01: GUID identity contract --------------------------------

    def test_ch_id_01_me_exposes_guid_for_every_character(self):
        """CH-ID-01: /me character summaries carry an addressable GUID."""
        data, expected_guids = asyncio.run(self._me_guid_body())
        self.assertEqual(len(data["characters"]), 2)
        self.assertEqual({row["guid"] for row in data["characters"]}, expected_guids)
        for row in data["characters"]:
            self.assertIn("id", row)
            self.assertIn("name", row)
            self.assertTrue(row["guid"])

    async def _me_guid_body(self):
        player = await self._member()
        response = await self._get("/me", player)
        expected_guids = {
            row["guid"]
            async for row in Character.objects.filter(player=player).values("guid")
        }
        return response.json(), expected_guids

    async def _per_character_responses(self, player, guid: str | None):
        suffix = f"?character_guid={guid}" if guid is not None else ""
        return {
            name: await self._get(f"/{name}{suffix}", player)
            for name in ("bank", "deliveries", "jobs", "gov", "summary")
        }

    def test_ch_id_01_own_foreign_unknown_and_omitted_guid(self):
        """CH-ID-01: own GUID resolves everywhere; foreign/unknown are 403."""
        own, foreign, unknown, omitted, beta_guid, alpha_guid = asyncio.run(
            self._guid_selection_body()
        )
        for name, response in own.items():
            self.assertEqual(response.status_code, 200, name)
            data = response.json()
            self.assertEqual(data["character_guid"], beta_guid, name)
            self.assertEqual(data["character_name"], "Beta", name)
        for response_set in (foreign, unknown):
            for name, response in response_set.items():
                self.assertEqual(response.status_code, 403, name)
                self.assertEqual(response.json(), {"error": "invalid_character"}, name)
        for name, response in omitted.items():
            self.assertEqual(response.status_code, 200, name)
            self.assertEqual(response.json()["character_guid"], alpha_guid, name)

    async def _guid_selection_body(self):
        player = await self._member()
        alpha = await Character.objects.aget(player=player, name="Alpha")
        beta = await Character.objects.aget(player=player, name="Beta")
        other = await self._other()
        canary = await Character.objects.aget(player=other, name="Canary")
        return (
            await self._per_character_responses(player, beta.guid),
            await self._per_character_responses(player, canary.guid),
            await self._per_character_responses(player, "NO-SUCH-GUID"),
            await self._per_character_responses(player, None),
            beta.guid,
            alpha.guid,
        )

    def test_ch_id_01_legacy_character_id_is_not_an_alias(self):
        """CH-ID-01: the dropped character_id parameter selects nothing."""
        responses, alpha_guid = asyncio.run(self._legacy_character_id_body())
        for name, response in responses.items():
            self.assertEqual(response.status_code, 200, name)
            self.assertEqual(response.json()["character_guid"], alpha_guid, name)

    async def _legacy_character_id_body(self):
        player = await self._member()
        beta = await Character.objects.aget(player=player, name="Beta")
        alpha = await Character.objects.aget(player=player, name="Alpha")
        return (
            {
                name: await self._get(f"/{name}?character_id={beta.pk}", player)
                for name in ("bank", "deliveries", "jobs", "gov", "summary")
            },
            alpha.guid,
        )

    def test_ch_id_01_same_name_characters_return_distinct_data(self):
        """CH-ID-01: identical display names must not merge two characters."""
        responses, first_guid, second_guid = asyncio.run(self._twin_canary_body())
        data_keys = {
            "bank": "ledger",
            "deliveries": "totals",
            "jobs": "history",
            "gov": "contributions",
            "summary": "loan_balance",
        }
        for name, (first, second) in responses.items():
            self.assertEqual(first.status_code, 200, name)
            self.assertEqual(second.status_code, 200, name)
            first_data, second_data = first.json(), second.json()
            self.assertEqual(first_data["character_name"], "Twin", name)
            self.assertEqual(second_data["character_name"], "Twin", name)
            self.assertEqual(first_data["character_guid"], first_guid, name)
            self.assertEqual(second_data["character_guid"], second_guid, name)
            self.assertNotEqual(
                first_data[data_keys[name]], second_data[data_keys[name]], name
            )

    async def _twin_canary_body(self):
        player = await self.fixtures.make_member(character_names=())
        first = await Character.objects.acreate(
            player=player, guid=uuid4().hex[:12].upper(), name="Twin"
        )
        second = await Character.objects.acreate(
            player=player, guid=uuid4().hex[:12].upper(), name="Twin"
        )
        self.fixtures.tracked_characters.extend([first.pk, second.pk])

        first_account = await self.fixtures.add_account(first, 1111)
        second_account = await self.fixtures.add_account(second, 2222)
        await self.fixtures.add_ledger(first_account, "Twin A ledger", 1111)
        await self.fixtures.add_ledger(second_account, "Twin B ledger", 2222)
        for character, payment in ((first, 111), (second, 222)):
            await self.fixtures.add_delivery(
                timestamp=timezone.now(),
                character=character,
                cargo_key=CargoKey.SmallBox,
                quantity=1,
                payment=payment,
                subsidy=1,
            )
        job = await self.fixtures.add_job(
            name="Twin job",
            quantity_requested=100,
            expired_at=timezone.now() + timedelta(days=1),
        )
        for character, payment in ((first, 111), (second, 222)):
            await self.fixtures.add_delivery(
                timestamp=timezone.now(),
                character=character,
                cargo_key=CargoKey.SmallBox,
                quantity=1,
                payment=payment,
                job=job,
            )
        first.gov_employee_contributions = 111
        second.gov_employee_contributions = 222
        await first.asave(update_fields=["gov_employee_contributions"])
        await second.asave(update_fields=["gov_employee_contributions"])
        await self._add_loan_account(first, 111)
        await self._add_loan_account(second, 222)

        responses = {}
        for name in ("bank", "deliveries", "jobs", "gov", "summary"):
            responses[name] = (
                await self._get(f"/{name}?character_guid={first.guid}", player),
                await self._get(f"/{name}?character_guid={second.guid}", player),
            )
        return responses, first.guid, second.guid

    def test_ch_id_01_null_guid_characters_get_zero_state(self):
        """CH-ID-01: a player with only null-GUID characters gets zero state."""
        responses, resolver_result = asyncio.run(self._null_guid_body())
        self.assertIsNone(resolver_result)
        for name, response in responses.items():
            self.assertEqual(response.status_code, 200, name)
            data = response.json()
            self.assertIsNone(data["character_guid"], name)
            self.assertIsNone(data["character_name"], name)
        bank = responses["bank"].json()
        self.assertEqual(bank["balance"], 0)
        self.assertEqual(bank["loan_balance"], 0)
        self.assertEqual(bank["ledger"], [])
        deliveries = responses["deliveries"].json()
        self.assertEqual(
            deliveries["totals"],
            {"count": 0, "payment": 0, "subsidy": 0, "quantity": 0},
        )
        self.assertEqual(deliveries["deliveries"], [])
        self.assertEqual(responses["jobs"].json()["history"], [])
        gov = responses["gov"].json()
        self.assertFalse(gov["is_employee"])
        self.assertEqual(gov["contributions"], 0)
        self.assertEqual(gov["recent"], [])
        summary = responses["summary"].json()
        self.assertEqual(summary["characters"], 2)
        self.assertEqual(summary["deliveries_30d"], 0)
        self.assertEqual(summary["loan_balance"], 0)
        self.assertFalse(summary["is_gov_employee"])

    async def _null_guid_body(self):
        player = await self.fixtures.make_member(character_names=("Null A", "Null B"))
        async for character in Character.objects.filter(player=player):
            await Character.objects.filter(pk=character.pk).aupdate(guid=None)
        resolver_result = await MODULE._resolve_character_by_guid(player, None)
        return await self._per_character_responses(player, None), resolver_result

    def test_ch_id_01_omitted_guid_skips_null_guid_character(self):
        """CH-ID-01: the fallback is the lowest-id character WITH a GUID."""
        null_guid, selected_guid = asyncio.run(self._skip_null_body())
        self.assertIsNone(null_guid)
        self.assertTrue(selected_guid)

    async def _skip_null_body(self):
        player = await self.fixtures.make_member(character_names=())
        unverified = await Character.objects.acreate(
            player=player, guid=None, name="Unverified"
        )
        verified = await Character.objects.acreate(
            player=player, guid=uuid4().hex[:12].upper(), name="Verified"
        )
        self.fixtures.tracked_characters.extend([unverified.pk, verified.pk])
        response = await self._get("/summary", player)
        return unverified.guid, response.json()["character_guid"]


class DashboardLedgerSeriesTests(TestCase):
    """BANK-L / BANK-Q / SER contracts for the dashboard read-only API."""

    # Measured from the optimized handler by test_bank_query_count_bounded;
    # the test prints the observed count so a regression is attributable.
    BANK_QUERY_BUDGET = 11

    def setUp(self) -> None:
        self.client = TestAsyncClient(MODULE.dashboard_router)
        self.fixtures = FeatureFixtures()

    def tearDown(self) -> None:
        asyncio.run(self.fixtures.cleanup())

    async def _get(self, path: str, player, *, member: bool = True):
        token = signed_token(
            player,
            member=member,
            discord_user={"id": str(player.discord_user_id), "username": "tester"},
        )
        return await cast(
            Any, self.client.get(path, headers={"Authorization": f"Bearer {token}"})
        )

    async def _member(self, names=("Alpha", "Beta")):
        return await self.fixtures.make_member(character_names=list(names))

    async def _other(self, names=("Canary",)):
        return await self.fixtures.make_other_player(character_names=list(names))

    # --- B: full paginated bank ledger -----------------------------------

    async def _ledger_pages_body(self):
        player = await self._member()
        char = await Character.objects.aget(player=player, name="Alpha")
        account = await self.fixtures.add_account(char, 1000)
        base = datetime(2025, 1, 1, 12, 0, tzinfo=dt_timezone.utc)
        journals = [
            await self.fixtures.add_ledger(account, "First", -50, created_at=base),
            await self.fixtures.add_ledger(
                account, "Second", 100, created_at=base + timedelta(hours=1)
            ),
            await self.fixtures.add_ledger(
                account, "Third", 25, created_at=base + timedelta(hours=2)
            ),
        ]
        first = await self._get(
            f"/bank/ledger?character_guid={char.guid}&page=1&limit=2", player
        )
        second = await self._get(
            f"/bank/ledger?character_guid={char.guid}&page=2&limit=2", player
        )
        return first, second, char, account, journals

    def test_bank_ledger_shape_pagination_and_stable_order(self):
        """BANK-L-01: key set, keyset fields, newest-first order, has_more."""
        first, second, char, account, journals = asyncio.run(self._ledger_pages_body())
        self.assertEqual(first.status_code, 200)
        data = first.json()
        self.assertEqual(
            set(data),
            {
                "character_id",
                "character_name",
                "character_guid",
                "items",
                "page",
                "limit",
                "total",
                "has_more",
            },
        )
        self.assertEqual(data["character_id"], char.pk)
        self.assertEqual(data["character_guid"], char.guid)
        self.assertEqual(data["character_name"], "Alpha")
        self.assertEqual(data["page"], 1)
        self.assertEqual(data["limit"], 2)
        self.assertEqual(data["total"], 3)
        self.assertTrue(data["has_more"])
        self.assertEqual(
            [row["description"] for row in data["items"]], ["Third", "Second"]
        )
        item = data["items"][0]
        self.assertEqual(
            set(item),
            {
                "id",
                "journal_id",
                "date",
                "created_at",
                "description",
                "debit",
                "credit",
                "amount",
                "account_name",
            },
        )
        self.assertEqual(item["journal_id"], journals[2].pk)
        self.assertEqual(item["account_name"], "Checking Account")
        self.assertEqual(item["credit"], "25.00")
        self.assertEqual(item["debit"], "0.00")
        self.assertEqual(item["amount"], 25)

        second_data = second.json()
        self.assertEqual(second_data["page"], 2)
        self.assertEqual(second_data["total"], 3)
        self.assertFalse(second_data["has_more"])
        self.assertEqual(
            [row["description"] for row in second_data["items"]], ["First"]
        )
        self.assertEqual(second_data["items"][0]["debit"], "50.00")
        self.assertEqual(second_data["items"][0]["amount"], -50)

    async def _ledger_tie_body(self):
        player = await self._member()
        char = await Character.objects.aget(player=player, name="Alpha")
        account = await self.fixtures.add_account(char, 10)
        stamp = datetime(2025, 5, 5, 5, 0, tzinfo=dt_timezone.utc)
        await self.fixtures.add_ledger(account, "Older id", 10, created_at=stamp)
        await self.fixtures.add_ledger(account, "Newer id", 20, created_at=stamp)
        return await self._get(f"/bank/ledger?character_guid={char.guid}", player)

    def test_bank_ledger_break_ties_by_id_desc(self):
        """BANK-L-02: equal created_at still has a deterministic id order."""
        response = asyncio.run(self._ledger_tie_body())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [row["description"] for row in response.json()["items"]],
            ["Newer id", "Older id"],
        )

    async def _ledger_filter_body(self):
        player = await self._member()
        char = await Character.objects.aget(player=player, name="Alpha")
        account = await self.fixtures.add_account(char, 100)
        await self.fixtures.add_ledger(
            account,
            "January credit",
            100,
            entry_date=date(2026, 1, 15),
        )
        await self.fixtures.add_ledger(
            account,
            "February debit",
            -25,
            entry_date=date(2026, 2, 15),
        )
        credit = await self._get(
            f"/bank/ledger?character_guid={char.guid}&direction=credit", player
        )
        debit = await self._get(
            f"/bank/ledger?character_guid={char.guid}&direction=debit", player
        )
        window = await self._get(
            f"/bank/ledger?character_guid={char.guid}"
            "&direction=all&date_from=2026-02-01&date_to=2026-02-28",
            player,
        )
        return credit, debit, window

    def test_bank_ledger_direction_and_date_filters(self):
        """BANK-L-03: debit/credit and inclusive date window filters."""
        credit, debit, window = asyncio.run(self._ledger_filter_body())
        self.assertEqual(credit.status_code, 200)
        self.assertEqual(debit.status_code, 200)
        self.assertEqual(window.status_code, 200)
        self.assertEqual(credit.json()["total"], 1)
        self.assertEqual(
            [r["description"] for r in credit.json()["items"]], ["January credit"]
        )
        self.assertEqual(debit.json()["total"], 1)
        self.assertEqual(
            [r["description"] for r in debit.json()["items"]], ["February debit"]
        )
        self.assertEqual(window.json()["total"], 1)
        self.assertEqual(
            [r["description"] for r in window.json()["items"]], ["February debit"]
        )

    async def _ledger_defaults_and_guard_body(self):
        player = await self._member()
        other = await self._other()
        canary = await Character.objects.aget(player=other, name="Canary")
        alpha = await Character.objects.aget(player=player, name="Alpha")
        account = await self.fixtures.add_account(alpha, 5)
        await self.fixtures.add_ledger(account, "Own only", 5)
        await self.fixtures.add_account(canary, 99999)
        defaults = await self._get(f"/bank/ledger?character_guid={alpha.guid}", player)
        capped = await self._get(
            f"/bank/ledger?character_guid={alpha.guid}&page=0&limit=9999", player
        )
        foreign = await self._get(f"/bank/ledger?character_guid={canary.guid}", player)
        unknown = await self._get("/bank/ledger?character_guid=NO-SUCH-GUID", player)
        non_member = await self._get(
            f"/bank/ledger?character_guid={alpha.guid}", player, member=False
        )
        return defaults, capped, foreign, unknown, non_member

    def test_bank_ledger_defaults_cap_and_guard(self):
        """BANK-L-04: defaults, 100-row cap, page floor and shared GUID guard."""
        defaults, capped, foreign, unknown, non_member = asyncio.run(
            self._ledger_defaults_and_guard_body()
        )
        data = defaults.json()
        self.assertEqual(defaults.status_code, 200)
        self.assertEqual((data["page"], data["limit"]), (1, 50))
        self.assertEqual(data["total"], 1)
        self.assertNotIn("canary", str(data).lower())
        capped_data = capped.json()
        self.assertEqual((capped_data["page"], capped_data["limit"]), (1, 100))
        for response in (foreign, unknown, non_member):
            self.assertEqual(response.status_code, 403)
        self.assertEqual(foreign.json(), {"error": "invalid_character"})
        self.assertEqual(unknown.json(), {"error": "invalid_character"})

    async def _ledger_null_guid_body(self):
        player = await self.fixtures.make_member(character_names=("No GUID",))
        async for character in Character.objects.filter(player=player):
            await Character.objects.filter(pk=character.pk).aupdate(guid=None)
        return await self._get("/bank/ledger", player)

    def test_bank_ledger_null_guid_character_has_empty_page(self):
        """BANK-L-05: no addressable character yields a well-formed empty page."""
        response = asyncio.run(self._ledger_null_guid_body())
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIsNone(data["character_id"])
        self.assertEqual(data["items"], [])
        self.assertEqual(data["total"], 0)
        self.assertFalse(data["has_more"])

    # --- C: /bank query budget -------------------------------------------

    def _capture_bank(self, player, path: str):
        """Run inside the DB thread so CaptureQueriesContext sees every query."""
        from asgiref.sync import async_to_sync
        from django.db import DEFAULT_DB_ALIAS, connections
        from django.test.utils import CaptureQueriesContext

        connection = connections[DEFAULT_DB_ALIAS]
        with CaptureQueriesContext(connection) as captured:
            response = async_to_sync(self._get)(path, player)
        return response, len(captured.captured_queries)

    async def _bank_query_body(self):
        """Capture DB queries on the thread-sensitive connection /bank uses."""
        from asgiref.sync import sync_to_async

        player = await self._member()
        char = await Character.objects.aget(player=player, name="Alpha")
        await self.fixtures.add_account(char, 12345)
        return await sync_to_async(self._capture_bank)(
            player, f"/bank?character_guid={char.guid}"
        )

    def test_bank_query_count_bounded(self):
        """BANK-Q-01: /bank stays within the measured query budget."""
        response, count = asyncio.run(self._bank_query_body())
        print(f"BANK_QUERY_COUNT={count}")  # noqa: T201 - reported to caller
        self.assertEqual(response.status_code, 200)
        self.assertGreater(count, 0, "query capture must observe the handler")
        self.assertLessEqual(count, self.BANK_QUERY_BUDGET)

    # --- D: graph series --------------------------------------------------

    @staticmethod
    def _bangkok_boundary():
        """A BKK calendar day ending 23:30 and the next day starting 00:30."""
        today = timezone.now().astimezone(BANGKOK).date() - timedelta(days=1)
        early = datetime(
            today.year, today.month, today.day, 16, 30, tzinfo=dt_timezone.utc
        )
        late = datetime(
            today.year, today.month, today.day, 17, 30, tzinfo=dt_timezone.utc
        )
        return today, early, late

    async def _series_body(self, metric: str):
        player = await self._member()
        other = await self._other()
        char = await Character.objects.aget(player=player, name="Alpha")
        canary = await Character.objects.aget(player=other, name="Canary")
        day, early, late = self._bangkok_boundary()
        if metric == "deliveries":
            await self.fixtures.add_delivery(
                timestamp=early,
                character=char,
                cargo_key=CargoKey.SmallBox,
                quantity=1,
                payment=100,
                subsidy=10,
            )
            await self.fixtures.add_delivery(
                timestamp=late,
                character=char,
                cargo_key=CargoKey.SmallBox,
                quantity=1,
                payment=200,
                subsidy=20,
            )
            await self.fixtures.add_delivery(
                timestamp=early,
                character=canary,
                cargo_key=CargoKey.CarrotBox,
                quantity=1,
                payment=99999,
                subsidy=99999,
            )
        elif metric in ("bank_balance", "bank_cashflow"):
            account = await self.fixtures.add_account(char, 1000)
            await self.fixtures.add_ledger(account, "Credit", 100, created_at=early)
            await self.fixtures.add_ledger(account, "Debit", -30, created_at=late)
            # A loan account is also in the BANK book. Its flow must never
            # contaminate the checking-account balance series.
            loan = await Account.objects.acreate(
                character=char,
                book=Account.Book.BANK,
                account_type=Account.AccountType.ASSET,
                name=f"Loan #{char.pk}",
                balance=Decimal(0),
            )
            await self.fixtures.add_ledger(loan, "Loan canary", 99999, created_at=early)
            canary_account = await self.fixtures.add_account(canary, 5000)
            await self.fixtures.add_ledger(
                canary_account, "Canary", 99999, created_at=early
            )
        elif metric == "gov":
            await self.fixtures.add_gov_log(
                character=char, contribution=100, timestamp=early
            )
            await self.fixtures.add_gov_log(
                character=char, contribution=50, timestamp=late
            )
            await self.fixtures.add_gov_log(
                character=canary, contribution=99999, timestamp=early
            )
        elif metric == "jobs":
            job = await self.fixtures.add_job(
                name="Series job",
                quantity_requested=100,
                expired_at=timezone.now() + timedelta(days=1),
            )
            await self.fixtures.add_delivery(
                timestamp=early,
                character=char,
                cargo_key=CargoKey.SmallBox,
                quantity=1,
                payment=100,
                subsidy=10,
                job=job,
            )
            await self.fixtures.add_delivery(
                timestamp=late,
                character=char,
                cargo_key=CargoKey.SmallBox,
                quantity=1,
                payment=200,
                subsidy=20,
                job=job,
            )
            await self.fixtures.add_delivery(
                timestamp=early,
                character=char,
                cargo_key=CargoKey.SmallBox,
                quantity=1,
                payment=7777,
                subsidy=7777,
            )
            await self.fixtures.add_delivery(
                timestamp=early,
                character=canary,
                cargo_key=CargoKey.CarrotBox,
                quantity=1,
                payment=99999,
                subsidy=99999,
                job=job,
            )
        response = await self._get(
            f"/series?character_guid={char.guid}&metric={metric}&days=30", player
        )
        return response, char, day

    def _assert_series_shape(self, response, char, metric: str):
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(
            set(data),
            {
                "character_id",
                "character_name",
                "character_guid",
                "metric",
                "days",
                "points",
            },
        )
        self.assertEqual(data["character_id"], char.pk)
        self.assertEqual(data["character_guid"], char.guid)
        self.assertEqual(data["character_name"], "Alpha")
        self.assertEqual((data["metric"], data["days"]), (metric, 30))
        for point in data["points"]:
            self.assertEqual(set(point), {"date", "value"})
            self.assertRegex(point["date"], r"^\d{4}-\d{2}-\d{2}$")
            self.assertIsInstance(point["value"], str)
        return data

    def _assert_flow_points(self, data, last_two: list[str]) -> None:
        """Flow series must cover all 30 Bangkok days, not just non-empty ones."""
        points = data["points"]
        self.assertEqual(len(points), 30)
        values = [point["value"] for point in points]
        self.assertEqual(values[:-2], ["0"] * 28)
        self.assertEqual(values[-2:], last_two)

    def test_series_deliveries_buckets_in_bangkok(self):
        """SER-01: delivery income is summed per Bangkok day, own rows only."""
        response, char, day = asyncio.run(self._series_body("deliveries"))
        data = self._assert_series_shape(response, char, "deliveries")
        self._assert_flow_points(data, ["110", "220"])
        self.assertEqual(data["points"][-2]["date"], day.isoformat())

    def test_series_bank_balance_is_a_daily_closing_balance(self):
        """SER-02: balance is cumulative, flat days included, loan flow excluded.

        The checking account's live balance is 1000; its window flows are
        +100 (yesterday 23:30 BKK) and -30 (today 00:30 BKK), so the opening
        balance is 930 and the final point must equal 1000. A 99999 flow on
        the loan account (same BANK book) must not appear at all.
        """
        response, char, day = asyncio.run(self._series_body("bank_balance"))
        data = self._assert_series_shape(response, char, "bank_balance")
        points = data["points"]
        self.assertEqual(len(points), 30)
        self.assertEqual(points[-2]["date"], day.isoformat())
        self.assertEqual(points[-1]["date"], (day + timedelta(days=1)).isoformat())
        values = [point["value"] for point in points]
        self.assertEqual(values[:-2], ["930.00"] * 28)
        self.assertEqual(values[-2:], ["1030.00", "1000.00"])

    def test_series_bank_balance_no_account_is_read_only_zeros(self):
        """SER-02b: missing checking account returns zeros without writing Account."""

        async def run():
            player = await self._member()
            char = await Character.objects.aget(player=player, name="Alpha")
            response = await self._get(
                f"/series?character_guid={char.guid}&metric=bank_balance&days=5",
                player,
            )
            exists = await Account.objects.filter(character=char).aexists()
            return response, char, exists

        response, char, exists = asyncio.run(run())
        self.assertEqual(response.status_code, 200)
        self.assertFalse(exists)
        data = response.json()
        self.assertEqual(len(data["points"]), 5)
        self.assertTrue(all(p["value"] == "0" for p in data["points"]))

    def test_series_bank_cashflow_buckets_in_bangkok(self):
        """SER-02c: bank_cashflow returns daily Bangkok net credit-debit."""
        response, char, day = asyncio.run(self._series_body("bank_cashflow"))
        data = self._assert_series_shape(response, char, "bank_cashflow")
        self._assert_flow_points(data, ["100.00", "-30.00"])
        self.assertEqual(data["points"][-2]["date"], day.isoformat())

    def test_series_gov_contributions_buckets_in_bangkok(self):
        """SER-03: gov contributions aggregate per Bangkok day."""
        response, char, day = asyncio.run(self._series_body("gov"))
        data = self._assert_series_shape(response, char, "gov")
        self._assert_flow_points(data, ["100", "50"])
        self.assertEqual(data["points"][-2]["date"], day.isoformat())

    def test_series_jobs_excludes_non_job_deliveries(self):
        """SER-04: the jobs series only counts job-linked delivery income."""
        response, char, day = asyncio.run(self._series_body("jobs"))
        data = self._assert_series_shape(response, char, "jobs")
        self._assert_flow_points(data, ["110", "220"])
        self.assertEqual(data["points"][-2]["date"], day.isoformat())

    async def _series_clamp_guard_body(self):
        player = await self._member()
        other = await self._other()
        canary = await Character.objects.aget(player=other, name="Canary")
        alpha = await Character.objects.aget(player=player, name="Alpha")
        capped = await self._get(
            f"/series?character_guid={alpha.guid}&metric=deliveries&days=9999", player
        )
        floored = await self._get(
            f"/series?character_guid={alpha.guid}&metric=deliveries&days=0", player
        )
        foreign = await self._get(
            f"/series?character_guid={canary.guid}&metric=deliveries", player
        )
        unknown = await self._get(
            "/series?character_guid=NO-SUCH-GUID&metric=deliveries", player
        )
        non_member = await self._get(
            f"/series?character_guid={alpha.guid}&metric=deliveries",
            player,
            member=False,
        )
        no_guid = await self.fixtures.make_member(character_names=("No GUID",))
        async for character in Character.objects.filter(player=no_guid):
            await Character.objects.filter(pk=character.pk).aupdate(guid=None)
        empty = await self._get("/series?metric=deliveries", no_guid)
        return capped, floored, foreign, unknown, non_member, empty

    def test_series_days_clamp_guard_and_empty_state(self):
        """SER-05: days clamped to [1, 365], shared guard, empty point list."""
        capped, floored, foreign, unknown, non_member, empty = asyncio.run(
            self._series_clamp_guard_body()
        )
        self.assertEqual(capped.status_code, 200)
        self.assertEqual(floored.status_code, 200)
        self.assertEqual(capped.json()["days"], MAX_DAYS)
        self.assertEqual(floored.json()["days"], 1)
        for response in (foreign, unknown):
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json(), {"error": "invalid_character"})
        self.assertEqual(non_member.status_code, 403)
        self.assertEqual(non_member.json(), {"error": "not_member"})
        self.assertEqual(empty.status_code, 200)
        data = empty.json()
        self.assertIsNone(data["character_id"])
        self.assertEqual(data["points"], [])


class DashboardStreakTests(TestCase):
    """STREAK-I: the dashboard mirror of the in-game daily login reward."""

    def setUp(self) -> None:
        self.client = TestAsyncClient(MODULE.dashboard_router)
        self.fixtures = FeatureFixtures()

    def tearDown(self) -> None:
        asyncio.run(self.fixtures.cleanup())

    async def _get(self, path: str, player, *, member: bool = True):
        token = signed_token(
            player,
            member=member,
            discord_user={"id": str(player.discord_user_id), "username": "tester"},
        )
        return await cast(
            Any, self.client.get(path, headers={"Authorization": f"Bearer {token}"})
        )

    async def _set_streak(
        self, player, streak: int, *, used: int = 0, last: date | None = None
    ):
        from amc.models import Player

        await Player.objects.filter(pk=player.pk).aupdate(
            login_streak=streak,
            login_shields_used=used,
            last_login_reward_date=last,
        )

    def test_streak_reports_banked_shield_and_tag(self):
        """STREAK-U-01: 9 days -> one shield banked, next in 5, tag L9."""
        response = asyncio.run(
            self._streak_body(9, last=timezone.localdate() - timedelta(days=1))
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["current_streak"], 9)
        self.assertEqual(data["shields_earned"], 1)
        self.assertEqual(data["shields_available"], 1)
        self.assertEqual(data["shields_used"], 0)
        self.assertEqual(data["next_shield_in"], 5)
        self.assertEqual(data["shield_every_days"], 7)
        self.assertFalse(data["claimed_today"])
        self.assertEqual(data["name_tag"], "L9")
        self.assertEqual(data["tag_min_streak"], LOGIN_STREAK_TAG_MIN)
        # One skipped day would be covered by the shield: 9 -> 10.
        self.assertEqual(data["next_reward"], reward_amount_for_streak(10))

    async def _streak_body(self, streak: int, **kwargs):
        player = await self.fixtures.make_member(character_names=["Alpha"])
        await self._set_streak(player, streak, **kwargs)
        return await self._get("/streak", player)

    def test_streak_below_tag_threshold_shows_no_tag(self):
        """STREAK-U-02: 3 days is below the tag threshold and banks nothing."""
        response = asyncio.run(self._streak_body(3))
        data = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(data["current_streak"], 3)
        self.assertIsNone(data["name_tag"])
        self.assertEqual(data["shields_earned"], 0)
        self.assertEqual(data["shields_available"], 0)
        self.assertEqual(data["next_shield_in"], 4)

    def test_streak_claimed_today_is_frozen(self):
        """STREAK-U-03: a claimed day does not advance the streak again."""
        response = asyncio.run(
            self._streak_body(8, last=timezone.localdate())
        )
        data = response.json()
        self.assertTrue(data["claimed_today"])
        self.assertEqual(data["last_claim_date"], timezone.localdate().isoformat())
        self.assertEqual(data["current_streak"], 8)
        self.assertEqual(data["next_reward"], reward_amount_for_streak(8))

    def test_streak_spent_shield_is_subtracted(self):
        """STREAK-U-04: spent shields come off the earned count (2 of 3 spent)."""
        response = asyncio.run(
            self._streak_body(
                22, used=2, last=timezone.localdate() - timedelta(days=2)
            )
        )
        data = response.json()
        self.assertEqual(data["shields_earned"], 3)
        self.assertEqual(data["shields_used"], 2)
        self.assertEqual(data["shields_available"], 1)
        # Yesterday was missed but a shield covers it: the next claim is day 23.
        self.assertEqual(data["next_reward"], reward_amount_for_streak(23))
        self.assertEqual(data["max_reward"], MAX_REWARD)

    def test_streak_long_absence_reports_reset_on_next_claim(self):
        """STREAK-U-05: a gap wider than the shields resets the next claim to 1."""
        response = asyncio.run(
            self._streak_body(
                30, used=4, last=timezone.localdate() - timedelta(days=10)
            )
        )
        data = response.json()
        self.assertEqual(data["next_reward"], reward_amount_for_streak(1))
        # The stored streak is still what the player's tag shows until a claim.
        self.assertEqual(data["name_tag"], "L30")

    def test_streak_is_account_wide_and_guarded(self):
        """STREAK-I-01: no character scoping; the shared member guard applies."""
        blocked, scoped = asyncio.run(self._streak_guard_body())
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(blocked.json(), {"error": "not_member"})
        self.assertEqual(scoped.status_code, 200)
        # A stray character_guid is ignored: the payload never becomes
        # character-scoped, so it carries no character fields at all.
        self.assertNotIn("character_guid", scoped.json())

    async def _streak_guard_body(self):
        player = await self.fixtures.make_member(character_names=["Alpha"])
        await self._set_streak(player, 5)
        return (
            await self._get("/streak", player, member=False),
            await self._get("/streak?character_guid=NO-SUCH-GUID", player),
        )
