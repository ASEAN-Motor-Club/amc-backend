"""Dashboard online-only bank withdrawal: endpoint and audit tests.

Fixtures that touch the DB are tracked and deleted children-first because
async ORM writes commit outside ``TestCase`` rollback. Roster, wallet, ledger
and verification calls are mocked at the import site of the new router module.
"""

import asyncio
import importlib
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from django.db import IntegrityError
from django.test import TestCase
from django.utils import timezone
from ninja.testing import TestAsyncClient

from amc.models import Character, PendingWalletPayout
from amc.test_dashboard_helpers import DashboardFixtures, signed_token
from amc_finance.models import DashboardWithdrawal

MODULE = importlib.import_module("amc.api.dashboard_bank_routes")
JOURNAL_ID = 4242


class WithdrawalTests(TestCase):
    """Subplan F: online-only, idempotent, audited dashboard withdrawal."""

    def setUp(self):
        self.client = TestAsyncClient(MODULE.dashboard_bank_router)
        self.fixtures = DashboardFixtures()
        self.prefix = f"wd-{uuid4().hex[:8]}-"

    def tearDown(self):
        asyncio.run(self._cleanup())

    async def _cleanup(self):
        # Scoped keys start with the player id, not our test prefix, so also
        # delete audit rows by the players this test created.
        await DashboardWithdrawal.objects.filter(
            player_id__in=self.fixtures.tracked_players
        ).adelete()
        await DashboardWithdrawal.objects.filter(
            idempotency_key__startswith=self.prefix
        ).adelete()
        await PendingWalletPayout.objects.filter(
            reason__startswith=self.prefix
        ).adelete()
        await self.fixtures.cleanup()

    def _key(self, suffix="one"):
        return f"{self.prefix}{suffix}"

    async def _setup(self):
        player = await self.fixtures.make_member(character_names=["Withdrawer"])
        character = await player.characters.filter(name="Withdrawer").afirst()
        assert character is not None
        return player, character, signed_token(player, member=True)

    def _headers(self, token, key=None):
        headers = {"Authorization": f"Bearer {token}"}
        if key is not None:
            headers["Idempotency-Key"] = key
        return headers

    async def _post(self, token, guid, amount, key=None, code=None):
        body = {"character_guid": guid, "amount": amount}
        if code is not None:
            body["confirmation_code"] = code
        return await self.client.post(
            "/bank/withdraw",
            json=body,
            headers=self._headers(token, key),
        )

    def _mocks(
        self,
        *,
        roster=None,
        roster_side_effect=None,
        balance="4500000",
        withdraw_side_effect=None,
        verified=True,
        transfer_side_effect=None,
        verification=None,
    ):
        """Return a context manager patching every external boundary."""
        roster_value = (
            [{"UniqueID": 1, "CharacterGuid": "ROSTER"}] if roster is None else roster
        )
        roster_mock = AsyncMock(return_value=roster_value)
        if roster_side_effect is not None:
            roster_mock.side_effect = roster_side_effect

        register = AsyncMock(return_value=SimpleNamespace(id=JOURNAL_ID))
        if withdraw_side_effect is not None:
            register.side_effect = withdraw_side_effect

        transfer = AsyncMock()
        if transfer_side_effect is not None:
            transfer.side_effect = transfer_side_effect

        from contextlib import ExitStack

        stack = ExitStack()
        stack.enter_context(patch.object(MODULE, "get_players_mod", roster_mock))
        stack.enter_context(
            patch.object(MODULE, "register_player_withdrawal", register)
        )
        stack.enter_context(patch.object(MODULE, "transfer_money", transfer))
        stack.enter_context(
            patch.object(
                MODULE,
                "get_player_bank_balance",
                AsyncMock(return_value=Decimal(balance)),
            )
        )
        stack.enter_context(
            patch.object(
                MODULE,
                "with_verification_code",
                verification or MagicMock(return_value=("WXYZ", verified)),
            )
        )
        return stack, register, transfer

    def _code_verifier(self, expected, code="WXYZ"):
        """Verification mock bound to one (amount, guid) tuple, with call log."""
        calls = []

        def verify(value, submitted):
            calls.append((value, submitted))
            return code, submitted.lower() == code.lower() and value == expected

        return MagicMock(side_effect=verify), calls

    def test_success_books_two_phase_payout_and_returns_projection(self):
        """Live online withdrawal mirrors /withdraw and marks both phases."""

        async def body():
            player, character, token = await self._setup()
            key = self._key("ok")
            roster = [
                {
                    "UniqueID": player.unique_id,
                    "CharacterGuid": character.guid,
                    "PlayerName": character.name,
                }
            ]
            stack, register, transfer = self._mocks(roster=roster)
            with stack:
                response = await self._post(token, character.guid, 500_000, key)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.json(),
                {
                    "character_id": character.pk,
                    "character_name": character.name,
                    "character_guid": character.guid,
                    "amount": 500_000,
                    "balance_after": 4_500_000,
                    "journal_id": JOURNAL_ID,
                    "status": "completed",
                },
            )
            register.assert_awaited_once()
            self.assertEqual(register.await_args.args[0], 500_000)
            self.assertIn("Dashboard", register.await_args.kwargs["description"])
            transfer.assert_awaited_once()
            self.assertEqual(transfer.await_args.args[1], 500_000)
            payout = await PendingWalletPayout.objects.aget(
                reason__startswith=self.prefix
            )
            self.assertIsNotNone(payout.booked_at)
            self.assertIsNotNone(payout.paid_at)
            audit = await DashboardWithdrawal.objects.aget(
                idempotency_key=MODULE._storage_key(player, key)
            )
            self.assertEqual(audit.status, DashboardWithdrawal.Status.COMPLETED)
            self.assertEqual(audit.journal_id, JOURNAL_ID)

        asyncio.run(body())

    def test_offline_character_is_rejected_without_booking(self):
        """A character absent from the live roster cannot withdraw."""

        async def body():
            player, character, token = await self._setup()
            await Character.objects.filter(pk=character.pk).aupdate(
                last_online=timezone.now() - timedelta(seconds=120)
            )
            stack, register, _transfer = self._mocks(roster=[])
            with stack:
                response = await self._post(
                    token, character.guid, 500_000, self._key("offline")
                )
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json(), {"error": "offline"})
            register.assert_not_awaited()
            audit = await DashboardWithdrawal.objects.aget(
                idempotency_key=MODULE._storage_key(player, self._key("offline"))
            )
            self.assertEqual(audit.error_code, "offline")

        asyncio.run(body())

    def test_roster_failure_falls_back_to_fresh_last_online(self):
        """When the mod roster cannot be read, a 60s-fresh last_online permits."""

        async def body():
            player, character, token = await self._setup()
            await Character.objects.filter(pk=character.pk).aupdate(
                last_online=timezone.now() - timedelta(seconds=10)
            )
            stack, register, _transfer = self._mocks(
                roster_side_effect=RuntimeError("mod down")
            )
            with stack:
                response = await self._post(
                    token, character.guid, 500_000, self._key("fallback")
                )
            self.assertEqual(response.status_code, 200)
            register.assert_awaited_once()

        asyncio.run(body())

    def test_foreign_guid_is_invalid_character(self):
        """A GUID from another player never resolves for the token owner."""

        async def body():
            _player, _character, token = await self._setup()
            other = await self.fixtures.make_other_player(character_names=["Canary"])
            foreign = await other.characters.filter(name="Canary").afirst()
            assert foreign is not None
            stack, register, _transfer = self._mocks()
            with stack:
                response = await self._post(
                    token, foreign.guid, 500_000, self._key("foreign")
                )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json(), {"error": "invalid_character"})
            register.assert_not_awaited()

        asyncio.run(body())

    def test_invalid_amounts_are_422(self):
        """Zero, negative and non-numeric amounts never touch the wallet."""

        async def body():
            _player, character, token = await self._setup()
            stack, register, _transfer = self._mocks()
            with stack:
                for i, amount in enumerate([0, -50, "abc"]):
                    response = await self._post(
                        token, character.guid, amount, self._key(f"amt{i}")
                    )
                    self.assertEqual(response.status_code, 422, amount)
                    self.assertEqual(response.json(), {"error": "invalid_amount"})
            register.assert_not_awaited()

        asyncio.run(body())

    def test_large_withdrawal_requires_a_confirmation_code(self):
        """Amounts >= 1M follow the in-game with_verification_code gate."""

        async def body():
            player, character, token = await self._setup()
            roster = [{"UniqueID": player.unique_id, "CharacterGuid": character.guid}]
            stack, register, _transfer = self._mocks(roster=roster, verified=False)
            with stack:
                first = await self._post(
                    token, character.guid, 1_000_000, self._key("big1")
                )
                self.assertEqual(first.status_code, 400)
                self.assertEqual(
                    first.json(),
                    {"error": "confirmation_required", "confirmation_code": "WXYZ"},
                )
                register.assert_not_awaited()

            # Same amount with the code succeeds under a NEW key. Build the
            # second patch stack only after the first has fully unwound —
            # closing an outer ExitStack from inside can restore originals
            # over patches installed by a nested stack.
            stack2, register2, _transfer2 = self._mocks(roster=roster, verified=True)
            with stack2:
                second = await self._post(
                    token,
                    character.guid,
                    1_000_000,
                    self._key("big2"),
                    code="WXYZ",
                )
            self.assertEqual(second.status_code, 200, second.json())
            register2.assert_awaited_once()

        asyncio.run(body())

    def test_challenge_first_post_returns_code_and_stores_one_attempt(self):
        """A large withdrawal returns the code and stores exactly one attempt."""

        async def body():
            player, character, token = await self._setup()
            key = self._key("challenge-first")
            verifier, _calls = self._code_verifier((1_000_000, character.guid))
            stack, register, transfer = self._mocks(
                verified=False, verification=verifier
            )
            with stack:
                first = await self._post(token, character.guid, 1_000_000, key)
            self.assertEqual(first.status_code, 400)
            self.assertEqual(
                first.json(),
                {"error": "confirmation_required", "confirmation_code": "WXYZ"},
            )
            register.assert_not_awaited()
            transfer.assert_not_awaited()
            rows = [
                row
                async for row in DashboardWithdrawal.objects.filter(
                    player=player, idempotency_key=MODULE._storage_key(player, key)
                )
            ]
            self.assertEqual(len(rows), 1)
            audit = rows[0]
            self.assertEqual(audit.status, DashboardWithdrawal.Status.FAILED)
            self.assertEqual(audit.error_code, "confirmation_required")
            self.assertEqual(audit.confirmation_code, "WXYZ")
            self.assertEqual(audit.amount, 1_000_000)
            self.assertEqual(audit.character_guid, character.guid)
            self.assertFalse(
                await PendingWalletPayout.objects.filter(
                    reason__startswith=self.prefix
                ).aexists()
            )

        asyncio.run(body())

    def test_replay_same_key_with_valid_code_completes_once(self):
        """Same key + code finishes the original row: one audit row, one debit."""

        async def body():
            player, character, token = await self._setup()
            key = self._key("resume-ok")
            roster = [{"UniqueID": player.unique_id, "CharacterGuid": character.guid}]
            verifier, calls = self._code_verifier((1_000_000, character.guid))
            stack, _register, _transfer = self._mocks(
                roster=roster, verified=False, verification=verifier
            )
            with stack:
                first = await self._post(token, character.guid, 1_000_000, key)
            self.assertEqual(first.status_code, 400)

            # Fresh patch stack: the first one must fully unwind before the
            # second request installs its own mocks.
            stack2, register2, transfer2 = self._mocks(
                roster=roster, verification=verifier
            )
            with stack2:
                second = await self._post(
                    token, character.guid, 1_000_000, key, code="WXYZ"
                )
            self.assertEqual(second.status_code, 200, second.json())
            self.assertEqual(second.json()["amount"], 1_000_000)
            self.assertEqual(second.json()["status"], "completed")
            register2.assert_awaited_once()
            transfer2.assert_awaited_once()
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0][0], (1_000_000, character.guid))
            self.assertEqual(calls[1], ((1_000_000, character.guid), "WXYZ"))

            rows = [
                row
                async for row in DashboardWithdrawal.objects.filter(
                    player=player, idempotency_key=MODULE._storage_key(player, key)
                )
            ]
            self.assertEqual(len(rows), 1)
            audit = rows[0]
            self.assertEqual(audit.status, DashboardWithdrawal.Status.COMPLETED)
            self.assertEqual(audit.error_code, "")
            self.assertEqual(audit.replay_count, 1)
            payouts = [
                row
                async for row in PendingWalletPayout.objects.filter(
                    reason__startswith=self.prefix
                )
            ]
            self.assertEqual(len(payouts), 1)
            self.assertIsNotNone(payouts[0].booked_at)
            self.assertIsNotNone(payouts[0].paid_at)

        asyncio.run(body())

    def test_replay_without_or_invalid_code_returns_stored_challenge(self):
        """A missing or wrong code keeps the original challenge stored."""

        async def body():
            player, character, token = await self._setup()
            key = self._key("resume-nocode")
            verifier, calls = self._code_verifier((1_000_000, character.guid))
            stack, _register, _transfer = self._mocks(
                verified=False, verification=verifier
            )
            with stack:
                first = await self._post(token, character.guid, 1_000_000, key)
            self.assertEqual(first.status_code, 400)

            stack2, register2, transfer2 = self._mocks(verification=verifier)
            with stack2:
                replay = await self._post(token, character.guid, 1_000_000, key)
                wrong = await self._post(
                    token, character.guid, 1_000_000, key, code="ZZZZ"
                )
            self.assertEqual(replay.status_code, 400)
            self.assertEqual(replay.json(), first.json())
            self.assertEqual(wrong.status_code, 400)
            self.assertEqual(wrong.json(), first.json())
            register2.assert_not_awaited()
            transfer2.assert_not_awaited()
            self.assertEqual(calls[1], ((1_000_000, character.guid), "ZZZZ"))
            audit = await DashboardWithdrawal.objects.aget(
                idempotency_key=MODULE._storage_key(player, key)
            )
            self.assertEqual(audit.status, DashboardWithdrawal.Status.FAILED)
            self.assertEqual(audit.error_code, "confirmation_required")
            self.assertEqual(audit.replay_count, 2)

        asyncio.run(body())

    def test_replay_with_mismatched_body_does_not_complete(self):
        """A replay that changes amount or GUID cannot spend the challenge."""

        async def body():
            player, character, token = await self._setup()
            key = self._key("resume-mismatch")
            verifier, calls = self._code_verifier((1_000_000, character.guid))
            stack, _register, _transfer = self._mocks(
                verified=False, verification=verifier
            )
            with stack:
                first = await self._post(token, character.guid, 1_000_000, key)
            self.assertEqual(first.status_code, 400)

            stack2, register2, transfer2 = self._mocks(verification=verifier)
            with stack2:
                other_amount = await self._post(
                    token, character.guid, 2_000_000, key, code="WXYZ"
                )
                other_guid = await self._post(
                    token, "NOT-THE-STORED-GUID", 1_000_000, key, code="WXYZ"
                )
            self.assertEqual(other_amount.status_code, 400)
            self.assertEqual(other_amount.json(), first.json())
            self.assertEqual(other_guid.status_code, 400)
            self.assertEqual(other_guid.json(), first.json())
            register2.assert_not_awaited()
            transfer2.assert_not_awaited()
            # Neither replay even reached verification: the stored body wins.
            self.assertEqual(len(calls), 1)
            audit = await DashboardWithdrawal.objects.aget(
                idempotency_key=MODULE._storage_key(player, key)
            )
            self.assertEqual(audit.status, DashboardWithdrawal.Status.FAILED)
            self.assertEqual(audit.amount, 1_000_000)
            self.assertEqual(audit.character_guid, character.guid)
            self.assertEqual(audit.replay_count, 2)
            self.assertFalse(
                await PendingWalletPayout.objects.filter(
                    reason__startswith=self.prefix
                ).aexists()
            )

        asyncio.run(body())

    def test_completed_replay_returns_stored_success_not_a_new_debit(self):
        """Once completed, the key replays success even without a code."""

        async def body():
            player, character, token = await self._setup()
            key = self._key("completed-replay")
            roster = [{"UniqueID": player.unique_id, "CharacterGuid": character.guid}]
            verifier, _calls = self._code_verifier((1_000_000, character.guid))
            stack, register, transfer = self._mocks(
                roster=roster, verification=verifier
            )
            with stack:
                first = await self._post(
                    token, character.guid, 1_000_000, key, code="WXYZ"
                )
            self.assertEqual(first.status_code, 200, first.json())
            register.assert_awaited_once()
            transfer.assert_awaited_once()

            stack2, register2, transfer2 = self._mocks(roster=roster)
            with stack2:
                replay = await self._post(token, character.guid, 100, key)
            self.assertEqual(replay.status_code, 200)
            self.assertEqual(replay.json(), first.json())
            register2.assert_not_awaited()
            transfer2.assert_not_awaited()
            audit = await DashboardWithdrawal.objects.aget(
                idempotency_key=MODULE._storage_key(player, key)
            )
            self.assertEqual(audit.status, DashboardWithdrawal.Status.COMPLETED)
            self.assertEqual(audit.replay_count, 1)
            self.assertEqual(
                await PendingWalletPayout.objects.filter(
                    reason__startswith=self.prefix
                ).acount(),
                1,
            )

        asyncio.run(body())

    def test_race_with_stored_challenge_replays_the_challenge(self):
        """The IntegrityError path echoes a concurrent challenge, not an empty 200."""

        async def body():
            player, character, _token = await self._setup()
            key = self._key("race-challenge")
            challenge = {
                "error": "confirmation_required",
                "confirmation_code": "WXYZ",
            }
            await DashboardWithdrawal.objects.acreate(
                idempotency_key=MODULE._storage_key(player, key),
                player=player,
                character=character,
                character_guid=character.guid,
                amount=1_000_000,
                status=DashboardWithdrawal.Status.FAILED,
                http_status=400,
                error_code="confirmation_required",
                confirmation_code="WXYZ",
                response=challenge,
            )
            with patch.object(
                DashboardWithdrawal.objects, "acreate", side_effect=IntegrityError
            ):
                audit, replay = await MODULE._start_attempt(
                    key, player, character.guid, 1_000_000
                )
            self.assertIsNone(audit)
            self.assertEqual(replay, (400, challenge))

        asyncio.run(body())

    def test_duplicate_key_replays_original_result(self):
        """A replayed key returns the first result and books nothing new."""

        async def body():
            player, character, token = await self._setup()
            roster = [{"UniqueID": player.unique_id, "CharacterGuid": character.guid}]
            stack, register, transfer = self._mocks(roster=roster)
            with stack:
                first = await self._post(
                    token, character.guid, 500_000, self._key("dup")
                )
                self.assertEqual(first.status_code, 200)
                replay = await self._post(token, character.guid, 100, self._key("dup"))
            self.assertEqual(replay.status_code, 200)
            self.assertEqual(replay.json(), first.json())
            register.assert_awaited_once()
            transfer.assert_awaited_once()
            audit = await DashboardWithdrawal.objects.aget(
                idempotency_key=MODULE._storage_key(player, self._key("dup"))
            )
            self.assertEqual(audit.replay_count, 1)

        asyncio.run(body())

    def test_daily_cap_is_429(self):
        """Completed withdrawals in the Bangkok day count toward the daily cap."""

        async def body():
            player, character, token = await self._setup()
            await DashboardWithdrawal.objects.acreate(
                idempotency_key=self._key("seed"),
                player=player,
                character=character,
                character_guid=character.guid,
                amount=MODULE.DAILY_WITHDRAWAL_CAP - 100_000,
                status=DashboardWithdrawal.Status.COMPLETED,
                http_status=200,
                response={"status": "completed"},
            )
            roster = [{"UniqueID": player.unique_id, "CharacterGuid": character.guid}]
            stack, register, _transfer = self._mocks(roster=roster)
            with stack:
                response = await self._post(
                    token, character.guid, 200_000, self._key("cap")
                )
            self.assertEqual(response.status_code, 429)
            self.assertEqual(response.json(), {"error": "rate_limited"})
            register.assert_not_awaited()

        asyncio.run(body())

    def test_insufficient_funds_is_409_and_unbooked_row_is_removed(self):
        """register_player_withdrawal raises before posting; no payout lingers."""

        async def body():
            player, character, token = await self._setup()
            roster = [{"UniqueID": player.unique_id, "CharacterGuid": character.guid}]
            stack, _register, transfer = self._mocks(
                roster=roster,
                withdraw_side_effect=ValueError("Unable to withdraw more than balance"),
            )
            with stack:
                response = await self._post(
                    token, character.guid, 500_000, self._key("poor")
                )
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json(), {"error": "insufficient_funds"})
            transfer.assert_not_awaited()
            self.assertFalse(
                await PendingWalletPayout.objects.filter(
                    reason__startswith=self.prefix
                ).aexists()
            )
            audit = await DashboardWithdrawal.objects.aget(
                idempotency_key=MODULE._storage_key(player, self._key("poor"))
            )
            self.assertEqual(audit.error_code, "insufficient_funds")

        asyncio.run(body())

    def test_transfer_failure_keeps_booked_payout_for_login_retry(self):
        """A wallet-transfer failure after booking leaves a retryable row."""

        async def body():
            player, character, token = await self._setup()
            roster = [{"UniqueID": player.unique_id, "CharacterGuid": character.guid}]
            stack, _register, _transfer = self._mocks(
                roster=roster,
                transfer_side_effect=RuntimeError("mod unavailable"),
            )
            with stack:
                response = await self._post(
                    token, character.guid, 500_000, self._key("xfer")
                )
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json(), {"error": "transfer_failed"})
            payout = await PendingWalletPayout.objects.aget(
                reason__startswith=self.prefix
            )
            self.assertIsNotNone(payout.booked_at)
            self.assertIsNone(payout.paid_at)

        asyncio.run(body())

    def test_idempotency_key_is_scoped_to_the_authenticated_player(self):
        """A key used by another member must not replay this member's result."""

        async def body():
            player, character, token = await self._setup()
            other = await self.fixtures.make_member(character_names=["Other"])
            other_character = await other.characters.filter(name="Other").afirst()
            assert other_character is not None
            other_token = signed_token(other, member=True)
            roster = [
                {"UniqueID": player.unique_id, "CharacterGuid": character.guid},
                {"UniqueID": other.unique_id, "CharacterGuid": other_character.guid},
            ]
            stack, register, transfer = self._mocks(roster=roster)
            with stack:
                first = await self._post(
                    token, character.guid, 500_000, self._key("scope")
                )
                second = await self._post(
                    other_token, other_character.guid, 500_000, self._key("scope")
                )
            self.assertEqual((first.status_code, second.status_code), (200, 200))
            self.assertEqual(first.json()["character_guid"], character.guid)
            self.assertEqual(second.json()["character_guid"], other_character.guid)
            rows = [
                row
                async for row in DashboardWithdrawal.objects.filter(
                    player_id__in=[player.pk, other.pk]
                )
            ]
            self.assertEqual(len(rows), 2)
            self.assertEqual(register.await_count, 2)
            self.assertEqual(transfer.await_count, 2)

        asyncio.run(body())

    def test_sibling_online_does_not_make_offline_character_withdrawable(self):
        """UniqueID is the account, not the selected character."""

        async def body():
            player = await self.fixtures.make_member(
                character_names=["Withdrawer", "Sibling"]
            )
            character = await player.characters.filter(name="Withdrawer").afirst()
            sibling = await player.characters.filter(name="Sibling").afirst()
            assert character is not None and sibling is not None
            # Only 10 seconds stale: a healthy roster that omits this GUID
            # must still deny, not fall back to last_online.
            await Character.objects.filter(pk=character.pk).aupdate(
                last_online=timezone.now() - timedelta(seconds=10)
            )
            token = signed_token(player, member=True)
            roster = [
                {"UniqueID": player.unique_id, "CharacterGuid": sibling.guid},
            ]
            stack, register, _transfer = self._mocks(roster=roster)
            with stack:
                response = await self._post(
                    token, character.guid, 100, self._key("sibling")
                )
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json(), {"error": "offline"})
            register.assert_not_awaited()

        asyncio.run(body())

    def test_pending_payout_blocks_a_second_bank_debit(self):
        """A queued wallet payout must not be followed by a second withdrawal."""

        async def body():
            player, character, token = await self._setup()
            await PendingWalletPayout.objects.acreate(
                player=player,
                amount=100,
                reason=f"{self.prefix}queued",
                booked_at=timezone.now(),
            )
            roster = [{"UniqueID": player.unique_id, "CharacterGuid": character.guid}]
            stack, register, _transfer = self._mocks(roster=roster)
            with stack:
                response = await self._post(
                    token, character.guid, 100, self._key("queued")
                )
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json(), {"error": "pending_payout"})
            register.assert_not_awaited()

        asyncio.run(body())

    def test_integrity_error_path_returns_in_progress_not_empty_200(self):
        """Exercise _start_attempt's IntegrityError guard directly."""

        async def body():
            player, character, _token = await self._setup()
            key = self._key("race-direct")
            await DashboardWithdrawal.objects.acreate(
                idempotency_key=MODULE._storage_key(player, key),
                player=player,
                character=character,
                character_guid=character.guid,
                amount=100,
            )
            with patch.object(
                DashboardWithdrawal.objects, "acreate", side_effect=IntegrityError
            ):
                audit, replay = await MODULE._start_attempt(
                    key, player, character.guid, 100
                )
            self.assertIsNone(audit)
            self.assertEqual(replay, (409, {"error": "withdrawal_in_progress"}))

        asyncio.run(body())

    def test_pending_audit_row_replays_as_in_progress_not_empty_200(self):
        """The IntegrityError path must never echo an unfinished result."""

        async def body():
            player, character, token = await self._setup()
            await DashboardWithdrawal.objects.acreate(
                idempotency_key=MODULE._storage_key(player, self._key("racing")),
                player=player,
                character=character,
                character_guid=character.guid,
                amount=100,
            )
            roster = [{"UniqueID": player.unique_id, "CharacterGuid": character.guid}]
            stack, register, _transfer = self._mocks(roster=roster)
            with stack:
                response = await self._post(
                    token, character.guid, 100, self._key("racing")
                )
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json(), {"error": "withdrawal_in_progress"})
            register.assert_not_awaited()

        asyncio.run(body())

    def test_missing_idempotency_key_is_400(self):
        """The write endpoint requires a caller-supplied idempotency key."""

        async def body():
            _player, character, token = await self._setup()
            stack, register, _transfer = self._mocks()
            with stack:
                response = await self._post(token, character.guid, 500_000)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json(), {"error": "idempotency_key_required"})
            register.assert_not_awaited()

        asyncio.run(body())

    def test_legacy_unprefixed_replay_increments_replay_count(self):
        """A legacy unprefixed row still increments replay_count by PK."""

        async def body():
            player, character, token = await self._setup()
            raw_key = self._key("legacy")
            stored_response = {
                "character_id": character.pk,
                "character_name": character.name,
                "character_guid": character.guid,
                "amount": 100,
                "balance_after": 900,
                "journal_id": JOURNAL_ID,
                "status": "completed",
            }
            legacy = await DashboardWithdrawal.objects.acreate(
                idempotency_key=raw_key,
                player=player,
                character=character,
                character_guid=character.guid,
                amount=100,
                status=DashboardWithdrawal.Status.COMPLETED,
                http_status=200,
                response=stored_response,
            )
            stack, register, transfer = self._mocks()
            with stack:
                replay = await self._post(token, character.guid, 100, raw_key)
            self.assertEqual(replay.status_code, 200)
            self.assertEqual(replay.json(), stored_response)
            register.assert_not_awaited()
            transfer.assert_not_awaited()
            await legacy.arefresh_from_db()
            self.assertEqual(legacy.replay_count, 1)

        asyncio.run(body())

    def test_steam_verified_member_can_withdraw(self):
        """Steam login with verified=True satisfies require_member even when JWT member=False."""

        async def body():
            player, character, _token = await self._setup()
            self.assertTrue(player.verified)
            steam_token = signed_token(player, provider="steam", member=False)
            roster = [{"UniqueID": player.unique_id, "CharacterGuid": character.guid}]
            stack, register, transfer = self._mocks(roster=roster)
            with stack:
                response = await self._post(
                    steam_token, character.guid, 100, self._key("steam-ok")
                )
            self.assertEqual(response.status_code, 200)
            register.assert_awaited_once()
            transfer.assert_awaited_once()

        asyncio.run(body())

    def test_router_has_only_a_withdraw_post_and_no_deposit(self):
        """The new router exposes exactly one write path; no deposit endpoint."""

        methods = []
        for path, path_view in MODULE.dashboard_bank_router.path_operations.items():
            for operation in path_view.operations:
                methods.extend((method, path) for method in operation.methods)
        self.assertEqual(methods, [("POST", "/bank/withdraw")])

    def test_api_module_registers_the_router_at_dashboard_prefix(self):
        """api.py keeps the read-only router and adds the bank router once."""

        source = (
            Path(__file__).resolve().parent.parent / "amc_backend" / "api.py"
        ).read_text()
        self.assertIn(
            'api.add_router("/dashboard/", "amc.api.dashboard_bank_routes.dashboard_bank_router")',
            source,
        )
