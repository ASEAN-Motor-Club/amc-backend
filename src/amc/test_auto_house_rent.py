"""Tests for the automatic in-game house-rent payment flow.

A player renting or extending rent in game is blocked by the mod hook, which
emits a ``Blocked = true`` event over SSE. The backend pays the rent itself:
verify the Discord link, price it (market multiplier + license rebate), check
the bank, withdraw the net cost, float the GAME's own price into the wallet (the
quote is not what the wallet loses), then re-execute through the mod webserver.
"""

from decimal import Decimal
from unittest.mock import AsyncMock, patch

from asgiref.sync import sync_to_async
from django.test import TestCase
from django.utils import timezone

from amc.factories import CharacterFactory, PlayerFactory
from amc.handlers.house import handle_rent, handle_rent_extend
from amc.models import Delivery, HousingLicense
from amc.webhook_context import EventContext

DEFAULT_MARKET_BREAKDOWN = {
    "avg_players": 10.0,
    "player_factor": 1.0,
    "avg_rent_pct": 100.0,
    "rent_health": 1.0,
    "multiplier": 1.0,
}

HOUSE_GUID = "house-123"
RENT_INFO = {
    "HousegKey": "TestHouse_01",
    "Cost": 1000,
    "HousingPlotRentalPriceRatio": 5.0,
    "MaxHousingPlotRentalDays": 15,
    "Net_RentLeftTimeSeconds": 5 * 86400,
}


class _Base(TestCase):
    async def _fixtures(self):
        self.player = await sync_to_async(PlayerFactory)(characters=None)
        self.character = await sync_to_async(CharacterFactory)(
            player=self.player, guid="a" * 32
        )
        self.mod = AsyncMock()
        self.ctx = EventContext(http_client=AsyncMock(), http_client_mod=self.mod)
        self._patch_common()

    def _patch_common(self):
        """Patch the mod/DB seams used by the auto flow."""
        self.get_rent_info = AsyncMock(return_value=dict(RENT_INFO))
        self.get_houses = AsyncMock(return_value=[])
        self.get_market_multiplier = AsyncMock(
            return_value=(1.0, DEFAULT_MARKET_BREAKDOWN)
        )
        self.get_player_bank_balance = AsyncMock(return_value=Decimal("10000"))
        self.register_player_withdrawal = AsyncMock()
        self.register_player_deposit = AsyncMock()
        self.transfer_money = AsyncMock()
        self.extend_house_rent = AsyncMock()
        self.rent_house = AsyncMock()
        self.record_treasury_rent_income = AsyncMock()
        self.show_popup = AsyncMock()

        for target, mock in (
            ("get_rent_info", self.get_rent_info),
            ("get_houses", self.get_houses),
            ("get_market_multiplier", self.get_market_multiplier),
            ("get_player_bank_balance", self.get_player_bank_balance),
            ("register_player_withdrawal", self.register_player_withdrawal),
            ("register_player_deposit", self.register_player_deposit),
            ("transfer_money", self.transfer_money),
            ("extend_house_rent", self.extend_house_rent),
            ("rent_house", self.rent_house),
            ("record_treasury_rent_income", self.record_treasury_rent_income),
            ("show_popup", self.show_popup),
        ):
            p = patch(f"amc.handlers.house.{target}", new=mock)
            p.start()
            self.addCleanup(p.stop)

    def extend_event(self, **overrides):
        data = {
            "CharacterGuid": self.character.guid,
            "PlayerId": str(self.player.unique_id),
            "HouseGuid": HOUSE_GUID,
            "Money": 3330,
            "Seconds": 10 * 86400,
            "Blocked": True,
        }
        data.update(overrides)
        return {"hook": "ServerRentExtendHouse", "data": data}


