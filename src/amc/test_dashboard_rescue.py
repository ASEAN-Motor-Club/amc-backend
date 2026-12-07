"""Tests for dashboard rescue, assistance, RP mode, and police duty endpoints.

Covers EP-62, EP-63, EP-69..EP-71, EP-74, EP-114..EP-116.
Plain async pytest functions with explicit cleanup in ``finally`` blocks.
"""

from __future__ import annotations

from contextlib import contextmanager
import asyncio
from datetime import timedelta
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from django.core.cache import cache
from django.utils import timezone
from ninja.testing import TestAsyncClient

from amc.api import dashboard_rescue_routes as MODULE
from amc.commands import events as events_cmd
from amc.commands import refuel as refuel_cmd
from amc.config import RP_MIN_DURATION_HOURS
from amc.models import (
    DashboardAuditLog,
    DashboardIdempotencyKey,
    GameEvent,
    GameEventCharacter,
    PoliceSession,
    RPSession,
    RescueRequest,
    Wanted,
)
from amc.test_dashboard_helpers import (
    DashboardFixtures,
    isolated_finance_state,
    signed_token,
)


@contextmanager
def _client():
    router = MODULE.dashboard_rescue_router
    prev_api = getattr(router, "api", None)
    try:
        yield TestAsyncClient(router)
    finally:
        router.api = prev_api


def _headers(token: str | None, key: str | None = None) -> dict[str, str]:
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if key is not None:
        headers["Idempotency-Key"] = key
    return headers


async def _cleanup(
    fixtures: DashboardFixtures,
    *,
    event_ids: list[int] | None = None,
) -> None:
    player_ids = list(fixtures.tracked_players)
    char_ids = list(fixtures.tracked_characters)
    if char_ids:
        await RescueRequest.objects.filter(character_id__in=char_ids).adelete()
        await RPSession.objects.filter(character_id__in=char_ids).adelete()
        await PoliceSession.objects.filter(character_id__in=char_ids).adelete()
        await Wanted.objects.filter(character_id__in=char_ids).adelete()
        await GameEventCharacter.objects.filter(character_id__in=char_ids).adelete()
    if event_ids:
        await GameEvent.objects.filter(pk__in=event_ids).adelete()
    if player_ids:
        await DashboardAuditLog.objects.filter(actor_player_id__in=player_ids).adelete()
        await DashboardIdempotencyKey.objects.filter(player_id__in=player_ids).adelete()
    await fixtures.cleanup()


async def _drain_background_tasks() -> None:
    for task in list(MODULE._background_tasks):
        await task


@pytest.fixture(autouse=True)
def _clear_cache_and_fast_sleeps(monkeypatch):
    cache.clear()
    monkeypatch.setattr(refuel_cmd, "_sleep", AsyncMock())
    monkeypatch.setattr(events_cmd, "REPAIR_COUNTDOWN_SECONDS", 2)
    monkeypatch.setattr(events_cmd, "REPAIR_COUNTDOWN_TICK_SECONDS", 0)
    yield
    cache.clear()


# ---------------------------------------------------------------------------
# Auth & IDOR guards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_idor_foreign_character_guid_rejected_with_403():
    """Passing another player's character_guid must return 403 invalid_character."""
    fixtures = DashboardFixtures()
    try:
        caller = await fixtures.make_member(character_names=["CallerOne"])
        victim = await fixtures.make_other_player(character_names=["VictimOne"])
        victim_char = await victim.characters.afirst()
        assert victim_char is not None
        token = signed_token(caller, member=True)

        with _client() as client:
            gets = [
                f"/assistance/status?character_guid={victim_char.guid}",
                f"/rescue/board?character_guid={victim_char.guid}",
                f"/police?character_guid={victim_char.guid}",
            ]
            for path in gets:
                resp = await cast(Any, client.get(path, headers=_headers(token)))
                assert resp.status_code == 403
                assert resp.json() == {"error": "invalid_character"}

            posts = [
                ("/rescue", {"character_guid": victim_char.guid, "message": "help"}),
                ("/rescue/1/respond", {"character_guid": victim_char.guid}),
                ("/assistance/refuel", {"character_guid": victim_char.guid}),
                ("/assistance/repair", {"character_guid": victim_char.guid}),
                ("/character/rp-mode", {"character_guid": victim_char.guid}),
                ("/character/police-duty", {"character_guid": victim_char.guid}),
            ]
            for path, body in posts:
                resp = await cast(
                    Any,
                    client.post(
                        path,
                        json=body,
                        headers=_headers(token, key="idor-key"),
                    ),
                )
                assert resp.status_code == 403
                assert resp.json() == {"error": "invalid_character"}
    finally:
        await _cleanup(fixtures)


