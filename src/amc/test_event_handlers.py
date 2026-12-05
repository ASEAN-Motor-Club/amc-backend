"""Tests for the SSE event handler module (amc.handlers.events)."""

import asyncio
import time
import pytest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from asgiref.sync import sync_to_async
from django.test import TestCase
from django.utils import timezone

from amc.config import UNDERGROUND_CHAMPIONSHIP_NAME
from amc.events import print_results
from amc.factories import ChampionshipFactory, CharacterFactory, PlayerFactory
from amc.handlers import REGISTRY, dispatch
from amc.handlers.events import (
    _upsert_game_event,
    _upsert_game_event_character,
    crosscheck_live_events,
    handle_add_event,
    handle_change_event_state,
    handle_join_event,
    handle_leave_event,
    handle_passed_race_section,
    handle_remove_event,
)
from amc.models import (
    Championship,
    Character,
    GameEvent,
    GameEventCharacter,
    LapSectionTime,
    Player,
    RaceSetup,
    ScheduledEvent,
    TTClass,
)
from amc.webhook import process_events
from amc.webhook_context import EventContext


def _make_ctx(**kwargs):
    """Create an EventContext with sensible defaults for tests."""
    defaults = dict(
        http_client=None,
        http_client_mod=None,
        discord_client=None,
        treasury_balance=100_000,
        is_rp_mode=False,
        used_shortcut=False,
        active_term=None,
    )
    defaults.update(kwargs)
    return EventContext(**defaults)


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------

RACE_SETUP_RAW = {
    "NumLaps": 0,
    "Route": {
        "RouteName": "Test Route",
        "Waypoints": [
            {
                "Location": {"X": -254858.0, "Y": 118884.0, "Z": -19609.0},
                "Rotation": {"X": 0.0, "Y": -0.0, "Z": 0.0, "W": 1.0},
                "Scale3D": {"X": 1.0, "Y": 20.0, "Z": 10.0},
            },
            {
                "Location": {"X": -240477.0, "Y": 99544.0, "Z": -19115.0},
                "Rotation": {"X": 0.0, "Y": -0.0, "Z": 0.0, "W": 1.0},
                "Scale3D": {"X": 1.0, "Y": 20.0, "Z": 10.0},
            },
        ],
    },
    "VehicleKeys": [],
    "EngineKeys": [],
}

EVENT_GUID = "5B11926A45D1869C3AA6309F3F564829"
CHAR_GUID = "E603C74946EFF3F8834C9AAB3D0E3181"
PLAYER_ID = "76561198378447512"


def _make_event_data(state=1, players=None, race_setup_empty=False):
    """Build a full FMTEvent dict as emitted by the C++ ServerAddEvent hook."""
    if players is None:
        players = [
            {
                "CharacterId": {
                    "UniqueNetId": PLAYER_ID,
                    "CharacterGuid": CHAR_GUID,
                },
                "PlayerName": "testplayer",
                "Rank": 0,
                "SectionIndex": -1,
                "Laps": 0,
                "BestLapTime": 0.0,
                "LastSectionTotalTimeSeconds": 0.0,
                "bFinished": False,
                "bDisqualified": False,
                "bWrongVehicle": False,
                "bWrongEngine": False,
                "LapTimes": [],
                "Reward_Money": {"BaseValue": 0},
            }
        ]

    return {
        "EventGuid": EVENT_GUID,
        "EventName": "Test Event",
        "State": state,
        "EventType": 1,
        "OwnerCharacterId": {
            "UniqueNetId": PLAYER_ID,
            "CharacterGuid": CHAR_GUID,
        },
        "RaceSetup": {} if race_setup_empty else RACE_SETUP_RAW,
        "Players": players,
    }


# ---------------------------------------------------------------------------
# Tests: _upsert_game_event
# ---------------------------------------------------------------------------


class UpsertGameEventTests(TestCase):
    async def test_creates_game_event(self):
        event_data = _make_event_data(state=1)
        game_event, transition = await _upsert_game_event(event_data)

        self.assertIsNotNone(game_event)
        self.assertEqual(game_event.guid, EVENT_GUID)
        self.assertEqual(game_event.name, "Test Event")
        self.assertEqual(game_event.state, 1)
        self.assertIsNone(transition)
        self.assertTrue(await GameEvent.objects.filter(guid=EVENT_GUID).aexists())

    async def test_creates_race_setup(self):
        event_data = _make_event_data()
        await _upsert_game_event(event_data)

        race_setup = await RaceSetup.objects.aget(
            config__Route__RouteName="Test Route"
        )
        self.assertEqual(race_setup.config["Route"]["RouteName"], "Test Route")
        self.assertEqual(race_setup.config["NumLaps"], 0)

    async def test_updates_state_with_transition(self):
        event_data = _make_event_data(state=1)
        await _upsert_game_event(event_data)

        event_data["State"] = 2
        game_event, transition = await _upsert_game_event(event_data)

        self.assertEqual(game_event.state, 2)
        self.assertEqual(transition, (1, 2))

    async def test_no_transition_for_same_state(self):
        event_data = _make_event_data(state=1)
        await _upsert_game_event(event_data)

        game_event, transition = await _upsert_game_event(event_data)
        self.assertIsNone(transition)

    async def test_associates_owner_character(self):
        await sync_to_async(CharacterFactory)(
            player__unique_id=int(PLAYER_ID), guid=CHAR_GUID
        )
        event_data = _make_event_data()
        game_event, _ = await _upsert_game_event(event_data)

        self.assertIsNotNone(game_event.owner)
        self.assertEqual(game_event.owner.guid, CHAR_GUID)


# ---------------------------------------------------------------------------
# Tests: _upsert_game_event_character
# ---------------------------------------------------------------------------


class UpsertGameEventCharacterTests(TestCase):
    async def test_creates_game_event_character(self):
        event_data = _make_event_data(state=1)
        game_event, _ = await _upsert_game_event(event_data)

        player_info = event_data["Players"][0]
        gec, _created = await _upsert_game_event_character(game_event, player_info)

        self.assertIsNotNone(gec)
        self.assertEqual(gec.rank, 0)
        self.assertEqual(gec.section_index, -1)
        self.assertFalse(gec.finished)

    async def test_skips_finished_character(self):
        event_data = _make_event_data(state=2)
        game_event, _ = await _upsert_game_event(event_data)

        player_info = event_data["Players"][0]
        player_info["bFinished"] = True
        gec, _created = await _upsert_game_event_character(game_event, player_info)
        self.assertIsNotNone(gec)
        self.assertTrue(gec.finished)

        # Second call should return None (already finished)
        player_info["Rank"] = 1
        result, _created = await _upsert_game_event_character(game_event, player_info)
        self.assertIsNone(result)

    async def test_records_lap_section_time(self):
        event_data = _make_event_data(state=2)
        game_event, _ = await _upsert_game_event(event_data)

        player_info = event_data["Players"][0]
        player_info["SectionIndex"] = 0
        player_info["Laps"] = 1
        player_info["LastSectionTotalTimeSeconds"] = 69.73
        player_info["Rank"] = 1

        gec, _created = await _upsert_game_event_character(game_event, player_info)
        self.assertIsNotNone(gec)

        lst = await LapSectionTime.objects.filter(
            game_event_character=gec
        ).afirst()
        self.assertIsNotNone(lst)
        self.assertEqual(lst.section_index, 0)
        self.assertEqual(lst.total_time_seconds, 69.73)

    async def test_first_section_time_tracking(self):
        event_data = _make_event_data(state=2)
        game_event, _ = await _upsert_game_event(event_data)

        player_info = event_data["Players"][0]
        player_info["SectionIndex"] = 0
        player_info["Laps"] = 1
        player_info["LastSectionTotalTimeSeconds"] = 69.73

        gec, _created = await _upsert_game_event_character(game_event, player_info)
        await gec.arefresh_from_db()
        self.assertEqual(gec.first_section_total_time_seconds, 69.73)

    async def test_first_section_buggy_large_number(self):
        event_data = _make_event_data(state=2)
        game_event, _ = await _upsert_game_event(event_data)

        player_info = event_data["Players"][0]
        player_info["SectionIndex"] = 0
        player_info["Laps"] = 1
        player_info["LastSectionTotalTimeSeconds"] = 99_999_999.0  # buggy value

        gec, _created = await _upsert_game_event_character(game_event, player_info)
        await gec.arefresh_from_db()
        self.assertEqual(gec.first_section_total_time_seconds, 0)

    async def test_start_payload_writes_wrong_flags(self):
        """The state-2 start payload is the game's race-start evaluation —
        its verdict is authoritative (prod: run 1 in a wrong vehicle/engine)."""
        event_data = _make_event_data(state=2)
        player_info = event_data["Players"][0]
        player_info["bWrongVehicle"] = True
        player_info["bWrongEngine"] = True

        game_event, _ = await _upsert_game_event(event_data)
        gec, _created = await _upsert_game_event_character(game_event, player_info)
        await gec.arefresh_from_db()
        self.assertTrue(gec.wrong_vehicle)
        self.assertTrue(gec.wrong_engine)

    async def test_restart_payload_never_writes_wrong_flags(self):
        """Regression (prod 2026-09-06, guid 0EF8F49D…): the state-1 reset
        payload re-sends the game's STICKY prior-run verdict, so a re-run
        after swapping to a legal vehicle was logged with the previous
        run's Wrong Engine/Vehicle flags.  Flags may only be written by
        the state-2 start payload, on create and update alike."""
        # Run 1: started (and flagged) in a wrong vehicle/engine.
        run1_data = _make_event_data(state=2)
        run1_player = run1_data["Players"][0]
        run1_player["bWrongVehicle"] = True
        run1_player["bWrongEngine"] = True
        run1_event, _ = await _upsert_game_event(run1_data)
        run1_gec, _created = await _upsert_game_event_character(run1_event, run1_player)
        await run1_gec.arefresh_from_db()
        self.assertTrue(run1_gec.wrong_vehicle)

        # Restart while still carrying the stale verdict: creates the new
        # run's row + participant but must NOT write the flags.
        restart_data = _make_event_data(state=1, players=[dict(run1_player)])
        run2_event, _ = await _upsert_game_event(restart_data)
        self.assertIsNotNone(run2_event)
        self.assertNotEqual(run2_event.pk, run1_event.pk)
        run2_gec, _created = await _upsert_game_event_character(
            run2_event, restart_data["Players"][0]
        )
        await run2_gec.arefresh_from_db()
        self.assertFalse(run2_gec.wrong_vehicle)
        self.assertFalse(run2_gec.wrong_engine)

        # Run 2 starts in the now-legal vehicle: the fresh state-2
        # evaluation wins, and run 1's verdict is untouched.
        run2_start = _make_event_data(
            state=2,
            players=[dict(run1_player, bWrongVehicle=False, bWrongEngine=False)],
        )
        started_event, _ = await _upsert_game_event(run2_start)
        self.assertEqual(started_event.pk, run2_event.pk)
        await _upsert_game_event_character(started_event, run2_start["Players"][0])
        await run2_gec.arefresh_from_db()
        self.assertFalse(run2_gec.wrong_vehicle)
        self.assertFalse(run2_gec.wrong_engine)
        await run1_gec.arefresh_from_db()
        self.assertTrue(run1_gec.wrong_vehicle)
        self.assertTrue(run1_gec.wrong_engine)

    async def test_snapshot_lap_data_never_written(self):
        """Regression (prod 2026-09-06, guid 80A047D1…): the game's
        per-player LapTimes array ACCUMULATES across re-runs and is never
        cleared game-side (live lobby carried 12-14 entries for a 5-lap
        event), so payload-driven writes contaminated fresh run rows and
        the popup showed L1..L12.  Lap data is reconstruction-only; the
        per-run ``Laps`` counter is still honored."""
        event_data = _make_event_data(state=2)
        game_event, _ = await _upsert_game_event(event_data)

        player_info = event_data["Players"][0]
        player_info["LapTimes"] = [1.0] * 12  # accumulated game-side garbage
        player_info["BestLapTime"] = 9.9
        player_info["Laps"] = 5

        gec, _created = await _upsert_game_event_character(game_event, player_info)
        await gec.arefresh_from_db()
        self.assertEqual(gec.lap_times, [])
        self.assertEqual(gec.best_lap_time, 0)
        self.assertEqual(gec.laps, 5)

        # The update path can't stomp reconstructed laps either.
        gec.lap_times = [7.5]
        await gec.asave(update_fields=["lap_times"])
        await _upsert_game_event_character(game_event, player_info)
        await gec.arefresh_from_db()
        self.assertEqual(gec.lap_times, [7.5])

    async def test_finished_participant_flags_frozen_even_before_row_update(self):
        """A finished player exiting their vehicle must never pick up wrong
        flags — even when the DB row doesn't know they finished yet (the
        payload does): the verdict window closes at bFinished."""
        event_data = _make_event_data(state=2)
        game_event, _ = await _upsert_game_event(event_data)

        player_info = event_data["Players"][0]
        player_info["bWrongVehicle"] = False
        gec, _created = await _upsert_game_event_character(game_event, player_info)
        self.assertFalse(gec.wrong_vehicle)

        # Player finishes; the row isn't marked yet, but the payload says
        # bFinished=True while they're already out of the vehicle.
        player_info["bFinished"] = True
        player_info["bWrongVehicle"] = True
        player_info["bWrongEngine"] = True
        await _upsert_game_event_character(game_event, player_info)

        await gec.arefresh_from_db()
        self.assertTrue(gec.finished)
        self.assertFalse(gec.wrong_vehicle)
        self.assertFalse(gec.wrong_engine)


