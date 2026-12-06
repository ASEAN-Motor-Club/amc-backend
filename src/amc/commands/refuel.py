"""``/refuel`` — pay for an on-call tank fill, priced by vehicle class.

The mod's ``/repair`` already fills the tank, but it also zeroes part damage and
is free, so it is not a service players should be charged for. This command is
the fuel half only: it wraps the mod's fuel-only write and charges for the fuel
it delivers.

It also gives players a way out when a pump refuses them. Refuelling at a pump
is gated on the vehicle's engine data resolving server-side; a vehicle fitted
with engine parts the server has no rows for can be turned away at every pump,
vanilla and spawned alike. This command writes the fuel directly and so sidesteps
that path entirely.

Pricing is premium on-call, not budget: a flat 600 call-out plus 2.2x what the
pumps are charging, billed on the litres actually delivered. Station supply
moves the pump price — it sits at 150% of the balance-table rate until fuel is
delivered, which is 6.0/L gasoline, 7.5/L diesel and 3.0/L electric — and those
market rates are what the club prices from, giving 13.2/L, 16.5/L and 6.6/L plus
the call-out. That
sits above the game's own roadside refuel (~500 + 2x the market price, and half
a tank) at every fill size — see ``CALL_OUT`` — because this service delivers a
full tank, comes to the player, and is the only way to fuel the modded engines
pumps refuse. The total rounds up to the next 10.

The mod's fuel status does not carry the fuel type, so it is inferred: pure
electric vehicles are identified by their vehicle class (the four EVs in the
0.7.20 catalogue all ship an ``Electric1Speed_01`` transmission and no engine),
and everything else over 100 L of tank is a diesel truck or semi. An EV whose
class cannot be read is billed as gasoline, which overcharges rather than
undercharges; a diesel misread the same way would be undercharged, so the
capacity rule is the fallback rather than a guess about fuel.

RP mode refuses the service: an on-call fill is a remote delivery, the same class
of convenience as the teleport and roadside actions RP mode already blocks, and
RP players are expected to use a pump or call a rescuer. The gate reads
``character.rp_mode`` — the DB flag the toggle writes and the one the rest of the
economy keys on — not the ``[R]`` name tag, which is enforcement-only and can lag
or flap.

The fee is recorded twice, because they are two different records: the ledger
entries (player statement + treasury revenue) and the in-game wallet move. The
wallet move carries a message, and that message is the line the player sees in
their in-game bank statement, so the charge reads as a booked callout rather
than an unexplained debit. Both are reversed if the fill does not happen.
"""

import asyncio
import logging
import math
from typing import NamedTuple

from django.utils.translation import gettext as _, gettext_lazy

from amc.command_framework import registry, CommandContext
from amc.mod_server import (
    get_player_fuel,
    get_player_last_vehicle,
    refuel_player_vehicle,
    transfer_money,
)
from amc_finance.loans import get_player_bank_balance
from amc_finance.services import (
    refund_oncall_refuel_fee,
    register_oncall_refuel_fee,
)

logger = logging.getLogger(__name__)

#: Fuel writes below this are treated as "nothing was delivered".
FUEL_EPSILON = 0.5

#: What the pumps charge, used as the base the surcharge is applied to.
#:
#: These are the CLUB-SET market prices, not the balance-table base. The balance
#: table says gasoline 4, diesel 5, electric 2, but station supply holds the
#: price at 150% of that until fuel is delivered, and 150% is where it
#: effectively lives -- so 4 x 1.5 = 6, 5 x 1.5 = 7.5, 2 x 1.5 = 3.
#:
#: Priced off the base instead, the on-call service lands *under* the roadside
#: refuel it is meant to beat whenever the market is capped (40 L of gasoline
#: 960 against a 980 callout). Change these two numbers to move the market
#: assumption; once the mod can report the live station price this becomes a
#: per-call input instead of a constant.
PUMP_PRICE_GASOLINE = 6.0
PUMP_PRICE_DIESEL = 7.5
PUMP_PRICE_ELECTRIC = 3.0