# ---------------------------------------------------------------------------
# GET /assistance/status (EP-114)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_assistance_status_computes_live_readiness_and_ev_quote():
    fixtures = DashboardFixtures()
    event_ids: list[int] = []
    try:
        player = await fixtures.make_member(character_names=["HubDriver"])
        character = await player.characters.afirst()
        assert character is not None
        character.rp_mode = False
        await character.asave(update_fields=["rp_mode"])

        # Seed active GameEvent + GameEventCharacter + repair countdown cache lock
        ev = await GameEvent.objects.acreate(
            name="Jeju Circuit", guid="EVGUID0001", state=1, owner=character
        )
        event_ids.append(ev.pk)
        await GameEventCharacter.objects.acreate(
            character=character, game_event=ev, rank=1
        )
        cache.set(f"repair_countdown:{player.unique_id}", ev.guid, timeout=30)

        # Seed active RescueRequest for cooldown & open count
        await RescueRequest.objects.acreate(character=character, message="Stuck")

        token = signed_token(player, member=True)
        with (
            patch.object(MODULE, "is_character_online", AsyncMock(return_value=True)),
            patch.object(MODULE, "get_player_fuel", AsyncMock(return_value=(10.0, 50.0))),
            patch.object(MODULE, "vehicle_fuel_for", AsyncMock(return_value="electric")),
            patch.object(MODULE, "get_player_bank_balance", AsyncMock(return_value=5000)),
        ):
            with _client() as client:
                resp = await cast(
                    Any,
                    client.get(
                        f"/assistance/status?character_guid={character.guid}",
                        headers=_headers(token),
                    ),
                )

        assert resp.status_code == 200
        data = resp.json()
        assert data["online"] is True
        assert data["rp_mode"] is False
        assert data["open_rescues_count"] >= 1
        assert data["rescue_cooldown_remaining_seconds"] > 0

        refuel = data["refuel"]
        assert refuel["in_vehicle"] is True
        assert refuel["fuel_now"] == 10.0
        assert refuel["capacity"] == 50.0
        assert refuel["litres_needed"] == 40.0
        assert refuel["fuel_label"] == "electric"
        assert refuel["billed_rate"] == 6.6
        assert refuel["call_out"] == 600
        assert refuel["estimated_fee"] == 870  # matches amc.commands.refuel.fee_for
        assert refuel["bank_balance"] == 5000
        assert refuel["can_afford"] is True
        assert refuel["rp_blocked"] is False
        assert refuel["already_full"] is False

        repair = data["repair"]
        assert repair["in_active_event"] is True
        assert repair["active_event_id"] == ev.pk
        assert repair["active_event_name"] == "Jeju Circuit"
        assert repair["countdown_active"] is True
    finally:
        await _cleanup(fixtures, event_ids=event_ids)