# ---------------------------------------------------------------------------
# Tests: live reconciliation (ServerJoinEvent + start transition)
# ---------------------------------------------------------------------------


LATE_JOINER_ID = "76561199000000001"
LATE_JOINER_GUID = "AAA1C74946EFF3F8834C9AAB3D0E3181"


def _make_joiner(**overrides):
    player = {
        "CharacterId": {"UniqueNetId": LATE_JOINER_ID, "CharacterGuid": LATE_JOINER_GUID},
        "PlayerName": "latejoiner",
        "Rank": 0,
        "SectionIndex": -1,
        "Laps": 0,
        "BestLapTime": 0.0,
        "LastSectionTotalTimeSeconds": 0.0,
        "bFinished": False,
        "bDisqualified": False,
        "bWrongVehicle": False,
        "bWrongEngine": False,
        "LapTimes": [],
        "Reward_Money": {"BaseValue": 0},
    }
    player.update(overrides)
    return player


@patch("amc.handlers.events.get_event_state", new_callable=AsyncMock)
class JoinEventReconcileTests(TestCase):
    async def test_join_records_player_between_snapshots(self, mock_get_live):
        """Joiners who arrive after the last Add/ChangeEventState snapshot
        were never recorded at all (prod: 3 of 10 lobby members had no
        rows).  The join now reconciles from the mod's live event state."""
        event_data = _make_event_data(state=1)
        game_event, _ = await _upsert_game_event(event_data)

        # Lobby live state: the joiner shows wrong flags purely because
        # they're on foot — lobby values must NOT become flags.
        joiner = _make_joiner(bWrongVehicle=True, bWrongEngine=True, LapTimes=[11.0, 12.0])
        mock_get_live.return_value = dict(event_data, Players=[joiner])

        ctx = _make_ctx(http_client_mod=object())
        result = await handle_join_event(
            {"data": {"EventGuid": EVENT_GUID}}, None, None, ctx
        )
        self.assertEqual(result, (0, 0, 0, 0))

        row = await GameEventCharacter.objects.filter(
            character__player__unique_id=LATE_JOINER_ID
        ).afirst()
        self.assertIsNotNone(row)
        self.assertFalse(row.wrong_vehicle)
        self.assertFalse(row.wrong_engine)
        self.assertEqual(row.lap_times, [])
        mock_get_live.assert_awaited_once()

    async def test_join_during_race_marks_wrong_engine(self, mock_get_live):
        """Prod (freeman's event): a wrong-engine participant was unmarked
        because no snapshot ever carried their verdict.  A join reconcile
        while racing records the game's live evaluation."""
        event_data = _make_event_data(state=2)
        await _upsert_game_event(event_data)

        joiner = _make_joiner(bWrongEngine=True)
        mock_get_live.return_value = dict(event_data, Players=[joiner])

        await handle_join_event({"data": {"EventGuid": EVENT_GUID}}, None, None, _make_ctx(http_client_mod=object()))

        row = await GameEventCharacter.objects.filter(
            character__player__unique_id=LATE_JOINER_ID
        ).afirst()
        self.assertIsNotNone(row)
        self.assertTrue(row.wrong_engine)
        self.assertFalse(row.wrong_vehicle)

    async def test_join_does_not_update_finished_participant(self, mock_get_live):
        """Finished participants stay frozen: they exit the vehicle right
        after completing the course and the live state then reads them as
        wrong (prod lobby: EVERYONE shows wrong while on foot)."""
        event_data = _make_event_data(state=2)
        game_event, _ = await _upsert_game_event(event_data)

        finisher = _make_joiner(bFinished=True)
        gec, _created = await _upsert_game_event_character(game_event, finisher)
        self.assertTrue(gec.finished)

        mock_get_live.return_value = dict(
            event_data, Players=[_make_joiner(bFinished=True, bWrongVehicle=True, bWrongEngine=True)]
        )
        await handle_join_event({"data": {"EventGuid": EVENT_GUID}}, None, None, _make_ctx(http_client_mod=object()))

        await gec.arefresh_from_db()
        self.assertTrue(gec.finished)
        self.assertFalse(gec.wrong_vehicle)
        self.assertFalse(gec.wrong_engine)

    async def test_join_survives_live_fetch_failure(self, mock_get_live):
        mock_get_live.side_effect = Exception("mod unreachable")
        await _upsert_game_event(_make_event_data(state=1))

        result = await handle_join_event(
            {"data": {"EventGuid": EVENT_GUID}}, None, None, _make_ctx(http_client_mod=object())
        )
        self.assertEqual(result, (0, 0, 0, 0))
        # No rows were created for the joiner, and the handler didn't raise.
        self.assertFalse(
            await GameEventCharacter.objects.filter(
                character__player__unique_id=LATE_JOINER_ID
            ).aexists()
        )

    async def test_start_transition_reconciles_omitted_players(self, mock_get_live):
        """The start snapshot can omit mid-countdown joiners entirely; the
        1→2 transition re-syncs from live state so nobody starts
        unrecorded (prod: wrong-engine participant unmarked)."""
        await handle_add_event(
            {"data": {"Event": _make_event_data(state=1, players=[])}},
            None,
            None,
            _make_ctx(http_client_mod=object()),
        )

        start_payload = _make_event_data(state=2, players=[])
        racer = _make_joiner(bWrongEngine=True)
        mock_get_live.return_value = dict(start_payload, Players=[racer])

        await handle_change_event_state(
            {"data": {"Event": start_payload}}, None, None, _make_ctx(http_client_mod=object())
        )

        row = await GameEventCharacter.objects.filter(
            character__player__unique_id=LATE_JOINER_ID
        ).afirst()
        self.assertIsNotNone(row)
        self.assertTrue(row.wrong_engine)

    async def test_start_transition_skips_reconcile_on_state_race(self, mock_get_live):
        """If the live fetch raced a concurrent restart and still reports
        state 1, the reconcile must not create a phantom per-run row."""
        await handle_add_event(
            {"data": {"Event": _make_event_data(state=1, players=[])}},
            None,
            None,
            _make_ctx(http_client_mod=object()),
        )

        start_payload = _make_event_data(state=2, players=[])
        mock_get_live.return_value = dict(start_payload, Players=[_make_joiner()], State=1)

        await handle_change_event_state(
            {"data": {"Event": start_payload}}, None, None, _make_ctx(http_client_mod=object())
        )

        self.assertFalse(
            await GameEventCharacter.objects.filter(
                character__player__unique_id=LATE_JOINER_ID
            ).aexists()
        )
        self.assertEqual(await GameEvent.objects.filter(guid=EVENT_GUID).acount(), 1)


ROSTER_GUID = "DDD1C74946EFF3F8834C9AAB3D0E3181"


def _roster_member(slot, name, **overrides):
    member = _make_joiner(
        CharacterId={
            "UniqueNetId": f"76561199000000{slot:03d}",
            "CharacterGuid": f"{chr(65 + slot)}{ROSTER_GUID[1:]}",
        },
        PlayerName=name,
    )
    member.update(overrides)
    return member


@patch("amc.handlers.events.get_event_state", new_callable=AsyncMock)
class LeaveReconcileTests(TestCase):
    """Events are only joinable while Ready (freeman 2026-09-06): joiners
    AND leavers both happen pre-race, so the roster reconciles prune
    never-raced rows of characters no longer in the event."""

    async def test_leave_prunes_never_raced_participant(self, mock_get_live):
        event_data = _make_event_data(state=1)
        game_event, _ = await _upsert_game_event(event_data)
        stayer = _roster_member(1, "stayer")
        leaver = _roster_member(2, "leaver")
        for member in (stayer, leaver):
            await _upsert_game_event_character(game_event, member)

        # Live roster after the leave: only the stayer remains.
        mock_get_live.return_value = dict(event_data, Players=[stayer])
        await handle_leave_event(
            {"data": {"EventGuid": EVENT_GUID}},
            None,
            None,
            _make_ctx(http_client_mod=object()),
        )

        self.assertFalse(
            await GameEventCharacter.objects.filter(
                game_event=game_event, character__guid=leaver["CharacterId"]["CharacterGuid"]
            ).aexists()
        )
        self.assertTrue(
            await GameEventCharacter.objects.filter(
                game_event=game_event, character__guid=stayer["CharacterId"]["CharacterGuid"]
            ).aexists()
        )

    async def test_leave_never_deletes_raced_or_finished_rows(self, mock_get_live):
        event_data = _make_event_data(state=1)
        game_event, _ = await _upsert_game_event(event_data)
        finisher = _roster_member(3, "finisher", bFinished=True)
        finished_row, _created = await _upsert_game_event_character(game_event, finisher)
        self.assertTrue(finished_row.finished)
        raced_dnf = _roster_member(4, "raceddnf")
        raced_row, _created = await _upsert_game_event_character(game_event, raced_dnf)
        raced_row.laps = 1
        await raced_row.asave(update_fields=["laps"])

        # Both absent from the live roster — but they raced; never delete.
        mock_get_live.return_value = dict(event_data, Players=[])
        await handle_leave_event(
            {"data": {"EventGuid": EVENT_GUID}},
            None,
            None,
            _make_ctx(http_client_mod=object()),
        )

        self.assertTrue(
            await GameEventCharacter.objects.filter(pk=finished_row.pk).aexists()
        )
        self.assertTrue(
            await GameEventCharacter.objects.filter(pk=raced_row.pk).aexists()
        )

    async def test_start_transition_prunes_pre_race_phantoms(self, mock_get_live):
        """A Ready-state joiner whose leave SSE was missed must not enter
        the race roster as a phantom DNF — the start reconcile prunes
        never-raced rows absent from the live roster."""
        await handle_add_event(
            {"data": {"Event": _make_event_data(state=1, players=[])}},
            None,
            None,
            _make_ctx(http_client_mod=object()),
        )
        run_row = (
            await GameEvent.objects.filter(guid=EVENT_GUID)
            .order_by("-start_time")
            .afirst()
        )
        phantom = _roster_member(5, "phantom")
        await _upsert_game_event_character(run_row, phantom)

        racer = _roster_member(6, "racer", bWrongEngine=True)
        start_payload = _make_event_data(state=2, players=[])
        mock_get_live.return_value = dict(start_payload, Players=[racer])
        await handle_change_event_state(
            {"data": {"Event": start_payload}}, None, None, _make_ctx(http_client_mod=object())
        )

        self.assertFalse(
            await GameEventCharacter.objects.filter(
                game_event=run_row, character__guid=phantom["CharacterId"]["CharacterGuid"]
            ).aexists()
        )
        racer_row = await GameEventCharacter.objects.filter(
            game_event=run_row, character__guid=racer["CharacterId"]["CharacterGuid"]
        ).afirst()
        self.assertIsNotNone(racer_row)
        self.assertTrue(racer_row.wrong_engine)

    async def test_malformed_payload_missing_players_prunes_nothing(self, mock_get_live):
        """A truncated live payload without an explicit Players roster must
        not be mistaken for an empty roster — prune nothing, sync nothing
        (freeman: consider edge cases now that we depend on pulling)."""
        event_data = _make_event_data(state=1)
        game_event, _ = await _upsert_game_event(event_data)
        member = _roster_member(7, "innocent")
        await _upsert_game_event_character(game_event, member)

        malformed = dict(event_data)
        del malformed["Players"]
        mock_get_live.return_value = malformed
        await handle_leave_event(
            {"data": {"EventGuid": EVENT_GUID}},
            None,
            None,
            _make_ctx(http_client_mod=object()),
        )

        self.assertTrue(
            await GameEventCharacter.objects.filter(
                game_event=game_event, character__guid=member["CharacterId"]["CharacterGuid"]
            ).aexists()
        )


OTHER_GUID = "AABBCCDDEEFF00112233445566778899"


