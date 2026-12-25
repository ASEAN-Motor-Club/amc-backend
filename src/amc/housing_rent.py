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
    rebate         = min(delivery earnings in the lookback window, effective_cost)
    net_cost       = max(0, rent_cost − rebate)

That is the *bank* leg. Executing the rent through the mod also makes the game
deduct its own price from the player's wallet — ``game_rent_price()`` — which no
licence, rebate or multiplier reaches. Every surface must float that amount into
the wallet first so the game charge is neutral; otherwise the player pays twice.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_CEILING, Decimal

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

    if license:
        effective_cost = int(rent_cost * license.rebate_pct / 100)
    else:
        effective_cost = rent_cost

    return min(int(total_earnings), effective_cost)


def days_to_top_up(rent_left_seconds: float | None, max_days: int) -> float:
    """Days a rent/extension will actually add.

    The native rent call ignores the duration we pass: it tops the rental up to
    ``MaxHousingPlotRentalDays``. Price and float must use this, not the
    ``Seconds`` we asked for.
    """
    remaining = float(max_days) - float(rent_left_seconds or 0) / SECONDS_PER_DAY
    return max(0.0, min(float(max_days), remaining))


def game_rent_price(base_cost: int, ratio, max_days: int, days_added: float) -> int:
    """Exact amount the game deducts from the player's in-game wallet.

    The native call computes its own price and ignores the ``Money`` argument we
    pass — measured on staging: base 200,000, ratio 0.01, 15 max days, 10 days
    added charged 1,334, i.e. ``ceil(base × ratio ÷ max_days × days_added)``.
    No licence, rebate or market multiplier reaches it.

    The wallet is charged in full for whatever the game grants, so every rent
    surface must credit this amount to the wallet before executing, or the
    player pays the bank *and* their own cash for the same renewal.
    """
    if base_cost <= 0 or max_days <= 0 or days_added <= 0:
        return 0
    try:
        ratio_dec = Decimal(str(ratio))
    except Exception:
        return 0
    if ratio_dec <= 0:
        return 0
    amount = (
        Decimal(int(base_cost)) * ratio_dec * Decimal(str(days_added))
    ) / Decimal(int(max_days))
    return int(amount.to_integral_value(rounding=ROUND_CEILING))


async def compute_game_charge(
    house_key: str, rent_info: dict, days_added: float
) -> int | None:
    """``game_rent_price`` with the base cost and ratio resolved from live data.

    Returns ``None`` when the plot cannot be priced — the caller must then
    refuse to execute rather than float 0, which would leave the game's charge
    landing on the player a second time.
    """
    base_cost = await resolve_base_cost(house_key, rent_info)
    if base_cost is None:
        logger.error(
            "Cannot price the game-side rent charge: house_key=%r missing from "
            "amc_house and rentinfo carries no Cost",
            house_key,
        )
        return None
    ratio = rent_info.get("HousingPlotRentalPriceRatio", DEFAULT_HOUSING_RATIO)
    max_days = rent_info.get("MaxHousingPlotRentalDays", DEFAULT_MAX_DAYS)
    return game_rent_price(base_cost, ratio, max_days, days_added)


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
