"""Tests for ``/auto_grid <hash prefix>`` — grid ordered by a previous result."""

from contextlib import ExitStack
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, MagicMock, patch

from amc.commands.events import (
    _latest_finished_event,
    cmd_auto_grid,
    resolve_grid_order,
)
from amc.events import _race_direction
from amc.events import auto_starting_grid


def player(unique_id, character_guid="GUID"):
    return {
        "CharacterId": {"UniqueNetId": unique_id, "CharacterGuid": character_guid},
        "PlayerName": f"player-{unique_id}",
    }


class _Response:
    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class _Client:
    def __init__(self, players):
        self._players = players

    def get(self, url):
        return _Response({"data": [{"State": 1, "Players": self._players}]})


def game_event():
    event = MagicMock()
    event.guid = "A" * 32
    setup = event.race_setup
    setup.lateral_spacing = 600
    setup.longitudinal_spacing = 1000
    setup.initial_offset = 1000
    setup.pole_side_right = True
    setup.reverse_starting_direction = False
    setup.waypoints = [
        {
            "Location": {"X": 0.0, "Y": 0.0, "Z": 0.0},
            "Rotation": {"W": 1.0, "X": 0.0, "Y": 0.0, "Z": 0.0},
        }
    ]
    return event


def teleported_ids(mock_teleport):
    return [call.args[1] for call in mock_teleport.await_args_list]


class GridOrderTests(IsolatedAsyncioTestCase):
    async def test_ranked_drivers_are_gridded_in_rank_order(self):
        players = [player(111), player(222), player(333)]
        with (
            patch("amc.events.load_roads", return_value=()),
            patch("amc.events.teleport_player", new=AsyncMock()) as teleport,
            patch("amc.events.asyncio.sleep", new=AsyncMock()),
        ):
            placed = await auto_starting_grid(
                _Client(players), game_event(), grid_order=[333, 111]
            )

        self.assertEqual(placed, 2)
        # 333 was ranked higher than 111, so it takes pole (front row, pole side)
        self.assertEqual(teleported_ids(teleport), [333, 111])

    async def test_unranked_drivers_are_not_gridded(self):
        players = [player(111), player(222)]
        with (
            patch("amc.events.load_roads", return_value=()),
            patch("amc.events.teleport_player", new=AsyncMock()) as teleport,
            patch("amc.events.asyncio.sleep", new=AsyncMock()),
        ):
            placed = await auto_starting_grid(
                _Client(players), game_event(), grid_order=[222]
            )

        self.assertEqual(placed, 1)
        self.assertEqual(teleported_ids(teleport), [222])

    async def test_ranked_driver_who_left_the_event_is_skipped(self):
        players = [player(111)]
        with (
            patch("amc.events.load_roads", return_value=()),
            patch("amc.events.teleport_player", new=AsyncMock()) as teleport,
            patch("amc.events.asyncio.sleep", new=AsyncMock()),
        ):
            placed = await auto_starting_grid(
                _Client(players), game_event(), grid_order=[999, 111]
            )

        self.assertEqual(placed, 1)
        self.assertEqual(teleported_ids(teleport), [111])

    async def test_no_ranked_driver_in_the_event_raises(self):
        players = [player(111)]
        with (
            patch("amc.events.load_roads", return_value=()),
            patch("amc.events.teleport_player", new=AsyncMock()),
            patch("amc.events.asyncio.sleep", new=AsyncMock()),
            self.assertRaises(Exception) as raised,
        ):
            await auto_starting_grid(
                _Client(players), game_event(), grid_order=[999]
            )
        self.assertIn("None of the ranked drivers", str(raised.exception))

    async def test_no_grid_order_keeps_everyone_in_event_order(self):
        players = [player(111), player(222)]
        with (
            patch("amc.events.load_roads", return_value=()),
            patch("amc.events.teleport_player", new=AsyncMock()) as teleport,
            patch("amc.events.asyncio.sleep", new=AsyncMock()),
        ):
            placed = await auto_starting_grid(_Client(players), game_event())

        self.assertEqual(placed, 2)
        self.assertEqual(teleported_ids(teleport), [111, 222])