@patch("amc.handlers.events.get_events", new_callable=AsyncMock)
class CrosscheckTests(TestCase):
    """Ready events reconcile unconditionally from live state (the
    1-year-ago monitor_events semantics); racing events are read-only;
    orphaned rows (guid no longer in a successful live fetch) are closed
    after a staleness grace."""

    def _state_fetch(self, payload):
        """Mock the per-guid fetch the Ready reconcile performs."""
        return patch(
            "amc.handlers.events.get_event_state",
            new_callable=AsyncMock,
            return_value=payload,
        )

    async def test_ignores_finished_and_non_race_events(self, mock_get_live):
        mock_get_live.return_value = [
            dict(_make_event_data(state=3)),
            dict(_make_event_data(state=1), EventType=2),
        ]
        self.assertEqual(await crosscheck_live_events(object()), [])

    async def test_missing_db_row_ready_recovered(self, mock_get_live):
        """Ready lobby with no row (AddEvent SSE lost): the poll recreates
        row + roster from live state."""
        payload = dict(
            _make_event_data(state=1), EventGuid=OTHER_GUID, EventName="Ghost"
        )
        mock_get_live.return_value = [payload]
        with self._state_fetch(payload):
            drift = await crosscheck_live_events(object())
        self.assertEqual(drift, [])
        row = await GameEvent.objects.filter(guid=OTHER_GUID).afirst()
        self.assertIsNotNone(row)
        self.assertTrue(
            await GameEventCharacter.objects.filter(game_event=row).aexists()
        )

    async def test_missing_db_row_racing_report_only(self, mock_get_live):
        """Racing event with no row: reported only — the start reconcile
        owns racing writes, the poll never creates racing rows."""
        mock_get_live.return_value = [
            dict(_make_event_data(state=2), EventGuid=OTHER_GUID, EventName="Ghost")
        ]
        drift = await crosscheck_live_events(object())
        self.assertEqual(len(drift), 1)
        self.assertIn("NO DB ROW", drift[0])
        self.assertEqual(
            await GameEvent.objects.filter(guid=OTHER_GUID).acount(), 0
        )

    async def test_unrecorded_joiner_reconciled(self, mock_get_live):
        """Owner-join case (freeman 2026-09-06): the host is always
        auto-joined and never fires ServerJoinEvent, so the poll is the
        only thing that can record them.  Lobby upserts write no flags —
        the live payload's bWrongVehicle is meaningless while on foot."""
        event_data = _make_event_data(state=1)
        await _upsert_game_event(event_data)
        joiner = _roster_member(8, "invisible", bWrongVehicle=True)
        mock_get_live.return_value = [dict(event_data, Players=[joiner])]
        with self._state_fetch(dict(event_data, Players=[joiner])):
            drift = await crosscheck_live_events(object())
        self.assertEqual(drift, [])
        row = await GameEvent.objects.filter(guid=EVENT_GUID).afirst()
        joiner_row = await GameEventCharacter.objects.filter(
            game_event=row, character__name="invisible"
        ).afirst()
        self.assertIsNotNone(joiner_row)
        self.assertFalse(joiner_row.wrong_vehicle)
        self.assertFalse(joiner_row.wrong_engine)

    async def test_phantom_never_raced_row_pruned(self, mock_get_live):
        event_data = _make_event_data(state=1)
        game_event, _ = await _upsert_game_event(event_data)
        present = _roster_member(9, "present")
        phantom = _roster_member(10, "gone")
        for member in (present, phantom):
            await _upsert_game_event_character(game_event, member)
        mock_get_live.return_value = [dict(event_data, Players=[present])]
        with self._state_fetch(dict(event_data, Players=[present])):
            drift = await crosscheck_live_events(object())
        self.assertEqual(drift, [])
        self.assertFalse(
            await GameEventCharacter.objects.filter(
                game_event=game_event, character__name="gone"
            ).aexists()
        )

    async def test_ready_setup_edit_healed(self, mock_get_live):
        """Setup edits emit no hook — AddEvent is the only payload that
        ever carries setup, so an edited event keeps its stale creation
        snapshot until the poll reconciles (freeman's waypoints case)."""
        event_data = _make_event_data(state=1)
        game_event, _ = await _upsert_game_event(event_data)
        old_hash = game_event.race_setup.hash
        edited = dict(
            event_data,
            RaceSetup={**RACE_SETUP_RAW, "NumLaps": 2},
            Players=[],
        )
        mock_get_live.return_value = [edited]
        with self._state_fetch(edited):
            drift = await crosscheck_live_events(object())
        self.assertEqual(drift, [])
        row = await GameEvent.objects.filter(guid=EVENT_GUID).select_related(
            "race_setup"
        ).afirst()
        self.assertEqual(row.state, 1)
        self.assertNotEqual(row.race_setup.hash, old_hash)
        self.assertEqual(row.race_setup.config["NumLaps"], 2)

    async def test_ready_setup_added_after_empty_add_event(self, mock_get_live):
        """Hand-built events AddEvent with an empty RaceSetup (creator
        draws waypoints afterwards) — the row starts with no setup at all
        and the poll links it once the live setup exists (prod 2026-09-06,
        guid 995216FF…: 'racesetup is empty')."""
        event_data = _make_event_data(state=1, race_setup_empty=True)
        game_event, _ = await _upsert_game_event(event_data)
        self.assertIsNone(game_event.race_setup_id)
        live = _make_event_data(state=1, players=[])
        mock_get_live.return_value = [live]
        with self._state_fetch(live):
            drift = await crosscheck_live_events(object())
        self.assertEqual(drift, [])
        row = await GameEvent.objects.filter(guid=EVENT_GUID).select_related(
            "race_setup"
        ).afirst()
        self.assertIsNotNone(row.race_setup)
        self.assertEqual(row.race_setup.config["Route"]["RouteName"], "Test Route")

    async def test_ready_missing_players_key_not_reconciled(self, mock_get_live):
        """Malformed payload without Players: sync and prune nothing —
        same contract as the leave reconcile (freeman: consider edge cases
        now that we depend on pulling)."""
        event_data = _make_event_data(state=1)
        game_event, _ = await _upsert_game_event(event_data)
        innocent = _roster_member(15, "innocent")
        await _upsert_game_event_character(game_event, innocent)
        malformed = dict(event_data)
        del malformed["Players"]
        mock_get_live.return_value = [malformed]
        with self._state_fetch(malformed):
            drift = await crosscheck_live_events(object())
        self.assertEqual(drift, [])
        self.assertTrue(
            await GameEventCharacter.objects.filter(
                game_event=game_event, character__name="innocent"
            ).aexists()
        )

    async def test_ready_event_went_racing_mid_tick_guard(self, mock_get_live):
        """The list snapshot said Ready but the event went racing before
        the per-guid fetch: require_state=1 rejects it — no lobby row is
        created, and an existing racing row is left untouched (a stale
        snapshot must not close a racing run as finished)."""
        event_data = _make_event_data(state=1)
        racing_row, _ = await _upsert_game_event(dict(event_data, State=2))
        self.assertEqual(racing_row.state, 2)
        mock_get_live.return_value = [event_data]  # stale snapshot: says Ready
        with self._state_fetch(dict(event_data, State=2)):
            drift = await crosscheck_live_events(object())
        self.assertEqual(drift, [])
        row = await GameEvent.objects.filter(guid=EVENT_GUID).afirst()
        self.assertEqual(row.state, 2)

    async def test_raced_dnf_absent_from_roster_not_reported(self, mock_get_live):
        event_data = _make_event_data(state=1)
        game_event, _ = await _upsert_game_event(event_data)
        raced = _roster_member(11, "raceddnf")
        raced_row, _created = await _upsert_game_event_character(game_event, raced)
        raced_row.laps = 2
        await raced_row.asave(update_fields=["laps"])
        live = dict(event_data, Players=[])
        mock_get_live.return_value = [live]
        with self._state_fetch(live):
            drift = await crosscheck_live_events(object())
        self.assertEqual(drift, [])
        self.assertTrue(
            await GameEventCharacter.objects.filter(
                game_event=game_event, character__name="raceddnf"
            ).aexists()
        )

    async def test_flag_drift_racing_reported(self, mock_get_live):
        event_data = _make_event_data(state=2)
        game_event, _ = await _upsert_game_event(event_data)
        racer = _roster_member(12, "racer")
        await _upsert_game_event_character(game_event, racer)
        mock_get_live.return_value = [
            dict(event_data, Players=[dict(racer, bWrongEngine=True)])
        ]
        drift = await crosscheck_live_events(object())
        self.assertEqual(len(drift), 1)
        self.assertIn("flag drift", drift[0])
        self.assertIn("wrong_engine live=True db=False", drift[0])

    async def test_finished_racer_flag_drift_not_reported(self, mock_get_live):
        event_data = _make_event_data(state=2)
        game_event, _ = await _upsert_game_event(event_data)
        finisher = _roster_member(13, "finisher")
        await _upsert_game_event_character(game_event, finisher)
        mock_get_live.return_value = [
            dict(event_data, Players=[dict(finisher, bFinished=True, bWrongVehicle=True)])
        ]
        self.assertEqual(await crosscheck_live_events(object()), [])

    async def test_lobby_flags_not_compared(self, mock_get_live):
        event_data = _make_event_data(state=1)
        game_event, _ = await _upsert_game_event(event_data)
        on_foot = _roster_member(14, "onfoot")
        await _upsert_game_event_character(game_event, on_foot)
        live = dict(
            event_data, Players=[dict(on_foot, bWrongVehicle=True, bWrongEngine=True)]
        )
        mock_get_live.return_value = [live]
        with self._state_fetch(live):
            drift = await crosscheck_live_events(object())
        self.assertEqual(drift, [])
        row = await GameEventCharacter.objects.filter(
            game_event=game_event, character__name="onfoot"
        ).afirst()
        self.assertFalse(row.wrong_vehicle)
        self.assertFalse(row.wrong_engine)

    async def test_state_drift_reported(self, mock_get_live):
        event_data = _make_event_data(state=1)
        await _upsert_game_event(event_data)
        mock_get_live.return_value = [dict(event_data, State=2, Players=[])]
        drift = await crosscheck_live_events(object())
        self.assertEqual(len(drift), 1)
        self.assertIn("state drift db=1 live=2", drift[0])

    async def test_fetch_failure_throttled_and_empty(self, mock_get_live):
        mock_get_live.side_effect = Exception("mod down")
        self.assertEqual(await crosscheck_live_events(object()), [])
        self.assertEqual(await crosscheck_live_events(object()), [])

    async def test_orphaned_racing_row_reaped_after_grace(self, mock_get_live):
        """Vanish-reap: the game deletes events silently (restart /
        rotation) and no hook fires — a DB row still Ready/Racing whose
        guid is no longer in a SUCCESSFUL /events fetch is orphaned and
        would sit at state=2 forever, re-applying its participants'
        suspect badge every 30 s suspect tick (hidra 2026-09-30). Close
        it as finished once it is stale beyond the grace."""
        event_data = _make_event_data(state=2)
        orphan, _ = await _upsert_game_event(event_data)
        await GameEvent.objects.filter(pk=orphan.pk).aupdate(
            last_updated=timezone.now() - timedelta(minutes=11)
        )
        mock_get_live.return_value = []  # fetch succeeded; event gone
        drift = await crosscheck_live_events(object())
        self.assertEqual(drift, [])
        row = await GameEvent.objects.aget(pk=orphan.pk)
        self.assertEqual(row.state, 3)

    async def test_orphaned_racing_row_within_grace_not_reaped(self, mock_get_live):
        """Grace guard: a row stale less than the reap window stays open —
        a momentary /events gap mid-run must not close a racing run."""
        event_data = _make_event_data(state=2)
        orphan, _ = await _upsert_game_event(event_data)
        await GameEvent.objects.filter(pk=orphan.pk).aupdate(
            last_updated=timezone.now() - timedelta(minutes=2)
        )
        mock_get_live.return_value = []
        drift = await crosscheck_live_events(object())
        self.assertEqual(drift, [])
        row = await GameEvent.objects.aget(pk=orphan.pk)
        self.assertEqual(row.state, 2)

    async def test_live_racing_row_never_reaped(self, mock_get_live):
        """A guid present in the live payload is never reaped, no matter
        how old its last_updated is (racing rows are only saved on the
        start transition, so their last_updated ages legitimately)."""
        event_data = _make_event_data(state=2)
        racing, _ = await _upsert_game_event(event_data)
        await GameEvent.objects.filter(pk=racing.pk).aupdate(
            last_updated=timezone.now() - timedelta(hours=2)
        )
        mock_get_live.return_value = [event_data]
        await crosscheck_live_events(object())
        row = await GameEvent.objects.aget(pk=racing.pk)
        self.assertEqual(row.state, 2)


# ---------------------------------------------------------------------------
# Tests: dispatch to event handlers
# ---------------------------------------------------------------------------