# ---------------------------------------------------------------------------
# Rescue Board / Create / Respond (EP-69, EP-70, EP-71)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_rescue_create_requires_online_and_enforces_5m_cooldown():
    fixtures = DashboardFixtures()
    try:
        player = await fixtures.make_member(character_names=["StrandedOne"])
        character = await player.characters.afirst()
        assert character is not None
        token = signed_token(player, member=True)

        # Offline -> 409 offline
        with patch.object(MODULE, "is_character_online", AsyncMock(return_value=False)):
            with _client() as client:
                resp_off = await cast(
                    Any,
                    client.post(
                        "/rescue",
                        json={"character_guid": character.guid, "message": "Ditch"},
                        headers=_headers(token),
                    ),
                )
        assert resp_off.status_code == 409
        assert resp_off.json() == {"error": "offline"}
        assert not await RescueRequest.objects.filter(character=character).aexists()

        # Online -> 200 created
        announce_mock = AsyncMock()
        with (
            patch.object(MODULE, "is_character_online", AsyncMock(return_value=True)),
            patch.object(MODULE, "get_players_mod", AsyncMock(return_value=[])),
            patch.object(
                MODULE,
                "get_player_last_vehicle",
                AsyncMock(return_value={"vehicle": {"fullName": "Tuscan"}}),
            ),
            patch.object(
                MODULE,
                "get_player_info",
                AsyncMock(return_value={"Location": {"X": 10.0, "Y": 20.0, "Z": 0.0}}),
            ),
            patch.object(MODULE, "announce", announce_mock),
        ):
            with _client() as client:
                resp_ok = await cast(
                    Any,
                    client.post(
                        "/rescue",
                        json={"character_guid": character.guid, "message": "Flipped"},
                        headers=_headers(token),
                    ),
                )
                assert resp_ok.status_code == 200
                body = resp_ok.json()
                assert body["status"] == "created"
                assert body["cooldown_remaining_seconds"] == 300
                rescue_id = body["rescue_id"]

                # Second request within 5 min -> 429 cooldown
                resp_cd = await cast(
                    Any,
                    client.post(
                        "/rescue",
                        json={"character_guid": character.guid, "message": "Still stuck"},
                        headers=_headers(token),
                    ),
                )
                assert resp_cd.status_code == 429
                assert resp_cd.json()["error"] == "rescue_cooldown"
                assert resp_cd.json()["cooldown_remaining_seconds"] > 0

        announce_mock.assert_awaited_once()
        assert await DashboardAuditLog.objects.filter(
            actor_player=player, action="rescue.create", target_id=str(rescue_id)
        ).aexists()
    finally:
        await _cleanup(fixtures)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_rescue_board_and_respond_flow():
    fixtures = DashboardFixtures()
    try:
        requester = await fixtures.make_member(character_names=["Requester"])
        req_char = await requester.characters.afirst()
        responder = await fixtures.make_other_player(character_names=["Rescuer"])
        resp_char = await responder.characters.afirst()
        assert req_char is not None and resp_char is not None

        rescue = await RescueRequest.objects.acreate(
            character=req_char, message="Need winch"
        )
        req_token = signed_token(requester, member=True)
        resp_token = signed_token(responder, member=True)

        with _client() as client:
            # Board lists the open rescue
            board_resp = await cast(
                Any, client.get("/rescue/board", headers=_headers(resp_token))
            )
            assert board_resp.status_code == 200
            matching = [
                r for r in board_resp.json()["open_rescues"] if r["id"] == rescue.id
            ]
            assert len(matching) == 1
            assert matching[0]["character_name"] == "Requester"
            assert matching[0]["responder_count"] == 0
            assert matching[0]["responded_by_me"] is False

            # Requester cannot respond to own rescue
            with patch.object(MODULE, "is_character_online", AsyncMock(return_value=True)):
                own_resp = await cast(
                    Any,
                    client.post(
                        f"/rescue/{rescue.id}/respond",
                        json={"character_guid": req_char.guid},
                        headers=_headers(req_token),
                    ),
                )
            assert own_resp.status_code == 400
            assert own_resp.json() == {"error": "cannot_respond_own_rescue"}

            # Offline responder -> 409 offline
            with patch.object(MODULE, "is_character_online", AsyncMock(return_value=False)):
                off_resp = await cast(
                    Any,
                    client.post(
                        f"/rescue/{rescue.id}/respond",
                        json={"character_guid": resp_char.guid},
                        headers=_headers(resp_token),
                    ),
                )
            assert off_resp.status_code == 409
            assert off_resp.json() == {"error": "offline"}

            # Online responder -> 200 + M2M responder + announce + audit
            announce_mock = AsyncMock()
            with (
                patch.object(MODULE, "is_character_online", AsyncMock(return_value=True)),
                patch.object(MODULE, "announce", announce_mock),
            ):
                ok_resp = await cast(
                    Any,
                    client.post(
                        f"/rescue/{rescue.id}/respond",
                        json={"character_guid": resp_char.guid},
                        headers=_headers(resp_token),
                    ),
                )
            assert ok_resp.status_code == 200
            assert ok_resp.json() == {"status": "responding", "rescue_id": rescue.id}
            assert await rescue.responders.filter(pk=responder.pk).aexists()
            announce_mock.assert_awaited_once()
            assert await DashboardAuditLog.objects.filter(
                actor_player=responder,
                action="rescue.respond",
                target_id=str(rescue.id),
                outcome="ok",
            ).aexists()
    finally:
        await _cleanup(fixtures)


