"""House-rent quoting shared by every rent surface.

Both the Discord ``/house buy`` / ``/house extend`` commands and the automatic
in-game flow (``ServerRentHouse`` / ``ServerRentExtendHouse`` hook → SSE event
→ backend) price a rent through this module, so the two paths can never
diverge on the market multiplier, the housing-license discount or the
delivery-earnings rebate.

The formula (unchanged from the Discord commands):

    base_cost      = House.cost (or rentinfo Cost) × HousingPlotRentalPriceRatio
    full rent      = base_cost × market_multiplier
    per-day rent   = int(base_cost / MaxHousingPlotRentalDays)
    effective_cost = int(rent_cost × license.rebate_pct / 100)   [if licensed]
    rebate         = max(min(delivery earnings, effective_cost),
                         int(rent_cost × license.subsidy_pct / 100))  [subsidy]
    net_cost       = max(0, rent_cost − rebate)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db.models import F, Sum
from django.utils import timezone

from amc.models import Delivery, House, HousingLicense

logger = logging.getLogger("amc.housing_rent")

SECONDS_PER_DAY = 86400
DEFAULT_HOUSING_RATIO = 5.0
DEFAULT_MAX_DAYS = 15


@dataclass(frozen=True)
class RentQuote:
    """Server-side authoritative price for one rent or extension."""

    rent_cost: int  # full price, before rebate
    rebate: int  # delivery-earnings/license rebate
    net_cost: int  # what the player's bank pays
    max_days: int
    extend_days: float  # duration being purchased (fractional days)
    extend_seconds: int  # duration in seconds, as sent to the mod


async def resolve_base_cost(house_key: str, rent_info: dict) -> int | None:
    """Base plot cost: the live server value, else the extracted House row."""
    cost = rent_info.get("Cost")
    if cost is not None:
        return cost
    if not house_key:
        return None
    try:
        return (await House.objects.aget(key=house_key)).cost
    except House.DoesNotExist:
        logger.warning("House model not found for key=%s", house_key)
        return None


def licence_rebate(rent_cost: int, earnings: int, license) -> int:
    """Rebate a licence grants against ``rent_cost`` for ``earnings``.

    ``license.rebate_pct`` caps how much of the rent the earnings may offset;
    ``license.subsidy_pct`` is a guaranteed offset that ignores earnings
    entirely. The larger rebate wins and the result never exceeds the rent.
    """
    if license is None:
        effective_cost = rent_cost
    else:
        effective_cost = int(rent_cost * license.rebate_pct / 100)

    rebate = min(int(earnings), effective_cost)

    if license is not None and license.subsidy_pct:
        rebate = max(rebate, int(rent_cost * license.subsidy_pct / 100))

    return max(0, min(rebate, rent_cost))


async def compute_rebate(character, house_guid: str | None, rent_cost: int) -> int:
    """Delivery-earnings rebate, capped by the best applicable license."""
    cutoff = timezone.now() - timedelta(days=settings.RENT_REBATE_LOOKBACK_DAYS)
    total_earnings = (
        await Delivery.objects.filter(
            character=character, timestamp__gte=cutoff
        ).aaggregate(total=Sum(F("payment") + F("subsidy")))
    )["total"] or 0

    licenses = HousingLicense.objects.filter(character=character)
    license = None
    if house_guid:
        license = (
            await licenses.filter(house_key=house_guid).order_by("-rebate_pct").afirst()
        )
    if license is None:
        license = (
            await licenses.filter(house_key__isnull=True)
            .order_by("-rebate_pct")
            .afirst()
        )

    return licence_rebate(rent_cost, int(total_earnings), license)


def _quote(rent_cost: int, rebate: int, max_days: int, extend_days: float) -> RentQuote:
    rebate = max(0, min(rebate, rent_cost))
    return RentQuote(
        rent_cost=rent_cost,
        rebate=rebate,
        net_cost=max(0, rent_cost - rebate),
        max_days=max_days,
        extend_days=extend_days,
        extend_seconds=int(extend_days * SECONDS_PER_DAY),
    )


async def quote_buy(
    character,
    *,
    house_guid: str,
    house_key: str,
    rent_info: dict,
    multiplier: float,
) -> RentQuote | None:
    """Price a first-time rental: the full ``MaxHousingPlotRentalDays``."""
    base_cost = await resolve_base_cost(house_key, rent_info)
    if base_cost is None:
        return None
    ratio = rent_info.get("HousingPlotRentalPriceRatio", DEFAULT_HOUSING_RATIO)
    max_days = rent_info.get("MaxHousingPlotRentalDays", DEFAULT_MAX_DAYS)

    rent_cost = int(int(base_cost * ratio) * multiplier)
    rebate = await compute_rebate(character, house_guid, rent_cost)
    return _quote(rent_cost, rebate, max_days, max_days)


async def quote_extend(
    character,
    *,
    house_guid: str,
    house_key: str,
    rent_info: dict,
    multiplier: float,
    seconds: float | None = None,
) -> RentQuote | None:
    """Price an extension.

    ``seconds=None`` buys the remaining capacity up to ``MaxHousingPlotRentalDays``
    (the Discord command's behaviour). A concrete ``seconds`` value buys exactly
    that much, clamped to the remaining capacity.
    """
    base_cost = await resolve_base_cost(house_key, rent_info)
    if base_cost is None:
        return None
    ratio = rent_info.get("HousingPlotRentalPriceRatio", DEFAULT_HOUSING_RATIO)
    max_days = rent_info.get("MaxHousingPlotRentalDays", DEFAULT_MAX_DAYS)
    rent_left_seconds = float(rent_info.get("Net_RentLeftTimeSeconds", 0) or 0)

    remaining_days = max(0.0, max_days - rent_left_seconds / SECONDS_PER_DAY)
    if remaining_days <= 0:
        return None

    if seconds is None:
        extend_days = remaining_days
    else:
        extend_days = min(max(0.0, seconds / SECONDS_PER_DAY), remaining_days)

    extend_days = int(extend_days * SECONDS_PER_DAY) / SECONDS_PER_DAY
    if extend_days <= 0:
        return None

    cost_per_day = int(base_cost * ratio / max_days)
    rent_cost = int(cost_per_day * extend_days * multiplier)
    if rent_cost <= 0:
        return None

    rebate = await compute_rebate(character, house_guid, rent_cost)
    return _quote(rent_cost, rebate, max_days, extend_days)