@patch("amc.webhook.get_rp_mode", new_callable=AsyncMock)
@patch("amc.webhook.get_treasury_fund_balance", new_callable=AsyncMock)
class EventDispatchTests(TestCase):
    async def test_server_add_event_dispatch(self, mock_get_treasury, mock_get_rp_mode):
        mock_get_rp_mode.return_value = False
        mock_get_treasury.return_value = 100_000

        player = await sync_to_async(PlayerFactory)()
        character = await sync_to_async(CharacterFactory)(
            player=player, guid=CHAR_GUID
        )

        event = {
            "hook": "ServerAddEvent",
            "timestamp": int(time.time()),
            "data": {
                "CharacterGuid": str(character.guid),
                "Event": _make_event_data(state=1),
            },
        }
        ctx = _make_ctx()
        base_pay, subsidy, contract_pay, clawback = await dispatch(
            "ServerAddEvent", event, player, character, ctx
        )

        self.assertEqual(base_pay, 0)
        self.assertEqual(subsidy, 0)
        self.assertTrue(await GameEvent.objects.filter(guid=EVENT_GUID).aexists())

    async def test_server_change_event_state_dispatch(
        self, mock_get_treasury, mock_get_rp_mode
    ):
        mock_get_rp_mode.return_value = False
        mock_get_treasury.return_value = 100_000

        player = await sync_to_async(PlayerFactory)()
        character = await sync_to_async(CharacterFactory)(
            player=player, guid=CHAR_GUID
        )

        # Create initial event
        event_data = _make_event_data(state=1)
        await _upsert_game_event(event_data)

        # Change state to 2
        event_data["State"] = 2
        event = {
            "hook": "ServerChangeEventState",
            "timestamp": int(time.time()),
            "data": {
                "CharacterGuid": str(character.guid),
                "Event": event_data,
            },
        }
        ctx = _make_ctx()
        base_pay, subsidy, contract_pay, clawback = await dispatch(
            "ServerChangeEventState", event, player, character, ctx
        )

        self.assertEqual(base_pay, 0)
        ge = await GameEvent.objects.aget(guid=EVENT_GUID)
        self.assertEqual(ge.state, 2)

    async def test_server_passed_race_section_dispatch(
        self, mock_get_treasury, mock_get_rp_mode
    ):
        mock_get_rp_mode.return_value = False
        mock_get_treasury.return_value = 100_000

        player = await sync_to_async(PlayerFactory)()
        character = await sync_to_async(CharacterFactory)(
            player=player, guid=CHAR_GUID
        )

        # Create event + character
        event_data = _make_event_data(state=2)
        game_event, _ = await _upsert_game_event(event_data)
        await _upsert_game_event_character(game_event, event_data["Players"][0])

        event = {
            "hook": "ServerPassedRaceSection",
            "timestamp": int(time.time()),
            "data": {
                "CharacterGuid": str(character.guid),
                "EventGuid": EVENT_GUID,
                "SectionIndex": 0,
                "TotalTimeSeconds": 69.73,
                "LaptimeSeconds": 69.73,
            },
        }
        ctx = _make_ctx()
        base_pay, subsidy, contract_pay, clawback = await dispatch(
            "ServerPassedRaceSection", event, player, character, ctx
        )

        self.assertEqual(base_pay, 0)
        gec = await GameEventCharacter.objects.filter(
            game_event=game_event, character=character
        ).afirst()
        self.assertIsNotNone(gec)
        self.assertEqual(gec.section_index, 0)
        self.assertEqual(gec.last_section_total_time_seconds, 69.73)

    async def test_server_passed_race_section_creates_lap_time(
        self, mock_get_treasury, mock_get_rp_mode
    ):
        mock_get_rp_mode.return_value = False
        mock_get_treasury.return_value = 100_000

        player = await sync_to_async(PlayerFactory)()
        character = await sync_to_async(CharacterFactory)(
            player=player, guid=CHAR_GUID
        )

        event_data = _make_event_data(state=2)
        game_event, _ = await _upsert_game_event(event_data)

        player_info = event_data["Players"][0]
        player_info["SectionIndex"] = 0
        player_info["Laps"] = 1
        gec, _created = await _upsert_game_event_character(game_event, player_info)

        event = {
            "hook": "ServerPassedRaceSection",
            "timestamp": int(time.time()),
            "data": {
                "CharacterGuid": str(character.guid),
                "EventGuid": EVENT_GUID,
                "SectionIndex": 1,
                "TotalTimeSeconds": 142.5,
                "LaptimeSeconds": 72.77,
            },
        }
        ctx = _make_ctx()
        await dispatch("ServerPassedRaceSection", event, player, character, ctx)

        lst = await LapSectionTime.objects.filter(
            game_event_character=gec, section_index=1
        ).afirst()
        self.assertIsNotNone(lst)
        self.assertEqual(lst.total_time_seconds, 142.5)

    async def test_multi_lap_natural_finish_on_final_s0(
        self, mock_get_treasury, mock_get_rp_mode
    ):
        """A 2-lap route finishes on the S0 crossing that completes the
        final lap (live-observed 2026-09-05: both laps drove, LapTimes
        recorded, finished stayed False forever)."""
        mock_get_rp_mode.return_value = False
        mock_get_treasury.return_value = 100_000

        player = await sync_to_async(PlayerFactory)()
        character = await sync_to_async(CharacterFactory)(
            player=player, guid=CHAR_GUID
        )

        event_data = _make_event_data(state=2)
        event_data["RaceSetup"] = {**RACE_SETUP_RAW, "NumLaps": 2}
        game_event, _ = await _upsert_game_event(event_data)
        await _upsert_game_event_character(game_event, event_data["Players"][0])

        ctx = _make_ctx()

        async def cross(section, total, laptime):
            event = {
                "hook": "ServerPassedRaceSection",
                "timestamp": int(time.time()),
                "data": {
                    "CharacterGuid": str(character.guid),
                    "EventGuid": EVENT_GUID,
                    "SectionIndex": section,
                    "TotalTimeSeconds": total,
                    "LaptimeSeconds": laptime,
                },
            }
            await dispatch("ServerPassedRaceSection", event, player, character, ctx)

        # Start line: sentinel LaptimeSeconds (boot time) is rejected as a lap
        await cross(0, 1.08, 2241.17)
        # Lap 1
        await cross(1, 3.72, 2.63)
        await cross(2, 6.52, 2.80)
        await cross(3, 8.20, 1.68)
        await cross(0, 12.42, 11.33)
        gec = await GameEventCharacter.objects.filter(
            game_event=game_event, character=character
        ).afirst()
        self.assertFalse(gec.finished)

        # Lap 2 completes -> natural finish
        await cross(1, 14.33, 1.92)
        await cross(2, 16.90, 2.57)
        await cross(3, 18.47, 1.57)
        await cross(0, 21.97, 9.55)

        gec = await GameEventCharacter.objects.filter(
            game_event=game_event, character=character
        ).afirst()
        self.assertTrue(gec.finished)
        # laps = 1 in-progress marker + 2 completed laps
        self.assertEqual(gec.laps, 3)
        self.assertEqual(gec.best_lap_time, 9.55)

    async def test_zero_lap_event_does_not_finish_on_s0(
        self, mock_get_treasury, mock_get_rp_mode
    ):
        mock_get_rp_mode.return_value = False
        mock_get_treasury.return_value = 100_000

        player = await sync_to_async(PlayerFactory)()
        character = await sync_to_async(CharacterFactory)(
            player=player, guid=CHAR_GUID
        )

        event_data = _make_event_data(state=2)  # RACE_SETUP_RAW NumLaps=0
        game_event, _ = await _upsert_game_event(event_data)
        await _upsert_game_event_character(game_event, event_data["Players"][0])

        event = {
            "hook": "ServerPassedRaceSection",
            "timestamp": int(time.time()),
            "data": {
                "CharacterGuid": str(character.guid),
                "EventGuid": EVENT_GUID,
                "SectionIndex": 0,
                "TotalTimeSeconds": 69.73,
                "LaptimeSeconds": 69.73,
            },
        }
        ctx = _make_ctx()
        await dispatch("ServerPassedRaceSection", event, player, character, ctx)

        gec = await GameEventCharacter.objects.filter(
            game_event=game_event, character=character
        ).afirst()
        self.assertFalse(gec.finished)

    async def test_backend_finish_when_all_participants_finished(
        self, mock_get_treasury, mock_get_rp_mode
    ):
        """The game never announces completion — when the section stream
        says every participant finished, the backend performs the finish:
        state 3 + results popup + EXP (freeman 2026-09-05)."""
        mock_get_rp_mode.return_value = False
        mock_get_treasury.return_value = 100_000

        player = await sync_to_async(PlayerFactory)()
        character = await sync_to_async(CharacterFactory)(
            player=player, guid=CHAR_GUID
        )

        event_data = _make_event_data(state=2)
        event_data["RaceSetup"] = {**RACE_SETUP_RAW, "NumLaps": 2}
        game_event, _ = await _upsert_game_event(event_data)
        await _upsert_game_event_character(game_event, event_data["Players"][0])

        ctx = _make_ctx()

        async def cross(section, total, laptime):
            event = {
                "hook": "ServerPassedRaceSection",
                "timestamp": int(time.time()),
                "data": {
                    "CharacterGuid": str(character.guid),
                    "EventGuid": EVENT_GUID,
                    "SectionIndex": section,
                    "TotalTimeSeconds": total,
                    "LaptimeSeconds": laptime,
                },
            }
            await dispatch("ServerPassedRaceSection", event, player, character, ctx)

        with patch(
            "amc.handlers.events._show_finish_results", new_callable=AsyncMock
        ) as mock_popup, patch(
            "amc.handlers.events._reward_event_exp", new_callable=AsyncMock
        ) as mock_exp, patch(
            "amc.handlers.events.delay", new=lambda coro, seconds: coro
        ), patch(
            "amc.handlers.events._throttled_update_embed", new_callable=AsyncMock
        ):
            # Start line + lap 1 (not finished yet).
            await cross(0, 1.08, 2241.17)
            await cross(1, 3.72, 2.63)
            await cross(0, 12.42, 11.33)
            await game_event.arefresh_from_db()
            self.assertEqual(game_event.state, 2)
            mock_popup.assert_not_awaited()

            # Lap 2 completes -> all participants finished -> backend finish.
            await cross(1, 14.33, 1.92)
            await cross(0, 21.97, 9.55)
            # Let the scheduled _maybe_finish_event task (and its nested
            # popup/EXP tasks) run to completion.
            pending = [
                t for t in asyncio.all_tasks() if t is not asyncio.current_task()
            ]
            if pending:
                await asyncio.wait_for(
                    asyncio.gather(*pending, return_exceptions=True), timeout=2
                )

        await game_event.arefresh_from_db()
        self.assertEqual(game_event.state, 3)
        mock_popup.assert_awaited_once()
        mock_exp.assert_awaited_once()

    async def test_backend_finish_waits_for_all_participants(
        self, mock_get_treasury, mock_get_rp_mode
    ):
        """A participant who has not finished blocks the backend finish."""
        mock_get_rp_mode.return_value = False
        mock_get_treasury.return_value = 100_000

        player = await sync_to_async(PlayerFactory)()
        character = await sync_to_async(CharacterFactory)(
            player=player, guid=CHAR_GUID
        )
        other = await sync_to_async(CharacterFactory)(player=player)

        event_data = _make_event_data(state=2)
        event_data["RaceSetup"] = {**RACE_SETUP_RAW, "NumLaps": 1}
        game_event, _ = await _upsert_game_event(event_data)
        await _upsert_game_event_character(game_event, event_data["Players"][0])
        # A second participant who never completes (valid GEC via the upsert
        # helper — the model requires rank etc.).
        other_info = {
            "CharacterId": {
                "UniqueNetId": "76561190000000001",
                "CharacterGuid": str(other.guid),
            },
            "PlayerName": "other",
        }
        await _upsert_game_event_character(game_event, other_info)

        ctx = _make_ctx()
        event = {
            "hook": "ServerPassedRaceSection",
            "timestamp": int(time.time()),
            "data": {
                "CharacterGuid": str(character.guid),
                "EventGuid": EVENT_GUID,
                "SectionIndex": 0,
                "TotalTimeSeconds": 10.0,
                "LaptimeSeconds": 10.0,
            },
        }
        with patch(
            "amc.handlers.events._show_finish_results", new_callable=AsyncMock
        ) as mock_popup, patch(
            "amc.handlers.events.delay", new=lambda coro, seconds: coro
        ):
            # First S0 = start marker; second S0 completes lap 1 -> finished.
            await dispatch("ServerPassedRaceSection", event, player, character, ctx)
            event["data"]["TotalTimeSeconds"] = 20.0
            event["data"]["LaptimeSeconds"] = 10.0
            await dispatch("ServerPassedRaceSection", event, player, character, ctx)

        await game_event.arefresh_from_db()
        self.assertEqual(game_event.state, 2)  # other participant still racing
        mock_popup.assert_not_awaited()

    async def test_remove_event_noop(self, mock_get_treasury, mock_get_rp_mode):
        mock_get_rp_mode.return_value = False
        mock_get_treasury.return_value = 100_000

        player = await sync_to_async(PlayerFactory)()
        character = await sync_to_async(CharacterFactory)(player=player)

        event = {
            "hook": "ServerRemoveEvent",
            "timestamp": int(time.time()),
            "data": {
                "CharacterGuid": str(character.guid),
                "EventGuid": EVENT_GUID,
            },
        }
        ctx = _make_ctx()
        base_pay, _, _, _ = await dispatch(
            "ServerRemoveEvent", event, player, character, ctx
        )
        self.assertEqual(base_pay, 0)

    async def test_join_event_noop(self, mock_get_treasury, mock_get_rp_mode):
        mock_get_rp_mode.return_value = False
        mock_get_treasury.return_value = 100_000

        player = await sync_to_async(PlayerFactory)()
        character = await sync_to_async(CharacterFactory)(player=player)

        event = {
            "hook": "ServerJoinEvent",
            "timestamp": int(time.time()),
            "data": {
                "CharacterGuid": str(character.guid),
                "EventGuid": EVENT_GUID,
            },
        }
        ctx = _make_ctx()
        base_pay, _, _, _ = await dispatch(
            "ServerJoinEvent", event, player, character, ctx
        )
        self.assertEqual(base_pay, 0)

    async def test_leave_event_noop(self, mock_get_treasury, mock_get_rp_mode):
        mock_get_rp_mode.return_value = False
        mock_get_treasury.return_value = 100_000

        player = await sync_to_async(PlayerFactory)()
        character = await sync_to_async(CharacterFactory)(player=player)

        event = {
            "hook": "ServerLeaveEvent",
            "timestamp": int(time.time()),
            "data": {
                "CharacterGuid": str(character.guid),
                "EventGuid": EVENT_GUID,
            },
        }
        ctx = _make_ctx()
        base_pay, _, _, _ = await dispatch(
            "ServerLeaveEvent", event, player, character, ctx
        )
        self.assertEqual(base_pay, 0)


