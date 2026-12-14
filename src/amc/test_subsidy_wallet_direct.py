"""Subsidies land in the player's wallet and are never swept into the bank.

The subsidy's wallet leg is booked by Steam ID, but a savings sweep is booked to
a CHARACTER. Sweeping a subsidy therefore credited whichever character the event
resolver picked — for a multi-character player that is their newest-login
character, not necessarily the one driving — so the player watched the money
leave the wallet and never saw it on the character they were playing.
"""

from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import sync_to_async
from django.test import TestCase

from amc.factories import CharacterFactory, PlayerFactory
from amc.pipeline.profit import on_player_profit


class SubsidyWalletDirectTests(TestCase):
    async def _character(self):
        player = await sync_to_async(PlayerFactory)()
        return await sync_to_async(CharacterFactory)(player=player)

    @patch("amc.pipeline.profit.set_aside_player_savings", new_callable=AsyncMock)
    @patch("amc.pipeline.profit.repay_loan_for_profit", new_callable=AsyncMock)
    @patch("amc.pipeline.profit.subsidise_player", new_callable=AsyncMock)
    async def test_subsidy_is_excluded_from_the_savings_sweep(
        self, mock_subsidy, mock_repay, mock_savings
    ):
        mock_repay.return_value = 0
        character = await self._character()
        session = MagicMock()

        await on_player_profit(character, 10_000, 5_000, session)

        mock_subsidy.assert_awaited_once_with(10_000, character, session)
        # Only the game-earned income is swept; the 10,000 subsidy stays put.
        mock_savings.assert_awaited_once_with(character, 5_000, session)

    @patch("amc.pipeline.profit.set_aside_player_savings", new_callable=AsyncMock)
    @patch("amc.pipeline.profit.repay_loan_for_profit", new_callable=AsyncMock)
    @patch("amc.pipeline.profit.subsidise_player", new_callable=AsyncMock)
    async def test_loan_repayment_still_comes_off_the_sweep(
        self, mock_subsidy, mock_repay, mock_savings
    ):
        mock_repay.return_value = 2_000
        character = await self._character()
        session = MagicMock()

        await on_player_profit(character, 10_000, 5_000, session)

        mock_savings.assert_awaited_once_with(character, 3_000, session)

    @patch("amc.pipeline.profit.set_aside_player_savings", new_callable=AsyncMock)
    @patch("amc.pipeline.profit.repay_loan_for_profit", new_callable=AsyncMock)
    @patch("amc.pipeline.profit.subsidise_player", new_callable=AsyncMock)
    async def test_contract_payment_is_still_swept(
        self, mock_subsidy, mock_repay, mock_savings
    ):
        mock_repay.return_value = 0
        character = await self._character()
        session = MagicMock()

        await on_player_profit(
            character, 2_500, 4_000, session, contract_payment=1_500
        )

        mock_savings.assert_awaited_once_with(character, 5_500, session)

    @patch("amc.pipeline.profit.set_aside_player_savings", new_callable=AsyncMock)
    @patch("amc.pipeline.profit.repay_loan_for_profit", new_callable=AsyncMock)
    @patch("amc.pipeline.profit.subsidise_player", new_callable=AsyncMock)
    async def test_subsidy_only_income_sweeps_nothing(
        self, mock_subsidy, mock_repay, mock_savings
    ):
        mock_repay.return_value = 0
        character = await self._character()
        session = MagicMock()

        await on_player_profit(character, 2_500, 0, session)

        mock_subsidy.assert_awaited_once_with(2_500, character, session)
        mock_savings.assert_not_awaited()