# ---------------------------------------------------------------------------
# POST /assistance/refuel (EP-115)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_assistance_refuel_offline_and_rp_mode_gates():
    fixtures = DashboardFixtures()
    try:
        player = await fixtures.make_member(character_names=["FuelDriver"])
        character = await player.characters.afirst()
        assert character is not None
        token = signed_token(player, member=True)

        charge_mock = AsyncMock()
        # 1. Offline -> 409 BEFORE any ledger write
        with (
            patch.object(MODULE, "is_character_online", AsyncMock(return_value=False)),
            patch.object(MODULE, "charge_refuel_fee", charge_mock),
        ):
            with _client() as client:
                resp_off = await cast(
                    Any,
                    client.post(
                        "/assistance/refuel",
                        json={"character_guid": character.guid},
                        headers=_headers(token, key="refuel-off-1"),
                    ),
                )
        assert resp_off.status_code == 409
        assert resp_off.json() == {"error": "offline"}
        charge_mock.assert_not_awaited()

        # 2. RP mode active -> 403 rp_mode_blocked
        character.rp_mode = True
        await character.asave(update_fields=["rp_mode"])
        with (
            patch.object(MODULE, "is_character_online", AsyncMock(return_value=True)),
            patch.object(MODULE, "charge_refuel_fee", charge_mock),
        ):
            with _client() as client:
                resp_rp = await cast(
                    Any,
                    client.post(
                        "/assistance/refuel",
                        json={"character_guid": character.guid},
                        headers=_headers(token, key="refuel-rp-1"),
                    ),
                )
        assert resp_rp.status_code == 403
        assert resp_rp.json() == {"error": "rp_mode_blocked"}
        charge_mock.assert_not_awaited()
    finally:
        await _cleanup(fixtures)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_assistance_refuel_dispatches_charges_replays_and_refunds_on_failure():
    async with isolated_finance_state():
        await _run_assistance_refuel_dispatches_charges_replays_and_refunds_on_failure()


