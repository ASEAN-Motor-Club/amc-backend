"""Tests for dashboard government, UBI, and treasury endpoints.

Covers EP-57, EP-59, EP-108, and EP-109. Async pytest functions commit outside
Django's TestCase transaction, so every created row is tracked and cleaned up in
``finally`` blocks.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from django.core.cache import cache
from django.utils import timezone
from ninja.testing import TestAsyncClient

from amc.api import dashboard_gov_routes
from amc.models import (
    Character,
    DashboardAuditLog,
    JobPostingConfig,
    MinistryCandidacy,
    MinistryElection,
    MinistryTerm,
    MinistryVote,
    PoliceSession,
)
from amc.test_dashboard_helpers import (
    DashboardFixtures,
    isolated_finance_state,
    signed_token,
)
from amc.ubi import handout_ubi
from amc_finance.models import (
    Account,
    BankPolicy,
    DailyTreasurySnapshot,
    JournalEntry,
    LedgerEntry,
)


@asynccontextmanager
async def _client():
    router = dashboard_gov_routes.dashboard_gov_router
    prev_api = getattr(router, "api", None)
    async with isolated_finance_state():
        try:
            yield TestAsyncClient(router)
        finally:
            router.api = prev_api


def _headers(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_gov_endpoints_require_auth_and_membership():
    fixtures = DashboardFixtures()
    try:
        player = await fixtures.make_member(character_names=["MemberOne"])
        non_member_headers = _headers(signed_token(player, member=False))

        async with _client() as client:
            for method, path in (
                ("get", "/gov/overview"),
                ("get", "/gov/treasury"),
                ("post", "/gov/activate"),
                ("post", "/character/ubi"),
            ):
                unauth = await cast(Any, getattr(client, method)(path))
                assert unauth.status_code == 401

                forbidden = await cast(
                    Any, getattr(client, method)(path, headers=non_member_headers)
                )
                assert forbidden.status_code == 403
                assert forbidden.json() == {"error": "not_member"}
    finally:
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_gov_overview_leaderboard_and_rank_order():
    fixtures = DashboardFixtures()
    try:
        caller = await fixtures.make_member(character_names=["CallerMain", "CallerZero"])
        caller_char = await Character.objects.aget(player=caller, name="CallerMain")
        zero_char = await Character.objects.aget(player=caller, name="CallerZero")

        other = await fixtures.make_other_player(
            character_names=[f"GovLeader{i:02d}" for i in range(11)]
        )
        leaders = [
            c async for c in Character.objects.filter(player=other).order_by("name")
        ]
        # Assign descending contributions to 11 other characters: 110k..10k
        for idx, leader in enumerate(leaders):
            leader.gov_employee_contributions = (11 - idx) * 100_000
            await leader.asave(update_fields=["gov_employee_contributions"])

        # Caller sits at 550k -> should rank above 500k and below 600k
        caller_char.gov_employee_contributions = 550_000
        caller_char.gov_employee_until = timezone.now() + timedelta(hours=6)
        await caller_char.asave(
            update_fields=["gov_employee_contributions", "gov_employee_until"]
        )

        token = signed_token(caller, member=True)
        async with _client() as client:
            resp = await cast(
                Any,
                client.get(
                    f"/gov/overview?character_guid={caller_char.guid}",
                    headers=_headers(token),
                ),
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["character_guid"] == caller_char.guid
            assert data["is_gov_employee"] is True
            assert data["gov_employee_level"] == 2
            assert data["gov_employee_contributions"] == 550_000
            assert len(data["top_10"]) == 10
            contribs = [row["contributions"] for row in data["top_10"]]
            assert contribs == sorted(contribs, reverse=True)
            assert [row["rank"] for row in data["top_10"]] == list(range(1, 11))
            expected_rank = (
                await Character.objects.filter(
                    gov_employee_contributions__gt=550_000
                ).acount()
                + 1
            )
            assert data["rank"] == expected_rank
            assert data["total_ranked"] >= 12

            # Zero-contribution character is unranked
            zero_resp = await cast(
                Any,
                client.get(
                    f"/gov/overview?character_guid={zero_char.guid}",
                    headers=_headers(token),
                ),
            )
            assert zero_resp.status_code == 200
            assert zero_resp.json()["rank"] is None

            # Foreign character GUID rejected with 403
            foreign_resp = await cast(
                Any,
                client.get(
                    f"/gov/overview?character_guid={leaders[0].guid}",
                    headers=_headers(token),
                ),
            )
            assert foreign_resp.status_code == 403
            assert foreign_resp.json() == {"error": "invalid_character"}
    finally:
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_gov_overview_ubi_formula_parity_and_payouts():
    async with isolated_finance_state():
        await _run_gov_overview_ubi_formula_parity_and_payouts()


async def _run_gov_overview_ubi_formula_parity_and_payouts():
    fixtures = DashboardFixtures()
    created_accounts: list[int] = []
    created_journals: list[int] = []
    created_ledger: list[int] = []
    police_session_ids: list[int] = []
    prev_treasury_balance: Decimal | None = None
    try:
        await cache.adelete("economy:activity_multiplier:v1")
        player = await fixtures.make_member(character_names=["UbiDriver"])
        char = await Character.objects.aget(player=player, name="UbiDriver")
        char.driver_level = 120
        char.ubi_multiplier = 1.0
        char.reject_ubi = False
        await char.asave(
            update_fields=["driver_level", "ubi_multiplier", "reject_ubi"]
        )

        # Ensure Treasury Fund is above the 5M UBI floor
        treasury_fund, _ = await Account.objects.aget_or_create(
            account_type=Account.AccountType.ASSET,
            book=Account.Book.GOVERNMENT,
            character=None,
            name="Treasury Fund",
        )
        prev_treasury_balance = treasury_fund.balance
        treasury_fund.balance = Decimal("25000000.00")
        await treasury_fund.asave(update_fields=["balance"])

        expenses_acct, _ = await Account.objects.aget_or_create(
            account_type=Account.AccountType.EXPENSE,
            book=Account.Book.GOVERNMENT,
            character=None,
            name="Treasury Expenses",
        )
        created_accounts.extend([treasury_fund.pk, expenses_acct.pk])

        # Seed recent and stale UBI ledger entries + an unrelated subsidy entry
        today = timezone.now().date()
        j_recent = await JournalEntry.objects.acreate(
            date=today, description="Universal Basic Income"
        )
        j_gov = await JournalEntry.objects.acreate(
            date=today, description="Government Salary"
        )
        j_old = await JournalEntry.objects.acreate(
            date=today - timedelta(days=45), description="Police Salary"
        )
        j_other = await JournalEntry.objects.acreate(
            date=today, description="Cargo Subsidy"
        )
        created_journals.extend([j_recent.pk, j_gov.pk, j_old.pk, j_other.pk])
        for journal, amt in (
            (j_recent, Decimal("1800")),
            (j_gov, Decimal("3600")),
            (j_old, Decimal("4000")),
            (j_other, Decimal("9999")),
        ):
            entry = await LedgerEntry.objects.acreate(
                journal_entry=journal,
                account=expenses_acct,
                debit=amt,
                credit=Decimal("0"),
            )
            created_ledger.append(entry.pk)

        await BankPolicy.objects.aupdate_or_create(
            pk=1, defaults={"gov_salary_multiplier": Decimal("2.000")}
        )
        await JobPostingConfig.aget_config()

        # Run actual handout_ubi with activity=1.0 to capture exact active & AFK transfers
        mock_transfer_active = AsyncMock()
        mock_transfer_afk = AsyncMock()

        async def _run_handout(is_active: bool, transfer_mock: AsyncMock) -> int:
            with (
                patch("amc.ubi.get_activity_multiplier", AsyncMock(return_value=1.0)),
                patch("amc.ubi.get_players", AsyncMock(return_value=[(str(player.unique_id), {"character_guid": char.guid})])),
                patch("amc.ubi.CharacterLocation.batch_get_character_activity", AsyncMock(return_value={char.id: (True, is_active)})),
                patch("amc.ubi.send_fund_to_player_wallet", AsyncMock()),
                patch("amc.ubi.transfer_money", transfer_mock),
                patch("amc.ubi.on_player_profit", AsyncMock()),
            ):
                await handout_ubi({"http_client": AsyncMock(), "http_client_mod": AsyncMock()})
            return int(transfer_mock.call_args[0][1])

        actual_active = await _run_handout(True, mock_transfer_active)
        actual_afk = await _run_handout(False, mock_transfer_afk)

        token = signed_token(player, member=True)
        with patch(
            "amc.api.dashboard_gov_routes.get_activity_multiplier",
            AsyncMock(return_value=1.0),
        ):
            async with _client() as client:
                resp = await cast(
                    Any,
                    client.get(
                        f"/gov/overview?character_guid={char.guid}",
                        headers=_headers(token),
                    ),
                )
                assert resp.status_code == 200
                data = resp.json()
                assert data["ubi_active"] is True
                assert data["treasury_floor"] == 5_000_000
                assert data["salary_multiplier"] == 1.0
                assert data["estimated_active_payout"] == actual_active
                assert data["estimated_afk_payout"] == actual_afk
                assert data["ubi_30d_total"] >= 5400.0
                descriptions = [row["description"] for row in data["ubi_payouts"]]
                assert "Universal Basic Income" in descriptions
                assert "Government Salary" in descriptions
                assert "Cargo Subsidy" not in descriptions

                # Gov employee + active PoliceSession both yield 2x (not 4x)
                char.gov_employee_until = timezone.now() + timedelta(hours=4)
                await char.asave(update_fields=["gov_employee_until"])
                session = await PoliceSession.objects.acreate(character=char)
                police_session_ids.append(session.pk)

                actual_gov_police_active = await _run_handout(True, AsyncMock())
                resp_2x = await cast(
                    Any,
                    client.get(
                        f"/gov/overview?character_guid={char.guid}",
                        headers=_headers(token),
                    ),
                )
                assert resp_2x.status_code == 200
                data_2x = resp_2x.json()
                assert data_2x["is_police_on_duty"] is True
                assert data_2x["salary_multiplier"] == 2.0
                assert data_2x["estimated_active_payout"] == actual_gov_police_active
                assert data_2x["estimated_active_payout"] == actual_active * 2

                # Reject UBI zeroes estimated payouts
                char.reject_ubi = True
                await char.asave(update_fields=["reject_ubi"])
                resp_opt_out = await cast(
                    Any,
                    client.get(
                        f"/gov/overview?character_guid={char.guid}",
                        headers=_headers(token),
                    ),
                )
                assert resp_opt_out.status_code == 200
                assert resp_opt_out.json()["estimated_active_payout"] == 0
                assert resp_opt_out.json()["estimated_afk_payout"] == 0

                # Treasury below floor marks ubi_active False and zeroes payouts
                char.reject_ubi = False
                await char.asave(update_fields=["reject_ubi"])
                treasury_fund.balance = Decimal("4999999.00")
                await treasury_fund.asave(update_fields=["balance"])
                resp_floor = await cast(
                    Any,
                    client.get(
                        f"/gov/overview?character_guid={char.guid}",
                        headers=_headers(token),
                    ),
                )
                assert resp_floor.status_code == 200
                assert resp_floor.json()["ubi_active"] is False
                assert resp_floor.json()["estimated_active_payout"] == 0
                assert resp_floor.json()["estimated_afk_payout"] == 0
    finally:
        await cache.adelete("economy:activity_multiplier:v1")
        if police_session_ids:
            await PoliceSession.objects.filter(pk__in=police_session_ids).adelete()
        if created_ledger:
            await LedgerEntry.objects.filter(pk__in=created_ledger).adelete()
        if created_journals:
            await JournalEntry.objects.filter(pk__in=created_journals).adelete()
        if prev_treasury_balance is not None:
            await Account.objects.filter(
                account_type=Account.AccountType.ASSET,
                book=Account.Book.GOVERNMENT,
                character=None,
                name="Treasury Fund",
            ).aupdate(balance=prev_treasury_balance)
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_gov_treasury_serialization_donors_and_ministry():
    async with isolated_finance_state():
        await _run_gov_treasury_serialization_donors_and_ministry()


async def _run_gov_treasury_serialization_donors_and_ministry():
    fixtures = DashboardFixtures()
    created_journals: list[int] = []
    created_ledger: list[int] = []
    snapshot_dates: list[date] = []
    term_ids: list[int] = []
    election_ids: list[int] = []
    try:
        player = await fixtures.make_member(
            character_names=["BigDonor"], discord_name="MinisterAlice"
        )
        donor = await Character.objects.aget(player=player, name="BigDonor")
        donor.total_donations = 2_500_000
        await donor.asave(update_fields=["total_donations"])

        treasury_fund, _ = await Account.objects.aget_or_create(
            account_type=Account.AccountType.ASSET,
            book=Account.Book.GOVERNMENT,
            character=None,
            name="Treasury Fund",
        )
        reserves, _ = await Account.objects.aget_or_create(
            account_type=Account.AccountType.ASSET,
            book=Account.Book.GOVERNMENT,
            character=None,
            name="Sovereign Reserves",
        )
        revenue, _ = await Account.objects.aget_or_create(
            account_type=Account.AccountType.REVENUE,
            book=Account.Book.GOVERNMENT,
            character=None,
            name="Treasury Revenue",
        )
        expenses, _ = await Account.objects.aget_or_create(
            account_type=Account.AccountType.EXPENSE,
            book=Account.Book.GOVERNMENT,
            character=None,
            name="Treasury Expenses",
        )

        yesterday = (timezone.now() - timedelta(days=1)).date()
        j1 = await JournalEntry.objects.acreate(
            date=yesterday, description="Player Donation", creator=donor
        )
        j2 = await JournalEntry.objects.acreate(
            date=yesterday, description="Universal Basic Income"
        )
        created_journals.extend([j1.pk, j2.pk])
        for journal, account, debit, credit in (
            (j1, revenue, Decimal("0"), Decimal("50000")),
            (j1, treasury_fund, Decimal("50000"), Decimal("0")),
            (j2, expenses, Decimal("12000"), Decimal("0")),
            (j2, treasury_fund, Decimal("0"), Decimal("12000")),
        ):
            le = await LedgerEntry.objects.acreate(
                journal_entry=journal, account=account, debit=debit, credit=credit
            )
            created_ledger.append(le.pk)

        snap_date = yesterday - timedelta(days=2)
        await DailyTreasurySnapshot.objects.aupdate_or_create(
            date=snap_date,
            defaults={
                "treasury_balance": Decimal("10000000"),
                "reserves_balance": Decimal("3000000"),
                "total_income": Decimal("250000"),
                "total_expenses": Decimal("100000"),
                "surplus": Decimal("150000"),
                "wealth_tax_collected": Decimal("20000"),
                "nirc_amount": Decimal("5000"),
                "data": {
                    "date_start": snap_date.isoformat(),
                    "date_end": snap_date.isoformat(),
                    "income": {"total": 250000.0, "breakdown": {}},
                    "expenses": {"total": 100000.0, "breakdown": {}},
                    "surplus": 150000.0,
                    "treasury_balance": 10000000.0,
                    "reserves_balance": 3000000.0,
                    "nirc_amount": 5000.0,
                    "wealth_tax_collected": 20000.0,
                },
            },
        )
        snapshot_dates.append(snap_date)

        now = timezone.now()
        term = await MinistryTerm.objects.acreate(
            minister=player,
            start_date=now - timedelta(days=5),
            end_date=now + timedelta(days=25),
            initial_budget=Decimal("1000000"),
            current_budget=Decimal("750000"),
            total_spent=Decimal("250000"),
            is_active=True,
            created_jobs_count=4,
            expired_jobs_count=1,
        )
        term_ids.append(term.pk)

        election = await MinistryElection.objects.acreate(
            candidacy_end_at=now - timedelta(days=10),
            poll_end_at=now - timedelta(days=5),
            winner=player,
            term_created=term,
            is_processed=True,
        )
        election_ids.append(election.pk)
        cand = await MinistryCandidacy.objects.acreate(
            election=election, candidate=player, manifesto="More cargo jobs"
        )
        await MinistryVote.objects.acreate(
            election=election, voter=player, candidate=cand
        )

        token = signed_token(player, member=True)
        async with _client() as client:
            resp = await cast(
                Any, client.get("/gov/treasury", headers=_headers(token))
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["is_snapshot"] is False
            assert isinstance(data["balance"], float)
            assert data["total_income"] >= 50000.0
            assert data["total_expenses"] >= 12000.0
            assert data["top_donors"][0]["name"] == "BigDonor"
            assert data["top_donors"][0]["total_donations"] == 2_500_000
            assert len(data["trend"]["labels"]) == 7
            assert data["ministry_term"]["minister_name"] == "MinisterAlice"
            assert data["ministry_term"]["created_jobs_count"] == 4
            assert len(data["recent_elections"]) >= 1
            assert data["recent_elections"][0]["candidates"][0]["vote_count"] == 1

            # Snapshot lookup by target_date
            snap_resp = await cast(
                Any,
                client.get(
                    f"/gov/treasury?target_date={snap_date.isoformat()}",
                    headers=_headers(token),
                ),
            )
            assert snap_resp.status_code == 200
            snap_data = snap_resp.json()
            assert snap_data["is_snapshot"] is True
            assert snap_data["surplus"] == 150000.0

            # Invalid target_date returns 400
            bad_resp = await cast(
                Any,
                client.get("/gov/treasury?target_date=not-a-date", headers=_headers(token)),
            )
            assert bad_resp.status_code == 400
            assert bad_resp.json() == {"error": "invalid_date"}
    finally:
        if election_ids:
            await MinistryElection.objects.filter(pk__in=election_ids).adelete()
        if term_ids:
            await MinistryTerm.objects.filter(pk__in=term_ids).adelete()
        if snapshot_dates:
            await DailyTreasurySnapshot.objects.filter(date__in=snapshot_dates).adelete()
        if created_ledger:
            await LedgerEntry.objects.filter(pk__in=created_ledger).adelete()
        if created_journals:
            await JournalEntry.objects.filter(pk__in=created_journals).adelete()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_gov_activate_offline_online_and_idempotent():
    fixtures = DashboardFixtures()
    try:
        player = await fixtures.make_member(character_names=["GovRunner"])
        other = await fixtures.make_other_player(character_names=["ForeignChar"])
        char = await Character.objects.aget(player=player, name="GovRunner")
        foreign_char = await Character.objects.aget(player=other, name="ForeignChar")
        char.gov_employee_contributions = 1_000_000
        await char.asave(update_fields=["gov_employee_contributions"])

        token = signed_token(player, member=True)
        async with _client() as client:
            # 1. Offline activation -> DB activates, tag_deferred=True, audit written
            with patch(
                "amc.api.dashboard_gov_routes.is_character_online",
                AsyncMock(return_value=False),
            ):
                resp = await cast(
                    Any,
                    client.post(
                        "/gov/activate",
                        json={"character_guid": char.guid},
                        headers=_headers(token),
                    ),
                )
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "activated"
            assert body["level"] == 3
            assert body["until"] is not None
            assert body["tag_deferred"] is True

            await char.arefresh_from_db()
            assert char.is_gov_employee is True
            assert char.gov_employee_level == 3

            audit = await DashboardAuditLog.objects.filter(
                actor_player=player, action="gov.activate"
            ).afirst()
            assert audit is not None
            assert audit.detail["tag_deferred"] is True

            # 2. Idempotent when already active
            resp_again = await cast(
                Any,
                client.post(
                    "/gov/activate",
                    json={"character_guid": char.guid},
                    headers=_headers(token),
                ),
            )
            assert resp_again.status_code == 200
            assert resp_again.json()["status"] == "already_active"
            assert resp_again.json()["level"] == 3

            # 3. Reset role and test online activation path
            char.gov_employee_until = None
            char.gov_employee_level = 0
            await char.asave(update_fields=["gov_employee_until", "gov_employee_level"])

            with (
                patch(
                    "amc.api.dashboard_gov_routes.is_character_online",
                    AsyncMock(return_value=True),
                ),
                patch(
                    "amc.player_tags.set_character_name",
                    AsyncMock(),
                ),
            ):
                resp_online = await cast(
                    Any,
                    client.post(
                        "/gov/activate",
                        json={"character_guid": char.guid},
                        headers=_headers(token),
                    ),
                )
            assert resp_online.status_code == 200
            assert resp_online.json()["status"] == "activated"
            assert resp_online.json()["tag_deferred"] is False

            # 4. Foreign GUID rejected (IDOR)
            resp_foreign = await cast(
                Any,
                client.post(
                    "/gov/activate",
                    json={"character_guid": foreign_char.guid},
                    headers=_headers(token),
                ),
            )
            assert resp_foreign.status_code == 403
            assert resp_foreign.json() == {"error": "invalid_character"}
            await foreign_char.arefresh_from_db()
            assert foreign_char.is_gov_employee is False
    finally:
        await DashboardAuditLog.objects.filter(
            actor_player_id__in=fixtures.tracked_players
        ).adelete()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_ubi_toggle_idor_and_audit():
    fixtures = DashboardFixtures()
    try:
        player = await fixtures.make_member(character_names=["UbiToggleChar"])
        other = await fixtures.make_other_player(character_names=["VictimChar"])
        char = await Character.objects.aget(player=player, name="UbiToggleChar")
        victim = await Character.objects.aget(player=other, name="VictimChar")
        assert char.reject_ubi is False

        token = signed_token(player, member=True)
        async with _client() as client:
            # Implicit toggle False -> True
            r1 = await cast(
                Any,
                client.post(
                    "/character/ubi",
                    json={"character_guid": char.guid},
                    headers=_headers(token),
                ),
            )
            assert r1.status_code == 200
            assert r1.json() == {
                "status": "ok",
                "character_guid": char.guid,
                "reject_ubi": True,
            }
            await char.arefresh_from_db()
            assert char.reject_ubi is True

            # Explicit set False
            r2 = await cast(
                Any,
                client.post(
                    "/character/ubi",
                    json={"character_guid": char.guid, "reject_ubi": False},
                    headers=_headers(token),
                ),
            )
            assert r2.status_code == 200
            assert r2.json()["reject_ubi"] is False
            await char.arefresh_from_db()
            assert char.reject_ubi is False

            audits = [
                a
                async for a in DashboardAuditLog.objects.filter(
                    actor_player=player, action="character.ubi"
                ).order_by("id")
            ]
            assert len(audits) == 2
            assert audits[0].detail == {"reject_ubi": True}
            assert audits[1].detail == {"reject_ubi": False}

            # IDOR check: foreign character_guid -> 403 and victim unchanged
            r_foreign = await cast(
                Any,
                client.post(
                    "/character/ubi",
                    json={"character_guid": victim.guid, "reject_ubi": True},
                    headers=_headers(token),
                ),
            )
            assert r_foreign.status_code == 403
            assert r_foreign.json() == {"error": "invalid_character"}
            await victim.arefresh_from_db()
            assert victim.reject_ubi is False
    finally:
        await DashboardAuditLog.objects.filter(
            actor_player_id__in=fixtures.tracked_players
        ).adelete()
        await fixtures.cleanup()
