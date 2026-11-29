"""Tests for the activity side of payout homeostasis (PR A, Task A4)."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.utils import timezone

from amc.economy_homeostasis import (
    CACHE_KEY,
    calculate_activity_multiplier,
    get_activity_multiplier,
)
from amc.models import DeliveryJob, JobPostingConfig


def test_zero_jobs_pays_maximum():
    assert calculate_activity_multiplier(0, 20) == 1.4


def test_half_target_clamps_to_maximum():
    assert calculate_activity_multiplier(10, 20) == 1.4


def test_at_target_is_neutral():
    assert calculate_activity_multiplier(20, 20) == pytest.approx(1.0)


def test_double_target_pays_less():
    assert calculate_activity_multiplier(40, 20) == pytest.approx(0.70710678)


def test_very_busy_server_clamps_to_minimum():
    assert calculate_activity_multiplier(200, 20) == 0.6


def test_zero_target_is_neutral():
    assert calculate_activity_multiplier(30, 0) == 1.0


def test_zero_sensitivity_is_neutral():
    assert calculate_activity_multiplier(30, 20, sensitivity=0) == pytest.approx(1.0)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_accessor_uses_24h_window_and_caches_result():
    cache.clear()
    job_pks = []
    config_existed = await JobPostingConfig.objects.filter(pk=1).aexists()
    try:
        await JobPostingConfig.aget_config()
        await JobPostingConfig.objects.filter(pk=1).aupdate(
            activity_target_jobs_per_day=20,
            activity_sensitivity=0.5,
            activity_min_multiplier=0.6,
            activity_max_multiplier=1.4,
        )
        now = timezone.now()
        for index in range(30):
            job = await DeliveryJob.objects.acreate(
                name=f"homeostasis-recent-{index}",
                quantity_requested=1,
                fulfilled_at=now,
            )
            job_pks.append(job.pk)
        for index in range(3):
            job = await DeliveryJob.objects.acreate(
                name=f"homeostasis-old-{index}",
                quantity_requested=1,
                fulfilled_at=now - timedelta(hours=48),
            )
            job_pks.append(job.pk)

        recent = await DeliveryJob.objects.filter(
            fulfilled_at__gte=now - timedelta(hours=24)
        ).acount()
        expected = calculate_activity_multiplier(recent, 20)
        assert recent >= 30  # includes only this test's fresh rows on a clean DB

        assert await get_activity_multiplier() == pytest.approx(expected)
        assert await cache.aget(CACHE_KEY) == pytest.approx(expected)

        with patch(
            "amc.economy_homeostasis.calculate_activity_multiplier",
            side_effect=AssertionError("recomputed on cache hit"),
        ):
            assert await get_activity_multiplier() == pytest.approx(expected)
    finally:
        if job_pks:
            await DeliveryJob.objects.filter(pk__in=job_pks).adelete()
        if not config_existed:
            await JobPostingConfig.objects.filter(pk=1).adelete()
        cache.clear()