async def _run_assistance_refuel_dispatches_charges_replays_and_refunds_on_failure():
    fixtures = DashboardFixtures()
    try:
        player = await fixtures.make_member(character_names=["GasDriver"])
        character = await player.characters.afirst()
        assert character is not None
        token = signed_token(player, member=True)

        # Insufficient funds -> 400
        with (
            patch.object(MODULE, "is_character_online", AsyncMock(return_value=True)),
            patch.object(MODULE, "get_player_fuel", AsyncMock(return_value=(10.0, 50.0))),
            patch.object(MODULE, "vehicle_fuel_for", AsyncMock(return_value=None)),
            patch.object(MODULE, "get_player_bank_balance", AsyncMock(return_value=100)),
        ):
            with _client() as client:
                resp_poor = await cast(
                    Any,
                    client.post(
                        "/assistance/refuel",
                        json={"character_guid": character.guid},
                        headers=_headers(token, key="refuel-poor-1"),
                    ),
                )
        assert resp_poor.status_code == 400
        assert resp_poor.json() == {"error": "insufficient_funds"}

        # Happy path -> 202 dispatched + idempotent replay + background fill
        charge_mock = AsyncMock()
        refund_mock = AsyncMock()
        fill_mock = AsyncMock(return_value=(40.0, 50.0, None))
        with (
            patch.object(MODULE, "is_character_online", AsyncMock(return_value=True)),
            patch.object(MODULE, "get_player_fuel", AsyncMock(return_value=(10.0, 50.0))),
            patch.object(MODULE, "vehicle_fuel_for", AsyncMock(return_value=None)),
            patch.object(MODULE, "get_player_bank_balance", AsyncMock(return_value=50_000)),
            patch.object(MODULE, "charge_refuel_fee", charge_mock),
            patch.object(MODULE, "refund_refuel_fee", refund_mock),
            patch.object(MODULE, "fill_in_steps_for", fill_mock),
            patch.object(MODULE, "send_system_message", AsyncMock()),
        ):
            with _client() as client:
                resp_ok = await cast(
                    Any,
                    client.post(
                        "/assistance/refuel",
                        json={"character_guid": character.guid},
                        headers=_headers(token, key="refuel-ok-1"),
                    ),
                )
                assert resp_ok.status_code == 202
                body = resp_ok.json()
                assert body["status"] == "dispatched"
                assert body["litres"] == 40.0
                assert body["fee"] == 1130  # 600 + 40 * 13.2 = 1128 -> 1130
                assert body["fuel_label"] == "gasoline"

                # Idempotent replay does NOT double charge
                resp_replay = await cast(
                    Any,
                    client.post(
                        "/assistance/refuel",
                        json={"character_guid": character.guid},
                        headers=_headers(token, key="refuel-ok-1"),
                    ),
                )
                assert resp_replay.status_code == 202
                assert resp_replay.json() == body

            await _drain_background_tasks()

        charge_mock.assert_awaited_once()
        fill_mock.assert_awaited_once()
        refund_mock.assert_not_awaited()

        # Interrupted fill (0 delivered) -> automatic refund
        charge_fail_mock = AsyncMock()
        refund_fail_mock = AsyncMock()
        with (
            patch.object(MODULE, "is_character_online", AsyncMock(return_value=True)),
            patch.object(MODULE, "get_player_fuel", AsyncMock(return_value=(10.0, 50.0))),
            patch.object(MODULE, "vehicle_fuel_for", AsyncMock(return_value=None)),
            patch.object(MODULE, "get_player_bank_balance", AsyncMock(return_value=50_000)),
            patch.object(MODULE, "charge_refuel_fee", charge_fail_mock),
            patch.object(MODULE, "refund_refuel_fee", refund_fail_mock),
            patch.object(
                MODULE,
                "fill_in_steps_for",
                AsyncMock(return_value=(0.0, None, "no_vehicle")),
            ),
            patch.object(MODULE, "send_system_message", AsyncMock()),
        ):
            with _client() as client:
                resp_dispatched = await cast(
                    Any,
                    client.post(
                        "/assistance/refuel",
                        json={"character_guid": character.guid},
                        headers=_headers(token, key="refuel-refund-1"),
                    ),
                )
                assert resp_dispatched.status_code == 202
            await _drain_background_tasks()

        refund_fail_mock.assert_awaited_once()
        assert refund_fail_mock.await_args.args[3] == 1130
    finally:
        await _cleanup(fixtures)