# ---------------------------------------------------------------------------
# Integration: full event lifecycle via SSE
# ---------------------------------------------------------------------------


@patch("amc.webhook.get_rp_mode", new_callable=AsyncMock)
@patch("amc.webhook.get_treasury_fund_balance", new_callable=AsyncMock)
class EventLifecycleTests(TestCase):
    async def test_add_then_state_change_then_section(
        self, mock_get_treasury, mock_get_rp_mode
    ):
        """Simulate: AddEvent(state=1) → ChangeState(2) → PassedRaceSection → ChangeState(3)."""
        mock_get_rp_mode.return_value = False
        mock_get_treasury.return_value = 100_000

        player = await sync_to_async(PlayerFactory)()
        character = await sync_to_async(CharacterFactory)(
            player=player, guid=CHAR_GUID
        )
        ctx = _make_ctx()

        # 1. AddEvent (state=1, Ready)
        event_data = _make_event_data(state=1)
        event = {
            "hook": "ServerAddEvent",
            "timestamp": int(time.time()),
            "data": {"CharacterGuid": str(character.guid), "Event": event_data},
        }
        await dispatch("ServerAddEvent", event, player, character, ctx)

        ge = await GameEvent.objects.aget(guid=EVENT_GUID)
        self.assertEqual(ge.state, 1)

        # 2. ChangeState to 2 (In Progress)
        event_data["State"] = 2
        event["hook"] = "ServerChangeEventState"
        event["data"]["Event"] = event_data
        await dispatch("ServerChangeEventState", event, player, character, ctx)

        await ge.arefresh_from_db()
        self.assertEqual(ge.state, 2)

        # 3. PassedRaceSection (first section)
        section_event = {
            "hook": "ServerPassedRaceSection",
            "timestamp": int(time.time()),
            "data": {
                "CharacterGuid": str(character.guid),
                "EventGuid": EVENT_GUID,
                "SectionIndex": 0,
                "TotalTimeSeconds": 69.73,
                "LaptimeSeconds": 69.73,
            },
        }
        await dispatch(
            "ServerPassedRaceSection", section_event, player, character, ctx
        )

        gec = await GameEventCharacter.objects.filter(
            game_event__guid=EVENT_GUID, character=character
        ).afirst()
        self.assertEqual(gec.section_index, 0)
        self.assertEqual(gec.last_section_total_time_seconds, 69.73)
        self.assertEqual(gec.first_section_total_time_seconds, 69.73)

        # 4. PassedRaceSection (second section)
        section_event["data"]["SectionIndex"] = 1
        section_event["data"]["TotalTimeSeconds"] = 142.5
        await dispatch(
            "ServerPassedRaceSection", section_event, player, character, ctx
        )

        await gec.arefresh_from_db()
        self.assertEqual(gec.section_index, 1)
        self.assertEqual(gec.last_section_total_time_seconds, 142.5)

        # 5. ChangeState to 3 (Finished)
        event_data["State"] = 3
        event_data["Players"][0]["bFinished"] = True
        event_data["Players"][0]["SectionIndex"] = 1
        event_data["Players"][0]["Laps"] = 1
        event_data["Players"][0]["LastSectionTotalTimeSeconds"] = 142.5
        event["data"]["Event"] = event_data
        await dispatch("ServerChangeEventState", event, player, character, ctx)

        await ge.arefresh_from_db()
        self.assertEqual(ge.state, 3)


# ---------------------------------------------------------------------------
# Tests: scheduled-event association (time-trial and non-time-trial)
# ---------------------------------------------------------------------------


class ScheduledEventAssociationTests(TestCase):
    async def _make_scheduled_event(
        self, time_trial: bool, started_minutes_ago: int, ends_in_minutes: int
    ) -> ScheduledEvent:
        race_setup, _ = await RaceSetup.objects.aget_or_create(
            hash=RaceSetup.calculate_hash(RACE_SETUP_RAW),
            defaults={"config": RACE_SETUP_RAW, "name": "Test Route"},
        )
        now = timezone.now()
        return await ScheduledEvent.objects.acreate(
            name="Scheduled Race",
            start_time=now - timedelta(minutes=started_minutes_ago),
            end_time=now + timedelta(minutes=ends_in_minutes),
            time_trial=time_trial,
            race_setup=race_setup,
        )

    async def test_associates_nontt_scheduled_event(self):
        scheduled_event = await self._make_scheduled_event(
            time_trial=False, started_minutes_ago=30, ends_in_minutes=30
        )
        event_data = _make_event_data(state=1)
        game_event, _ = await _upsert_game_event(event_data)
        await game_event.arefresh_from_db()

        self.assertEqual(game_event.scheduled_event_id, scheduled_event.id)

    async def test_associates_tt_scheduled_event_unchanged(self):
        scheduled_event = await self._make_scheduled_event(
            time_trial=True, started_minutes_ago=30, ends_in_minutes=30
        )
        event_data = _make_event_data(state=1)
        game_event, _ = await _upsert_game_event(event_data)
        await game_event.arefresh_from_db()

        self.assertEqual(game_event.scheduled_event_id, scheduled_event.id)

    async def test_no_association_after_window(self):
        # Player-created event (owner resolves) outside any SE window:
        # no SE link — a rogue setup copy must not inherit an SE's results.
        await self._make_scheduled_event(
            time_trial=False, started_minutes_ago=120, ends_in_minutes=-60
        )
        await sync_to_async(CharacterFactory)(
            player__unique_id=int(PLAYER_ID), guid=CHAR_GUID
        )
        event_data = _make_event_data(state=1)
        game_event, _ = await _upsert_game_event(event_data)
        await game_event.arefresh_from_db()

        self.assertIsNone(game_event.scheduled_event_id)

    async def test_event_outside_window_stays_unlinked(self):
        # B2 (Yuuka 2026-10-03): SE association is WINDOW MATCH ONLY — the
        # owner-less out-of-window fallback is removed (no auto-poster
        # exists anymore). A posted event outside every window gets no SE.
        scheduled_event = await self._make_scheduled_event(
            time_trial=False, started_minutes_ago=120, ends_in_minutes=-60
        )
        event_data = _make_event_data(state=1, players=[])
        game_event, _ = await _upsert_game_event(event_data)
        await game_event.arefresh_from_db()

        self.assertIsNone(game_event.scheduled_event_id)
        self.assertIsNotNone(scheduled_event.id)  # sanity: the SE exists


# ---------------------------------------------------------------------------
# Tests: finish results popup (2→3 transition)
# ---------------------------------------------------------------------------


class LapBreakdownTests(TestCase):
    """print_results per-lap breakdown (pure formatting, no DB rows)."""

    @staticmethod
    def _participant(name, lap_times=None, net_time=120.0, finished=True):
        from types import SimpleNamespace

        return SimpleNamespace(
            character=SimpleNamespace(name=name, guid="G" * 32),
            net_time=net_time,
            finished=finished,
            wrong_engine=False,
            wrong_vehicle=False,
            best_lap_time=min(lap_times) if lap_times else 0,
            lap_times=list(lap_times or []),
        )

    def test_breakdown_rows_with_best_delta_and_position(self):
        p1 = self._participant("yuyou", [19.44, 17.99, 18.24])
        p2 = self._participant("freeman", [20.10, 18.55, 18.90])
        text = print_results([p1, p2])

        self.assertIn("<Title>Lap breakdown</>", text)
        # Row format: lap, lap time, delta to own best (BEST on fastest),
        # in-lap position among all participants' same-index laps.
        self.assertIn("  L1     19.440s     +1.450  P1", text)
        self.assertIn("  L2     17.990s       BEST  P1", text)
        self.assertIn("  L1     20.100s     +1.550  P2", text)
        self.assertIn("  L2     18.550s       BEST  P2", text)
        self.assertIn("  L3     18.900s     +0.350  P2", text)

    def test_breakdown_omitted_when_no_laps(self):
        p = self._participant("sprinter", [])
        text = print_results([p])
        self.assertNotIn("Lap breakdown", text)
        self.assertIn("#01: ", text)  # legacy results layout unchanged

    def test_breakdown_skips_sentinel_and_excludes_lapless(self):
        p1 = self._participant("yuyou", [6329.98, 17.99])
        p2 = self._participant("noLaps", [])
        text = print_results([p1, p2])

        self.assertNotIn("6329", text)  # boot-age sentinel never rendered
        self.assertIn("  L1     17.990s       BEST", text)
        # noLaps appears only in the results table, not the breakdown.
        self.assertEqual(text.count("noLaps"), 1)
        self.assertEqual(text.count("yuyou"), 2)

    def test_single_participant_rows_have_no_position(self):
        p = self._participant("solo", [11.32, 9.54])
        text = print_results([p])
        self.assertIn("  L1     11.320s     +1.780", text)
        self.assertIn("  L2      9.540s       BEST", text)
        self.assertNotIn("  P1", text)  # no in-lap position for solo runs


