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

Pricing is what the pumps charge plus a 20% on-call surcharge, billed on the
litres actually delivered, so a 40 L top-up costs 40 L of fuel and no more.
The live balance table prices gasoline at 4/L, diesel at 5/L and electric at
2/L, giving 4.8/L, 6.0/L and 2.4/L; the total rounds up to the next 10 so the
surcharge is never rounded away.

The mod's fuel status does not carry the fuel type, so it is inferred: pure
electric vehicles are identified by their vehicle class (the four EVs in the
0.7.20 catalogue all ship an ``Electric1Speed_01`` transmission and no engine),
and everything else over 100 L of tank is a diesel truck or semi. An EV whose
class cannot be read is billed as gasoline, which overcharges rather than
undercharges; a diesel misread the same way would be undercharged, so the
capacity rule is the fallback rather than a guess about fuel.

The fee is recorded twice, because they are two different records: the ledger
entries (player statement + treasury revenue) and the in-game wallet move. The
wallet move carries a message, and that message is the line the player sees in
their in-game bank statement, so the charge reads as a booked callout rather
than an unexplained debit. Both are reversed if the fill does not happen.
"""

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
#: Straight from the live balance table (``FuelCostPerLiter`` 4,
#: ``FuelCostPerLiters`` diesel 5 / electric 2).
PUMP_PRICE_GASOLINE = 4
PUMP_PRICE_DIESEL = 5
PUMP_PRICE_ELECTRIC = 2

#: Vehicles with a tank bigger than this are diesel trucks or machinery.
DIESEL_ABOVE_LITRES = 100.0

#: Vehicle classes that are pure electric, by class asset name.
#:
#: Taken from the 0.7.20 ``Vehicles`` DataTable: these four are the only rows
#: whose default parts carry an ``Electric1Speed_01`` transmission and no
#: engine. Re-check this list when the game adds vehicles — a new EV that is
#: missing here is billed as gasoline (overcharged, not undercharged).
EV_CLASS_ASSETS = frozenset({"Pulse_C", "EVan_C", "Zydro_C", "Zydro_Police_C"})

#: On-call surcharge on top of the pump price.
SURCHARGE = 1.20

#: Fees round up to this many currency units, so the surcharge is never lost.
FEE_ROUNDING = 10

#: The transaction line players see in their in-game bank statement.
#:
#: Phrased as a booked on-call service rather than a roadside repair, so the
#: debit reads as a scheduled callout the player ordered, not an emergency.
FEE_LABEL = "On-Call Refuel Service"

#: The line shown when the fee is handed back.
REFUND_LABEL = "Refuel Refund"


class Fee(NamedTuple):
    """One refuel bill: what the player pays and how it splits."""

    fee: int  # total charged
    rate: float  # price per litre actually billed (includes markup)
    label: str  # "gasoline" / "diesel"
    base: int  # the fuel's pump-price value
    surcharge: int  # the markup on top, which is treasury revenue


def pump_price(capacity, fuel=None):
    """Return ``(pump_price_per_litre, fuel_label)`` for a tank and fuel type.

    ``fuel`` is an explicit fuel label (``"electric"``) when the vehicle could be
    identified; otherwise the tank size decides, which separates the diesel
    trucks from the cars.
    """
    if fuel == "electric":
        return PUMP_PRICE_ELECTRIC, "electric"
    if capacity > DIESEL_ABOVE_LITRES:
        return PUMP_PRICE_DIESEL, "diesel"
    return PUMP_PRICE_GASOLINE, "gasoline"


def rate_for(capacity, fuel=None):
    """Return ``(billed_price_per_litre, fuel_label)``.

    The billed rate already includes the on-call surcharge.
    """
    price, label = pump_price(capacity, fuel)
    return round(price * SURCHARGE, 2), label


def fee_for(litres, capacity, fuel=None):
    """Return a :class:`Fee` for the litres actually delivered.

    The player pays the fuel's pump value plus the on-call surcharge, rounded up
    to the next ``FEE_ROUNDING`` so the markup is never rounded away. ``base``
    and ``surcharge`` are the pricing decomposition; billing books the whole fee
    as treasury revenue, because the fuel itself came out of the treasury.
    """
    price, label = pump_price(capacity, fuel)
    litres = max(litres, 0)
    base = int(round(litres * price))
    fee = int(math.ceil(base * SURCHARGE / FEE_ROUNDING) * FEE_ROUNDING)
    if fee < FEE_ROUNDING:
        fee = FEE_ROUNDING
    surcharge = max(fee - base, 0)
    return Fee(
        fee=fee,
        rate=rate_for(capacity, fuel)[0],
        label=label,
        base=base,
        surcharge=surcharge,
    )


def _class_asset(class_full_name):
    """Pull the asset name out of ``/Game/Cars/Models/EVan/EVan.EVan_C``."""
    if not class_full_name:
        return ""
    tail = str(class_full_name).rsplit("/", 1)[-1]
    return tail.rsplit(".", 1)[-1]


async def vehicle_fuel(ctx: CommandContext):
    """Return ``"electric"`` when the player's current vehicle is an EV.

    Reads the class name off the mod's minimal last-vehicle record. Any failure
    (route missing, no vehicle, malformed payload) returns None, which leaves the
    price to be decided by tank size alone.
    """
    try:
        data = await get_player_last_vehicle(ctx.http_client_mod, ctx.character.guid)
    except Exception:
        logger.info("refuel: could not read the vehicle class, pricing by tank size")
        return None
    vehicle = (data or {}).get("vehicle") or {}
    return "electric" if _class_asset(vehicle.get("classFullName")) in EV_CLASS_ASSETS else None


async def _refund(ctx: CommandContext, amount: int, surcharge: int = 0):
    """Give the fee back on both records, logging rather than raising."""
    if amount <= 0:
        return
    try:
        await refund_oncall_refuel_fee(
            amount, surcharge, ctx.character, ctx.player, description=REFUND_LABEL
        )
    except Exception:
        logger.exception("refuel: ledger refund of %s failed", amount)
    try:
        await transfer_money(
            ctx.http_client_mod,
            amount,
            REFUND_LABEL,
            str(ctx.player.unique_id),
        )
    except Exception:
        logger.exception("refuel: in-game refund transfer of %s failed", amount)


async def _charge(ctx: CommandContext, bill: Fee):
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
        bill.fee, bill.fee, ctx.character, ctx.player, description=FEE_LABEL
    )
    try:
        await transfer_money(
            ctx.http_client_mod,
            -bill.fee,
            FEE_LABEL,
            str(ctx.player.unique_id),
        )
    except Exception:
        logger.exception("refuel: in-game fee transfer failed, reversing ledger")
        await _refund(ctx, bill.fee, bill.fee)
        raise


@registry.register(
    "/refuel",
    description=gettext_lazy("On-call refuel, priced by vehicle class"),
    category="Vehicle Management",
)
async def cmd_refuel(ctx: CommandContext):
    if ctx.character is None or ctx.player is None:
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

    bill = fee_for(litres_needed, capacity, await vehicle_fuel(ctx))

    balance = await get_player_bank_balance(ctx.character)
    if balance < bill.fee:
        await ctx.reply(
            _(
                "<Bold>Refuel</>\n\n<Small>Insufficient bank balance — {fee:,} required for "
                "{litres:.1f} L at {rate}/L ({label}).</>"
            ).format(fee=bill.fee, litres=litres_needed, rate=bill.rate, label=bill.label)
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

    # A dead mod (timeout, connection refused, a route that is not deployed)
    # must never leave the fee taken, so treat a raise exactly like a failure.
    try:
        result = await refuel_player_vehicle(ctx.http_client_mod, ctx.character.guid)
    except Exception:
        logger.exception("refuel: mod write raised")
        await _refund(ctx, bill.fee, bill.fee)
        await ctx.reply(
            _(
                "<Bold>Refuel</>\n\n<Small>Refuel failed — your fee has been refunded.</>"
            )
        )
        return

    if result is None:
        await _refund(ctx, bill.fee, bill.fee)
        await ctx.reply(
            _(
                "<Bold>Refuel</>\n\n<Small>No vehicle found to refuel — your fee has been refunded.</>"
            )
        )
        return

    after = result.get("after")
    before = result.get("before")

    if after is None:
        await _refund(ctx, bill.fee, bill.fee)
        await ctx.reply(
            _(
                "<Bold>Refuel</>\n\n<Small>Refuel failed — your fee has been refunded.</>"
            )
        )
        return

    delivered = after - before if before is not None else litres_needed
    if delivered <= FUEL_EPSILON:
        await _refund(ctx, bill.fee, bill.fee)
        await ctx.reply(
            _(
                "<Bold>Tank Already Full</>\n\n<Small>Fuel: {fuel:.1f} / {cap:.1f} L. No fee charged.</>"
            ).format(fuel=after, cap=result.get("capacity") or capacity)
        )
        return

    # Charged on the estimate; if the tank took less than that, hand back the
    # difference rather than billing for fuel that was not delivered.
    if delivered < litres_needed - FUEL_EPSILON:
        due = fee_for(delivered, capacity)
        if due.fee < bill.fee:
            await _refund(ctx, bill.fee - due.fee, bill.fee - due.fee)
            bill = due

    await ctx.reply(
        _(
            "<Bold>Refuelled</>\n\n<Small>{litres:.1f} L at {rate}/L ({label})\nFee: {fee:,}</>"
        ).format(litres=delivered, rate=bill.rate, label=bill.label, fee=bill.fee)
    )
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