#: Vehicles with a tank bigger than this are diesel trucks or machinery.
DIESEL_ABOVE_LITRES = 100.0

#: Vehicle classes that are pure electric, by class asset name.
#:
#: Taken from the 0.7.20 ``Vehicles`` DataTable: these four are the only rows
#: whose default parts carry an ``Electric1Speed_01`` transmission and no
#: engine. Re-check this list when the game adds vehicles — a new EV that is
#: missing here is billed as gasoline (overcharged, not undercharged).
EV_CLASS_ASSETS = frozenset({"Pulse_C", "EVan_C", "Zydro_C", "Zydro_Police_C"})

#: On-call pricing: a flat call-out plus a multiplier on the fuel's pump value.
#:
#: The game's own roadside refuel costs about ``500 + 2x fuel`` (base 500,
#: ``RoadsideServiceRefuelingCostMultiplier`` 2.0) and only tops the tank up to
#: half. The on-call service is deliberately priced ABOVE that: it delivers a
#: full tank, it comes to the player, and it is the only way to fuel the modded
#: engines that pumps refuse -- so it is the premium option, not the budget one.
#:
#: ``600 + 2.2x`` the market price clears roadside at every size, even with the
#: market capped: a 5 L splash is 670 against ~560 there, a 40 L car 1,130
#: against ~980, a dry 200 L truck 3,900 against ~3,500, a 355 L semi 6,460
#: against ~5,825.
CALL_OUT = 600
SURCHARGE = 2.20

#: Fees round up to this many currency units, so the surcharge is never lost.
FEE_ROUNDING = 10

#: The transaction line players see in their in-game bank statement.
#:
#: Phrased as a booked on-call service rather than a roadside repair, so the
#: debit reads as a scheduled callout the player ordered, not an emergency.
FEE_LABEL = "On-Call Refuel Service"

#: The line shown when the fee is handed back.
REFUND_LABEL = "Refuel Refund"

#: A refuel is pumped, not granted: the tank climbs in steps so the service reads
#: as something being performed rather than a teleport. Budget is one second per
#: litre, clamped, written in ticks of ``PUMP_TICK_SECONDS`` — 40 L takes 40 s,
#: a 5 L splash 10 s, a dry semi 60 s.
PUMP_SECONDS_PER_LITRE = 1.0
PUMP_MIN_SECONDS = 10.0
PUMP_MAX_SECONDS = 60.0
PUMP_TICK_SECONDS = 5.0

#: Indirection so tests can drop the waiting without touching the step maths.
_sleep = asyncio.sleep


class Fee(NamedTuple):
    """One refuel bill: what the player pays and how it splits."""

    fee: int  # total charged
    rate: float  # price per litre actually billed (includes markup)
    label: str  # "gasoline" / "diesel" / "electric"
    base: int  # the fuel's pump-price value
    surcharge: int  # everything above the fuel value: call-out + markup
    call_out: int  # the flat part of that


def pump_price(capacity, fuel=None):
    """Return ``(market_price_per_litre, fuel_label)`` for a tank and fuel type.

    This is what the pumps are charging now, not the balance-table base: the
    club prices on-call fuel at the 150% market cap, which is where station
    prices sit between deliveries. ``fuel`` is an explicit fuel label
    (``"electric"``) when the vehicle could be identified; otherwise the tank
    size decides, which separates the diesel trucks from the cars.
    """
    if fuel == "electric":
        base = PUMP_PRICE_ELECTRIC
        label = "electric"
    elif capacity > DIESEL_ABOVE_LITRES:
        base = PUMP_PRICE_DIESEL
        label = "diesel"
    else:
        base = PUMP_PRICE_GASOLINE
        label = "gasoline"
    return base, label


def rate_for(capacity, fuel=None):
    """Return ``(billed_price_per_litre, fuel_label)``.

    The billed rate already includes the on-call surcharge.
    """
    price, label = pump_price(capacity, fuel)
    return round(price * SURCHARGE, 2), label


