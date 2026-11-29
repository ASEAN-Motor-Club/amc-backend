"""Activity-side of payout homeostasis.

Treasury health is handled by jobs.calculate_treasury_multiplier; this module
only computes the counter-cyclical ACTIVITY multiplier. Payout sites multiply
both. The 24h fulfilled-job count is cached for 5 minutes so logins and the
UBI tick share one query instead of one per event.
"""

from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone

from amc.models import DeliveryJob, JobPostingConfig

CACHE_KEY = "economy:activity_multiplier:v1"
CACHE_TTL_SECONDS = 300
WINDOW_HOURS = 24


def calculate_activity_multiplier(
    jobs_completed: int,
    target_jobs_per_day: float,
    sensitivity: float = 0.5,
    min_multiplier: float = 0.6,
    max_multiplier: float = 1.4,
) -> float:
    """Inverse power curve: busy server pays less, quiet server pays more."""
    if target_jobs_per_day <= 0:
        return 1.0
    if jobs_completed <= 0:
        return max_multiplier
    ratio = jobs_completed / target_jobs_per_day
    value = ratio ** (-max(sensitivity, 0.0))
    return min(max(value, min_multiplier), max_multiplier)


async def get_activity_multiplier() -> float:
    cached = await cache.aget(CACHE_KEY)
    if cached is not None:
        return float(cached)

    config = await JobPostingConfig.aget_config()
    since = timezone.now() - timedelta(hours=WINDOW_HOURS)
    completed = await DeliveryJob.objects.filter(fulfilled_at__gte=since).acount()
    multiplier = calculate_activity_multiplier(
        completed,
        target_jobs_per_day=float(config.activity_target_jobs_per_day),
        sensitivity=float(config.activity_sensitivity),
        min_multiplier=float(config.activity_min_multiplier),
        max_multiplier=float(config.activity_max_multiplier),
    )
    await cache.aset(CACHE_KEY, multiplier, timeout=CACHE_TTL_SECONDS)
    return multiplier