class AutoGridCommandTests(IsolatedAsyncioTestCase):
    def _ctx(self):
        ctx = MagicMock()
        ctx.reply = AsyncMock()
        ctx.character = MagicMock()
        ctx.http_client_mod = MagicMock()
        return ctx

    def _stack(self, active_event):
        """Patch the two managers the active-event lookup touches.

        ``Exists(GameEventCharacter.objects.filter(...))`` is built before the
        outer ``filter`` call, so the inner manager must be mocked too or Django
        refuses to build the subquery with a mock as the character.
        """
        stack = ExitStack()
        queryset = MagicMock()
        queryset.select_related.return_value.order_by.return_value.afirst = AsyncMock(
            return_value=active_event
        )
        stack.enter_context(
            patch("amc.commands.events.GameEventCharacter.objects.filter")
        )
        stack.enter_context(
            patch(
                "amc.commands.events.GameEvent.objects.filter",
                return_value=queryset,
            )
        )
        return stack

    async def test_hash_prefix_forwards_the_ranked_order(self):
        ctx = self._ctx()
        previous = MagicMock()
        previous.id = 225
        previous.guid = "4A83E3484E1B3B3044F2A0B4FB142AF7"

        with (
            self._stack(MagicMock()),
            patch(
                "amc.commands.events.resolve_grid_order",
                new=AsyncMock(return_value=([333, 111], previous, 2)),
            ),
            patch(
                "amc.commands.events.auto_starting_grid",
                new=AsyncMock(return_value=2),
            ) as grid,
        ):
            await cmd_auto_grid(ctx, "4A83")

        assert grid.await_args is not None
        self.assertEqual(grid.await_args.kwargs["grid_order"], [333, 111])
        reply = ctx.reply.await_args.args[0]
        self.assertIn("2 of 2 classified finishers", reply)
        self.assertIn("#225", reply)

    async def test_unresolvable_hash_prefix_replies_and_does_not_grid(self):
        ctx = self._ctx()
        with (
            self._stack(MagicMock()),
            patch(
                "amc.commands.events.resolve_grid_order",
                new=AsyncMock(side_effect=ValueError("No event matches hash ZZ")),
            ),
            patch("amc.commands.events.auto_starting_grid", new=AsyncMock()) as grid,
        ):
            await cmd_auto_grid(ctx, "ZZ")

        grid.assert_not_awaited()
        self.assertIn("No event matches hash ZZ", ctx.reply.await_args.args[0])

    async def test_no_argument_grids_everyone_the_old_way(self):
        ctx = self._ctx()
        with (
            self._stack(MagicMock()),
            patch("amc.commands.events.auto_starting_grid", new=AsyncMock()) as grid,
        ):
            await cmd_auto_grid(ctx)

        assert grid.await_args is not None
        self.assertIsNone(grid.await_args.kwargs.get("grid_order"))
        ctx.reply.assert_not_awaited()

    async def test_hash_prefixed_id_is_accepted(self):
        """The embed shows `Event #225`, so `#225` must work too."""
        ctx = self._ctx()
        previous = MagicMock()
        previous.id = 225
        with (
            self._stack(MagicMock()),
            patch(
                "amc.commands.events.resolve_grid_order",
                new=AsyncMock(return_value=([333], previous, 1)),
            ) as resolve,
            patch(
                "amc.commands.events.auto_starting_grid",
                new=AsyncMock(return_value=1),
            ),
        ):
            await cmd_auto_grid(ctx, "#225")

        assert resolve.await_args is not None
        self.assertEqual(resolve.await_args.args[0], "#225")

    async def test_nobody_ranked_present_replies_instead_of_raising(self):
        ctx = self._ctx()
        with (
            self._stack(MagicMock()),
            patch(
                "amc.commands.events.resolve_grid_order",
                new=AsyncMock(return_value=([333], MagicMock(id=225), 1)),
            ),
            patch(
                "amc.commands.events.auto_starting_grid",
                new=AsyncMock(
                    side_effect=ValueError("None of the ranked drivers are in this event")
                ),
            ),
        ):
            await cmd_auto_grid(ctx, "225")

        self.assertIn("None of the ranked drivers", ctx.reply.await_args.args[0])

    async def test_not_in_an_event_replies_without_gridding(self):
        ctx = self._ctx()
        with (
            self._stack(None),
            patch("amc.commands.events.auto_starting_grid", new=AsyncMock()) as grid,
        ):
            await cmd_auto_grid(ctx, "4A83")

        grid.assert_not_awaited()
        ctx.reply.assert_awaited()

class LatestFinishedEventTests(IsolatedAsyncioTestCase):
    def _patch_participants(self, participant):
        queryset = MagicMock()
        queryset.select_related.return_value.order_by.return_value.afirst = AsyncMock(
            return_value=participant
        )
        return patch(
            "amc.commands.events.GameEventCharacter.objects.filter",
            return_value=queryset,
        )

    async def test_returns_the_newest_finished_event_of_the_caller(self):
        previous = MagicMock()
        participant = MagicMock()
        participant.game_event = previous
        with self._patch_participants(participant):
            self.assertIs(await _latest_finished_event(MagicMock()), previous)

    async def test_no_finished_event_raises_a_user_facing_message(self):
        with (
            self._patch_participants(None),
            self.assertRaises(ValueError) as raised,
        ):
            await _latest_finished_event(MagicMock())
        self.assertIn("no finished event", str(raised.exception))

    async def test_missing_character_raises(self):
        with self.assertRaises(ValueError):
            await _latest_finished_event(None)

def _aiter(items):
    async def gen():
        for item in items:
            yield item

    return gen()


def _finisher(unique_id):
    return SimpleNamespace(
        character=SimpleNamespace(player=SimpleNamespace(unique_id=unique_id))
    )


