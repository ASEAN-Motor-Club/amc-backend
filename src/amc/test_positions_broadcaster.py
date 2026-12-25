"""Tests for the shared positions broadcaster.

All position streams (SSE positions, SSE count, WebSocket) must consume the
same per-tick snapshot produced by ONE loop — no per-connection fetch loops.
"""

import asyncio
import time
from unittest.mock import AsyncMock, patch

from django.test import SimpleTestCase

from amc.api.player_positions_common import HEARTBEAT_INTERVAL, POSITION_UPDATE_SLEEP
from amc.api.positions_broadcaster import PositionsBroadcaster


def _make_player(unique_id, x=1, y=2, z=3, vehicle_key="DUKE", hidden=False):
    return {
        "UniqueID": str(unique_id),
        "PlayerName": f"P{unique_id}",
        "Location": {"X": x, "Y": y, "Z": z},
        "VehicleKey": vehicle_key,
        "hidden": hidden,
    }


async def _stop_broadcaster(b):
    if b._task is not None and not b._task.done():
        b._task.cancel()
        try:
            await b._task
        except asyncio.CancelledError:
            pass
    for sess in (b._session, b._mgmt_session):
        if sess is not None:
            await sess.close()


class TickScheduleTests(SimpleTestCase):
    async def test_tick_period_does_not_drift_with_slow_fetch(self):
        """Tick N must start at ~N * interval after the previous tick start,
        not previous_end + interval — a slow fetch must not accumulate drift."""
        interval = 0.05
        fetch_durations = [interval / 2] * 4
        tick_starts: list[float] = []

        async def fetch(session, mgmt_session=None):
            # measured from tick start: fetch itself takes half the interval
            tick_starts.append(asyncio.get_running_loop().time())
            await asyncio.sleep(fetch_durations[len(tick_starts) - 1])
            return []

        b = PositionsBroadcaster(fetch=fetch, sleep_s=interval)
        b.ensure_started()
        g = b.stream_masked()
        for _ in range(4):
            await g.__anext__()
        await _stop_broadcaster(b)

        self.assertEqual(len(tick_starts), 4)
        periods = [
            t2 - t1 for t1, t2 in zip(tick_starts, tick_starts[1:])
        ]
        for period in periods:
            # absolute schedule: period ≈ interval, NOT interval + duration
            self.assertLess(period, interval * 1.25, periods)


class StreamMaskedTests(SimpleTestCase):
    async def test_subscribers_share_one_fetch_per_tick(self):
        calls = 0

        async def fetch(session, mgmt_session=None):
            nonlocal calls
            calls += 1
            return [_make_player(1, x=calls)]

        b = PositionsBroadcaster(fetch=fetch, sleep_s=0.01)
        try:
            g1 = b.stream_masked()
            g2 = b.stream_masked()
            s1, ts1 = await g1.__anext__()
            s2, ts2 = await g2.__anext__()
            self.assertIs(s1, s2)  # same snapshot generation
            self.assertEqual(ts1, ts2)  # same tick timestamp
            self.assertGreater(ts1, 0)  # tick time recorded
            self.assertEqual(calls, 1)  # one fetch, not one per subscriber

            await asyncio.sleep(0.05)  # let the next tick(s) run
            n1, nts1 = await g1.__anext__()
            n2, nts2 = await g2.__anext__()
            self.assertIs(n1, n2)  # still the same generation for both
            self.assertEqual(nts1, nts2)
            self.assertGreaterEqual(nts1, ts1)  # timestamps are monotonic
            self.assertGreaterEqual(calls, 2)
        finally:
            await _stop_broadcaster(b)

    async def test_first_snapshot_waited_not_empty(self):
        async def fetch(session, mgmt_session=None):
            return [_make_player(1)]

        b = PositionsBroadcaster(fetch=fetch, sleep_s=0.01)
        try:
            async for snapshot, ts in b.stream_masked():
                self.assertEqual(len(snapshot), 1)
                self.assertGreater(ts, 0)
                break
        finally:
            await _stop_broadcaster(b)

    async def test_fetch_failure_keeps_last_snapshot(self):
        state = {"fail": False}
        good = [_make_player(1)]

        async def fetch(session, mgmt_session=None):
            if state["fail"]:
                raise RuntimeError("mod server down")
            return good

        b = PositionsBroadcaster(fetch=fetch, sleep_s=0.01)
        try:
            gen = b.stream_masked()
            first, _ts = await gen.__anext__()
            state["fail"] = True
            await asyncio.sleep(0.08)  # several failing ticks
            self.assertFalse(b._task.done())  # loop survives
            self.assertEqual(b._snapshot, first)  # last good snapshot retained
            self.assertIs(first, good)
        finally:
            await _stop_broadcaster(b)