def fee_for(litres, capacity, fuel=None):
    """Return a :class:`Fee` for the litres actually delivered.

    The player pays a flat call-out plus the fuel's pump value times the markup,
    rounded up to the next ``FEE_ROUNDING``. The call-out is charged once per
    fill, so an interrupted fill still pays for the truck turning up while the
    fuel it did not get is refunded. ``base`` and ``surcharge`` are the pricing
    decomposition; billing books the whole fee as treasury revenue, because the
    fuel itself came out of the treasury.
    """
    price, label = pump_price(capacity, fuel)
    litres = max(litres, 0)
    base = int(round(litres * price))
    call_out = CALL_OUT if litres > 0 else 0
    # Integer tenths: 2.2 is 22/10, so this avoids float drift that would nudge
    # a fee up by a whole rounding unit (1500 * 2.2 == 3300.0000000000005).
    tenths = call_out * 10 + base * 22
    fee = int(math.ceil(tenths / (FEE_ROUNDING * 10)) * FEE_ROUNDING)
    if fee < FEE_ROUNDING:
        fee = FEE_ROUNDING
    return Fee(
        fee=fee,
        rate=rate_for(capacity, fuel)[0],
        label=label,
        base=base,
        surcharge=max(fee - base, 0),
        call_out=call_out,
    )


def pump_seconds(litres):
    """How long filling ``litres`` should visibly take."""
    return min(max(litres * PUMP_SECONDS_PER_LITRE, PUMP_MIN_SECONDS), PUMP_MAX_SECONDS)


def pump_steps(seconds):
    """How many writes the fill is split into, one per tick."""
    return max(1, int(math.ceil(seconds / PUMP_TICK_SECONDS)))


async def fill_in_steps_for(http_client_mod, character_guid, litres, fuel_now, steps):
    """Pour ``litres`` into the tank over ``steps`` writes, one per tick.

    Each write sets an absolute target, so a missed or slow write self-corrects
    on the next one. Returns ``(delivered, capacity, failure)`` where ``failure``
    is None on a clean run, ``"raised"`` when the mod call blew up, or
    ``"no_vehicle"`` when the mod stopped resolving a usable vehicle. Anything
    already in the tank when it stops still counts as delivered — the caller
    bills what arrived.
    """
    delivered = 0.0
    capacity = None
    for step in range(1, steps + 1):
        target = fuel_now + litres * step / steps
        try:
            result = await refuel_player_vehicle(
                http_client_mod, character_guid, value=target
            )
        except Exception:
            logger.exception("refuel: mod write raised on step %s/%s", step, steps)
            return delivered, capacity, "raised"
        if result is None:
            return delivered, capacity, "no_vehicle"
        if result.get("after") is not None:
            delivered = result["after"] - fuel_now
        if result.get("capacity"):
            capacity = result["capacity"]
        if step < steps:
            await _sleep(PUMP_TICK_SECONDS)
    return delivered, capacity, None


async def fill_in_steps(ctx, litres, fuel_now, steps):
    """CommandContext wrapper around :func:`fill_in_steps_for`."""
    return await fill_in_steps_for(
        ctx.http_client_mod, ctx.character.guid, litres, fuel_now, steps
    )


def _class_asset(class_full_name):
    """Pull the asset name out of ``/Game/Cars/Models/EVan/EVan.EVan_C``."""
    if not class_full_name:
        return ""
    tail = str(class_full_name).rsplit("/", 1)[-1]
    return tail.rsplit(".", 1)[-1]


async def vehicle_fuel_for(http_client_mod, character_guid):
    """Return ``"electric"`` when the character's current vehicle is an EV.

    Reads the class name off the mod's minimal last-vehicle record. Any failure
    (route missing, no vehicle, malformed payload) returns None, which leaves the
    price to be decided by tank size alone.
    """
    try:
        data = await get_player_last_vehicle(http_client_mod, character_guid)
    except Exception:
        logger.info("refuel: could not read the vehicle class, pricing by tank size")
        return None
    vehicle = (data or {}).get("vehicle") or {}
    return (
        "electric"
        if _class_asset(vehicle.get("classFullName")) in EV_CLASS_ASSETS
        else None
    )


