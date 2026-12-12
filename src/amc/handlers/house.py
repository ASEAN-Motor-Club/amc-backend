"""House event handlers.

Handles: ServerRentHouse, ServerRentExtendHouse

Both hooks fire from the game when a player rents or extends rent *in game*.
The mod cancels the transaction (zeroed ``Money``/``Seconds``, ownership
terminated for a new rent) and emits the event with ``Blocked = true``. The
backend then pays for it automatically:

  1. the owning character's player must be Discord-verified,
  2. the bank balance must cover the net cost (rent minus rebate),
  3. the net cost is withdrawn from the bank,
  4. the wallet is floated the FULL rent so the game-side charge always
     succeeds regardless of the wallet balance,
  5. the rent/extension is re-executed through the mod webserver with the
     float in place.

A backend-initiated execution comes back through the same hook with
``AutoManaged = true``; that echo is ignored because this handler already did
the accounting.
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.db.models import F, Sum
from django.utils import timezone

from amc.handlers import register
from amc.housing_rent import (
    compute_game_charge,
    days_to_top_up,
    quote_buy,
    quote_extend,
)
from amc.mod_server import (
    extend_house_rent,
    get_houses,
    get_rent_info,
    rent_house,
    show_popup,
    transfer_money,
)
from amc.models import Delivery, HousingLicense
from amc_cogs.housing_market import get_market_multiplier
from amc_finance.loans import get_player_bank_balance
from amc_finance.services import (
    record_treasury_rent_income,
    register_player_deposit,
    register_player_withdrawal,
    send_fund_to_player_wallet,
)

logger = logging.getLogger("amc.webhook.handlers.house")

DEFAULT_HOUSING_RATIO = 5.0

RENT_FAILED_POPUP = (
    "<Title>Rent Payment Failed</>\n"
    "\n"
    "Plot: <Highlight>{plot}</>\n"
    "\n"
    "{reason}"
)

RENT_UNVERIFIED_POPUP = (
    "<Title>Rent Needs a Linked Account</>\n"
    "\n"
    "Plot: <Highlight>{plot}</>\n"
    "\n"
    "House rent is paid from your bank automatically, which needs your\n"
    "Discord account linked. Run <Highlight>/verify</> in the AMC Discord,\n"
    "then try again."
)

RENT_INSUFFICIENT_POPUP = (
    "<Title>Not Enough in the Bank</>\n"
    "\n"
    "Plot: <Highlight>{plot}</>\n"
    "\n"
    "Rent: <Highlight>₱{net:,}</>\n"
    "Bank balance: ₱{balance:,}\n"
    "\n"
    "Top up your bank, then try again."
)

RENT_SUCCESS_POPUP = (
    "<Title>{title}</>\n"
    "\n"
    "Plot: <Highlight>{plot}</>\n"
    "{duration}"
    "Paid from bank: <Highlight>₱{net:,}</>\n"
    "{rebate}"
)


async def _fetch_rent_info(http_client_mod, house_guid):
    """Fetch the mod's rent config for a plot; empty dict when unavailable."""
    if not house_guid:
        return {}
    try:
        return await get_rent_info(http_client_mod, house_guid)
    except Exception:
        logger.warning("Failed to get rent info for house %s", house_guid, exc_info=True)
        return {}


def _plot_label(rent_info, house_guid):
    """The identifier the player pastes into /house buy or /house extend."""
    return rent_info.get("HousegKey") or house_guid or "unknown"


async def _game_charge_for_new_rent(http_client_mod, house_guid, rent_info=None):
    """What the game itself charges the wallet for a fresh rental.

    Not the backend's quote: the native call prices the plot off its own config
    (``Cost × ratio ÷ max_days × days``), ignoring licences, rebates and the
    market multiplier. This is the amount to refund a blocked in-game rent and
    the amount to float before executing one.
    """
    if not house_guid:
        return 0

    if rent_info is None:
        rent_info = await _fetch_rent_info(http_client_mod, house_guid)

    house_key = rent_info.get("HousegKey", "")
    if not house_key:
        return 0

    max_days = rent_info.get("MaxHousingPlotRentalDays", 15)
    return await compute_game_charge(house_key, rent_info, float(max_days))


async def _popup(ctx, character, message):
    try:
        await show_popup(
            ctx.http_client_mod, message, character_guid=str(character.guid)
        )
    except Exception:
        logger.warning(
            "Failed to send rent popup to %s", character.guid, exc_info=True
        )


