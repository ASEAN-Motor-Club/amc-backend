"""Tests for ``amc.api.dashboard_money_routes`` (EP-10, EP-50, EP-52..EP-56, EP-58)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from django.utils import timezone
from ninja.testing import TestAsyncClient

from amc.api import dashboard_money_routes, dashboard_write_support
from amc.models import (
    DashboardAuditLog,
    DashboardIdempotencyKey,
    Delivery,
    Voucher,
)
from amc.test_dashboard_helpers import (
    DashboardFixtures,
    isolated_finance_state,
    signed_token,
)
from amc_finance.loans import get_player_bank_balance, get_player_loan_balance
from amc_finance.models import Account, JournalEntry, LedgerEntry
from amc_finance.services import register_player_deposit


@asynccontextmanager
async def _isolated_client():
    router = dashboard_money_routes.dashboard_money_router
    prev_api = getattr(router, "api", None)
    async with isolated_finance_state():
        try:
            yield TestAsyncClient(router)
        finally:
            router.api = prev_api


async def _cleanup_finance_for_characters(
    character_ids: list[int], player_ids: list[int]
) -> None:
    if character_ids:
        await LedgerEntry.objects.filter(
            account__character_id__in=character_ids
        ).adelete()
        await LedgerEntry.objects.filter(
            journal_entry__creator_id__in=character_ids
        ).adelete()
        await JournalEntry.objects.filter(creator_id__in=character_ids).adelete()
        await Account.objects.filter(character_id__in=character_ids).adelete()
        await Delivery.objects.filter(character_id__in=character_ids).adelete()
    if player_ids:
        await Voucher.objects.filter(player_id__in=player_ids).adelete()
        await Voucher.objects.filter(claimed_by_id__in=character_ids).adelete()
        await DashboardAuditLog.objects.filter(actor_player_id__in=player_ids).adelete()
        await DashboardIdempotencyKey.objects.filter(player_id__in=player_ids).adelete()


async def _seed_treasury(amount: Decimal = Decimal("50000000")) -> None:
    treasury_fund, _ = await Account.objects.aget_or_create(
        account_type=Account.AccountType.ASSET,
        book=Account.Book.GOVERNMENT,
        character=None,
        name="Treasury Fund",
    )
    if treasury_fund.balance < amount:
        treasury_fund.balance = amount
        await treasury_fund.asave(update_fields=["balance"])


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_money_endpoints_auth_and_cross_player_idor():
    fixtures = DashboardFixtures()
    async with _isolated_client() as client:
        try:
            member = await fixtures.make_member(character_names=["MemberChar"])
            other = await fixtures.make_other_player(character_names=["OtherChar"])
            other_char = await other.characters.afirst()
            assert other_char is not None

            non_member_token = signed_token(member, member=False)
            member_token = signed_token(member, member=True)

            calls: list[tuple[str, str, dict[str, Any] | None]] = [
                ("get", f"/loans?character_guid={other_char.guid}", None),
                (
                    "post",
                    "/bank/preview",
                    {
                        "character_guid": other_char.guid,
                        "action": "donate",
                        "amount": 100,
                    },
                ),
                (
                    "post",
                    "/bank/donate",
                    {
                        "character_guid": other_char.guid,
                        "amount": 100,
                        "confirm_token": "x",
                    },
                ),
                (
                    "post",
                    "/bank/loan",
                    {
                        "character_guid": other_char.guid,
                        "amount": 100,
                        "confirm_token": "x",
                    },
                ),
                (
                    "post",
                    "/bank/burn",
                    {
                        "character_guid": other_char.guid,
                        "amount": 100,
                        "confirm_token": "x",
                    },
                ),
                (
                    "patch",
                    "/character/saving-rate",
                    {"character_guid": other_char.guid, "rate_percent": 10},
                ),
                (
                    "patch",
                    "/character/repayment-rate",
                    {"character_guid": other_char.guid, "rate_percent": 10},
                ),
                (
                    "post",
                    "/vouchers/redeem",
                    {"character_guid": other_char.guid, "code": "V-TEST01"},
                ),
            ]

            for method, path, body in calls:
                fn = getattr(client, method)
                kwargs: dict[str, Any] = {}
                if body is not None:
                    kwargs["json"] = body

                resp_unauth = await cast(Any, fn(path, **kwargs))
                assert resp_unauth.status_code == 401, (method, path)

                resp_non_member = await cast(
                    Any,
                    fn(
                        path,
                        headers={
                            "Authorization": f"Bearer {non_member_token}",
                            "Idempotency-Key": "k-auth-1",
                        },
                        **kwargs,
                    ),
                )
                assert resp_non_member.status_code == 403, (method, path)
                assert resp_non_member.json() == {"error": "not_member"}

                resp_idor = await cast(
                    Any,
                    fn(
                        path,
                        headers={
                            "Authorization": f"Bearer {member_token}",
                            "Idempotency-Key": "k-idor-1",
                        },
                        **kwargs,
                    ),
                )
                assert resp_idor.status_code == 403, (method, path)
                assert resp_idor.json() == {"error": "invalid_character"}
        finally:
            await _cleanup_finance_for_characters(
                fixtures.tracked_characters, fixtures.tracked_players
            )
            await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_get_loans_returns_credit_npl_and_history(settings):
    settings.MOD_SERVER_API_URL = "http://127.0.0.1:59999"
    fixtures = DashboardFixtures()
    async with _isolated_client() as client:
        try:
            player = await fixtures.make_member(character_names=["LoanChar"])
            character = await player.characters.afirst()
            assert character is not None
            character.driver_level = 100
            character.truck_level = 100
            character.credit_score = 135
            character.loan_repayment_rate = Decimal("0.60")
            await character.asave(
                update_fields=[
                    "driver_level",
                    "truck_level",
                    "credit_score",
                    "loan_repayment_rate",
                ]
            )
            await Delivery.objects.acreate(
                timestamp=timezone.now(),
                character=character,
                cargo_key="Coal",
                quantity=10,
                payment=400_000,
                subsidy=0,
            )

            token = signed_token(player, member=True)
            headers = {"Authorization": f"Bearer {token}"}

            with (
                patch.object(
                    dashboard_write_support,
                    "get_players_mod",
                    AsyncMock(return_value=[{"CharacterGuid": character.guid}]),
                ),
                patch.object(dashboard_money_routes, "transfer_money", AsyncMock()),
            ):
                preview = await cast(
                    Any,
                    client.post(
                        "/bank/preview",
                        json={
                            "character_guid": character.guid,
                            "action": "loan",
                            "amount": 600_000,
                        },
                        headers=headers,
                    ),
                )
                assert preview.status_code == 200
                confirm_token = preview.json()["confirm_token"]

                take_resp = await cast(
                    Any,
                    client.post(
                        "/bank/loan",
                        json={
                            "character_guid": character.guid,
                            "amount": 600_000,
                            "confirm_token": confirm_token,
                        },
                        headers={**headers, "Idempotency-Key": "loan-init-1"},
                    ),
                )
                assert take_resp.status_code == 200

            resp = await cast(
                Any,
                client.get(f"/loans?character_guid={character.guid}", headers=headers),
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["character_guid"] == character.guid
            assert data["credit_score"] == 135
            assert data["credit_label"] == "Very Good"
            assert data["repayment_rate"] == pytest.approx(0.6)
            assert data["has_delivery_history"] is True
            assert data["loan_balance"] > 600_000
            assert data["max_loan"] >= 600_000
            assert data["npl"] is not None
            assert data["npl"]["is_npl"] is True
            assert data["npl"]["repaid"] == 0
            assert data["npl"]["required"] > 0
            assert len(data["history"]) == 1
            assert data["history"][0]["kind"] == "loan"
            assert data["history"][0]["debit"] == data["loan_balance"]
        finally:
            await _cleanup_finance_for_characters(
                fixtures.tracked_characters, fixtures.tracked_players
            )
            await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_saving_and_repayment_rates_offline_bounds_and_audit():
    fixtures = DashboardFixtures()
    async with _isolated_client() as client:
        try:
            player = await fixtures.make_member(character_names=["RateChar"])
            character = await player.characters.afirst()
            assert character is not None
            character.last_online = timezone.now() - timedelta(days=5)
            await character.asave(update_fields=["last_online"])

            token = signed_token(player, member=True)
            headers = {"Authorization": f"Bearer {token}"}

            for endpoint in ("/character/saving-rate", "/character/repayment-rate"):
                for bad_rate in (-1, 101, 250):
                    resp_bad = await cast(
                        Any,
                        client.patch(
                            endpoint,
                            json={
                                "character_guid": character.guid,
                                "rate_percent": bad_rate,
                            },
                            headers=headers,
                        ),
                    )
                    assert resp_bad.status_code == 422
                    assert resp_bad.json() == {"error": "invalid_rate"}

            resp_save = await cast(
                Any,
                client.patch(
                    "/character/saving-rate",
                    json={"character_guid": character.guid, "rate_percent": 35},
                    headers=headers,
                ),
            )
            assert resp_save.status_code == 200
            assert resp_save.json()["rate_percent"] == 35

            resp_repay = await cast(
                Any,
                client.patch(
                    "/character/repayment-rate",
                    json={"character_guid": character.guid, "rate_percent": 75},
                    headers=headers,
                ),
            )
            assert resp_repay.status_code == 200
            assert resp_repay.json()["rate_percent"] == 75

            await character.arefresh_from_db()
            assert character.saving_rate == Decimal("0.35")
            assert character.loan_repayment_rate == Decimal("0.75")

            # Boundary values 0 and 100
            assert (
                await cast(
                    Any,
                    client.patch(
                        "/character/saving-rate",
                        json={"character_guid": character.guid, "rate_percent": 0},
                        headers=headers,
                    ),
                )
            ).status_code == 200
            assert (
                await cast(
                    Any,
                    client.patch(
                        "/character/repayment-rate",
                        json={"character_guid": character.guid, "rate_percent": 100},
                        headers=headers,
                    ),
                )
            ).status_code == 200

            audits = [
                a.action
                async for a in DashboardAuditLog.objects.filter(
                    actor_player=player
                ).order_by("created_at")
            ]
            assert "character_saving_rate" in audits
            assert "character_repayment_rate" in audits
        finally:
            await _cleanup_finance_for_characters(
                fixtures.tracked_characters, fixtures.tracked_players
            )
            await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_bank_donate_offline_safe_idempotency_and_audit(settings):
    settings.MOD_SERVER_API_URL = "http://127.0.0.1:59999"
    fixtures = DashboardFixtures()
    async with _isolated_client() as client:
        try:
            player = await fixtures.make_member(character_names=["DonorChar"])
            character = await player.characters.afirst()
            assert character is not None
            character.last_online = timezone.now() - timedelta(days=2)
            await character.asave(update_fields=["last_online"])
            await register_player_deposit(50_000, character, player)

            token = signed_token(player, member=True)
            headers = {"Authorization": f"Bearer {token}"}

            # Preview rejects insufficient balance
            bad_prev = await cast(
                Any,
                client.post(
                    "/bank/preview",
                    json={
                        "character_guid": character.guid,
                        "action": "donate",
                        "amount": 90_000,
                    },
                    headers=headers,
                ),
            )
            assert bad_prev.status_code == 409
            assert bad_prev.json() == {"error": "insufficient_funds"}

            prev = await cast(
                Any,
                client.post(
                    "/bank/preview",
                    json={
                        "character_guid": character.guid,
                        "action": "donate",
                        "amount": 15_000,
                    },
                    headers=headers,
                ),
            )
            assert prev.status_code == 200
            pdata = prev.json()
            assert pdata["fee"] == 0
            assert pdata["net_amount"] == 15_000
            assert pdata["balance_before"] == 50_000
            assert pdata["balance_after"] == 35_000
            assert pdata["requires_online"] is False
            confirm_token = pdata["confirm_token"]

            # Missing Idempotency-Key -> 400
            no_key = await cast(
                Any,
                client.post(
                    "/bank/donate",
                    json={
                        "character_guid": character.guid,
                        "amount": 15_000,
                        "confirm_token": confirm_token,
                    },
                    headers=headers,
                ),
            )
            assert no_key.status_code == 400
            assert no_key.json() == {"error": "idempotency_key_required"}

            # Tampered confirm_token -> 400
            bad_tok = await cast(
                Any,
                client.post(
                    "/bank/donate",
                    json={
                        "character_guid": character.guid,
                        "amount": 15_000,
                        "confirm_token": "bad.token",
                    },
                    headers={**headers, "Idempotency-Key": "donate-bad-tok"},
                ),
            )
            assert bad_tok.status_code == 400
            assert bad_tok.json() == {"error": "invalid_confirm_token"}

            # Offline donate succeeds
            with patch.object(
                dashboard_write_support, "get_players_mod", AsyncMock(return_value=[])
            ):
                ok_resp = await cast(
                    Any,
                    client.post(
                        "/bank/donate",
                        json={
                            "character_guid": character.guid,
                            "amount": 15_000,
                            "confirm_token": confirm_token,
                        },
                        headers={**headers, "Idempotency-Key": "donate-ok-1"},
                    ),
                )
            assert ok_resp.status_code == 200
            assert ok_resp.json()["balance_after"] == 35_000
            assert ok_resp.json()["total_donations"] == 15_000
            assert int(await get_player_bank_balance(character)) == 35_000

            # Idempotency replay returns 200 without debiting again
            replay = await cast(
                Any,
                client.post(
                    "/bank/donate",
                    json={
                        "character_guid": character.guid,
                        "amount": 15_000,
                        "confirm_token": confirm_token,
                    },
                    headers={**headers, "Idempotency-Key": "donate-ok-1"},
                ),
            )
            assert replay.status_code == 200
            assert replay.json()["balance_after"] == 35_000
            assert int(await get_player_bank_balance(character)) == 35_000

            # Idempotency conflict on different payload
            conflict = await cast(
                Any,
                client.post(
                    "/bank/donate",
                    json={
                        "character_guid": character.guid,
                        "amount": 20_000,
                        "confirm_token": confirm_token,
                    },
                    headers={**headers, "Idempotency-Key": "donate-ok-1"},
                ),
            )
            assert conflict.status_code == 409
            assert conflict.json() == {"error": "idempotency_conflict"}

            audit = await DashboardAuditLog.objects.filter(
                actor_player=player, action="bank_donate", outcome="ok"
            ).afirst()
            assert audit is not None
            assert audit.idempotency_key == "donate-ok-1"
        finally:
            await _cleanup_finance_for_characters(
                fixtures.tracked_characters, fixtures.tracked_players
            )
            await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_bank_loan_and_burn_online_gates_and_idempotency(settings):
    settings.MOD_SERVER_API_URL = "http://127.0.0.1:59999"
    fixtures = DashboardFixtures()
    async with _isolated_client() as client:
        try:
            player = await fixtures.make_member(character_names=["OnlineOnlyChar"])
            character = await player.characters.afirst()
            assert character is not None
            character.driver_level = 50
            character.last_online = timezone.now() - timedelta(hours=3)
            await character.asave(update_fields=["driver_level", "last_online"])
            await register_player_deposit(100_000, character, player)

            token = signed_token(player, member=True)
            headers = {"Authorization": f"Bearer {token}"}

            # Offline loan and burn -> 409 BEFORE any DB writes (no idempotency row created)
            with patch.object(
                dashboard_write_support, "get_players_mod", AsyncMock(return_value=[])
            ):
                off_loan = await cast(
                    Any,
                    client.post(
                        "/bank/loan",
                        json={
                            "character_guid": character.guid,
                            "amount": 10_000,
                            "confirm_token": "ignored",
                        },
                        headers={**headers, "Idempotency-Key": "off-loan-1"},
                    ),
                )
                assert off_loan.status_code == 409
                assert off_loan.json() == {"error": "offline"}

                off_burn = await cast(
                    Any,
                    client.post(
                        "/bank/burn",
                        json={
                            "character_guid": character.guid,
                            "amount": 10_000,
                            "confirm_token": "ignored",
                        },
                        headers={**headers, "Idempotency-Key": "off-burn-1"},
                    ),
                )
                assert off_burn.status_code == 409
                assert off_burn.json() == {"error": "offline"}

            assert not await DashboardIdempotencyKey.objects.filter(
                player=player, key__in=["off-loan-1", "off-burn-1"]
            ).aexists()

            # Loan fails delivery prerequisite when no Delivery exists
            loan_prev_no_deliv = await cast(
                Any,
                client.post(
                    "/bank/preview",
                    json={
                        "character_guid": character.guid,
                        "action": "loan",
                        "amount": 10_000,
                    },
                    headers=headers,
                ),
            )
            assert loan_prev_no_deliv.status_code == 409
            assert loan_prev_no_deliv.json() == {"error": "delivery_required"}

            await Delivery.objects.acreate(
                timestamp=timezone.now(),
                character=character,
                cargo_key="Coal",
                quantity=5,
                payment=100_000,
                subsidy=0,
            )

            # Online burn overdraft blocked
            burn_over = await cast(
                Any,
                client.post(
                    "/bank/preview",
                    json={
                        "character_guid": character.guid,
                        "action": "burn",
                        "amount": 500_000,
                    },
                    headers=headers,
                ),
            )
            assert burn_over.status_code == 409
            assert burn_over.json() == {"error": "insufficient_funds"}

            burn_prev = await cast(
                Any,
                client.post(
                    "/bank/preview",
                    json={
                        "character_guid": character.guid,
                        "action": "burn",
                        "amount": 25_000,
                    },
                    headers=headers,
                ),
            )
            assert burn_prev.status_code == 200
            burn_tok = burn_prev.json()["confirm_token"]
            assert burn_prev.json()["requires_online"] is True
            assert len(burn_prev.json()["warnings"]) > 0

            transfer_mock = AsyncMock()
            with (
                patch.object(
                    dashboard_write_support,
                    "get_players_mod",
                    AsyncMock(return_value=[{"CharacterGuid": character.guid}]),
                ),
                patch.object(dashboard_money_routes, "transfer_money", transfer_mock),
            ):
                burn_ok = await cast(
                    Any,
                    client.post(
                        "/bank/burn",
                        json={
                            "character_guid": character.guid,
                            "amount": 25_000,
                            "confirm_token": burn_tok,
                        },
                        headers={**headers, "Idempotency-Key": "burn-ok-1"},
                    ),
                )
                assert burn_ok.status_code == 200
                assert transfer_mock.await_count == 1
                assert transfer_mock.await_args.args[1] == -25_000
                assert transfer_mock.await_args.args[2] == "Burn"

                # Replay does not call transfer_money again
                burn_replay = await cast(
                    Any,
                    client.post(
                        "/bank/burn",
                        json={
                            "character_guid": character.guid,
                            "amount": 25_000,
                            "confirm_token": burn_tok,
                        },
                        headers={**headers, "Idempotency-Key": "burn-ok-1"},
                    ),
                )
                assert burn_replay.status_code == 200
                assert transfer_mock.await_count == 1

            # Online loan success + replay
            loan_prev = await cast(
                Any,
                client.post(
                    "/bank/preview",
                    json={
                        "character_guid": character.guid,
                        "action": "loan",
                        "amount": 20_000,
                    },
                    headers=headers,
                ),
            )
            assert loan_prev.status_code == 200
            loan_tok = loan_prev.json()["confirm_token"]

            loan_transfer_mock = AsyncMock()
            with (
                patch.object(
                    dashboard_write_support,
                    "get_players_mod",
                    AsyncMock(return_value=[{"CharacterGuid": character.guid}]),
                ),
                patch.object(
                    dashboard_money_routes, "transfer_money", loan_transfer_mock
                ),
            ):
                loan_ok = await cast(
                    Any,
                    client.post(
                        "/bank/loan",
                        json={
                            "character_guid": character.guid,
                            "amount": 20_000,
                            "confirm_token": loan_tok,
                        },
                        headers={**headers, "Idempotency-Key": "loan-ok-1"},
                    ),
                )
                assert loan_ok.status_code == 200
                assert loan_ok.json()["loan_balance_after"] == int(
                    await get_player_loan_balance(character)
                )
                assert loan_transfer_mock.await_count == 1
                assert loan_transfer_mock.await_args.args[1] == 20_000

                loan_replay = await cast(
                    Any,
                    client.post(
                        "/bank/loan",
                        json={
                            "character_guid": character.guid,
                            "amount": 20_000,
                            "confirm_token": loan_tok,
                        },
                        headers={**headers, "Idempotency-Key": "loan-ok-1"},
                    ),
                )
                assert loan_replay.status_code == 200
                assert loan_transfer_mock.await_count == 1

            # Audit rows created for both
            assert await DashboardAuditLog.objects.filter(
                actor_player=player, action="bank_burn", outcome="ok"
            ).aexists()
            assert await DashboardAuditLog.objects.filter(
                actor_player=player, action="bank_loan", outcome="ok"
            ).aexists()
        finally:
            await _cleanup_finance_for_characters(
                fixtures.tracked_characters, fixtures.tracked_players
            )
            await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_voucher_redeem_offline_rate_limit_and_double_claim_atomicity():
    fixtures = DashboardFixtures()
    async with _isolated_client() as client:
        try:
            await _seed_treasury()
            player = await fixtures.make_member(character_names=["VoucherChar"])
            character = await player.characters.afirst()
            assert character is not None
            other = await fixtures.make_other_player(
                character_names=["OtherVoucherChar"]
            )

            token = signed_token(player, member=True)
            headers = {"Authorization": f"Bearer {token}"}

            await Voucher.objects.acreate(
                code="V-OWNED1",
                player=other,
                amount=5_000,
                reason="Private reward",
            )
            await Voucher.objects.acreate(
                code="V-OPEN01",
                player=None,
                amount=12_500,
                reason="Event prize",
            )

            with patch.object(
                dashboard_money_routes,
                "check_rate_limit",
                AsyncMock(return_value=False),
            ):
                # Missing code -> 404
                resp_404 = await cast(
                    Any,
                    client.post(
                        "/vouchers/redeem",
                        json={"character_guid": character.guid, "code": "V-NOPE99"},
                        headers=headers,
                    ),
                )
                assert resp_404.status_code == 404
                assert resp_404.json() == {"error": "voucher_not_found"}

                # Wrong player's voucher -> 403
                resp_403 = await cast(
                    Any,
                    client.post(
                        "/vouchers/redeem",
                        json={"character_guid": character.guid, "code": "V-OWNED1"},
                        headers=headers,
                    ),
                )
                assert resp_403.status_code == 403
                assert resp_403.json() == {"error": "voucher_not_yours"}

                # Concurrent double-claim atomicity: exactly one succeeds, one gets 409
                r1, r2 = await asyncio.gather(
                    cast(
                        Any,
                        client.post(
                            "/vouchers/redeem",
                            json={"character_guid": character.guid, "code": "v-open01"},
                            headers=headers,
                        ),
                    ),
                    cast(
                        Any,
                        client.post(
                            "/vouchers/redeem",
                            json={"character_guid": character.guid, "code": "V-OPEN01"},
                            headers=headers,
                        ),
                    ),
                )
                statuses = sorted([r1.status_code, r2.status_code])
                assert statuses == [200, 409]
                assert int(await get_player_bank_balance(character)) == 12_500

            # Rate-limited -> 429
            with patch.object(
                dashboard_money_routes, "check_rate_limit", AsyncMock(return_value=True)
            ):
                resp_429 = await cast(
                    Any,
                    client.post(
                        "/vouchers/redeem",
                        json={"character_guid": character.guid, "code": "V-OPEN01"},
                        headers=headers,
                    ),
                )
                assert resp_429.status_code == 429
                assert resp_429.json() == {"error": "rate_limited"}

            assert await DashboardAuditLog.objects.filter(
                actor_player=player, action="voucher_redeem", outcome="ok"
            ).aexists()
        finally:
            await Voucher.objects.filter(code__in=["V-OWNED1", "V-OPEN01"]).adelete()
            await _cleanup_finance_for_characters(
                fixtures.tracked_characters, fixtures.tracked_players
            )
            await fixtures.cleanup()