async def vehicle_fuel(ctx: CommandContext):
    """CommandContext wrapper around :func:`vehicle_fuel_for`."""
    return await vehicle_fuel_for(ctx.http_client_mod, ctx.character.guid)


async def refund_refuel_fee(
    http_client_mod, character, player, amount: int, surcharge: int = 0
):
    """Give the fee back on both records, logging rather than raising."""
    if amount <= 0:
        return
    try:
        await refund_oncall_refuel_fee(
            amount, surcharge, character, player, description=REFUND_LABEL
        )
    except Exception:
        logger.exception("refuel: ledger refund of %s failed", amount)
    try:
        await transfer_money(
            http_client_mod,
            amount,
            REFUND_LABEL,
            str(player.unique_id),
        )
    except Exception:
        logger.exception("refuel: in-game refund transfer of %s failed", amount)


async def _refund(ctx: CommandContext, amount: int, surcharge: int = 0):
    """Give the fee back on both records, logging rather than raising."""
    await refund_refuel_fee(
        ctx.http_client_mod, ctx.character, ctx.player, amount, surcharge
    )


async def charge_refuel_fee(http_client_mod, character, player, bill: Fee):
    """Book the fee on the ledger and take it out of the in-game wallet.

    Raises ValueError when the bank balance is short (nothing is booked), and
    re-raises any wallet failure after undoing the ledger booking, so callers
    only have to handle "too poor" and "did not go through".
    """
    # The fuel comes out of the treasury, so the whole fee is treasury revenue.
    # The surcharge is pricing, not a separate cost recovery: passing
    # bill.surcharge here would carve out a fuel-cost line for a supplier that
    # does not exist. See register_oncall_refuel_fee for the split.
    await register_oncall_refuel_fee(
        bill.fee, bill.fee, character, player, description=FEE_LABEL
    )
    try:
        await transfer_money(
            http_client_mod,
            -bill.fee,
            FEE_LABEL,
            str(player.unique_id),
        )
    except Exception:
        logger.exception("refuel: in-game fee transfer failed, reversing ledger")
        try:
            await refund_oncall_refuel_fee(
                bill.fee, bill.fee, character, player, description=REFUND_LABEL
            )
        except Exception:
            logger.exception("refuel: ledger refund after failed charge also failed")
        raise


async def _charge(ctx: CommandContext, bill: Fee):
    """CommandContext wrapper around :func:`charge_refuel_fee`."""
    await charge_refuel_fee(ctx.http_client_mod, ctx.character, ctx.player, bill)