async def _market_multiplier(http_client_mod, rent_info):
    max_days = rent_info.get("MaxHousingPlotRentalDays", 15)
    try:
        houses = await get_houses(http_client_mod)
        multiplier, _ = await get_market_multiplier(houses, max_days)
        return multiplier
    except Exception:
        logger.warning("Failed to compute market multiplier, using 1.0", exc_info=True)
        return 1.0


async def _reverse_wallet_float(ctx, player, character, amount, reason):
    """Best-effort reversal of the wallet float when execution fails."""
    if amount <= 0:
        return
    try:
        await transfer_money(
            ctx.http_client_mod,
            -amount,
            "House Rent Reversal",
            str(player.unique_id),
        )
    except Exception:
        logger.exception(
            "Could not claw back wallet float of %d for %s (%s) — reconcile manually",
            amount,
            character.guid,
            reason,
        )


async def _refund_bank(character, player, quote, reason):
    if quote.net_cost <= 0:
        return
    try:
        await register_player_deposit(
            quote.net_cost, character, player, description="House Rent Reversal"
        )
    except Exception:
        logger.exception(
            "Could not refund bank withdrawal of %d for %s (%s) — reconcile manually",
            quote.net_cost,
            character.guid,
            reason,
        )


async def _auto_pay_rent(*, mode, data, player, character, ctx, rent_info=None):
    """Pay for and execute a cancelled in-game rent/extend.

    ``mode`` is ``"buy"`` or ``"extend"``. The caller has already refunded the
    wallet charge the game made for a blocked *buy*; a blocked *extend* charged
    nothing, so there is nothing to refund there.
    """
    house_guid = data.get("HouseGuid")
    if not house_guid:
        return

    if rent_info is None:
        rent_info = await _fetch_rent_info(ctx.http_client_mod, house_guid)
    plot = _plot_label(rent_info, house_guid)

    if player.discord_user_id is None:
        logger.info(
            "Auto-rent skipped: character=%s player=%s is not Discord-verified",
            character.guid,
            player.unique_id,
        )
        await _popup(ctx, character, RENT_UNVERIFIED_POPUP.format(plot=plot))
        return

    multiplier = await _market_multiplier(ctx.http_client_mod, rent_info)

    # The native call tops the plot up to max_days and charges the wallet while
    # the RPC is being handled — the mod's blocked branch only zeroes the
    # parameters, which the game ignores. So by the time this event reaches us
    # rent_info already shows the topped-up plot, and days_to_top_up() would
    # read zero. The hook reports the pre-grant figure for exactly this reason.
    max_days = int(rent_info.get("MaxHousingPlotRentalDays", 15) or 15)
    if mode == "buy":
        days_added = float(max_days)
    else:
        pre_grant = data.get("RentLeftSeconds")
        if pre_grant is not None and pre_grant >= 0:
            rent_info["Net_RentLeftTimeSeconds"] = pre_grant
            days_added = days_to_top_up(pre_grant, max_days)
        else:
            # Mod build without the pre-grant field. The client computed
            # Seconds before the RPC, so it is pre-grant by construction and
            # beats live rent_info, which the game has already topped up.
            requested = float(data.get("Seconds", 0) or 0)
            if requested > 0:
                days_added = min(requested / 86400.0, float(max_days))
                rent_info["Net_RentLeftTimeSeconds"] = (
                    max_days - days_added
                ) * 86400.0
                logger.info(
                    "ServerRentExtendHouse for character=%s carried no "
                    "RentLeftSeconds (mod predates it); pricing %.2f days from "
                    "the client's Seconds",
                    character.guid,
                    days_added,
                )
            else:
                rent_info["Net_RentLeftTimeSeconds"] = rent_info.get(
                    "Net_RentLeftTimeSeconds", 0
                )
                days_added = days_to_top_up(
                    rent_info.get("Net_RentLeftTimeSeconds", 0), max_days
                )
                logger.warning(
                    "ServerRentExtendHouse for character=%s carried neither "
                    "RentLeftSeconds nor Seconds; falling back to live "
                    "rent_info, which may already be topped up",
                    character.guid,
                )

    if mode == "buy":
        quote = await quote_buy(
            character,
            house_guid=house_guid,
            house_key=rent_info.get("HousegKey", ""),
            rent_info=rent_info,
            multiplier=multiplier,
        )
    else:
        quote = await quote_extend(
            character,
            house_guid=house_guid,
            house_key=rent_info.get("HousegKey", ""),
            rent_info=rent_info,
            multiplier=multiplier,
            # Charge the bank for what the game actually grants, not for what
            # the client asked for: the game always tops up to max, so a
            # partial request would otherwise be a free ride on the bank leg.
            seconds=days_added * 86400.0,
        )

    if quote is None:
        logger.info(
            "Auto-rent skipped: no priceable rent for character=%s house=%s (%s)",
            character.guid,
            house_guid,
            mode,
        )
        await _popup(
            ctx,
            character,
            RENT_FAILED_POPUP.format(
                plot=plot,
                reason="This plot has no rent left to buy.",
            ),
        )
        return

    balance = await get_player_bank_balance(character)
    if balance < quote.net_cost:
        logger.info(
            "Auto-rent skipped: character=%s bank=%s < net=%d",
            character.guid,
            balance,
            quote.net_cost,
        )
        await _popup(
            ctx,
            character,
            RENT_INSUFFICIENT_POPUP.format(
                plot=plot, net=quote.net_cost, balance=int(balance)
            ),
        )
        return

    if quote.net_cost > 0:
        try:
            await register_player_withdrawal(
                quote.net_cost, character, player, description="House Rent"
            )
        except ValueError as exc:
            logger.warning(
                "Auto-rent bank withdrawal failed for %s: %s", character.guid, exc
            )
            await _popup(
                ctx,
                character,
                RENT_FAILED_POPUP.format(plot=plot, reason=f"Bank error: {exc}"),
            )
            return

    # Float the wallet the amount the GAME will charge — not the quote. The
    # native call prices the plot itself (base × ratio ÷ max_days × days added)
    # and ignores licences, rebate and market multiplier, so floating
    # quote.rent_cost leaves the player short whenever the multiplier is < 1.
    wallet_charge = await compute_game_charge(
        rent_info.get("HousegKey", ""), rent_info, days_added
    )
    if wallet_charge is None:
        # Executing without the float would charge the player twice. Refuse.
        await _refund_bank(character, player, quote, "plot cannot be priced")
        await _popup(
            ctx,
            character,
            RENT_FAILED_POPUP.format(
                plot=plot, reason="The plot could not be priced. Nothing was charged."
            ),
        )
        return

    floated = False
    try:
        if wallet_charge > 0:
            await transfer_money(
                ctx.http_client_mod,
                wallet_charge,
                "House Rent",
                str(player.unique_id),
            )
        floated = True
    except Exception:
        logger.warning(
            "Failed to float wallet rent of %d for %s",
            wallet_charge,
            character.guid,
            exc_info=True,
        )

    if not floated:
        # Without the float the game-side charge cannot succeed; don't execute.
        await _refund_bank(character, player, quote, "wallet float failed")
        await _popup(
            ctx,
            character,
            RENT_FAILED_POPUP.format(
                plot=plot, reason="Could not credit the wallet for the rent."
            ),
        )
        return

    try:
        if mode == "buy":
            await rent_house(ctx.http_client_mod, house_guid, character.guid)
        else:
            await extend_house_rent(
                ctx.http_client_mod,
                house_guid,
                character.guid,
                quote.extend_seconds,
                money=quote.rent_cost,
            )
    except Exception as exc:
        logger.warning(
            "Auto-rent execution failed for character=%s house=%s (%s): %s",
            character.guid,
            house_guid,
            mode,
            exc,
            exc_info=True,
        )
        if floated:
            await _reverse_wallet_float(
                ctx, player, character, wallet_charge, str(exc)
            )
        await _refund_bank(character, player, quote, str(exc))
        await _popup(
            ctx,
            character,
            RENT_FAILED_POPUP.format(plot=plot, reason=f"Server error: {exc}"),
        )
        return

    if quote.net_cost > 0:
        await record_treasury_rent_income(
            quote.net_cost, f"House Rent — {character.guid}"
        )

    logger.info(
        "Auto-rent executed: character=%s house=%s mode=%s rent=%d rebate=%d net=%d",
        character.guid,
        house_guid,
        mode,
        quote.rent_cost,
        quote.rebate,
        quote.net_cost,
    )

    if mode == "buy":
        title = "House Rented"
        duration = f"Duration: {int(quote.extend_days)} days\n"
    else:
        title = "House Rent Extended"
        duration = f"Extended: {int(quote.extend_days)} days\n"
    await _popup(
        ctx,
        character,
        RENT_SUCCESS_POPUP.format(
            title=title,
            plot=plot,
            duration=duration,
            net=quote.net_cost,
            rebate=(
                f"Rebate: ₱{quote.rebate:,}\n" if quote.rebate > 0 else ""
            ),
        ),
    )


