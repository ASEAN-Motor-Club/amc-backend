from decimal import Decimal
from datetime import timedelta
from asgiref.sync import sync_to_async
from django.utils import timezone
from amc.models import (
    Character,
    CharacterLocation,
    JobPostingConfig,
)
from amc.economy_homeostasis import get_activity_multiplier
from amc.fire_department import FIRE_DUTY_LABEL, get_active_fire_duty_character_ids
from amc.game_server import get_players
from amc.jobs import calculate_treasury_multiplier
from amc.mod_server import transfer_money
from amc.pipeline.profit import on_player_profit
from amc.police import is_police
from amc_finance.models import BankPolicy
from amc_finance.services import (
    send_fund_to_player_wallet,
    get_treasury_fund_balance,
)

TASK_FREQUENCY = 20  # minutes
ACTIVE_GRANT_AMOUNT = 18_000 / (60 / TASK_FREQUENCY)
AFK_GRANT_AMOUNT = 6_000 / (60 / TASK_FREQUENCY)
MAX_LEVEL = 400
TREASURY_UBI_FLOOR = 5_000_000


async def handout_ubi(ctx):
    http_client = ctx.get("http_client")
    http_client_mod = ctx.get("http_client_mod")
    now = timezone.now()
    start_time = now - timedelta(minutes=TASK_FREQUENCY)

    treasury_balance = await get_treasury_fund_balance()
    if treasury_balance <= TREASURY_UBI_FLOOR:
        return

    gov_salary_multiplier = await sync_to_async(
        BankPolicy.get_gov_salary_multiplier
    )()
    fire_salary_multiplier = await sync_to_async(
        BankPolicy.get_fire_salary_multiplier
    )()
    # One query instead of an is_fire_duty() round-trip per online player.
    fire_duty_ids = await get_active_fire_duty_character_ids()

    config = await JobPostingConfig.aget_config()
    ubi_scale = calculate_treasury_multiplier(
        float(treasury_balance),
        equilibrium=float(config.treasury_equilibrium),
        sensitivity=float(config.treasury_sensitivity),
        cap_ratio=float(config.treasury_cap_ratio),
    )
    activity_scale = await get_activity_multiplier()

    players = await get_players(http_client)
    if not players:
        return

    # Batch fetch all characters in one query
    guids = [p["character_guid"] for _, p in players]
    characters = {
        c.guid: c
        async for c in Character.objects.select_related("player").filter(
            guid__in=guids,
            driver_level__isnull=False,
            reject_ubi=False,
        )
    }

    # Filter out characters with no driver_level (driver_level=0 is falsy)
    eligible = {guid: c for guid, c in characters.items() if c.driver_level}

    if not eligible:
        return

    # Batch activity check: single query for all characters
    activity = await CharacterLocation.batch_get_character_activity(
        list(eligible.values()),
        start_time,
        now,
    )

    # Process payouts sequentially (transactional money operations)
    for player_id, player in players:
        guid = player["character_guid"]
        character = eligible.get(guid)
        if not character:
            continue

        try:
            is_online, is_active = activity.get(character.id, (False, False))

            if is_active:
                grant_amount = ACTIVE_GRANT_AMOUNT
            else:
                grant_amount = AFK_GRANT_AMOUNT
            amount = min(
                Decimal(str(grant_amount)),
                character.driver_level
                * Decimal(str(grant_amount))
                * Decimal(str(character.ubi_multiplier))
                / MAX_LEVEL,
            )
            amount = amount * Decimal(str(ubi_scale)) * Decimal(str(activity_scale))

            on_duty = await is_police(character)
            if on_duty:
                amount *= gov_salary_multiplier
                label = "Police Salary"
            elif character.is_gov_employee:
                amount *= gov_salary_multiplier
                label = "Government Salary"
            elif character.id in fire_duty_ids:
                amount *= fire_salary_multiplier
                label = FIRE_DUTY_LABEL
            else:
                label = "Universal Basic Income"

            await send_fund_to_player_wallet(amount, character, label)
            await transfer_money(http_client_mod, int(amount), label, player_id)

            await on_player_profit(
                character,
                subsidy=0,
                base_payment=int(amount),
                session=http_client_mod,
                http_client=http_client,
                skip_gov_redirect=True,
            )
        except Exception as e:
            print(f"Error handing out UBI to player {player_id}: {e}")
            continue