async def _wait_for(predicate, timeout=10.0, interval=0.01):
    """Poll ``predicate`` until true or ``timeout`` elapses.

    Deterministic replacement for a fixed ``asyncio.sleep`` that has to cover a
    DB round-trip: the work happens in a thread pool, so its latency scales with
    host load and a fixed sleep is a flake waiting to happen.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return False


class FinishResultsPopupTests(TestCase):
    @patch("amc.handlers.events.delay", new=lambda coro, seconds: coro)
    async def test_finish_schedules_results_popup(self):
        await sync_to_async(CharacterFactory)(
            player__unique_id=int(PLAYER_ID), guid=CHAR_GUID
        )

        event_data = _make_event_data(state=2)
        game_event, _ = await _upsert_game_event(event_data)
        await _upsert_game_event_character(game_event, event_data["Players"][0])

        event_data["State"] = 3
        event = {
            "hook": "ServerChangeEventState",
            "timestamp": int(time.time()),
            "data": {
                "CharacterGuid": CHAR_GUID,
                "Event": event_data,
            },
        }
        ctx = _make_ctx(http_client_mod=AsyncMock())

        with patch(
            "amc.handlers.events.show_results_popup", new=AsyncMock()
        ) as mock_popup:
            await handle_change_event_state(event, None, None, ctx)
            # The popup task re-reads the participants through the async ORM
            # before calling show_results_popup, so a fixed sleep races the DB
            # round-trip and flakes on a loaded machine (seen on a 16-minute
            # full-suite run under a parallel nix deploy). Wait for the call.
            await _wait_for(lambda: mock_popup.await_count, timeout=10.0)

        mock_popup.assert_awaited_once()
        args = mock_popup.await_args.args
        self.assertEqual(args[0], ctx.http_client_mod)
        self.assertEqual(len(args[1]), 1)  # the one participant

    @patch("amc.handlers.events.delay", new=lambda coro, seconds: coro)
    async def test_no_popup_without_finish_transition(self):
        await _upsert_game_event(_make_event_data(state=1))

        event_data = _make_event_data(state=2)  # 1→2, not a finish
        event = {
            "hook": "ServerChangeEventState",
            "timestamp": int(time.time()),
            "data": {
                "CharacterGuid": CHAR_GUID,
                "Event": event_data,
            },
        }
        ctx = _make_ctx(http_client_mod=AsyncMock())

        with patch(
            "amc.handlers.events.show_results_popup", new=AsyncMock()
        ) as mock_popup:
            await handle_change_event_state(event, None, None, ctx)
            await asyncio.sleep(0.05)

        mock_popup.assert_not_awaited()


# ---------------------------------------------------------------------------
# Tests: per-run row resolution + natural finish detection
#
# The game keeps ONE event guid across re-runs (it resets the event to state 1
# between runs), so the backend stores one GameEvent row per run.  Every guid
# lookup must therefore resolve to the LATEST row, and a natural finish (which
# never arrives as a ChangeEventState(3) SSE event — it is a server-internal
# transition) must be derived from the last section crossing.
# ---------------------------------------------------------------------------


class RunRowResolutionTests(TestCase):
    RUN_GUID = "AAAA1111BBBB2222CCCC3333DDDD4444"

    def _section_event(self, section_index, total_time):
        return {
            "hook": "ServerPassedRaceSection",
            "timestamp": int(time.time()),
            "data": {
                "CharacterGuid": CHAR_GUID,
                "EventGuid": self.RUN_GUID,
                "SectionIndex": section_index,
                "TotalTimeSeconds": total_time,
                "LaptimeSeconds": total_time,
            },
        }

    async def _make_two_run_rows(self):
        """Simulate two runs of one game event: run 1 created + started
        (state 2), then the game resets the event to state 1 → a second
        GameEvent row is created for run 2."""
        event_data = _make_event_data(state=1)
        event_data["EventGuid"] = self.RUN_GUID
        run1, _ = await _upsert_game_event(event_data)

        event_data["State"] = 2
        run1, _ = await _upsert_game_event(event_data)

        event_data["State"] = 1  # game reset between runs → new row
        run2, _ = await _upsert_game_event(event_data)
        self.assertNotEqual(run1.pk, run2.pk)

        # Deterministic start_time ordering (auto_now_add resolution).
        await GameEvent.objects.filter(pk=run1.pk).aupdate(
            start_time=timezone.now() - timedelta(minutes=5)
        )

        for run in (run1, run2):
            await _upsert_game_event_character(run, event_data["Players"][0])
        return run1, run2

    async def test_section_events_target_latest_run_row(self):
        run1, run2 = await self._make_two_run_rows()
        ctx = _make_ctx()

        await handle_passed_race_section(
            self._section_event(0, 12.5), None, None, ctx
        )

        gec2 = await GameEventCharacter.objects.filter(game_event=run2).afirst()
        await gec2.arefresh_from_db()
        self.assertEqual(gec2.section_index, 0)
        self.assertEqual(gec2.last_section_total_time_seconds, 12.5)

        # The stale run-1 row must stay untouched.
        gec1 = await GameEventCharacter.objects.filter(game_event=run1).afirst()
        await gec1.arefresh_from_db()
        self.assertEqual(gec1.section_index, -1)
        self.assertEqual(gec1.last_section_total_time_seconds, 0)

    async def test_natural_finish_marks_participant_finished(self):
        """Last section of a single-lap route (NumLaps=0, 2 waypoints → last
        index 1) ⇒ participant finished=True, and since the game never
        announces completion the backend performs the finish itself: state
        3 + results popup + EXP (freeman 2026-09-05)."""
        event_data = _make_event_data(state=2)
        event_data["EventGuid"] = self.RUN_GUID
        game_event, _ = await _upsert_game_event(event_data)
        await _upsert_game_event_character(game_event, event_data["Players"][0])
        ctx = _make_ctx()

        with patch(
            "amc.handlers.events._show_finish_results", new_callable=AsyncMock
        ) as mock_popup, patch(
            "amc.handlers.events._reward_event_exp", new_callable=AsyncMock
        ), patch(
            "amc.handlers.events.delay", new=lambda coro, seconds: coro
        ), patch(
            "amc.handlers.events._throttled_update_embed", new_callable=AsyncMock
        ):
            await handle_passed_race_section(
                self._section_event(0, 60.0), None, None, ctx
            )
            await handle_passed_race_section(
                self._section_event(1, 142.5), None, None, ctx
            )
            # Let the scheduled _maybe_finish_event task (and its nested
            # popup/EXP tasks) run to completion.
            pending = [
                t for t in asyncio.all_tasks() if t is not asyncio.current_task()
            ]
            if pending:
                await asyncio.wait_for(
                    asyncio.gather(*pending, return_exceptions=True), timeout=2
                )

        gec = await GameEventCharacter.objects.filter(game_event=game_event).afirst()
        await gec.arefresh_from_db()
        self.assertTrue(gec.finished)
        self.assertEqual(gec.last_section_total_time_seconds, 142.5)
        self.assertEqual(gec.first_section_total_time_seconds, 60.0)
        # net_time is a DB-generated column: last - first.
        self.assertAlmostEqual(gec.net_time, 82.5, places=5)

        await game_event.arefresh_from_db()
        self.assertEqual(game_event.state, 3)  # backend-detected finish
        mock_popup.assert_awaited_once()

    async def test_multilap_route_does_not_natural_finish(self):
        """Multi-lap routes carry no reliable lap count on the section stream,
        so crossing the last section of a lap must NOT mark finished."""
        event_data = _make_event_data(state=2)
        event_data["EventGuid"] = self.RUN_GUID
        event_data["RaceSetup"] = {**RACE_SETUP_RAW, "NumLaps": 3}
        game_event, _ = await _upsert_game_event(event_data)
        await _upsert_game_event_character(game_event, event_data["Players"][0])
        ctx = _make_ctx()

        await handle_passed_race_section(
            self._section_event(1, 142.5), None, None, ctx
        )

        gec = await GameEventCharacter.objects.filter(game_event=game_event).afirst()
        await gec.arefresh_from_db()
        self.assertFalse(gec.finished)

    async def test_one_lap_finishes_on_s0_not_last_waypoint(self):
        """NumLaps>=1 routes finish at the FIRST waypoint (freeman
        2026-09-05): crossing the last waypoint must not finish a 1-lap
        run; the S0 crossing that completes the lap does."""
        event_data = _make_event_data(state=2)
        event_data["EventGuid"] = self.RUN_GUID
        event_data["RaceSetup"] = {**RACE_SETUP_RAW, "NumLaps": 1}
        game_event, _ = await _upsert_game_event(event_data)
        await _upsert_game_event_character(game_event, event_data["Players"][0])
        ctx = _make_ctx()

        # Start line.
        await handle_passed_race_section(
            self._section_event(0, 60.0), None, None, ctx
        )
        # Last waypoint of a NumLaps=1 route — NOT the finish checkpoint.
        await handle_passed_race_section(
            self._section_event(1, 142.5), None, None, ctx
        )
        gec = await GameEventCharacter.objects.filter(game_event=game_event).afirst()
        await gec.arefresh_from_db()
        self.assertFalse(gec.finished)

        # S0 crossing completes lap 1 -> the finish checkpoint -> finished.
        await handle_passed_race_section(
            self._section_event(0, 300.0), None, None, ctx
        )
        gec = await GameEventCharacter.objects.filter(game_event=game_event).afirst()
        await gec.arefresh_from_db()
        self.assertTrue(gec.finished)
        self.assertEqual(gec.laps, 2)  # start marker + 1 completed lap
        self.assertEqual(gec.lap_times, [300.0])

    async def test_fresh_run_clears_snapshot_carried_laps(self):
        """A re-run's start snapshot carries the PRIOR run's LapTimes/
        BestLapTime — the run's first crossing must wipe them so the lap
        breakdown shows only this run's laps (live evidence 2026-09-05:
        GE31 held 4 stale entries from run 1)."""
        event_data = _make_event_data(state=2)
        event_data["EventGuid"] = self.RUN_GUID
        game_event, _ = await _upsert_game_event(event_data)
        gec, _created = await _upsert_game_event_character(
            game_event, event_data["Players"][0]
        )
        await GameEventCharacter.objects.filter(pk=gec.pk).aupdate(
            lap_times=[11.32, 9.54], best_lap_time=9.54, laps=0
        )
        ctx = _make_ctx()

        # First crossing of the new run: the start-line marker.
        await handle_passed_race_section(
            self._section_event(0, 60.0), None, None, ctx
        )

        gec = await GameEventCharacter.objects.filter(game_event=game_event).afirst()
        await gec.arefresh_from_db()
        self.assertEqual(gec.laps, 1)
        self.assertEqual(gec.lap_times, [])  # stale prior-run laps wiped
        self.assertEqual(gec.best_lap_time, 0)
        self.assertEqual(gec.first_section_total_time_seconds, 60.0)

    async def test_finished_participant_ignores_late_sections(self):
        """Delayed SSE bursts re-deliver sections after the finish — a
        finished participant must not be updated again."""
        event_data = _make_event_data(state=2)
        event_data["EventGuid"] = self.RUN_GUID
        game_event, _ = await _upsert_game_event(event_data)
        await _upsert_game_event_character(game_event, event_data["Players"][0])
        ctx = _make_ctx()

        await handle_passed_race_section(
            self._section_event(0, 60.0), None, None, ctx
        )
        await handle_passed_race_section(
            self._section_event(1, 142.5), None, None, ctx
        )
        # Straggler re-delivery with a different total must be ignored.
        await handle_passed_race_section(
            self._section_event(1, 999.0), None, None, ctx
        )

        gec = await GameEventCharacter.objects.filter(game_event=game_event).afirst()
        await gec.arefresh_from_db()
        self.assertTrue(gec.finished)
        self.assertEqual(gec.last_section_total_time_seconds, 142.5)
        lst = await LapSectionTime.objects.filter(
            game_event_character=gec, section_index=1
        ).afirst()
        self.assertEqual(lst.total_time_seconds, 142.5)

    async def test_new_run_closes_out_previous_unfinished_row(self):
        """The game resets to state 1 for a new run without announcing the
        previous run's finish — the prior In-Progress row is assumed
        Finished before the new run's row is created (freeman 2026-09-05)."""
        event_data = _make_event_data(state=2)
        event_data["EventGuid"] = self.RUN_GUID
        run1, _ = await _upsert_game_event(event_data)

        new_data = _make_event_data(state=1)
        new_data["EventGuid"] = self.RUN_GUID
        run2, transition = await _upsert_game_event(new_data)

        self.assertIsNotNone(run2)
        self.assertNotEqual(run2.pk, run1.pk)
        self.assertEqual(run2.state, 1)
        self.assertEqual(transition, (2, 1))
        await run1.arefresh_from_db()
        self.assertEqual(run1.state, 3)  # assumed Finished

    async def test_ownerless_add_event_creates_auto_event(self):
        """Backend-posted auto TTs carry OwnerCharacterId.UniqueNetId == "" —
        the upsert must not crash on the BigInteger lookup and must still
        create the row with owner=None / auto_created=True."""
        event_data = _make_event_data(state=1)
        event_data["EventGuid"] = self.RUN_GUID
        event_data["OwnerCharacterId"] = {"UniqueNetId": "", "CharacterGuid": ""}

        game_event, transition = await _upsert_game_event(event_data)

        self.assertIsNotNone(game_event)
        self.assertIsNone(game_event.owner_id)
        self.assertTrue(game_event.auto_created)
        self.assertIsNone(transition)


# ---------------------------------------------------------------------------
# Tests: race_legality derives from the SE's championship, not the HP class
# (Yuuka 2026-10-15 — decoupling; /racelegality stays the manual override)
# ---------------------------------------------------------------------------