class _EventQuery:
    """Minimal stand-in for the event queryset: afirst() is awaitable."""

    def __init__(self, event):
        self._event = event
        self.filter_kwargs = None

    def select_related(self, *args, **kwargs):
        return self

    def filter(self, *args, **kwargs):
        self.filter_kwargs = kwargs
        return self

    async def afirst(self):
        return self._event


class _RowQuery:
    """Minimal stand-in for the participant queryset: async-iterable rows."""

    def __init__(self, rows):
        self._rows = list(rows)

    def select_related(self, *args, **kwargs):
        return self

    def order_by(self, *args, **kwargs):
        return self

    def __aiter__(self):
        return _aiter(self._rows)


class EventIdResolutionTests(IsolatedAsyncioTestCase):
    """The argument is the GameEvent id (`#225`), not a guid and not a route."""

    def _patch(self, previous, rows):
        self.qs = _EventQuery(previous)
        self.stack = ExitStack()
        self.stack.enter_context(
            patch(
                "amc.commands.events.GameEvent.objects.select_related",
                return_value=self.qs,
            )
        )
        self.stack.enter_context(
            patch(
                "amc.commands.events.GameEventCharacter.objects.filter",
                side_effect=lambda *a, **k: _RowQuery(rows),
            )
        )
        return self.stack

    async def test_event_id_selects_that_events_classification(self):
        previous = SimpleNamespace(id=225, state=3)
        rows = [_finisher(333), _finisher(111)]
        with self._patch(previous, rows):
            ids, event, ranked = await resolve_grid_order("225")

        self.assertEqual(ids, [333, 111])
        self.assertIs(event, previous)
        self.assertEqual(ranked, 2)
        self.assertEqual(self.qs.filter_kwargs, {"pk": 225})

    async def test_hash_prefixed_id_still_resolves(self):
        previous = SimpleNamespace(id=225, state=3)
        with self._patch(previous, [_finisher(333)]):
            ids, _event, _ranked = await resolve_grid_order("#225")

        self.assertEqual(ids, [333])
        self.assertEqual(self.qs.filter_kwargs, {"pk": 225})

    async def test_unknown_event_id_raises(self):
        with self._patch(None, []), self.assertRaises(ValueError) as raised:
            await resolve_grid_order("999")
        self.assertIn("No event #999", str(raised.exception))

    async def test_unfinished_event_raises_instead_of_gridding_stale_ranks(self):
        previous = SimpleNamespace(id=226, state=2)
        with self._patch(previous, []), self.assertRaises(ValueError) as raised:
            await resolve_grid_order("226")
        self.assertIn("not finished yet", str(raised.exception))

    async def test_non_numeric_argument_raises(self):
        with self._patch(None, []), self.assertRaises(ValueError) as raised:
            await resolve_grid_order("8f5382fb")
        self.assertIn("must be a number", str(raised.exception))

    async def test_event_with_no_classified_finishers_raises(self):
        previous = SimpleNamespace(id=225, state=3)
        with self._patch(previous, []), self.assertRaises(ValueError) as raised:
            await resolve_grid_order("225")
        self.assertIn("no classified finishers", str(raised.exception))


IDENTITY_QUAT = {"X": 0.0, "Y": 0.0, "Z": 0.0, "W": 1.0}


def waypoint(x, y, z=0.0):
    return {"Location": {"X": x, "Y": y, "Z": z}, "Rotation": IDENTITY_QUAT}


class RaceDirectionTests(TestCase):
    """Travel direction comes from the waypoint ORDER, not the start rotation.

    Across the staging race setups the start line's stored rotation disagrees
    with waypoint 0 -> 1 on ~44% of routes; trusting it lays the grid out in
    front of the line with every car facing backwards.
    """

    def test_waypoint_order_beats_a_contradicting_rotation(self):
        # identity quaternion: -X forward, but the route heads +X
        direction = _race_direction([waypoint(0, 0), waypoint(5000, 0)], IDENTITY_QUAT)
        self.assertAlmostEqual(direction["X"], 1.0, places=6)
        self.assertAlmostEqual(direction["Y"], 0.0, places=6)

    def test_rotation_is_used_when_waypoints_agree(self):
        direction = _race_direction([waypoint(0, 0), waypoint(-5000, 0)], IDENTITY_QUAT)
        self.assertAlmostEqual(direction["X"], -1.0, places=6)

    def test_single_waypoint_falls_back_to_the_rotation(self):
        direction = _race_direction([waypoint(0, 0)], IDENTITY_QUAT)
        self.assertAlmostEqual(direction["X"], -1.0, places=6)

    def test_coincident_waypoints_fall_back_to_the_rotation(self):
        direction = _race_direction([waypoint(0, 0), waypoint(50, 0)], IDENTITY_QUAT)
        self.assertAlmostEqual(direction["X"], -1.0, places=6)

    def test_no_race_setup_waypoints_falls_back_to_the_rotation(self):
        direction = _race_direction([], IDENTITY_QUAT)
        self.assertAlmostEqual(direction["X"], -1.0, places=6)