@register("ServerRentHouse")
async def handle_rent(event, player, character, ctx):
    logger.info(
        "ServerRentHouse: player=%s character=%s house=%s blocked=%s",
        player.unique_id,
        character.guid,
        event["data"].get("HouseGuid"),
        event["data"].get("Blocked"),
    )
    if not event["data"].get("Blocked") or not ctx.http_client_mod:
        return 0, 0, 0, 0

    house_guid = event["data"].get("HouseGuid")
    rent_info = await _fetch_rent_info(ctx.http_client_mod, house_guid)

    # The blocked in-game rent already charged the wallet; refund it before the
    # automatic path re-executes the rental with a controlled float.
    rent_cost = await _game_charge_for_new_rent(
        ctx.http_client_mod, house_guid, rent_info=rent_info
    )
    if rent_cost is None:
        # We cannot know what the game took, so refunding a guess would be
        # wrong in either direction. Log loudly for manual reconciliation.
        logger.error(
            "Blocked in-game rent on an unpriced plot: player=%s character=%s "
            "house=%s — wallet was charged by the game, refund not issued",
            player.unique_id,
            character.guid,
            house_guid,
        )
    elif rent_cost > 0:
        try:
            await transfer_money(
                ctx.http_client_mod,
                rent_cost,
                "House Rent Refund",
                str(player.unique_id),
            )
            logger.info(
                "Refunded rent of %d to player=%s character=%s house=%s",
                rent_cost, player.unique_id, character.guid, house_guid,
            )
        except Exception:
            logger.warning(
                "Failed to refund rent of %d to %s", rent_cost, character.guid,
                exc_info=True,
            )

    await _auto_pay_rent(
        mode="buy",
        data=event["data"],
        player=player,
        character=character,
        ctx=ctx,
        rent_info=rent_info,
    )
    return 0, 0, 0, 0


