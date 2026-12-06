"""Tests for the ``/refuel`` command."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from amc.command_framework import CommandContext, registry
from amc.commands.refuel import FEE_LABEL, REFUND_LABEL, fee_for, rate_for

PLAYER_ID = "76561198000000000"


def make_ctx(rp_mode=False):
    ctx = MagicMock(spec=CommandContext)
    ctx.reply = AsyncMock()
    ctx.announce = AsyncMock()
    ctx.player = SimpleNamespace(unique_id=int(PLAYER_ID))
    ctx.character = SimpleNamespace(
        guid="ABCDEF0123456789ABCDEF0123456789", name="Tester", rp_mode=rp_mode
    )
    ctx.player_info = {}
    ctx.http_client_mod = MagicMock()
    ctx.http_client = MagicMock()
    return ctx


def replies(ctx):
    return [call.args[0] for call in ctx.reply.await_args_list]


def harness(fuel_state, balance=100000, fill_result=None):
    """Patch every external call ``/refuel`` makes; returns the mock handles."""
    return {
        "state": patch(
            "amc.commands.refuel.get_player_fuel",
            new=AsyncMock(return_value=fuel_state),
        ),
        "balance": patch(
            "amc.commands.refuel.get_player_bank_balance",
            new=AsyncMock(return_value=balance),
        ),
        "ledger_charge": patch(
            "amc.commands.refuel.register_oncall_refuel_fee", new=AsyncMock()
        ),
        "ledger_refund": patch(
            "amc.commands.refuel.refund_oncall_refuel_fee", new=AsyncMock()
        ),
        "transfer": patch("amc.commands.refuel.transfer_money", new=AsyncMock()),
        "fill": patch(
            "amc.commands.refuel.refuel_player_vehicle",
            new=AsyncMock(return_value=fill_result),
        ),
    }


DEFAULT_VEHICLE = "/Game/Cars/Models/Tuscan/Tuscan.Tuscan_C"


@pytest.fixture(autouse=True)
def gas_car_by_default(monkeypatch):
    """Give every test a readable (gasoline) vehicle class unless it says otherwise."""

    async def _last_vehicle(session, character_guid):
        return {"vehicle": {"classFullName": DEFAULT_VEHICLE}}

    monkeypatch.setattr("amc.commands.refuel.get_player_last_vehicle", _last_vehicle)
    # The fill is pumped in real ticks; tests must not wait for them.
    monkeypatch.setattr("amc.commands.refuel._sleep", AsyncMock())


def set_vehicle_class(monkeypatch, class_full_name):
    async def _last_vehicle(session, character_guid):
        return {"vehicle": {"classFullName": class_full_name}}

    monkeypatch.setattr("amc.commands.refuel.get_player_last_vehicle", _last_vehicle)


def test_electric_is_priced_at_the_electric_pump_rate():
    assert rate_for(40.0, "electric") == (6.6, "electric")  # 2/L x 1.5 market x 2.2
    bill = fee_for(40.0, 40.0, "electric")    # 600 + 120 x 2.2 = 864 -> 870
    assert bill.fee == 870
    assert bill.base == 120
    assert bill.surcharge == 750
    # An EV is never priced as a diesel, whatever its tank.
    assert rate_for(300.0, "electric")[1] == "electric"


def test_electric_class_names_are_recognised():
    from amc.commands.refuel import _class_asset

    assert _class_asset("/Game/Cars/Models/EVan/EVan.EVan_C") == "EVan_C"
    assert _class_asset("/Game/Cars/Models/Pulse/Pulse.Pulse_C") == "Pulse_C"
    assert _class_asset("") == ""
    assert _class_asset(None) == ""


@pytest.mark.asyncio
async def test_refuel_bills_an_ev_at_the_electric_rate(monkeypatch):
    ctx = make_ctx()
    set_vehicle_class(monkeypatch, "/Game/Cars/Models/EVan/EVan.EVan_C")
    p = harness(
        (10.0, 50.0), fill_result={"before": 10.0, "after": 50.0, "capacity": 50.0}
    )

    with (
        p["state"],
        p["balance"],
        p["ledger_charge"] as charge,
        p["ledger_refund"],
        p["transfer"],
        p["fill"],
    ):
        from amc.commands.refuel import cmd_refuel

        await cmd_refuel(ctx)

    assert charge.await_args.args[0] == 870  # 600 call-out + 40 L x 6.6
    assert "6.6/L (electric)" in replies(ctx)[-1]


@pytest.mark.asyncio
async def test_refuel_falls_back_to_gasoline_when_the_class_is_unreadable(monkeypatch):
    ctx = make_ctx()
    p = harness(
        (10.0, 50.0), fill_result={"before": 10.0, "after": 50.0, "capacity": 50.0}
    )

    async def _dead_route(session, character_guid):
        raise Exception("no route")

    monkeypatch.setattr("amc.commands.refuel.get_player_last_vehicle", _dead_route)

    with (
        p["state"],
        p["balance"],
        p["ledger_charge"] as charge,
        p["ledger_refund"],
        p["transfer"],
        p["fill"],
    ):
        from amc.commands.refuel import cmd_refuel

        await cmd_refuel(ctx)

    # Overcharging an unknown EV is acceptable; failing the refuel is not.
    assert charge.await_args.args[0] == 1130  # 600 call-out + 40 L x 13.2
    assert "gasoline" in replies(ctx)[-1]


@pytest.mark.asyncio
async def test_refuel_keeps_diesel_for_a_big_tank(monkeypatch):
    ctx = make_ctx()
    set_vehicle_class(monkeypatch, "/Game/Cars/Models/Raton/Raton.Raton_C")
    p = harness(
        (0.0, 200.0), fill_result={"before": 0.0, "after": 200.0, "capacity": 200.0}
    )

    with (
        p["state"],
        p["balance"],
        p["ledger_charge"] as charge,
        p["ledger_refund"],
        p["transfer"],
        p["fill"],
    ):
        from amc.commands.refuel import cmd_refuel

        await cmd_refuel(ctx)

    assert charge.await_args.args[0] == 3900  # 600 call-out + 200 L x 16.5
    assert "diesel" in replies(ctx)[-1]


def test_rate_is_pump_price_plus_twenty_percent():
    assert rate_for(50.0) == (13.2, "gasoline")  # 4/L x 1.5 market x 2.2
    assert rate_for(100.0) == (13.2, "gasoline")
    assert rate_for(101.0) == (16.5, "diesel")  # 5/L x 1.5 market x 2.2
    assert rate_for(800.0) == (16.5, "diesel")


def test_fee_bills_delivered_litres_and_rounds_up():
    assert fee_for(40.0, 50.0)[0] == 1130  # 600 + 160 x 2.2 = 952 -> 960
    assert fee_for(50.0, 50.0)[0] == 1260  # 600 + 200 x 2.2 = 1040
    assert fee_for(200.0, 200.0)[0] == 3900  # 600 + 1000 x 2.2
    assert fee_for(400.0, 800.0)[0] == 7200  # 600 + 2000 x 2.2
    assert fee_for(1.0, 50.0)[0] == 620  # base 4 x 2.2 + call-out, rounded up
    # No litres means no call-out either; the rounding floor is never billed.
    assert fee_for(0.0, 50.0)[0] == 10
    # Rounding never loses the fee: 600 + 164 x 2.2 = 960.8 -> 970, not 960.
    assert fee_for(41.0, 50.0)[0] == 1150


def test_fee_decomposes_into_fuel_value_and_markup():
    # 40 L gasoline at the 6/L market rate = 240; 600 + 240 x 2.2 = 1,128 -> 1,130.
    # Pricing decomposition only: billing sends the whole fee to treasury.
    bill = fee_for(40.0, 50.0)
    assert bill.base == 240
    assert bill.fee == 1130
    assert bill.call_out == 600
    assert bill.surcharge == 890
    assert bill.base + bill.surcharge == bill.fee

    truck = fee_for(200.0, 200.0)  # 200 L diesel at 5/L = 1,000 fuel value
    assert truck.base == 1500
    assert truck.fee == 3900
    assert truck.call_out == 600
    assert truck.surcharge == 2400  # call-out + 1500 x 1.2 markup over fuel value


@pytest.mark.asyncio
async def test_refuel_charges_for_the_litres_delivered():
    ctx = make_ctx()
    p = harness(
        (10.0, 50.0), fill_result={"before": 10.0, "after": 50.0, "capacity": 50.0}
    )

    with (
        p["state"],
        p["balance"],
        p["ledger_charge"] as charge,
        p["ledger_refund"] as refund,
        p["transfer"] as transfer,
        p["fill"] as fill,
    ):
        from amc.commands.refuel import cmd_refuel

        await cmd_refuel(ctx)

    assert charge.await_args.args[0] == 1130  # 600 call-out + 40 L x 13.2
    assert charge.await_args.args[1] == 1130  # whole fee lands in treasury
    assert charge.await_args.kwargs["description"] == FEE_LABEL
    transfer.assert_awaited_once_with(ctx.http_client_mod, -1130, FEE_LABEL, PLAYER_ID)
    # Pumped in ticks, the last write landing on a full tank.
    assert fill.await_args_list[-1].kwargs["value"] == 50.0
    refund.assert_not_awaited()
    assert "40.0 L at 13.2/L (gasoline)" in replies(ctx)[-1]
    assert "Fee: 1,130" in replies(ctx)[-1]


@pytest.mark.asyncio
async def test_refuel_uses_the_diesel_price_for_big_tanks():
    ctx = make_ctx()
    p = harness(
        (0.0, 200.0), fill_result={"before": 0.0, "after": 200.0, "capacity": 200.0}
    )

    with (
        p["state"],
        p["balance"],
        p["ledger_charge"] as charge,
        p["ledger_refund"],
        p["transfer"],
        p["fill"],
    ):
        from amc.commands.refuel import cmd_refuel

        await cmd_refuel(ctx)

    assert charge.await_args.args[0] == 3900  # 600 call-out + 200 L x 16.5
    assert charge.await_args.args[1] == 3900  # whole fee lands in treasury
    assert "diesel" in replies(ctx)[-1]


@pytest.mark.asyncio
async def test_refuel_semi_pays_per_litre_not_per_class():
    ctx = make_ctx()
    p = harness(
        (400.0, 800.0), fill_result={"before": 400.0, "after": 800.0, "capacity": 800.0}
    )

    with (
        p["state"],
        p["balance"],
        p["ledger_charge"] as charge,
        p["ledger_refund"],
        p["transfer"],
        p["fill"],
    ):
        from amc.commands.refuel import cmd_refuel

        await cmd_refuel(ctx)

    assert charge.await_args.args[0] == 7200  # 600 call-out + 400 L x 16.5
    assert charge.await_args.args[1] == 7200  # whole fee lands in treasury
    assert "400.0 L at 16.5/L (diesel)" in replies(ctx)[-1]


@pytest.mark.asyncio
async def test_refuel_full_tank_never_charges():
    ctx = make_ctx()
    p = harness((50.0, 50.0))

    with (
        p["state"],
        p["balance"],
        p["ledger_charge"] as charge,
        p["ledger_refund"],
        p["transfer"] as transfer,
        p["fill"] as fill,
    ):
        from amc.commands.refuel import cmd_refuel

        await cmd_refuel(ctx)

    charge.assert_not_awaited()
    transfer.assert_not_awaited()
    fill.assert_not_awaited()
    assert "Already Full" in replies(ctx)[-1]


@pytest.mark.asyncio
async def test_refuel_without_a_vehicle_charges_nothing():
    ctx = make_ctx()
    p = harness(None)

    with p["state"], p["balance"], p["ledger_charge"] as charge, p["fill"] as fill:
        from amc.commands.refuel import cmd_refuel

        await cmd_refuel(ctx)

    charge.assert_not_awaited()
    fill.assert_not_awaited()
    assert "No vehicle found" in replies(ctx)[-1]


@pytest.mark.asyncio
async def test_refuel_rejects_insufficient_balance():
    ctx = make_ctx()
    p = harness((0.0, 800.0), balance=100)  # a dry semi needs 13,800

    with (
        p["state"],
        p["balance"],
        p["ledger_charge"] as charge,
        p["transfer"] as transfer,
        p["fill"] as fill,
    ):
        from amc.commands.refuel import cmd_refuel

        await cmd_refuel(ctx)

    charge.assert_not_awaited()
    transfer.assert_not_awaited()
    fill.assert_not_awaited()
    assert "Insufficient bank balance" in replies(ctx)[-1]
    assert "13,800" in replies(ctx)[-1]


@pytest.mark.asyncio
async def test_refuel_backs_out_when_the_wallet_move_fails():
    ctx = make_ctx()
    p = harness(
        (0.0, 50.0), fill_result={"before": 0.0, "after": 50.0, "capacity": 50.0}
    )
    failing_transfer = AsyncMock(side_effect=[Exception("mod down"), None])

    with (
        p["state"],
        p["balance"],
        p["ledger_charge"] as charge,
        p["ledger_refund"] as refund,
        p["fill"] as fill,
    ):
        with patch("amc.commands.refuel.transfer_money", new=failing_transfer):
            from amc.commands.refuel import cmd_refuel

            await cmd_refuel(ctx)

    charge.assert_awaited_once()
    refund.assert_awaited_once()
    fill.assert_not_awaited()
    assert failing_transfer.await_args_list[0].args[1] == -1260  # 50 L, not 40
    assert failing_transfer.await_args_list[1].args[1] == 1260
    assert "nothing has been charged" in replies(ctx)[-1]


@pytest.mark.asyncio
async def test_refuel_refunds_when_the_mod_route_is_missing():
    """A 404 off the mod (route not deployed) must not cost the player anything."""
    ctx = make_ctx()
    p = harness((0.0, 50.0))
    p["fill"] = patch(
        "amc.commands.refuel.refuel_player_vehicle",
        new=AsyncMock(side_effect=Exception("404 /repair/fuel_probe")),
    )

    with (
        p["state"],
        p["balance"],
        p["ledger_charge"],
        p["ledger_refund"] as refund,
        p["transfer"] as transfer,
        p["fill"],
    ):
        from amc.commands.refuel import cmd_refuel

        await cmd_refuel(ctx)

    assert refund.await_args.args[0] == 1260
    assert transfer.await_args_list[1].args[1] == 1260
    assert "refunded" in replies(ctx)[-1]


@pytest.mark.asyncio
async def test_refuel_refunds_when_the_fill_fails():
    ctx = make_ctx()
    p = harness((0.0, 50.0), fill_result=None)

    with (
        p["state"],
        p["balance"],
        p["ledger_charge"],
        p["ledger_refund"] as refund,
        p["transfer"] as transfer,
        p["fill"],
    ):
        from amc.commands.refuel import cmd_refuel

        await cmd_refuel(ctx)

    assert refund.await_args.args[0] == 1260
    assert refund.await_args.args[1] == 1260  # reversed out of treasury too
    assert refund.await_args.kwargs["description"] == REFUND_LABEL
    assert transfer.await_args_list[1].args[1] == 1260
    assert "refunded" in replies(ctx)[-1]


@pytest.mark.asyncio
async def test_refuel_hands_back_the_difference_on_a_short_fill():
    ctx = make_ctx()
    # Expected 40 L, the tank only took 30: 200 charged, 150 due, 50 back.
    p = harness(
        (10.0, 50.0), fill_result={"before": 10.0, "after": 40.0, "capacity": 50.0}
    )

    with (
        p["state"],
        p["balance"],
        p["ledger_charge"] as charge,
        p["ledger_refund"] as refund,
        p["transfer"],
        p["fill"],
    ):
        from amc.commands.refuel import cmd_refuel

        await cmd_refuel(ctx)

    assert charge.await_args.args[0] == 1130
    assert refund.await_args.args[0] == 130
    assert refund.await_args.args[1] == 130  # full difference, treasury side too
    assert "Fee: 1,000" in replies(ctx)[-1]


def test_pump_duration_scales_with_the_litres_and_is_clamped():
    from amc.commands.refuel import pump_seconds, pump_steps

    assert pump_seconds(40) == 40.0  # 1 s per litre
    assert pump_seconds(5) == 10.0  # floor, a splash is not instant
    assert pump_seconds(800) == 60.0  # ceiling, a dry semi is not a 13-minute wait
    assert pump_steps(40.0) == 8  # one write per 5 s tick
    assert pump_steps(0.0) == 1


@pytest.mark.asyncio
async def test_refuel_pumps_in_steps_instead_of_filling_instantly():
    ctx = make_ctx()
    p = harness(
        (10.0, 50.0), fill_result={"before": 10.0, "after": 50.0, "capacity": 50.0}
    )

    with (
        p["state"],
        p["balance"],
        p["ledger_charge"],
        p["ledger_refund"],
        p["transfer"],
        p["fill"] as fill,
    ):
        from amc.commands.refuel import cmd_refuel

        await cmd_refuel(ctx)

    # 40 L -> 40 s -> 8 ticks, the target climbing 15, 20, ... 50.
    targets = [call.kwargs["value"] for call in fill.await_args_list]
    assert targets == [15.0, 20.0, 25.0, 30.0, 35.0, 40.0, 45.0, 50.0]
    assert "about 40s" in replies(ctx)[0]
    assert "Refuelled" in replies(ctx)[-1]


@pytest.mark.asyncio
async def test_refuel_bills_only_what_was_delivered_when_the_pump_dies_midway():
    ctx = make_ctx()
    p = harness((10.0, 50.0))

    partial = {"before": 10.0, "capacity": 50.0}
    p["fill"] = patch(
        "amc.commands.refuel.refuel_player_vehicle",
        new=AsyncMock(
            side_effect=[
                dict(partial, after=15.0),
                dict(partial, after=20.0),
                dict(partial, after=25.0),
                dict(partial, after=30.0),
                Exception("mod went away"),
            ]
        ),
    )

    with (
        p["state"],
        p["balance"],
        p["ledger_charge"] as charge,
        p["ledger_refund"] as refund,
        p["transfer"],
        p["fill"],
    ):
        from amc.commands.refuel import cmd_refuel

        await cmd_refuel(ctx)

    assert charge.await_args.args[0] == 1130  # 40 L ordered, charged up front
    assert refund.await_args.args[0] == 260  # 20 L arrived: 870 due, 260 back
    assert "Fee: 870" in replies(ctx)[-1]
    assert "stopped early" in replies(ctx)[-1]


@pytest.mark.asyncio
async def test_refuel_is_refused_in_rp_mode():
    ctx = make_ctx(rp_mode=True)
    p = harness((10.0, 50.0), fill_result={"before": 10.0, "after": 50.0, "capacity": 50.0})

    with p["state"] as state, p["balance"] as balance, p["ledger_charge"] as charge, p[
        "ledger_refund"
    ] as refund, p["transfer"] as transfer, p["fill"] as fill:
        from amc.commands.refuel import cmd_refuel

        await cmd_refuel(ctx)

    # Refused before anything is read, charged, or written.
    state.assert_not_awaited()
    balance.assert_not_awaited()
    charge.assert_not_awaited()
    refund.assert_not_awaited()
    transfer.assert_not_awaited()
    fill.assert_not_awaited()
    assert "RP mode" in replies(ctx)[-1]


@pytest.mark.asyncio
async def test_refuel_routes_through_registry():
    ctx = make_ctx()
    p = harness(
        (0.0, 50.0), fill_result={"before": 0.0, "after": 50.0, "capacity": 50.0}
    )

    with (
        p["state"],
        p["balance"],
        p["ledger_charge"],
        p["ledger_refund"],
        p["transfer"],
        p["fill"],
    ):
        handled = await registry.execute("/refuel", ctx)

    assert handled is not False
    assert "Refuelled" in replies(ctx)[-1]