# ---------------------------------------------------------------------------
# POST /assistance/repair (EP-116)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_assistance_repair_event_gate_and_countdown_lock():
    fixtures = DashboardFixtures()
    event_ids: list[int] = []
    try:
        player = await fixtures.make_member(character_names=["RacerOne"])
        character = await player.characters.afirst()
        assert character is not None
        token = signed_token(player, member=True)

        # Outside event -> 409 not_in_active_event
        with patch.object(MODULE, "is_character_online", AsyncMock(return_value=True)):
            with _client() as client:
                resp_out = await cast(
                    Any,
                    client.post(
                        "/assistance/repair",
                        json={"character_guid": character.guid},
                        headers=_headers(token),
                    ),
                )
        assert resp_out.status_code == 409
        assert resp_out.json() == {"error": "not_in_active_event"}

        # Inside active event -> 200 countdown_started + lock blocks duplicate
        ev = await GameEvent.objects.acreate(
            name="Rally Stage", guid="RALLY001", state=1, owner=character
        )
        event_ids.append(ev.pk)
        await GameEventCharacter.objects.acreate(
            character=character, game_event=ev, rank=1
        )

        repair_mock = AsyncMock(
            return_value=(200, {"parts": {"damaged": 2, "repaired": 2, "failed": 0}})
        )
        player_payload = {
            "Location": {"X": 0.0, "Y": 0.0, "Z": 0.0},
            "JoinedEventGuids": [ev.guid],
        }
        repair_gate = asyncio.Event()

        async def _gated_say(*_args, **_kwargs):
            await repair_gate.wait()

        with (
            patch.object(MODULE, "is_character_online", AsyncMock(return_value=True)),
            patch.object(MODULE, "get_player_mod", AsyncMock(return_value=player_payload)),
            patch.object(events_cmd, "_say_repair", side_effect=_gated_say),
            patch.object(MODULE, "repair_player", repair_mock),
        ):
            with _client() as client:
                resp_in = await cast(
                    Any,
                    client.post(
                        "/assistance/repair",
                        json={"character_guid": character.guid},
                        headers=_headers(token),
                    ),
                )
                assert resp_in.status_code == 200
                assert resp_in.json()["status"] == "countdown_started"

                # Immediate second call while lock is held -> 409 repair_in_progress
                resp_dup = await cast(
                    Any,
                    client.post(
                        "/assistance/repair",
                        json={"character_guid": character.guid},
                        headers=_headers(token),
                    ),
                )
                assert resp_dup.status_code == 409
                assert resp_dup.json() == {"error": "repair_in_progress"}

            repair_gate.set()
            await _drain_background_tasks()

        repair_mock.assert_awaited_once_with(
            repair_mock.await_args.args[0], character.guid
        )
        assert await DashboardAuditLog.objects.filter(
            actor_player=player, action="assistance.repair", outcome="ok"
        ).aexists()
    finally:
        await _cleanup(fixtures, event_ids=event_ids)


# ---------------------------------------------------------------------------
# POST /character/rp-mode (EP-62)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_rp_mode_toggle_cooldown_and_vehicle_despawn():
    fixtures = DashboardFixtures()
    try:
        player = await fixtures.make_member(character_names=["Roleplayer"])
        character = await player.characters.afirst()
        assert character is not None
        token = signed_token(player, member=True)

        despawn_mock = AsyncMock()
        refresh_mock = AsyncMock()
        with (
            patch.object(MODULE, "is_character_online", AsyncMock(return_value=True)),
            patch.object(MODULE, "despawn_player_vehicle", despawn_mock),
            patch.object(MODULE, "refresh_player_name", refresh_mock),
        ):
            with _client() as client:
                # Enable RP mode
                on_resp = await cast(
                    Any,
                    client.post(
                        "/character/rp-mode",
                        json={"character_guid": character.guid, "enabled": True},
                        headers=_headers(token),
                    ),
                )
                assert on_resp.status_code == 200
                assert on_resp.json()["rp_mode"] is True
                await character.arefresh_from_db()
                assert character.rp_mode is True
                despawn_mock.assert_awaited_once()

                # Immediate disable blocked by RP_MIN_DURATION_HOURS
                off_early = await cast(
                    Any,
                    client.post(
                        "/character/rp-mode",
                        json={"character_guid": character.guid, "enabled": False},
                        headers=_headers(token),
                    ),
                )
                assert off_early.status_code == 409
                assert off_early.json()["error"] == "rp_cooldown_active"
                assert off_early.json()["remaining_minutes"] >= 1

                # Backdate session past RP_MIN_DURATION_HOURS -> disable succeeds
                rp_session = await RPSession.aget_active(character)
                assert rp_session is not None
                rp_session.created_at = timezone.now() - timedelta(
                    hours=RP_MIN_DURATION_HOURS, minutes=1
                )
                await rp_session.asave(update_fields=["created_at"])

                off_ok = await cast(
                    Any,
                    client.post(
                        "/character/rp-mode",
                        json={"character_guid": character.guid, "enabled": False},
                        headers=_headers(token),
                    ),
                )
                assert off_ok.status_code == 200
                assert off_ok.json()["rp_mode"] is False
                await character.arefresh_from_db()
                assert character.rp_mode is False
    finally:
        await _cleanup(fixtures)