class BlockedExtendTests(_Base):
    async def test_pre_grant_rent_left_drives_the_charge(self):
        """The live rent_info is already topped up by the time the event lands.

        Reading it would report 0 days to add and abort the payment, so the
        float and the bank charge must come from the hook's pre-grant figure.
        """
        await self._fixtures()
        topped_up = dict(RENT_INFO)
        topped_up["Net_RentLeftTimeSeconds"] = 15 * 86400
        self.get_rent_info.return_value = topped_up

        await handle_rent_extend(
            self.extend_event(RentLeftSeconds=5 * 86400),
            self.player,
            self.character,
            self.ctx,
        )

        # 10 days added either way: 3330 bank, 3334 float.
        self.register_player_withdrawal.assert_awaited_once()
        args = self.register_player_withdrawal.await_args.args
        self.assertEqual(args[0], 3330)
        self.transfer_money.assert_awaited_once()
        self.assertEqual(self.transfer_money.await_args.args[1], 3334)
        self.extend_house_rent.assert_awaited_once()

    async def test_old_mod_falls_back_to_client_seconds(self):
        """Without RentLeftSeconds the client's Seconds still beats live state.

        Deploying the backend ahead of the mod must not regress production into
        the "no rent left to buy" abort while the wallet is already charged.
        """
        await self._fixtures()
        topped_up = dict(RENT_INFO)
        topped_up["Net_RentLeftTimeSeconds"] = 15 * 86400
        self.get_rent_info.return_value = topped_up

        await handle_rent_extend(
            self.extend_event(), self.player, self.character, self.ctx
        )  # no RentLeftSeconds in the payload

        self.register_player_withdrawal.assert_awaited_once()
        self.assertEqual(
            self.register_player_withdrawal.await_args.args[0], 3330
        )
        self.transfer_money.assert_awaited_once()
        self.assertEqual(self.transfer_money.await_args.args[1], 3334)
        self.extend_house_rent.assert_awaited_once()

    async def test_happy_path_pays_net_and_floats_full_rent(self):
        await self._fixtures()
        await handle_rent_extend(
            self.extend_event(), self.player, self.character, self.ctx
        )

        # rent_cost = int(1000*5/15)=333 per day × 10 days = 3330, no rebate
        self.register_player_withdrawal.assert_awaited_once()
        args = self.register_player_withdrawal.await_args.args
        self.assertEqual(args[0], 3330)
        self.assertEqual(args[1], self.character)

        # Floated with the GAME's price, not the quote: ceil(1000 × 5.0 ÷ 15 ×
        # 10 days) = 3334, while the backend's quote rounds per-day to 3330.
        self.transfer_money.assert_awaited_once()
        t_args = self.transfer_money.await_args.args
        self.assertEqual(t_args[1], 3334)
        self.assertEqual(t_args[3], str(self.player.unique_id))

        # Executed with the requested duration AND the matching wallet charge.
        self.extend_house_rent.assert_awaited_once()
        e_args = self.extend_house_rent.await_args.args
        self.assertEqual(e_args[1], HOUSE_GUID)
        self.assertEqual(e_args[2], self.character.guid)
        self.assertEqual(e_args[3], 10 * 86400)
        self.assertEqual(self.extend_house_rent.await_args.kwargs["money"], 3330)

        self.record_treasury_rent_income.assert_awaited_once()
        self.assertEqual(self.record_treasury_rent_income.await_args.args[0], 3330)

        # Player sees a success popup, not the old "do it in Discord" one.
        self.show_popup.assert_awaited_once()
        message = self.show_popup.await_args.args[1]
        self.assertIn("House Rent Extended", message)
        self.assertNotIn("Discord", message)

    async def test_request_beyond_capacity_is_clamped(self):
        await self._fixtures()
        await handle_rent_extend(
            self.extend_event(Seconds=30 * 86400),
            self.player,
            self.character,
            self.ctx,
        )
        # Without a pre-grant figure the request is the only measure of what the
        # game will add, so the clamp is the 15-day cap rather than the live
        # remainder (which the game has already consumed by the time we read it).
        # A vanilla client never requests beyond the remaining room; a spoofed
        # request overpays its own bank and the float still matches exactly.
        self.assertEqual(self.extend_house_rent.await_args.args[3], 15 * 86400)
        self.assertEqual(self.register_player_withdrawal.await_args.args[0], 4995)

    async def test_unpriced_plot_never_charges(self):
        await self._fixtures()
        unpriced = dict(RENT_INFO)
        unpriced.pop("Cost")
        unpriced["HousegKey"] = "No_Such_Plot_99"
        self.get_rent_info.return_value = unpriced

        await handle_rent_extend(
            self.extend_event(), self.player, self.character, self.ctx
        )

        self.register_player_withdrawal.assert_not_awaited()
        self.transfer_money.assert_not_awaited()
        self.extend_house_rent.assert_not_awaited()
        self.record_treasury_rent_income.assert_not_awaited()

    async def test_unverified_player_is_blocked_without_charging(self):
        await self._fixtures()
        self.player.discord_user_id = None
        await sync_to_async(self.player.save)(update_fields=["discord_user_id"])

        await handle_rent_extend(
            self.extend_event(), self.player, self.character, self.ctx
        )

        self.register_player_withdrawal.assert_not_awaited()
        self.transfer_money.assert_not_awaited()
        self.extend_house_rent.assert_not_awaited()
        self.show_popup.assert_awaited_once()
        args = self.show_popup.await_args
        self.assertIn("/verify", args.args[1])
        # The popup names the plot and is addressed to the character, never
        # broadcast to the whole server.
        self.assertIn(RENT_INFO["HousegKey"], args.args[1])
        self.assertEqual(args.kwargs["character_guid"], self.character.guid)

    async def test_insufficient_bank_blocks_without_charging(self):
        await self._fixtures()
        self.get_player_bank_balance.return_value = Decimal("100")

        await handle_rent_extend(
            self.extend_event(), self.player, self.character, self.ctx
        )

        self.register_player_withdrawal.assert_not_awaited()
        self.transfer_money.assert_not_awaited()
        self.extend_house_rent.assert_not_awaited()
        message = self.show_popup.await_args.args[1]
        self.assertIn("₱3,330", message)
        self.assertIn("₱100", message)

    async def test_rebate_reduces_bank_charge_only(self):
        await self._fixtures()
        await sync_to_async(HousingLicense.objects.create)(
            character=self.character, house_key=None, rebate_pct=Decimal("50.00")
        )
        await sync_to_async(Delivery.objects.create)(
            character=self.character,
            timestamp=timezone.now(),
            cargo_key="SmallBox",
            quantity=1,
            payment=10000,
            subsidy=0,
        )

        await handle_rent_extend(
            self.extend_event(), self.player, self.character, self.ctx
        )

        # effective = 3330 * 50% = 1665 → rebate 1665 → net 1665
        self.assertEqual(self.register_player_withdrawal.await_args.args[0], 1665)
        # The wallet float is still the game's full price, so the charge lands.
        self.assertEqual(self.transfer_money.await_args.args[1], 3334)
        self.assertEqual(self.record_treasury_rent_income.await_args.args[0], 1665)

    async def test_execution_failure_reverses_float_and_bank(self):
        await self._fixtures()
        self.extend_house_rent.side_effect = Exception("API down")

        await handle_rent_extend(
            self.extend_event(), self.player, self.character, self.ctx
        )

        # Second transfer is the negative clawback of the float.
        self.assertEqual(self.transfer_money.await_count, 2)
        self.assertEqual(self.transfer_money.await_args.args[1], -3334)
        self.register_player_deposit.assert_awaited_once()
        self.assertEqual(self.register_player_deposit.await_args.args[0], 3330)
        self.record_treasury_rent_income.assert_not_awaited()
        message = self.show_popup.await_args.args[1]
        self.assertIn("Rent Payment Failed", message)

    async def test_auto_managed_echo_is_ignored(self):
        await self._fixtures()
        await handle_rent_extend(
            self.extend_event(Blocked=False, AutoManaged=True),
            self.player,
            self.character,
            self.ctx,
        )

        self.record_treasury_rent_income.assert_not_awaited()
        self.transfer_money.assert_not_awaited()
        self.extend_house_rent.assert_not_awaited()


