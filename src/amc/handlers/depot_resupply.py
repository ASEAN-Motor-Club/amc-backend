"""Depot resupply subsidy.

Pays a subsidy when a player **hands cargo over at a depot**, scaled by how empty
the depot was at that moment.

Why the handover and not the Restock button: only the depot's owner can press
Restock, so ``ServerRestockDepot`` stays silent through all normal player
activity even while a depot's fill visibly rises. The flow players actually use
is hauling pallets to a depot, and that is what this pays for.

Why scale on the storage level: cargo handed to a depot that is already full does
not add supply, so it should not earn the same as cargo that rescues an empty one.
The ramp is linear — full subsidy at an empty depot, nothing at a full one — which
also makes the subsidy self-limiting: every pallet handed over raises the depot's
fill and shrinks the next payout by the same proportion, so micro-drop farming
cannot outrun a single full drop.

The mod filters the event stream to vanilla ``Depot_01``/``Depot_02`` buildings and
groups every pallet handed over in one drop into a single event, so a truckload
pays once rather than per pallet. Attribution is by land plot (``PlotGuid``), which
survives a building being demolished and rebuilt. ``Payment`` is 0 at arrival, so
nothing here prices off the game's own payment. ``StorageLevel`` is the depot's fill
as the player arrived, before the handover is applied.
"""

from __future__ import annotations

import logging
import math

from amc import config
from amc.handlers import register

logger = logging.getLogger("amc.depot_resupply")

ZERO_PAYMENT = (0, 0, 0, 0)


def event_payload(event):
    """The event's ``data`` frame.

    Handlers are called with the whole SSE envelope
    (``{"hook": ..., "timestamp": ..., "data": {...}}``), so fields live one
    level down. A bare payload is accepted too so a direct call cannot silently
    read every field as missing — that failure mode is invisible: the subsidy
    just pays nothing.
    """
    data = event.get("data")
    return data if isinstance(data, dict) else event


def subsidy_for_storage(storage_level):
    """Subsidy for a handover into a depot sitting at ``storage_level`` (0.0–1.0).

    Linear: 0.0 -> full ``DEPOT_RESTOCK_SUBSIDY_AMOUNT``, 0.5 -> half, falling to
    ``DEPOT_RESTOCK_SUBSIDY_MINIMUM`` at a full depot so a top-up still pays for
    the trip. An unknown level falls back to the flat standard subsidy rather
    than paying nothing — a missing field must not silently stop the subsidy.
    """
    full = config.DEPOT_RESTOCK_SUBSIDY_AMOUNT
    if storage_level is None:
        return full
    try:
        level = float(storage_level)
    except (TypeError, ValueError):
        return full
    if math.isnan(level):
        return full
    level = min(1.0, max(0.0, level))
    return max(config.DEPOT_RESTOCK_SUBSIDY_MINIMUM, int(round(full * (1.0 - level))))


@register("DepotResupply")
async def handle_depot_resupply(event, player, character, ctx):
    """Pay the storage-scaled subsidy for one depot resupply drop."""
    data = event_payload(event)

    if character is None:
        logger.info(
            "DepotResupply without a character (plot=%s) — subsidy skipped",
            data.get("PlotGuid"),
        )
        return ZERO_PAYMENT

    pallets = data.get("Pallets") or 0
    try:
        pallets = int(pallets)
    except (TypeError, ValueError):
        pallets = 0
    if pallets <= 0:
        return ZERO_PAYMENT

    storage = data.get("StorageLevel")
    amount = subsidy_for_storage(storage)
    if logger.isEnabledFor(logging.INFO):
        logger.info(
            "Depot resupply: character=%s plot=%s depot=%s key=%s pallets=%d cargos=%s "
            "storage=%s subsidy=%d",
            getattr(character, "pk", None),
            data.get("PlotGuid"),
            data.get("DepotName"),
            data.get("BuildingKey"),
            pallets,
            ",".join(data.get("CargoKeys") or []),
            storage,
            amount,
        )
    if amount <= 0:
        return ZERO_PAYMENT
    return (0, amount, 0, 0)
