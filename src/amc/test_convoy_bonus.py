"""Same-job convoy bonus tests.

The convoy bonus replaces the old passive party-size bonus: only 2+ members of
the SAME party delivering the SAME DeliveryJob within the window earn it.
"""

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.utils import timezone

from amc.jobs import (
    CONVOY_BONUS_MAX_RATE,
    CONVOY_BONUS_WINDOW_SECONDS,
    convoy_bonus_rate,
    find_convoy_contributors,
    on_delivery_job_fulfilled,
)
from amc.models import Character, Delivery, DeliveryJob, Player


PARTY = {
    "PartyId": 1,
    "Players": ["AAAA0000BBBB1111CCCC2222DDDD3333", "EEEE4444FFFF5555AAAA6666BBBB7777"],
}
OTHER_PARTY = {
    "PartyId": 2,
    "Players": ["11112222333344445555666677778888"],
}


def _contributors(now, gap_seconds, guids):
    first = now
    second = now + timedelta(seconds=gap_seconds)
    return {
        1: {"guid": guids[0], "timestamps": [first]},
        2: {"guid": guids[1], "timestamps": [second]},
    }


class TestConvoyBonusRate:
    def test_solo_earns_nothing(self):
        assert convoy_bonus_rate(1) == 0.0

    def test_two_members(self):
        assert convoy_bonus_rate(2) == pytest.approx(0.15)

    def test_three_members(self):
        assert convoy_bonus_rate(3) == pytest.approx(0.20)

    def test_four_members_hits_cap(self):
        assert convoy_bonus_rate(4) == pytest.approx(CONVOY_BONUS_MAX_RATE)

    def test_larger_parties_stay_capped(self):
        assert convoy_bonus_rate(10) == pytest.approx(CONVOY_BONUS_MAX_RATE)


class TestFindConvoyContributors:
    def test_same_party_within_window(self):
        now = timezone.now()
        contributors = _contributors(now, 60, PARTY["Players"])
        rates = find_convoy_contributors(contributors, [PARTY])
        assert rates == {1: pytest.approx(0.15), 2: pytest.approx(0.15)}

    def test_same_party_outside_window(self):
        now = timezone.now()
        contributors = _contributors(
            now, CONVOY_BONUS_WINDOW_SECONDS + 60, PARTY["Players"]
        )
        assert find_convoy_contributors(contributors, [PARTY]) == {}

    def test_different_parties_never_convoy(self):
        now = timezone.now()
        contributors = _contributors(now, 60, PARTY["Players"])
        parties = [
            {"PartyId": 1, "Players": [PARTY["Players"][0]]},
            {"PartyId": 2, "Players": [PARTY["Players"][1]]},
        ]
        assert find_convoy_contributors(contributors, parties) == {}

    def test_guid_matching_is_case_insensitive(self):
        now = timezone.now()
        contributors = _contributors(now, 60, [p.lower() for p in PARTY["Players"]])
        rates = find_convoy_contributors(contributors, [PARTY])
        assert set(rates) == {1, 2}

    def test_unpartied_contributors_never_convoy(self):
        now = timezone.now()
        contributors = _contributors(now, 60, PARTY["Players"])
        assert find_convoy_contributors(contributors, []) == {}

    def test_third_member_outside_window_does_not_raise_rate(self):
        now = timezone.now()
        contributors = _contributors(now, 60, PARTY["Players"])
        contributors[3] = {
            "guid": "99998888777766665555444433332222",
            "timestamps": [now + timedelta(seconds=CONVOY_BONUS_WINDOW_SECONDS * 2)],
        }
        parties = [
            {
                "PartyId": 1,
                "Players": PARTY["Players"]
                + ["99998888777766665555444433332222"],
            }
        ]
        rates = find_convoy_contributors(contributors, parties)
        assert set(rates) == {1, 2}
        assert rates[1] == pytest.approx(0.15)


async def _make_character(name, unique_id, guid):
    player = await Player.objects.acreate(unique_id=unique_id)
    return await Character.objects.acreate(name=name, player=player, guid=guid)


