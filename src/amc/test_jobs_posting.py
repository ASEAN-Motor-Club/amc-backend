from collections import Counter
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.test import TestCase
from django.utils import timezone

from amc.jobs import (
    on_delivery_job_fulfilled,
    payout_partial_contributors,
    weighted_shuffle,
)
from amc.models import Character, Delivery, DeliveryJob, Player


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
