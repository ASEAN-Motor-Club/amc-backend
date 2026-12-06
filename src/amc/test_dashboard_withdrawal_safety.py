"""Regression tests for dashboard withdrawal safety fixes (P0-1, P0-2, P0-3).

Fixtures that touch the DB are cleaned up children-first in ``finally`` blocks
because async ORM writes commit outside ``TestCase`` rollback.
"""

import asyncio
import importlib
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from ninja.testing import TestAsyncClient

from amc.commands.finance import cmd_withdraw
from amc.models import PendingWalletPayout
from amc.test_dashboard_helpers import DashboardFixtures, signed_token
from amc_finance.loans import get_player_bank_balance
from amc_finance.models import Account, DashboardWithdrawal, JournalEntry, LedgerEntry
from amc_finance.services import register_player_deposit, register_player_withdrawal

MODULE = importlib.import_module("amc.api.dashboard_bank_routes")


async def _cleanup_all(fixtures: DashboardFixtures, prefix: str) -> None:
    char_ids = list(fixtures.tracked_characters)
    player_ids = list(fixtures.tracked_players)
    if player_ids:
        await DashboardWithdrawal.objects.filter(player_id__in=player_ids).adelete()
        await PendingWalletPayout.objects.filter(player_id__in=player_ids).adelete()
    await DashboardWithdrawal.objects.filter(
        idempotency_key__startswith=prefix
    ).adelete()
    if char_ids:
        account_ids = [
            pk
            async for pk in Account.objects.filter(
                character_id__in=char_ids
            ).values_list("pk", flat=True)
        ]
        journal_ids = [
            pk
            async for pk in JournalEntry.objects.filter(
                creator_id__in=char_ids
            ).values_list("pk", flat=True)
        ]
        if journal_ids:
            await LedgerEntry.objects.filter(journal_entry_id__in=journal_ids).adelete()
            await JournalEntry.objects.filter(pk__in=journal_ids).adelete()
        if account_ids:
            await LedgerEntry.objects.filter(account_id__in=account_ids).adelete()
            await Account.objects.filter(pk__in=account_ids).adelete()
    await fixtures.cleanup()