async def _cleanup(job, characters):
    try:
        if job is not None:
            await Delivery.objects.filter(job_id=job.id).adelete()
            await DeliveryJob.objects.filter(id=job.id).adelete()
        for character in characters:
            player_id = character.player_id
            await Character.objects.filter(id=character.id).adelete()
            await Player.objects.filter(id=player_id).adelete()
    except Exception:  # noqa: BLE001 - best-effort async-ORM cleanup
        pass


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_fulfilment_pays_convoy_bonus_to_same_party():
    job = None
    characters = []
    alice_guid = "c0nv0100000000000000000000000a01"
    bob_guid = "c0nv0100000000000000000000000b02"
    party = {"PartyId": 1, "Players": [alice_guid.upper(), bob_guid.upper()]}
    try:
        now = timezone.now()
        alice = await _make_character("Alice", 941101, alice_guid)
        bob = await _make_character("Bob", 941102, bob_guid)
        characters = [alice, bob]
        job = await DeliveryJob.objects.acreate(
            name="Convoy Run",
            cargo_key="test_cargo",
            quantity_requested=10,
            quantity_fulfilled=10,
            bonus_multiplier=1.0,
            completion_bonus=10_000,
            expired_at=now + timedelta(days=1),
        )
        await Delivery.objects.acreate(
            character=alice,
            job=job,
            cargo_key="test_cargo",
            quantity=5,
            timestamp=now,
            payment=0,
            subsidy=0,
        )
        await Delivery.objects.acreate(
            character=bob,
            job=job,
            cargo_key="test_cargo",
            quantity=5,
            timestamp=now + timedelta(minutes=2),
            payment=0,
            subsidy=0,
        )

        client = MagicMock()
        fund = AsyncMock()
        announce_mock = AsyncMock()
        broadcast = AsyncMock()
        spawned: list = []

        with (
            patch("amc.jobs.CONVOY_BONUS_ENABLED", True),
            patch("amc.mod_server.get_parties", AsyncMock(return_value=[party])),
            patch("amc.jobs.send_fund_to_player", fund),
            patch("amc.jobs.announce", announce_mock),
            patch("amc.mod_server.broadcast_server_message", broadcast),
            patch("amc.job_streak.record_job_completions", AsyncMock(return_value={})),
            patch("amc.jobs.asyncio.create_task", new=spawned.append),
        ):
            await on_delivery_job_fulfilled(job, client, MagicMock())
            for coro in spawned:
                await coro

        # 10,000 completion bonus / 10 units = 1,000 per unit; each delivered 5.
        base_calls = [
            call for call in fund.await_args_list if call.args[2] == "Job Completion"
        ]
        assert sorted(call.args[0] for call in base_calls) == [5_000, 5_000]
        convoy_calls = [
            call for call in fund.await_args_list if call.args[2] == "Convoy Bonus"
        ]
        assert len(convoy_calls) == 2
        assert sorted(call.args[0] for call in convoy_calls) == [750, 750]

        message = announce_mock.await_args.args[0]
        assert "Convoy Bonus +15%" in message
        broadcast.assert_awaited_once()
        assert "Convoy Bonus!" in broadcast.await_args.args[1]
    finally:
        await _cleanup(job, characters)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_no_convoy_bonus_outside_window():
    job = None
    characters = []
    alice_guid = "c0nv0200000000000000000000000a01"
    bob_guid = "c0nv0200000000000000000000000b02"
    party = {"PartyId": 1, "Players": [alice_guid.upper(), bob_guid.upper()]}
    try:
        now = timezone.now()
        alice = await _make_character("Alice", 941201, alice_guid)
        bob = await _make_character("Bob", 941202, bob_guid)
        characters = [alice, bob]
        job = await DeliveryJob.objects.acreate(
            name="Spread Out Run",
            cargo_key="test_cargo",
            quantity_requested=10,
            quantity_fulfilled=10,
            bonus_multiplier=1.0,
            completion_bonus=10_000,
            expired_at=now + timedelta(days=1),
        )
        await Delivery.objects.acreate(
            character=alice,
            job=job,
            cargo_key="test_cargo",
            quantity=5,
            timestamp=now,
            payment=0,
            subsidy=0,
        )
        await Delivery.objects.acreate(
            character=bob,
            job=job,
            cargo_key="test_cargo",
            quantity=5,
            timestamp=now + timedelta(seconds=CONVOY_BONUS_WINDOW_SECONDS + 120),
            payment=0,
            subsidy=0,
        )

        fund = AsyncMock()
        broadcast = AsyncMock()
        spawned: list = []

        with (
            patch("amc.jobs.CONVOY_BONUS_ENABLED", True),
            patch("amc.mod_server.get_parties", AsyncMock(return_value=[party])),
            patch("amc.jobs.send_fund_to_player", fund),
            patch("amc.jobs.announce", AsyncMock()),
            patch("amc.mod_server.broadcast_server_message", broadcast),
            patch("amc.job_streak.record_job_completions", AsyncMock(return_value={})),
            patch("amc.jobs.asyncio.create_task", new=spawned.append),
        ):
            await on_delivery_job_fulfilled(job, MagicMock(), MagicMock())
            for coro in spawned:
                await coro

        assert not [
            call for call in fund.await_args_list if call.args[2] == "Convoy Bonus"
        ]
        broadcast.assert_not_awaited()
    finally:
        await _cleanup(job, characters)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_convoy_disabled_flag_pays_no_bonus():
    job = None
    characters = []
    alice_guid = "c0nv0300000000000000000000000a01"
    try:
        now = timezone.now()
        alice = await _make_character("Alice", 941301, alice_guid)
        characters = [alice]
        job = await DeliveryJob.objects.acreate(
            name="Solo Run",
            cargo_key="test_cargo",
            quantity_requested=5,
            quantity_fulfilled=5,
            bonus_multiplier=1.0,
            completion_bonus=10_000,
            expired_at=now + timedelta(days=1),
        )
        await Delivery.objects.acreate(
            character=alice,
            job=job,
            cargo_key="test_cargo",
            quantity=5,
            timestamp=now,
            payment=0,
            subsidy=0,
        )

        fund = AsyncMock()
        spawned: list = []
        with (
            patch("amc.jobs.CONVOY_BONUS_ENABLED", False),
            patch("amc.jobs.send_fund_to_player", fund),
            patch("amc.jobs.announce", AsyncMock()),
            patch("amc.job_streak.record_job_completions", AsyncMock(return_value={})),
            patch("amc.jobs.asyncio.create_task", new=spawned.append),
        ):
            await on_delivery_job_fulfilled(job, MagicMock(), MagicMock())
            for coro in spawned:
                await coro

        assert not [
            call for call in fund.await_args_list if call.args[2] == "Convoy Bonus"
        ]
    finally:
        await _cleanup(job, characters)
