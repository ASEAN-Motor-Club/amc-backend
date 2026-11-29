"""Tests for the derived treasury target (PR A, Task A2)."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from amc.jobs import calculate_treasury_multiplier
from amc.models import JobPostingConfig
from amc.treasury_target import calculate_treasury_target, recalibrate_treasury_target
from amc_finance.models import DailyTreasurySnapshot


async def _cleanup(snapshot_pks):
    if snapshot_pks:
        await DailyTreasurySnapshot.objects.filter(pk__in=snapshot_pks).adelete()
    await JobPostingConfig.objects.filter(pk=1).adelete()


def test_target_median_odd_number_of_samples():
    assert calculate_treasury_target([10.0, 20.0, 30.0], 7) == 140.0


def test_target_median_even_number_of_samples():
    assert calculate_treasury_target([10.0, 20.0, 30.0, 40.0], 7) == 175.0


def test_target_zero_reserve_days_is_zero():
    assert calculate_treasury_target([10.0, 20.0, 30.0], 0) == 0.0


def test_target_no_expenses_is_zero():
    assert calculate_treasury_target([], 7) == 0.0


def test_uncalibrated_treasury_multiplier_is_neutral():
    assert calculate_treasury_multiplier(100_000_000, equilibrium=0) == 1.0
    assert calculate_treasury_multiplier(0, equilibrium=0) == 1.0


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_recalibrate_writes_derived_target_from_snapshots():
    snapshot_pks = []
    try:
        config = await JobPostingConfig.aget_config()
        await JobPostingConfig.objects.filter(pk=1).aupdate(
            treasury_equilibrium=0,
            treasury_reserve_days=7,
            auto_treasury_equilibrium=True,
        )
        today = timezone.now().date()
        for offset in range(1, 8):
            row = await DailyTreasurySnapshot.objects.acreate(
                date=today - timedelta(days=offset),
                treasury_balance=Decimal("100000000"),
                reserves_balance=Decimal("0"),
                total_income=Decimal("0"),
                total_expenses=Decimal(str(1_000_000 + offset * 100_000)),
                surplus=Decimal("0"),
                data={},
            )
            snapshot_pks.append(row.pk)

        target = await recalibrate_treasury_target()
        expected = int(
            calculate_treasury_target(
                [float(1_000_000 + offset * 100_000) for offset in range(1, 8)], 7
            )
        )
        assert target == float(expected)
        updated = await JobPostingConfig.objects.aget(pk=1)
        assert updated.treasury_equilibrium == expected
    finally:
        await _cleanup(snapshot_pks)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_recalibrate_below_minimum_snapshots_keeps_field():
    snapshot_pks = []
    try:
        await JobPostingConfig.aget_config()
        await JobPostingConfig.objects.filter(pk=1).aupdate(
            treasury_equilibrium=12_345,
            treasury_reserve_days=7,
            auto_treasury_equilibrium=True,
        )
        today = timezone.now().date()
        for offset in range(1, 5):
            row = await DailyTreasurySnapshot.objects.acreate(
                date=today - timedelta(days=offset),
                treasury_balance=Decimal("100000000"),
                reserves_balance=Decimal("0"),
                total_income=Decimal("0"),
                total_expenses=Decimal("5000000"),
                surplus=Decimal("0"),
                data={},
            )
            snapshot_pks.append(row.pk)

        target = await recalibrate_treasury_target()
        assert target == 12_345.0
        updated = await JobPostingConfig.objects.aget(pk=1)
        assert updated.treasury_equilibrium == 12_345
    finally:
        await _cleanup(snapshot_pks)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_recalibrate_respects_manual_equilibrium():
    snapshot_pks = []
    try:
        await JobPostingConfig.aget_config()
        await JobPostingConfig.objects.filter(pk=1).aupdate(
            treasury_equilibrium=42_000, auto_treasury_equilibrium=False
        )
        today = timezone.now().date()
        for offset in range(1, 8):
            row = await DailyTreasurySnapshot.objects.acreate(
                date=today - timedelta(days=offset),
                treasury_balance=Decimal("100000000"),
                reserves_balance=Decimal("0"),
                total_income=Decimal("0"),
                total_expenses=Decimal("10000000"),
                surplus=Decimal("0"),
                data={},
            )
            snapshot_pks.append(row.pk)

        target = await recalibrate_treasury_target(ctx=None)
        assert target == 42_000.0
        updated = await JobPostingConfig.objects.aget(pk=1)
        assert updated.treasury_equilibrium == 42_000
    finally:
        await _cleanup(snapshot_pks)