class BlockedBuyTests(_Base):
    def buy_event(self):
        return {
            "hook": "ServerRentHouse",
            "data": {
                "CharacterGuid": self.character.guid,
                "PlayerId": str(self.player.unique_id),
                "HouseGuid": HOUSE_GUID,
                "Blocked": True,
            },
        }

    async def test_buy_refunds_then_re_rents_with_float(self):
        await self._fixtures()
        from amc.models import House

        await sync_to_async(House.objects.create)(key="TestHouse_01", cost=1000)
        await handle_rent(self.buy_event(), self.player, self.character, self.ctx)

        # Refund of the blocked charge + the float both go through transfer_money.
        self.assertEqual(self.transfer_money.await_count, 2)
        refund = self.transfer_money.await_args_list[0].args
        self.assertEqual(refund[1], 5000)  # 1000 × 5 × 1.0, full plot, no rebate
        self.assertEqual(refund[2], "House Rent Refund")
        float_ = self.transfer_money.await_args_list[1].args
        self.assertEqual(float_[1], 5000)

        self.rent_house.assert_awaited_once()
        self.register_player_withdrawal.assert_awaited_once()
        self.assertEqual(self.register_player_withdrawal.await_args.args[0], 5000)
        self.record_treasury_rent_income.assert_awaited_once()
        message = self.show_popup.await_args.args[1]
        self.assertIn("House Rented", message)