@registry.register(
    "/refuel",
    description=gettext_lazy("On-call refuel, priced by vehicle class"),
    category="Vehicle Management",
)
async def cmd_refuel(ctx: CommandContext):
    if ctx.character is None or ctx.player is None:
        return

    if ctx.character.rp_mode:
        await ctx.reply(
            _(
                "<Bold>Refuel</>\n\n<Small>On-call refuelling is unavailable in RP mode — "
                "find a pump, or call /rescue.</>"
            )
        )
        return

    player_id = str(ctx.player.unique_id)
    state = await get_player_fuel(ctx.http_client_mod, player_id)

    if state is None:
        await ctx.reply(
            _(
                "<Bold>Refuel</>\n\n<Small>No vehicle found to refuel — get in a vehicle first.</>"
            )
        )
        return

    fuel_now, capacity = state
    litres_needed = max(capacity - fuel_now, 0.0)

    if litres_needed <= FUEL_EPSILON:
        await ctx.reply(
            _(
                "<Bold>Tank Already Full</>\n\n<Small>Fuel: {fuel:.1f} / {cap:.1f} L.</>"
            ).format(fuel=fuel_now, cap=capacity)
        )
        return

    fuel = await vehicle_fuel(ctx)
    bill = fee_for(litres_needed, capacity, fuel)

    balance = await get_player_bank_balance(ctx.character)
    if balance < bill.fee:
        await ctx.reply(
            _(
                "<Bold>Refuel</>\n\n<Small>Insufficient bank balance — {fee:,} required for "
                "{litres:.1f} L at {rate}/L ({label}).</>"
            ).format(
                fee=bill.fee, litres=litres_needed, rate=bill.rate, label=bill.label
            )
        )
        return

    try:
        await _charge(ctx, bill)
    except ValueError:
        await ctx.reply(
            _(
                "<Bold>Refuel</>\n\n<Small>Insufficient bank balance — {fee:,} required.</>"
            ).format(fee=bill.fee)
        )
        return
    except Exception:
        await ctx.reply(
            _(
                "<Bold>Refuel</>\n\n<Small>Could not take the fee — nothing has been charged.</>"
            )
        )
        return

    # The fill takes time on purpose: players read an instant top-up as a
    # teleport, not a service. Say so up front, then pump in ticks.
    seconds = pump_seconds(litres_needed)
    steps = pump_steps(seconds)
    await ctx.reply(
        _(
            "<Bold>Refuel Dispatched</>\n\n<Small>On-call truck is filling your "
            "tank — {litres:.1f} L, about {seconds:.0f}s.\nFee: {fee:,}</>"
        ).format(litres=litres_needed, seconds=seconds, fee=bill.fee)
    )

    # A dead mod (timeout, connection refused, a route that is not deployed)
    # must never leave the fee taken, so a raise is treated exactly like a
    # failure; whatever already reached the tank is billed, the rest refunded.
    delivered, fill_capacity, failure = await fill_in_steps(
        ctx, litres_needed, fuel_now, steps
    )

    if delivered <= FUEL_EPSILON:
        await _refund(ctx, bill.fee, bill.fee)
        if failure == "no_vehicle":
            await ctx.reply(
                _(
                    "<Bold>Refuel</>\n\n<Small>No vehicle found to refuel — your fee has been refunded.</>"
                )
            )
        elif failure is None:
            await ctx.reply(
                _(
                    "<Bold>Tank Already Full</>\n\n<Small>Fuel: {fuel:.1f} / {cap:.1f} L. No fee charged.</>"
                ).format(fuel=fuel_now, cap=capacity)
            )
        else:
            await ctx.reply(
                _(
                    "<Bold>Refuel</>\n\n<Small>Refuel failed — your fee has been refunded.</>"
                )
            )
        return

    # Charge for what arrived, not for what was ordered: a tank that stopped
    # taking fuel (or a mod that died mid-fill) only pays for the litres in it.
    if delivered < litres_needed - FUEL_EPSILON:
        capacity = fill_capacity or capacity
        due = fee_for(delivered, capacity, fuel)
        if due.fee < bill.fee:
            await _refund(ctx, bill.fee - due.fee, bill.fee - due.fee)
            bill = due

    if failure is None:
        message = _(
            "<Bold>Refuelled</>\n\n<Small>{litres:.1f} L at {rate}/L ({label})"
            " + {call_out:,} call-out\nFee: {fee:,}</>"
        ).format(
            litres=delivered,
            rate=bill.rate,
            label=bill.label,
            call_out=bill.call_out,
            fee=bill.fee,
        )
    else:
        message = _(
            "<Bold>Refuelled</>\n\n<Small>{litres:.1f} L at {rate}/L ({label})"
            " + {call_out:,} call-out\nFee: {fee:,}"
            "\nThe truck stopped early — you were only charged for what was delivered.</>"
        ).format(
            litres=delivered,
            rate=bill.rate,
            label=bill.label,
            call_out=bill.call_out,
            fee=bill.fee,
        )

    await ctx.reply(message)
    logger.info(
        "refuel: character=%s player=%s delivered=%.1f capacity=%.1f rate=%s fee=%s surcharge=%s",
        ctx.character.guid,
        player_id,
        delivered,
        capacity,
        bill.rate,
        bill.fee,
        bill.surcharge,
    )