def _headers(token: str, key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Idempotency-Key": key}


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_p0_1_concurrent_resume_challenge_withdraws_once():
    """Concurrent confirmation resumes on one key produce one debit and one transfer."""
    fixtures = DashboardFixtures()
    prefix = f"p01-{uuid4().hex[:8]}-"
    client = TestAsyncClient(MODULE.dashboard_bank_router)
    try:
        player = await fixtures.make_member(character_names=["Racer"])
        character = await player.characters.filter(name="Racer").afirst()
        assert character is not None
        token = signed_token(player, member=True)
        await register_player_deposit(5_000_000, character, player)

        key = f"{prefix}resume"
        roster = [{"UniqueID": player.unique_id, "CharacterGuid": character.guid}]

        def verify(value, submitted):
            return "WXYZ", submitted == "WXYZ" and value == (1_000_000, character.guid)

        with (
            patch.object(MODULE, "get_players_mod", AsyncMock(return_value=roster)),
            patch.object(MODULE, "transfer_money", AsyncMock()),
            patch.object(
                MODULE, "with_verification_code", MagicMock(side_effect=verify)
            ),
        ):
            first = await client.post(
                "/bank/withdraw",
                json={"character_guid": character.guid, "amount": 1_000_000},
                headers=_headers(token, key),
            )
        assert first.status_code == 400
        assert first.json() == {
            "error": "confirmation_required",
            "confirmation_code": "WXYZ",
        }

        # Deterministic interleaving: if both coroutines pass _resume_challenge,
        # the second pauses in get_players_mod until the first finishes transfer_money
        # (and marks paid_at), which triggers the double-payout hole without the CAS.
        first_transfer_done = asyncio.Event()
        roster_calls = 0

        async def staggered_roster(_session, use_cache=False):
            nonlocal roster_calls
            roster_calls += 1
            if roster_calls > 1:
                try:
                    await asyncio.wait_for(first_transfer_done.wait(), timeout=0.5)
                except TimeoutError:
                    pass
            return roster

        transfer_mock = AsyncMock()

        async def slow_transfer(*args, **kwargs):
            await transfer_mock(*args, **kwargs)
            first_transfer_done.set()

        with (
            patch.object(MODULE, "get_players_mod", side_effect=staggered_roster),
            patch.object(MODULE, "transfer_money", side_effect=slow_transfer),
            patch.object(
                MODULE, "with_verification_code", MagicMock(side_effect=verify)
            ),
        ):
            r1, r2 = await asyncio.gather(
                client.post(
                    "/bank/withdraw",
                    json={
                        "character_guid": character.guid,
                        "amount": 1_000_000,
                        "confirmation_code": "WXYZ",
                    },
                    headers=_headers(token, key),
                ),
                client.post(
                    "/bank/withdraw",
                    json={
                        "character_guid": character.guid,
                        "amount": 1_000_000,
                        "confirmation_code": "WXYZ",
                    },
                    headers=_headers(token, key),
                ),
            )

        statuses = sorted([r1.status_code, r2.status_code])
        assert statuses == [200, 409]
        loser = r1 if r1.status_code == 409 else r2
        assert loser.json() == {"error": "withdrawal_in_progress"}

        assert transfer_mock.await_count == 1
        withdrawal_journals = await JournalEntry.objects.filter(
            creator=character, description="Dashboard Withdrawal"
        ).acount()
        assert withdrawal_journals == 1
        payout_count = await PendingWalletPayout.objects.filter(player=player).acount()
        assert payout_count == 1
        assert await get_player_bank_balance(character) == Decimal(4_000_000)
    finally:
        await _cleanup_all(fixtures, prefix)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_p0_2_unbounded_amount_returns_422_not_500():
    """Amounts above DAILY_WITHDRAWAL_CAP or 2**63 return 422 invalid_amount, never 500."""
    fixtures = DashboardFixtures()
    prefix = f"p02a-{uuid4().hex[:8]}-"
    client = TestAsyncClient(MODULE.dashboard_bank_router)
    try:
        player = await fixtures.make_member(character_names=["Bounds"])
        character = await player.characters.filter(name="Bounds").afirst()
        assert character is not None
        token = signed_token(player, member=True)

        register_mock = AsyncMock()
        with patch.object(MODULE, "register_player_withdrawal", register_mock):
            for idx, bad_amount in enumerate(
                [2**63, str(2**63), MODULE.DAILY_WITHDRAWAL_CAP + 1]
            ):
                response = await client.post(
                    "/bank/withdraw",
                    json={"character_guid": character.guid, "amount": bad_amount},
                    headers=_headers(token, f"{prefix}{idx}"),
                )
                assert response.status_code == 422, bad_amount
                assert response.json() == {"error": "invalid_amount"}
        register_mock.assert_not_awaited()
    finally:
        await _cleanup_all(fixtures, prefix)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_p0_2_overlong_character_guid_returns_422_not_500():
    """A 200-char or empty character_guid returns 422 invalid_character before DB insert."""
    fixtures = DashboardFixtures()
    prefix = f"p02g-{uuid4().hex[:8]}-"
    client = TestAsyncClient(MODULE.dashboard_bank_router)
    try:
        player = await fixtures.make_member(character_names=["GuidBounds"])
        token = signed_token(player, member=True)

        register_mock = AsyncMock()
        with patch.object(MODULE, "register_player_withdrawal", register_mock):
            for idx, bad_guid in enumerate(["a" * 200, ""]):
                key = f"{prefix}{idx}"
                response = await client.post(
                    "/bank/withdraw",
                    json={"character_guid": bad_guid, "amount": 100},
                    headers=_headers(token, key),
                )
                assert response.status_code == 422, len(bad_guid)
                assert response.json() == {"error": "invalid_character"}
                assert not await DashboardWithdrawal.objects.filter(
                    idempotency_key=MODULE._storage_key(player, key)
                ).aexists()
        register_mock.assert_not_awaited()
    finally:
        await _cleanup_all(fixtures, prefix)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_p0_3_concurrent_register_player_withdrawal_cannot_overdraw():
    """Concurrent register_player_withdrawal calls serialize via select_for_update."""
    fixtures = DashboardFixtures()
    prefix = f"p03-{uuid4().hex[:8]}-"
    try:
        player = await fixtures.make_member(character_names=["VaultGuard"])
        character = await player.characters.filter(name="VaultGuard").afirst()
        assert character is not None
        await register_player_deposit(1_000, character, player)

        r1, r2 = await asyncio.gather(
            register_player_withdrawal(800, character, player),
            register_player_withdrawal(800, character, player),
            return_exceptions=True,
        )

        errors = [r for r in (r1, r2) if isinstance(r, ValueError)]
        successes = [r for r in (r1, r2) if not isinstance(r, Exception)]
        assert len(successes) == 1
        assert len(errors) == 1
        assert await get_player_bank_balance(character) == Decimal(200)
    finally:
        await _cleanup_all(fixtures, prefix)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_p0_3_ingame_cmd_withdraw_concurrent_cannot_overdraw():
    """In-game /withdraw shares register_player_withdrawal and cannot overdraw concurrently."""
    fixtures = DashboardFixtures()
    prefix = f"p03ig-{uuid4().hex[:8]}-"
    try:
        player = await fixtures.make_member(character_names=["InGame"])
        character = await player.characters.filter(name="InGame").afirst()
        assert character is not None
        await register_player_deposit(1_000, character, player)

        ctx = SimpleNamespace(
            character=character,
            player=player,
            http_client_mod=MagicMock(),
            reply=AsyncMock(),
        )
        transfer_mock = AsyncMock()
        with patch("amc.commands.finance.transfer_money", transfer_mock):
            r1, r2 = await asyncio.gather(
                cmd_withdraw(ctx, "800"),
                register_player_withdrawal(800, character, player),
                return_exceptions=True,
            )

        errors = [r for r in (r1, r2) if isinstance(r, ValueError)]
        successes = [r for r in (r1, r2) if not isinstance(r, Exception)]
        assert len(successes) == 1
        assert len(errors) == 1
        assert await get_player_bank_balance(character) == Decimal(200)
    finally:
        await _cleanup_all(fixtures, prefix)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_concurrent_different_keys_respect_daily_cap_under_lock():
    """Concurrent withdrawals with distinct keys serialize via _queue_payout."""
    fixtures = DashboardFixtures()
    prefix = f"p04cap-{uuid4().hex[:8]}-"
    client = TestAsyncClient(MODULE.dashboard_bank_router)
    try:
        player = await fixtures.make_member(character_names=["CapGuard"])
        character = await player.characters.filter(name="CapGuard").afirst()
        assert character is not None
        token = signed_token(player, member=True)
        await register_player_deposit(5_000_000, character, player)
        await DashboardWithdrawal.objects.acreate(
            idempotency_key=f"{prefix}seed",
            player=player,
            character=character,
            character_guid=character.guid,
            amount=MODULE.DAILY_WITHDRAWAL_CAP - 100_000,
            status=DashboardWithdrawal.Status.COMPLETED,
            http_status=200,
            response={"status": "completed"},
        )
        roster = [{"UniqueID": player.unique_id, "CharacterGuid": character.guid}]
        transfer_mock = AsyncMock()
        with (
            patch.object(MODULE, "get_players_mod", AsyncMock(return_value=roster)),
            patch.object(MODULE, "transfer_money", transfer_mock),
        ):
            r1, r2 = await asyncio.gather(
                client.post(
                    "/bank/withdraw",
                    json={"character_guid": character.guid, "amount": 100_000},
                    headers=_headers(token, f"{prefix}k1"),
                ),
                client.post(
                    "/bank/withdraw",
                    json={"character_guid": character.guid, "amount": 100_000},
                    headers=_headers(token, f"{prefix}k2"),
                ),
            )
        statuses = sorted([r1.status_code, r2.status_code])
        assert statuses[0] == 200
        assert statuses[1] in (409, 429)
        assert transfer_mock.await_count == 1
        completed_total = sum(
            [
                row.amount
                async for row in DashboardWithdrawal.objects.filter(
                    character=character, status=DashboardWithdrawal.Status.COMPLETED
                )
            ]
        )
        assert completed_total == MODULE.DAILY_WITHDRAWAL_CAP
    finally:
        await _cleanup_all(fixtures, prefix)