@register("ServerRentExtendHouse")
async def handle_rent_extend(event, player, character, ctx):
    data = event["data"]

    # Echo of a backend-initiated execution: the blocked branch already did the
    # payment and the treasury posting, so don't account for it twice.
    if data.get("AutoManaged"):
        return 0, 0, 0, 0

    if data.get("Blocked") and ctx.http_client_mod:
        await _auto_pay_rent(
            mode="extend",
            data=data,
            player=player,
            character=character,
            ctx=ctx,
        )
        return 0, 0, 0, 0

    rent_cost = int(data.get("Money", 0))
    if rent_cost <= 0:
        return 0, 0, 0, 0

    await record_treasury_rent_income(rent_cost, f"House Rent — {character.guid}")

    seconds = float(data.get("Seconds", 0))
    if seconds > 0:
        lookback_days = (seconds / 86400) * 2
    else:
        lookback_days = settings.RENT_REBATE_LOOKBACK_DAYS * 2
    cutoff = timezone.now() - timezone.timedelta(days=lookback_days)

    total_earnings = (
        await Delivery.objects.filter(
            character=character, timestamp__gte=cutoff
        ).aaggregate(total=Sum(F("payment") + F("subsidy")))
    )["total"] or 0

    house_guid = data.get("HouseGuid")
    licenses = HousingLicense.objects.filter(character=character)
    exact = (
        licenses.filter(house_key=house_guid)
        if house_guid
        else HousingLicense.objects.none()
    )
    general = licenses.filter(house_key__isnull=True)
    license = await exact.order_by("-rebate_pct").afirst()
    if license is None:
        license = await general.order_by("-rebate_pct").afirst()

    if license:
        effective_cost = int(rent_cost * license.rebate_pct / 100)
    else:
        effective_cost = rent_cost

    rebate = min(total_earnings, effective_cost)
    if rebate > 0 and ctx.http_client_mod:
        try:
            await transfer_money(
                ctx.http_client_mod,
                rebate,
                "House Rent Rebate",
                str(character.player.unique_id),
            )
            await send_fund_to_player_wallet(rebate, character, "House Rent Rebate")
        except Exception:
            logger.warning(
                "Failed to send rent rebate of %d to %s",
                rebate,
                character.guid,
                exc_info=True,
            )

    return 0, 0, 0, 0