class RaceLegalityDerivationTests(TestCase):
    async def _make_scheduled_event(self, championship=None) -> ScheduledEvent:
        race_setup, _ = await RaceSetup.objects.aget_or_create(
            hash=RaceSetup.calculate_hash(RACE_SETUP_RAW),
            defaults={"config": RACE_SETUP_RAW, "name": "Test Route"},
        )
        now = timezone.now()
        return await ScheduledEvent.objects.acreate(
            name="Classed Sprint",
            start_time=now - timedelta(minutes=30),
            end_time=now + timedelta(minutes=30),
            time_trial=True,
            race_setup=race_setup,
            championship=championship,
        )

    async def _make_classed_event(self):
        """An event whose name carries the IR class tag (tt_class set)."""
        await TTClass.objects.aget_or_create(
            name="IR-670", defaults={"max_hp": 670}
        )
        event_data = _make_event_data(state=1)
        event_data["EventName"] = "Test Event - IR - 670"
        game_event, _ = await _upsert_game_event(event_data)
        await game_event.arefresh_from_db()
        return game_event

    async def test_classed_event_without_championship_stays_legal(self):
        await self._make_scheduled_event(championship=None)
        game_event = await self._make_classed_event()
        self.assertEqual(game_event.race_legality, "legal")
        self.assertIsNotNone(game_event.tt_class_id)

    async def test_classed_event_in_other_championship_stays_legal(self):
        other = await sync_to_async(ChampionshipFactory)(name="Sunday Cup")
        await self._make_scheduled_event(championship=other)
        game_event = await self._make_classed_event()
        self.assertEqual(game_event.race_legality, "legal")

    async def test_underground_championship_event_is_illegal(self):
        underground = await sync_to_async(ChampionshipFactory)(
            name=UNDERGROUND_CHAMPIONSHIP_NAME
        )
        await self._make_scheduled_event(championship=underground)
        game_event = await self._make_classed_event()
        self.assertEqual(game_event.race_legality, "illegal")

    async def test_unlinked_event_is_legal(self):
        game_event = await self._make_classed_event()
        self.assertEqual(game_event.race_legality, "legal")

    async def test_racelegality_toggle_survives_reupsert(self):
        """The legality stamp happens at CREATE time only — a later SSE
        upsert (new run of the same guid) must not re-stamp legality."""
        underground = await sync_to_async(ChampionshipFactory)(
            name=UNDERGROUND_CHAMPIONSHIP_NAME
        )
        await self._make_scheduled_event(championship=underground)
        game_event = await self._make_classed_event()
        self.assertEqual(game_event.race_legality, "illegal")

        game_event.race_legality = "legal"
        await game_event.asave(update_fields=["race_legality"])

        event_data = _make_event_data(state=1)
        event_data["EventName"] = "Test Event - IR - 670"
        await _upsert_game_event(event_data)
        await game_event.arefresh_from_db()
        self.assertEqual(game_event.race_legality, "legal")



# ---------------------------------------------------------------------------
# Tests: start-line DQ gate (Yuuka 2026-10-18 — legal classed events get DQ'd)
# ---------------------------------------------------------------------------
#
# NOTE (2026-10-18): async test methods inside django TestCase DO NOT
# EXECUTE under pytest (probe-verified: a guaranteed self.fail inside a
# TestCase async method still let the suite pass). Plain module-level
# functions with @pytest.mark.asyncio + @pytest.mark.django_db are the
# only reliable shape (same as test_underground_racing.py). The async
# TestCase classes elsewhere in this file are legacy-vacuous — see the
# follow-up plan before trusting any "green" from them.


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.handlers.tt_police.announce_illegal_race", new_callable=AsyncMock)
@patch("amc.handlers.tt_dq.get_player_last_vehicle_parts", new_callable=AsyncMock)
@patch("amc.handlers.tt_dq.get_player_last_vehicle", new_callable=AsyncMock)
@patch("amc.handlers.tt_dq.kick_player_from_event", new_callable=AsyncMock)
@patch("amc.handlers.events.get_event_state", new_callable=AsyncMock)
async def test_dq_legal_classed_event_kicks_violator(
    mock_get_state, mock_kick, mock_veh, mock_parts, mock_announce,
):
    await _cleanup_probe_rows()
    """The state-2 gate keys DQ on tt_class (legal included); announce +
    wanted stay keyed on race_legality (PR #350)."""
    await TTClass.objects.aget_or_create(name="IR-670", defaults={"max_hp": 670})
    event_data = _make_event_data(state=1, players=[])
    event_data["EventName"] = "Test Event - IR - 670"
    await handle_add_event(
        {"data": {"Event": event_data}}, None, None,
        _make_ctx(http_client_mod=object()),
    )
    mock_veh.return_value = {"vehicle": {"fullName": "Mystery_X_C"}}
    mock_parts.return_value = {"parts": [{"Name": "Engine_X"}]}

    start_payload = _make_event_data(state=2)
    start_payload["EventName"] = "Test Event - IR - 670"
    mock_get_state.return_value = start_payload
    await handle_change_event_state(
        {"data": {"Event": start_payload}}, None, None,
        _make_ctx(http_client_mod=object()),
    )

    mock_kick.assert_awaited_once()
    mock_announce.assert_not_awaited()
    await _cleanup_probe_rows()


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.handlers.tt_police.announce_illegal_race", new_callable=AsyncMock)
@patch("amc.handlers.tt_dq.get_player_last_vehicle_parts", new_callable=AsyncMock)
@patch("amc.handlers.tt_dq.get_player_last_vehicle", new_callable=AsyncMock)
@patch("amc.handlers.tt_dq.kick_player_from_event", new_callable=AsyncMock)
@patch("amc.handlers.events.get_event_state", new_callable=AsyncMock)
async def test_dq_unclassed_legal_event_untouched(
    mock_get_state, mock_kick, mock_veh, mock_parts, mock_announce,
):
    await _cleanup_probe_rows()
    await TTClass.objects.aget_or_create(name="IR-670", defaults={"max_hp": 670})
    event_data = _make_event_data(state=1, players=[])
    event_data["EventName"] = "Test Event"
    await handle_add_event(
        {"data": {"Event": event_data}}, None, None,
        _make_ctx(http_client_mod=object()),
    )
    mock_veh.return_value = {"vehicle": {"fullName": "Mystery_X_C"}}
    mock_parts.return_value = {"parts": [{"Name": "Engine_X"}]}

    start_payload = _make_event_data(state=2)
    start_payload["EventName"] = "Test Event"
    mock_get_state.return_value = start_payload
    await handle_change_event_state(
        {"data": {"Event": start_payload}}, None, None,
        _make_ctx(http_client_mod=object()),
    )

    mock_kick.assert_not_awaited()
    mock_announce.assert_not_awaited()
    await _cleanup_probe_rows()


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.handlers.tt_police.announce_illegal_race", new_callable=AsyncMock)
@patch("amc.handlers.tt_dq.get_player_last_vehicle_parts", new_callable=AsyncMock)
@patch("amc.handlers.tt_dq.get_player_last_vehicle", new_callable=AsyncMock)
@patch("amc.handlers.tt_dq.kick_player_from_event", new_callable=AsyncMock)
@patch("amc.handlers.events.get_event_state", new_callable=AsyncMock)
async def test_dq_illegal_classed_event_kicks_and_announces(
    mock_get_state, mock_kick, mock_veh, mock_parts, mock_announce,
):
    await _cleanup_probe_rows()
    await TTClass.objects.aget_or_create(name="IR-670", defaults={"max_hp": 670})
    event_data = _make_event_data(state=1, players=[])
    event_data["EventName"] = "Test Event - IR - 670"
    await handle_add_event(
        {"data": {"Event": event_data}}, None, None,
        _make_ctx(http_client_mod=object()),
    )
    game_event = await GameEvent.objects.filter(guid=EVENT_GUID).afirst()
    game_event.race_legality = "illegal"
    await game_event.asave(update_fields=["race_legality"])
    mock_veh.return_value = {"vehicle": {"fullName": "Mystery_X_C"}}
    mock_parts.return_value = {"parts": [{"Name": "Engine_X"}]}

    start_payload = _make_event_data(state=2)
    start_payload["EventName"] = "Test Event - IR - 670"
    mock_get_state.return_value = start_payload
    await handle_change_event_state(
        {"data": {"Event": start_payload}}, None, None,
        _make_ctx(http_client_mod=object()),
    )

    mock_kick.assert_awaited_once()
    mock_announce.assert_awaited_once()
    await _cleanup_probe_rows()


async def _cleanup_probe_rows():
    """My new plain-async tests leak rows across test boundaries (the async
    ORM connection bypasses pytest-django's rollback — see
    test_underground_racing's _underground_world docstring). Explicitly
    delete everything these tests create, at start AND end."""
    await GameEventCharacter.objects.filter(character__guid=CHAR_GUID).adelete()
    await GameEvent.objects.filter(guid=EVENT_GUID).adelete()
    await Character.objects.filter(guid=CHAR_GUID).adelete()
    await ScheduledEvent.objects.filter(name="Test Event").adelete()
    await RaceSetup.objects.filter(name="Test Route").adelete()


# ---------------------------------------------------------------------------
# Empty-setup guard + pre-create survival (2026-10-18)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_empty_setup_add_hook_creates_no_race_setup_row():
    await _cleanup_probe_rows()
    """The AddEvent hook echoes an empty RaceSetup (no waypoints); the
    handler must not hash/get_or_create a junk RaceSetup row (36 such
    junk rows accumulated in prod)."""
    before = await RaceSetup.objects.acount()
    payload = _make_event_data(state=1, race_setup_empty=True)
    payload["EventName"] = "Test Event - IR - 670"
    game_event, _ = await _upsert_game_event(payload)
    assert game_event.race_setup_id is None
    assert await RaceSetup.objects.acount() == before
    await _cleanup_probe_rows()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_precreated_row_keeps_legality_and_se_through_add_hook():
    await _cleanup_probe_rows()
    """setup_event pre-creates the row (SE + legality stamped); the
    empty-setup add-hook upsert must UPDATE it without re-deriving
    legality or dropping the SE link."""
    underground, _ = await sync_to_async(Championship.objects.get_or_create)(
        name=UNDERGROUND_CHAMPIONSHIP_NAME, defaults={"description": ""}
    )
    race_setup, _ = await RaceSetup.objects.aget_or_create(
        hash=RaceSetup.calculate_hash(RACE_SETUP_RAW),
        defaults={"config": RACE_SETUP_RAW, "name": "Test Route"},
    )
    now = timezone.now()
    se = await ScheduledEvent.objects.acreate(
        name="Test Event",
        start_time=now - timedelta(minutes=30),
        end_time=now + timedelta(minutes=30),
        race_setup=race_setup,
        championship=underground,
    )
    row = await GameEvent.objects.acreate(
        guid=EVENT_GUID,
        name="Test Event - IR - 670",
        state=1,
        race_setup=race_setup,
        scheduled_event=se,
        race_legality="illegal",
    )

    add_payload = _make_event_data(state=1, race_setup_empty=True)
    add_payload["EventName"] = "Test Event - IR - 670"
    game_event, _ = await _upsert_game_event(add_payload)

    await row.arefresh_from_db()
    assert game_event.pk == row.pk
    assert game_event.scheduled_event_id == se.pk
    assert game_event.race_legality == "illegal"
    await _cleanup_probe_rows()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_real_setup_on_later_hook_still_links():
    await _cleanup_probe_rows()
    """A later hook carrying the REAL setup links it normally — the
    guard only swallows waypoint-less setups."""
    race_setup, _ = await RaceSetup.objects.aget_or_create(
        hash=RaceSetup.calculate_hash(RACE_SETUP_RAW),
        defaults={"config": RACE_SETUP_RAW, "name": "Test Route"},
    )
    await _upsert_game_event(_make_event_data(state=1))
    game_event, _ = await _upsert_game_event(_make_event_data(state=2))
    game_event = await GameEvent.objects.aget(pk=game_event.pk)
    assert game_event.race_setup_id == race_setup.pk
    await _cleanup_probe_rows()


# ---------------------------------------------------------------------------
# Workstream A — event integration hardening regressions
# ---------------------------------------------------------------------------
# Module-level async tests with pytest-asyncio markers: async methods on
# django TestCase are never awaited under pytest (see the note above).

A1_GUID = "A1" * 16
A2_GUID = "A2" * 16
A3_GUID = "A3" * 16
A4_GUID = "A4" * 16
A4_CHAR_GUID = "A4CHAR" + "0" * 26
A4_UNIQUE_ID = 7656119000004001
A5_CHAR_GUID = "A5CHAR" + "0" * 26
A5_UNIQUE_ID = 7656119000005001
A2_SE_NAME = "A2 Priest Run"
A2_TEMPLATE_NAME = "A2 Template Route"
A2_DRIFTED_NAME = "A2 Drifted Route"
A4_SETUP_NAME = "A4 Test Route"
A_WS_GUIDS = (A1_GUID, A2_GUID, A3_GUID, A4_GUID)


def _a_setup(route_name):
    """A copy of the base setup with a unique route name (unique hash)."""
    setup = dict(RACE_SETUP_RAW)
    setup["Route"] = dict(RACE_SETUP_RAW["Route"])
    setup["Route"]["RouteName"] = route_name
    return setup


