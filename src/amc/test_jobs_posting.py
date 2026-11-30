from collections import Counter
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.test import TestCase
from django.utils import timezone

from amc.jobs import (
    calculate_trade_weight,
    on_delivery_job_fulfilled,
    payout_partial_contributors,
    weighted_shuffle,
)
from amc.models import Character, Delivery, DeliveryJob, DeliveryPoint as DP, Player


class WeightedShuffleTestCase(TestCase):
    """Tests for the weighted_shuffle helper function."""

    def test_weighted_shuffle_returns_all_items(self):
        """All items should appear in the result."""
        items = ["a", "b", "c", "d"]
        result = weighted_shuffle(items, lambda x: 1.0)
        self.assertEqual(sorted(result), sorted(items))

    def test_weighted_shuffle_favors_high_weight(self):
        """Items with higher weight should appear first more often."""
        items = ["low", "high"]
        first_counts: Counter[str] = Counter()
        trials = 1000

        for _ in range(trials):
            result = weighted_shuffle(items, lambda x: 10.0 if x == "high" else 1.0)
            first_counts[result[0]] += 1

        # "high" should appear first roughly 10/11 of the time (~91%)
        self.assertGreater(
            first_counts["high"],
            trials * 0.75,
            f"Expected 'high' to be first most of the time, got {first_counts}",
        )

    def test_weighted_shuffle_with_zero_weights(self):
        """Zero-weight items should fall back to random order."""
        items = ["a", "b", "c"]
        result = weighted_shuffle(items, lambda x: 0.0)
        self.assertEqual(sorted(result), sorted(items))

    def test_weighted_shuffle_empty_list(self):
        """Empty input should return empty output."""
        result = weighted_shuffle([], lambda x: 1.0)
        self.assertEqual(result, [])

    def test_weighted_shuffle_single_item(self):
        """Single item should be returned as-is."""
        result = weighted_shuffle(["only"], lambda x: 5.0)
        self.assertEqual(result, ["only"])


def _trade_tpl(src_role, dst_role):
    def mgr(role):
        return SimpleNamespace(all=lambda: [SimpleNamespace(trade_role=role)])

    return SimpleNamespace(
        pk=1,
        name="t",
        job_posting_probability=1.0,
        success_score=1.0,
        source_points=mgr(src_role),
        destination_points=mgr(dst_role),
    )


def _trade_cfg(**over):
    base = dict(
        trade_priority_enabled=True,
        trade_boost_multiplier=2.0,
        trade_suppress_multiplier=0.5,
        trade_target_balance=0.0,
        trade_pressure_scale=500.0,
    )
    base.update(over)
    return SimpleNamespace(**base)


def _count_first(import_tpl, export_tpl, trade, cfg, trials=500):
    first_counts: Counter[str] = Counter()
    for _ in range(trials):
        order = weighted_shuffle(
            [import_tpl, export_tpl],
            lambda t: calculate_trade_weight(t, trade, cfg),
        )
        first_counts["import" if order[0] is import_tpl else "export"] += 1
    return first_counts


class TradePriorityShuffleTestCase(TestCase):
    """Statistical proof that trade balance steers template ordering."""

    def test_deficit_orders_exports_first(self):
        import_tpl = _trade_tpl(DP.TradeRole.IMPORT, DP.TradeRole.NONE)
        export_tpl = _trade_tpl(DP.TradeRole.NONE, DP.TradeRole.EXPORT)
        counts = _count_first(import_tpl, export_tpl, {"balance": -500}, _trade_cfg())
        self.assertGreater(counts["export"], 500 * 0.70, counts)

    def test_surplus_orders_imports_first(self):
        import_tpl = _trade_tpl(DP.TradeRole.IMPORT, DP.TradeRole.NONE)
        export_tpl = _trade_tpl(DP.TradeRole.NONE, DP.TradeRole.EXPORT)
        counts = _count_first(import_tpl, export_tpl, {"balance": 500}, _trade_cfg())
        self.assertGreater(counts["import"], 500 * 0.70, counts)

    def test_critical_storage_is_not_starved_by_mild_deficit(self):
        # Import dest is critically empty (urgency 2.0) -> 2.0 * 0.75 = 1.5.
        # Export source is unremarkable (urgency 1.0) -> 1.0 * 1.5 = 1.5.
        import_tpl = _trade_tpl(DP.TradeRole.IMPORT, DP.TradeRole.NONE)
        export_tpl = _trade_tpl(DP.TradeRole.NONE, DP.TradeRole.EXPORT)
        counts: Counter[str] = Counter()
        for _ in range(500):
            order = weighted_shuffle(
                [import_tpl, export_tpl],
                lambda t: calculate_trade_weight(t, {"balance": -250}, _trade_cfg())
                * (2.0 if t is import_tpl else 1.0),
            )
            counts["import" if order[0] is import_tpl else "export"] += 1
        self.assertGreater(counts["import"], 500 * 0.40, counts)
        self.assertGreater(counts["export"], 500 * 0.40, counts)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_fulfilment_appends_streak_clause_but_expiry_does_not_record():
    """Only real fulfilment records a streak; partial expiry payout does not."""
    job = None
    try:
        player = await Player.objects.acreate(unique_id=940001)
        character = await Character.objects.acreate(
            name="Alice", player=player, guid="guid940001"
        )
        job = await DeliveryJob.objects.acreate(
            name="Community Goal",
            cargo_key="test_cargo",
            quantity_requested=10,
            quantity_fulfilled=10,
            bonus_multiplier=1.0,
            completion_bonus=10_000,
            expired_at=timezone.now() + timedelta(days=1),
        )
        await Delivery.objects.acreate(
            character=character,
            job=job,
            cargo_key="test_cargo",
            quantity=10,
            timestamp=timezone.now(),
            payment=0,
            subsidy=0,
        )

        client = MagicMock()
        recorder = AsyncMock(return_value={character.id: 2})
        announce_mock = AsyncMock()
        spawned: list = []

        def _capture(coro):
            spawned.append(coro)

        with (
            patch("amc.jobs.send_fund_to_player", new_callable=AsyncMock),
            patch("amc.jobs.announce", announce_mock),
            patch("amc.job_streak.record_job_completions", recorder),
            patch("amc.jobs.asyncio.create_task", new=_capture),
        ):
            await on_delivery_job_fulfilled(job, client)
            for coro in spawned:
                await coro
            fulfil_message = announce_mock.await_args.args[0]
            spawned.clear()

            await payout_partial_contributors(job, client)
            for coro in spawned:
                await coro

        assert fulfil_message.startswith('"Community Goal" Completed!')
        assert " | Alice: 2-day job streak" in fulfil_message
        recorder.assert_awaited_once_with([character.id], client)
    finally:
        if job is not None:
            await Delivery.objects.filter(job_id=job.id).adelete()
            await DeliveryJob.objects.filter(pk=job.id).adelete()
        await Player.objects.filter(unique_id=940001).adelete()