class StreamCountTests(SimpleTestCase):
    async def test_count_excludes_hidden_players(self):
        async def fetch(session, mgmt_session=None):
            return [_make_player(1), _make_player(2, hidden=True)]

        b = PositionsBroadcaster(fetch=fetch, sleep_s=0.01)
        try:
            gen = b.stream_count()
            self.assertEqual(await gen.__anext__(), "data: 1\n\n")
        finally:
            await _stop_broadcaster(b)

    async def test_count_stable_then_heartbeat(self):
        async def fetch(session, mgmt_session=None):
            return [_make_player(1)]

        b = PositionsBroadcaster(fetch=fetch, sleep_s=0.01)
        try:
            gen = b.stream_count()
            self.assertEqual(await gen.__anext__(), "data: 1\n\n")
            ticks_needed = int(-(-HEARTBEAT_INTERVAL // POSITION_UPDATE_SLEEP))
            for _ in range(ticks_needed):
                await asyncio.sleep(0.02)
            msg = await asyncio.wait_for(gen.__anext__(), timeout=5)
            self.assertEqual(msg, ": heartbeat\n\n")
        finally:
            await _stop_broadcaster(b)

    async def test_count_yields_on_change(self):
        calls = 0

        async def fetch(session, mgmt_session=None):
            nonlocal calls
            calls += 1
            return (
                [_make_player(1), _make_player(2)] if calls > 2 else [_make_player(1)]
            )

        b = PositionsBroadcaster(fetch=fetch, sleep_s=0.01)
        try:
            gen = b.stream_count()
            self.assertEqual(await gen.__anext__(), "data: 1\n\n")
            await asyncio.sleep(0.08)
            msg = await asyncio.wait_for(gen.__anext__(), timeout=5)
            self.assertEqual(msg, "data: 2\n\n")
        finally:
            await _stop_broadcaster(b)


class DefaultFetchTests(SimpleTestCase):
    async def test_default_fetch_c_cpp_source_and_lua_identity(self):
        """C++ feed available: location/vehicle from the management API,
        identity from the Lua roster (cache-read allowed — identity only)."""
        from amc.api.player_positions_common import get_positions_masked

        now_ms = int(time.time() * 1000)
        locations = [
            {
                "CharacterGuid": "GUID-1",
                "Location": {"X": 5, "Y": 6, "Z": 7},
                "VehicleKey": None,  # get_players_locations yields None when empty
                "TimestampMS": now_ms,
            }
        ]
        identity = [
            {"CharacterGuid": "guid-1", "UniqueID": "42", "PlayerName": "P1"}
        ]
        hidden_ids = set()

        with (
            patch(
                "amc.api.player_positions_common.get_players_locations",
                new=AsyncMock(return_value=locations),
            ),
            patch(
                "amc.api.player_positions_common.get_players_mod",
                new=AsyncMock(return_value=identity),
            ),
            patch(
                "amc.api.player_positions_common._get_hidden_player_unique_ids",
                new=AsyncMock(return_value=(hidden_ids, set(), set())),
            ),
        ):
            roster, cpp_ts = await get_positions_masked(None, None)
            self.assertEqual(len(roster), 1)
            self.assertEqual(roster[0]["UniqueID"], "42")
            self.assertEqual(roster[0]["PlayerName"], "P1")
            self.assertEqual(roster[0]["Location"], {"X": 5, "Y": 6, "Z": 7})
            self.assertEqual(roster[0]["VehicleKey"], "None")
            self.assertFalse(roster[0]["hidden"])
            self.assertAlmostEqual(cpp_ts, now_ms / 1000.0, places=2)

    async def test_frozen_snapshot_counts_as_empty(self):
        """A snapshot older than CPP_SNAPSHOT_MAX_AGE_S is a frozen feed: the
        roster must be EMPTY, never the frozen entry, and the Lua roster must
        not be used as a substitute roster source."""
        from amc.api.player_positions_common import get_positions_masked

        stale_ms = int((time.time() - 60) * 1000)
        locations = [
            {
                "CharacterGuid": "GUID-1",
                "Location": {"X": 5, "Y": 6, "Z": 7},
                "VehicleKey": None,
                "TimestampMS": stale_ms,
            }
        ]
        # The leaving player is gone from the Lua roster now that he logged out.
        identity_mock = AsyncMock(return_value=[])
        with (
            patch(
                "amc.api.player_positions_common.get_players_locations",
                new=AsyncMock(return_value=locations),
            ),
            patch(
                "amc.api.player_positions_common.get_players_mod",
                new=identity_mock,
            ),
            patch(
                "amc.api.player_positions_common._get_hidden_player_unique_ids",
                new=AsyncMock(return_value=(set(), set(), set())),
            ),
        ):
            roster, cpp_ts = await get_positions_masked(None, None)
            self.assertEqual(roster, [])
            self.assertIsNone(cpp_ts)

    async def test_snapshot_without_timestamp_counts_as_empty(self):
        """No TimestampMS = freshness unprovable -> empty (fail closed)."""
        from amc.api.player_positions_common import get_positions_masked

        locations = [
            {
                "CharacterGuid": "GUID-1",
                "Location": {"X": 5, "Y": 6, "Z": 7},
                "VehicleKey": None,
            }
        ]
        with (
            patch(
                "amc.api.player_positions_common.get_players_locations",
                new=AsyncMock(return_value=locations),
            ),
            patch(
                "amc.api.player_positions_common.get_players_mod",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "amc.api.player_positions_common._get_hidden_player_unique_ids",
                new=AsyncMock(return_value=(set(), set(), set())),
            ),
        ):
            roster, cpp_ts = await get_positions_masked(None, None)
            self.assertEqual(roster, [])
            self.assertIsNone(cpp_ts)

    async def test_cpp_capture_timestamp_flows_to_broadcaster(self):
        """The C++ feed's snapshot timestamp_ms becomes the broadcaster ts
        (which the WS proto sends as timestamp_ms); a None ts (feed
        unavailable/frozen) uses the backend query time."""
        from amc.api.player_positions_common import get_positions_masked
        from amc.api import positions_broadcaster

        now_ms = int(time.time() * 1000)
        locations = [
            {"CharacterGuid": "GUID-1", "Location": {"X": 5, "Y": 6, "Z": 7},
             "VehicleKey": None, "TimestampMS": now_ms}
        ]
        with (
            patch(
                "amc.api.player_positions_common.get_players_locations",
                new=AsyncMock(return_value=locations),
            ),
            patch(
                "amc.api.player_positions_common.get_players_mod",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "amc.api.player_positions_common._get_hidden_player_unique_ids",
                new=AsyncMock(return_value=(set(), set(), set())),
            ),
        ):
            roster, cpp_ts = await get_positions_masked(None, None)
            self.assertAlmostEqual(cpp_ts, now_ms / 1000.0, places=2)

        # Broadcaster _tick: C++ ts wins over time.time()
        with patch.object(
            positions_broadcaster, "get_positions_masked",
            new=AsyncMock(return_value=([{"hidden": False}], cpp_ts)),
        ):
            b = positions_broadcaster.PositionsBroadcaster()
            await b._tick()
            self.assertAlmostEqual(b._ts, cpp_ts, places=2)

        # No C++ ts (unavailable/frozen) -> local query time
        with patch.object(
            positions_broadcaster, "get_positions_masked",
            new=AsyncMock(return_value=([{"hidden": False}], None)),
        ):
            b2 = positions_broadcaster.PositionsBroadcaster()
            before = time.time()
            await b2._tick()
            self.assertGreaterEqual(b2._ts, before)

    async def test_cpp_unavailable_counts_as_empty_without_lua_fallback(self):
        """C++ feed down (None): the roster is EMPTY. The Lua-only masked path
        must NOT be used as a fallback roster source."""
        from amc.api.player_positions_common import get_positions_masked

        lua_mock = AsyncMock(return_value=[{"UniqueID": "1", "PlayerName": "P1"}])
        with (
            patch(
                "amc.api.player_positions_common.get_players_locations",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "amc.api.player_positions_common.get_players_mod_masked",
                new=lua_mock,
            ),
        ):
            roster, cpp_ts = await get_positions_masked(None, None)
            self.assertEqual(roster, [])
            self.assertIsNone(cpp_ts)
            lua_mock.assert_not_awaited()

    async def test_default_fetch_wiring(self):
        """The broadcaster default fetch delegates to get_positions_masked."""
        from amc.api import positions_broadcaster

        merged = [{"UniqueID": "1"}]
        with patch.object(
            positions_broadcaster, "get_positions_masked",
            new=AsyncMock(return_value=(merged, None)),
        ) as mock_masked:
            out = await positions_broadcaster._default_fetch(None, None)
            self.assertEqual(out, (merged, None))
            mock_masked.assert_awaited_once_with(None, None)

    async def test_merged_roster_masks_hidden_player(self):
        """Hidden DB sets zero location/vehicle on the merged roster."""
        from amc.api.player_positions_common import _merge_masked_roster

        locations = [
            {"CharacterGuid": "G-WANTED", "Location": {"X": 9, "Y": 9, "Z": 9},
             "VehicleKey": "DUKE"},
            {"CharacterGuid": "G-OK", "Location": {"X": 1, "Y": 2, "Z": 3},
             "VehicleKey": None},
        ]
        identity = [
            {"CharacterGuid": "g-wanted", "UniqueID": "7", "PlayerName": "W"},
            {"CharacterGuid": "g-ok", "UniqueID": "8", "PlayerName": "O"},
        ]
        with patch(
            "amc.api.player_positions_common._get_hidden_player_unique_ids",
            new=AsyncMock(return_value=({7}, set(), set())),
        ):
            roster, _ts = await _merge_masked_roster(locations, identity)
        by_guid = {r["CharacterGuid"]: r for r in roster}
        wanted = by_guid["G-WANTED"]
        self.assertTrue(wanted["hidden"])
        self.assertEqual(wanted["Location"], {"X": 0.0, "Y": 0.0, "Z": 0.0})
        self.assertEqual(wanted["VehicleKey"], "")
        ok = by_guid["G-OK"]
        self.assertFalse(ok["hidden"])
        self.assertEqual(ok["Location"], {"X": 1, "Y": 2, "Z": 3})
        self.assertEqual(ok["PlayerName"], "O")

    async def test_merged_roster_on_foot_marker_normalised(self):
        """The C++ feed marks on-foot with an empty vehicle key; the merged
        roster must expose the "None" sentinel the position-stream consumers
        (amc-web) use to label a player as on foot, not a vehicle key they
        cannot resolve."""
        from amc.api.player_positions_common import _merge_masked_roster

        locations = [
            {"CharacterGuid": "G-FOOT", "Location": {"X": 1, "Y": 2, "Z": 3},
             "VehicleKey": None},
            {"CharacterGuid": "G-EMPTY", "Location": {"X": 4, "Y": 5, "Z": 6},
             "VehicleKey": ""},
            {"CharacterGuid": "G-CAR", "Location": {"X": 7, "Y": 8, "Z": 9},
             "VehicleKey": "DUKE"},
        ]
        identity = [
            {"CharacterGuid": "g-foot", "UniqueID": "1", "PlayerName": "F"},
            {"CharacterGuid": "g-empty", "UniqueID": "2", "PlayerName": "E"},
            {"CharacterGuid": "g-car", "UniqueID": "3", "PlayerName": "C"},
        ]
        with patch(
            "amc.api.player_positions_common._get_hidden_player_unique_ids",
            new=AsyncMock(return_value=(set(), set(), set())),
        ):
            roster, _ts = await _merge_masked_roster(locations, identity)
        by_guid = {r["CharacterGuid"]: r for r in roster}
        self.assertEqual(by_guid["G-FOOT"]["VehicleKey"], "None")
        self.assertEqual(by_guid["G-EMPTY"]["VehicleKey"], "None")
        self.assertEqual(by_guid["G-CAR"]["VehicleKey"], "DUKE")

