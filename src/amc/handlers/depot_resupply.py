"""Depot resupply subsidy.

Pays the flat depot resupply subsidy when a player **hands cargo over at a depot**.

Why the handover and not the Restock button: only the depot's owner can press
Restock, so ``ServerRestockDepot`` stays silent through all normal player
activity even while a depot's fill visibly rises. The flow players actually use
is hauling pallets to a depot, and that is what this pays for.

The mod groups every pallet handed over in one drop into a single
``DepotResupply`` event, so a truckload pays once rather than per pallet.

Attribution comes from the mod: ``PlotGuid`` is the land plot (survives a
building being demolished and rebuilt, unlike ``BuildingGuid``), ``Pallets`` is
the number handed over, and ``CargoKeys`` is what was delivered. ``Payment`` is
0 at arrival, so nothing here may price off the game's own payment.
"""

from __future__ import annotations

import logging

from amc import config
from amc.handlers import register

logger = logging.getLogger("amc.depot_resupply")

ZERO_PAYMENT = (0, 0, 0, 0)


@register("DepotResupply")
async def handle_depot_resupply(event, player, character, ctx):
    """Pay the flat subsidy for one depot resupply drop."""
    if character is None:
        logger.info(
            "DepotResupply without a character (plot=%s) — subsidy skipped",
            event.get("PlotGuid"),
        )
        return ZERO_PAYMENT

    pallets = event.get("Pallets") or 0
    try:
        pallets = int(pallets)
    except (TypeError, ValueError):
        pallets = 0
    if pallets <= 0:
        return ZERO_PAYMENT

    amount = config.DEPOT_RESTOCK_SUBSIDY_AMOUNT
    logger.info(
        "Depot resupply: character=%s plot=%s depot=%s pallets=%d cargos=%s subsidy=%d",
        getattr(character, "pk", None),
        event.get("PlotGuid"),
        event.get("DepotName"),
        pallets,
        ",".join(event.get("CargoKeys") or []),
        amount,
    )
    return (0, amount, 0, 0)
