"""Derived treasury target — no hardcoded equilibrium amount.

target = reserve_days × median(daily treasury expenses, trailing 30 days).
The median is deliberately slow; the activity multiplier is the fast term.
"""

import statistics
from datetime import timedelta

from django.utils import timezone

from amc.models import JobPostingConfig
from amc_finance.models import DailyTreasurySnapshot

LOOKBACK_DAYS = 30
MIN_SNAPSHOTS = 7


def calculate_treasury_target(daily_expenses: list[float], reserve_days: int) -> float:
    """Return 0 when there is not enough data; callers treat 0 as neutral."""
    if not daily_expenses or reserve_days <= 0:
        return 0.0
    return statistics.median(daily_expenses) * reserve_days


async def recalibrate_treasury_target(ctx=None) -> float:
    """Recompute the target from snapshots and persist it to the singleton.

    `ctx` is unused but present because arq calls crons as fn(ctx).
    """
    config = await JobPostingConfig.aget_config()
    if not config.auto_treasury_equilibrium:
        return float(config.treasury_equilibrium)

    since = timezone.now().date() - timedelta(days=LOOKBACK_DAYS)
    expenses = [
        float(s.total_expenses)
        async for s in DailyTreasurySnapshot.objects.filter(
            date__gte=since
        ).order_by("date")
    ]
    if len(expenses) < MIN_SNAPSHOTS:
        return float(config.treasury_equilibrium)  # stays 0 until calibrated

    target = int(
        calculate_treasury_target(expenses, config.treasury_reserve_days)
    )
    await JobPostingConfig.objects.filter(pk=1).aupdate(
        treasury_equilibrium=target
    )
    return float(target)