async def _cleanup_ws_a_rows():
    """Async ORM writes commit outside pytest-django's rollback."""
    await LapSectionTime.objects.filter(
        game_event_character__game_event__guid__in=A_WS_GUIDS
    ).adelete()
    await GameEventCharacter.objects.filter(
        game_event__guid__in=A_WS_GUIDS
    ).adelete()
    await GameEvent.objects.filter(guid__in=A_WS_GUIDS).adelete()
    await Character.objects.filter(
        guid__in=(A4_CHAR_GUID, A5_CHAR_GUID)
    ).adelete()
    await Player.objects.filter(
        unique_id__in=(A4_UNIQUE_ID, A5_UNIQUE_ID)
    ).adelete()
    await ScheduledEvent.objects.filter(name=A2_SE_NAME).adelete()
    await RaceSetup.objects.filter(
        name__in=(A2_TEMPLATE_NAME, A2_DRIFTED_NAME, A4_SETUP_NAME)
    ).adelete()


async def _a1_prior_racing_row():
    payload = _make_event_data(state=2)
    payload["EventGuid"] = A1_GUID
    payload["Players"] = []
    return await _upsert_game_event(payload)


def _a1_reset_payload(state=1):
    payload = _make_event_data(state=state)
    payload["EventGuid"] = A1_GUID
    payload["Players"] = []
    return payload


# --- A1: transition on rerun reset and direct state-2 start ---


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_a1_rerun_reset_returns_transition_and_closes_prior_row():
    await _cleanup_ws_a_rows()
    try:
        prior, _ = await _a1_prior_racing_row()
        row, transition = await _upsert_game_event(_a1_reset_payload())
        assert transition == (2, 1)
        assert row.state == 1 and row.pk != prior.pk
        await prior.arefresh_from_db()
        assert prior.state == 3
    finally:
        await _cleanup_ws_a_rows()


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.handlers.events._throttled_update_embed", new_callable=AsyncMock)
@patch("amc.handlers.tt_police.cancel_pending_race_alert")
async def test_a1_rerun_reset_cancels_pending_alert(mock_cancel, mock_embed):
    await _cleanup_ws_a_rows()
    try:
        await _a1_prior_racing_row()
        await handle_change_event_state(
            {"data": {"Event": _a1_reset_payload()}}, None, None, _make_ctx()
        )
        mock_cancel.assert_called_once_with(A1_GUID)
        await asyncio.sleep(0)
    finally:
        await _cleanup_ws_a_rows()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_a1_direct_state_2_without_prior_row_returns_transition():
    await _cleanup_ws_a_rows()
    try:
        payload = _a1_reset_payload(state=2)
        row, transition = await _upsert_game_event(payload)
        assert transition == (0, 2)
        assert row.state == 2
        assert await GameEvent.objects.filter(guid=A1_GUID).acount() == 1
    finally:
        await _cleanup_ws_a_rows()


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.handlers.events._throttled_update_embed", new_callable=AsyncMock)
@patch("amc.handlers.events._reconcile_event_players", new_callable=AsyncMock)
async def test_a1_direct_state_2_triggers_start_reconcile(
    mock_reconcile, mock_embed
):
    await _cleanup_ws_a_rows()
    try:
        await handle_change_event_state(
            {"data": {"Event": _a1_reset_payload(state=2)}},
            None, None, _make_ctx(http_client_mod=object()),
        )
        mock_reconcile.assert_awaited_once()
        assert mock_reconcile.await_args.kwargs["require_state"] == 2
        await asyncio.sleep(0)
    finally:
        await _cleanup_ws_a_rows()


# --- A2: hash-drift fallback to the IR-suffix SE match ---


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_a2_hash_drift_falls_back_to_ir_suffix_and_preserves_illegality():
    await _cleanup_ws_a_rows()
    try:
        underground, _ = await sync_to_async(Championship.objects.get_or_create)(
            name=UNDERGROUND_CHAMPIONSHIP_NAME, defaults={"description": ""}
        )
        template = _a_setup(A2_TEMPLATE_NAME)
        template_row, _ = await RaceSetup.objects.aget_or_create(
            hash=RaceSetup.calculate_hash(template),
            defaults={"config": template, "name": A2_TEMPLATE_NAME},
        )
        now = timezone.now()
        se = await ScheduledEvent.objects.acreate(
            name=A2_SE_NAME,
            start_time=now - timedelta(minutes=5),
            end_time=now + timedelta(minutes=5),
            race_setup=template_row,
            championship=underground,
        )

        payload = _make_event_data(state=1)
        payload["EventGuid"] = A2_GUID
        payload["EventName"] = f"{A2_SE_NAME} - IR - 480"
        payload["RaceSetup"] = _a_setup(A2_DRIFTED_NAME)  # hash no longer matches

        row, _ = await _upsert_game_event(payload)
        assert row.scheduled_event_id == se.pk
        assert row.race_legality == "illegal"
    finally:
        await _cleanup_ws_a_rows()


# --- A3: ServerRemoveEvent closes open rows and cancels the alert ---


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.handlers.tt_police.cancel_pending_race_alert")
async def test_a3_remove_event_closes_open_rows_and_cancels_alert(mock_cancel):
    await _cleanup_ws_a_rows()
    try:
        await GameEvent.objects.acreate(guid=A3_GUID, name="A3 ready", state=1)
        await GameEvent.objects.acreate(guid=A3_GUID, name="A3 racing", state=2)
        result = await handle_remove_event(
            {"data": {"EventGuid": A3_GUID}}, None, None, _make_ctx()
        )
        assert result == (0, 0, 0, 0)
        states = sorted(
            [r.state async for r in GameEvent.objects.filter(guid=A3_GUID)]
        )
        assert states == [3, 3]
        mock_cancel.assert_called_once_with(A3_GUID)
    finally:
        await _cleanup_ws_a_rows()


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.handlers.tt_police.cancel_pending_race_alert")
async def test_a3_remove_event_leaves_finished_row_untouched(mock_cancel):
    await _cleanup_ws_a_rows()
    try:
        finished = await GameEvent.objects.acreate(
            guid=A3_GUID, name="A3 finished", state=3, rewards_paid=True
        )
        await handle_remove_event(
            {"data": {"EventGuid": A3_GUID}}, None, None, _make_ctx()
        )
        await finished.arefresh_from_db()
        assert finished.state == 3
        assert finished.rewards_paid is True
        assert await GameEvent.objects.filter(guid=A3_GUID).acount() == 1
        mock_cancel.assert_called_once_with(A3_GUID)
    finally:
        await _cleanup_ws_a_rows()


# --- A4: heal missing participant + dedup duplicate section crossings ---


def _a4_section_payload(total_time, section=0, lap_time=0.0):
    return {
        "data": {
            "EventGuid": A4_GUID,
            "CharacterGuid": A4_CHAR_GUID,
            "SectionIndex": section,
            "TotalTimeSeconds": total_time,
            "LaptimeSeconds": lap_time,
        }
    }


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.handlers.events._throttled_update_embed", new_callable=AsyncMock)
async def test_a4_passed_section_creates_missing_participant_row(mock_embed):
    await _cleanup_ws_a_rows()
    try:
        setup = _a_setup(A4_SETUP_NAME)
        race_setup, _ = await RaceSetup.objects.aget_or_create(
            hash=RaceSetup.calculate_hash(setup),
            defaults={"config": setup, "name": A4_SETUP_NAME},
        )
        game_event = await GameEvent.objects.acreate(
            guid=A4_GUID, name="A4 run", state=2, race_setup=race_setup
        )
        char, *_ = await Character.objects.aget_or_create_character_player(
            "A4 Driver", A4_UNIQUE_ID, character_guid=A4_CHAR_GUID
        )
        # character arg is None: the handler must resolve the row by guid.
        await handle_passed_race_section(
            _a4_section_payload(6.5), None, None, _make_ctx()
        )
        gec = await GameEventCharacter.objects.filter(
            game_event=game_event, character=char
        ).afirst()
        assert gec is not None
        assert gec.laps == 1 and gec.section_index == 0
        assert await LapSectionTime.objects.filter(
            game_event_character=gec
        ).acount() == 1
        await asyncio.sleep(0)
    finally:
        await _cleanup_ws_a_rows()


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.handlers.events._throttled_update_embed", new_callable=AsyncMock)
async def test_a4_passed_section_ignores_duplicate_s0_crossing(mock_embed):
    await _cleanup_ws_a_rows()
    try:
        game_event = await GameEvent.objects.acreate(
            guid=A4_GUID, name="A4 run", state=2
        )
        char, *_ = await Character.objects.aget_or_create_character_player(
            "A4 Driver", A4_UNIQUE_ID, character_guid=A4_CHAR_GUID
        )
        gec = await GameEventCharacter.objects.acreate(
            game_event=game_event, character=char, rank=0,
            laps=1, section_index=0,
            first_section_total_time_seconds=4.0,
            last_section_total_time_seconds=10.0,
            best_lap_time=4.0, lap_times=[4.0],
        )
        await LapSectionTime.objects.acreate(
            game_event_character=gec, section_index=0, lap=0,
            total_time_seconds=10.0, rank=0,
        )
        # Duplicate/extra S0 RPC with a non-increasing total time.
        await handle_passed_race_section(
            _a4_section_payload(9.5, lap_time=4.0), None, char, _make_ctx()
        )
        await gec.arefresh_from_db()
        assert gec.laps == 1
        assert gec.lap_times == [4.0]
        assert gec.last_section_total_time_seconds == 10.0
        assert await LapSectionTime.objects.filter(
            game_event_character=gec
        ).acount() == 1
        await asyncio.sleep(0)
    finally:
        await _cleanup_ws_a_rows()


# --- A5: preserve arrival order for race hooks in process_events ---


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.webhook.persist_watermarks")
@patch("amc.webhook.deduplicate_events")
async def test_a5_cross_player_state_change_runs_before_checkpoint(
    mock_dedup, mock_persist
):
    """Player B's lower CharacterGuid must not sort its checkpoint ahead of
    the host's state-2 change from player A."""
    host_guid = "F" * 32
    other_guid = "0" * 32
    events = [
        {
            "hook": "ServerChangeEventState", "timestamp": 1, "_seq": 1,
            "data": {"CharacterGuid": host_guid, "Event": {"State": 2}},
        },
        {
            "hook": "ServerPassedRaceSection", "timestamp": 2, "_seq": 2,
            "data": {"CharacterGuid": other_guid, "SectionIndex": 0},
        },
    ]
    mock_dedup.return_value = (events, 2, 0)
    calls = []

    async def record_state(event, player, character, ctx):
        calls.append(("state", event["data"]["CharacterGuid"]))
        return 0, 0, 0, 0

    async def record_section(event, player, character, ctx):
        calls.append(("section", event["data"]["CharacterGuid"]))
        return 0, 0, 0, 0

    with patch.dict(REGISTRY, {
        "ServerChangeEventState": record_state,
        "ServerPassedRaceSection": record_section,
    }):
        await process_events(events)

    assert calls == [("state", host_guid), ("section", other_guid)]
    mock_persist.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.webhook.persist_watermarks")
@patch("amc.webhook.deduplicate_events")
async def test_a5_same_player_join_runs_before_state_change(
    mock_dedup, mock_persist
):
    await _cleanup_ws_a_rows()
    try:
        await Character.objects.aget_or_create_character_player(
            "A5 Driver", A5_UNIQUE_ID, character_guid=A5_CHAR_GUID
        )
        events = [
            {
                "hook": "ServerJoinEvent", "timestamp": 1, "_seq": 1,
                "data": {"CharacterGuid": A5_CHAR_GUID, "EventGuid": "A5" * 16},
            },
            {
                "hook": "ServerChangeEventState", "timestamp": 2, "_seq": 2,
                "data": {"CharacterGuid": A5_CHAR_GUID, "Event": {"State": 2}},
            },
        ]
        mock_dedup.return_value = (events, 2, 0)
        calls = []

        async def record_join(event, player, character, ctx):
            calls.append(("join", character.guid if character else None))
            return 0, 0, 0, 0

        async def record_state(event, player, character, ctx):
            calls.append(("state", character.guid if character else None))
            return 0, 0, 0, 0

        with patch.dict(REGISTRY, {
            "ServerJoinEvent": record_join,
            "ServerChangeEventState": record_state,
        }):
            await process_events(events)

        assert calls == [("join", A5_CHAR_GUID), ("state", A5_CHAR_GUID)]
        mock_persist.assert_called_once()
    finally:
        await _cleanup_ws_a_rows()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_a3_state3_after_closed_does_not_duplicate_row():
    guid = "A3D3" * 8
    await GameEvent.objects.filter(guid=guid).adelete()
    try:
        ev = await GameEvent.objects.acreate(
            guid=guid, name="Closed Race", state=3
        )
        returned, transition = await _upsert_game_event(
            {"EventGuid": guid, "EventName": "Closed Race", "State": 3}
        )
        assert returned.pk == ev.pk
        assert transition is None
        assert await GameEvent.objects.filter(guid=guid).acount() == 1
    finally:
        await GameEvent.objects.filter(guid=guid).adelete()