# ---------------------------------------------------------------------------
# POST /character/police-duty (EP-63) & GET /police (EP-74)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_police_duty_toggle_and_police_board_gate():
    fixtures = DashboardFixtures()
    try:
        officer_player = await fixtures.make_member(character_names=["OfficerOne"])
        officer = await officer_player.characters.afirst()
        suspect_player = await fixtures.make_other_player(character_names=["SuspectOne"])
        suspect = await suspect_player.characters.afirst()
        assert officer is not None and suspect is not None

        officer.costume_item_key = "Costume_Police_01"
        officer.criminal_score = 500
        await officer.asave(update_fields=["costume_item_key", "criminal_score"])

        await Wanted.objects.acreate(
            character=suspect, wanted_remaining=360.0, amount=150_000
        )

        token = signed_token(officer_player, member=True)

        with _client() as client:
            # Non-duty non-admin -> GET /police returns 403 forbidden
            denied = await cast(
                Any,
                client.get(
                    f"/police?character_guid={officer.guid}",
                    headers=_headers(token),
                ),
            )
            assert denied.status_code == 403
            assert denied.json() == {"error": "forbidden"}

            # Going on duty with criminal_score > 0 requires confirmation
            with (
                patch.object(MODULE, "is_character_online", AsyncMock(return_value=True)),
                patch.object(
                    MODULE,
                    "get_player_customization",
                    AsyncMock(return_value={"Costume": "Costume_Police_01"}),
                ),
                patch.object(MODULE, "get_players_mod", AsyncMock(return_value=[])),
            ):
                need_confirm = await cast(
                    Any,
                    client.post(
                        "/character/police-duty",
                        json={"character_guid": officer.guid, "on_duty": True},
                        headers=_headers(token),
                    ),
                )
                assert need_confirm.status_code == 409
                assert need_confirm.json()["error"] == "criminal_score_reset_required"
                assert need_confirm.json()["criminal_score"] == 500

                # Confirmed -> activates duty and wipes criminal_score
                with (
                    patch.object(MODULE, "announce", AsyncMock()),
                    patch("amc.police.refresh_player_name", AsyncMock()),
                    patch("amc.no_teleport.sync_no_teleport", AsyncMock()),
                ):
                    on_resp = await cast(
                        Any,
                        client.post(
                            "/character/police-duty",
                            json={
                                "character_guid": officer.guid,
                                "on_duty": True,
                                "confirm_criminal_reset": True,
                            },
                            headers=_headers(token),
                        ),
                    )
                assert on_resp.status_code == 200
                assert on_resp.json() == {"status": "on_duty", "on_duty": True}
                await officer.arefresh_from_db()
                assert officer.criminal_score == 0

            # Now GET /police succeeds and lists the active wanted suspect
            with patch.object(
                MODULE,
                "get_players_mod",
                AsyncMock(return_value=[{"CharacterGuid": suspect.guid}]),
            ):
                board_resp = await cast(
                    Any,
                    client.get(
                        f"/police?character_guid={officer.guid}",
                        headers=_headers(token),
                    ),
                )
            assert board_resp.status_code == 200
            board = board_resp.json()
            assert board["stats"]["on_duty"] is True
            assert len(board["shifts"]) >= 1
            wanted_names = [w["character_name"] for w in board["wanted"]]
            assert "SuspectOne" in wanted_names

            # Go off duty -> GET /police returns 403 forbidden again
            with (
                patch.object(MODULE, "is_character_online", AsyncMock(return_value=False)),
                patch("amc.police.refresh_player_name", AsyncMock()),
                patch("amc.no_teleport.sync_no_teleport", AsyncMock()),
            ):
                off_resp = await cast(
                    Any,
                    client.post(
                        "/character/police-duty",
                        json={"character_guid": officer.guid, "on_duty": False},
                        headers=_headers(token),
                    ),
                )
            assert off_resp.status_code == 200
            assert off_resp.json() == {"status": "off_duty", "on_duty": False}

            denied_after = await cast(
                Any,
                client.get(
                    f"/police?character_guid={officer.guid}",
                    headers=_headers(token),
                ),
            )
            assert denied_after.status_code == 403
            assert denied_after.json() == {"error": "forbidden"}
    finally:
        await _cleanup(fixtures)
