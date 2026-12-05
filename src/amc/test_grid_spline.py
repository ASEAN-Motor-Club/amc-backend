"""Tests for grid placement along the road splines (``amc.grid_spline``)."""

import itertools
import math
from unittest import TestCase

from amc.grid_spline import (
    HermiteRoad,
    compute_grid_slots,
    load_roads,
    match_road,
)

STRAIGHT = 100_000.0


def linear_road(points, closed=False, label="test-road"):
    """A polyline road: ``CIM_Linear`` needs no tangents, so geometry is exact."""
    return HermiteRoad.from_record(
        {
            "label": label,
            "closed": closed,
            "lane_width": None,
            "points": [[x, y, z, [0, 0, 0], [0, 0, 0], "CIM_Linear"] for x, y, z in points],
        }
    )


def circle_road(radius=5000.0, step_deg=15.0):
    """Closed polygonal ring, so heading rotates predictably with arc length."""
    points = []
    angle = 0.0
    while angle < 360.0 - 1e-9:
        rad = math.radians(angle)
        points.append((radius * math.cos(rad), radius * math.sin(rad), 0.0))
        angle += step_deg
    return linear_road(points, closed=True, label="circle")


def grid(
    road,
    anchor,
    forward,
    count=4,
    *,
    lateral_spacing=600.0,
    longitudinal_spacing=1000.0,
    initial_offset=1000.0,
    pole_side_right=True,
    reverse_starting_direction=False,
    max_match_height=1000.0,
    ground_z=None,
):
    return compute_grid_slots(
        anchor,
        forward,
        count,
        lateral_spacing=lateral_spacing,
        longitudinal_spacing=longitudinal_spacing,
        initial_offset=initial_offset,
        pole_side_right=pole_side_right,
        reverse_starting_direction=reverse_starting_direction,
        max_match_height=max_match_height,
        roads=(road,),
        ground_z=ground_z,
    )


class StraightRoadGridTests(TestCase):
    def test_rows_step_back_along_the_road(self):
        road = linear_road([(0.0, 0.0, 0.0), (STRAIGHT, 0.0, 0.0)])
        slots = grid(road, (50_000.0, 0.0, 0.0), (1.0, 0.0, 0.0), count=4)

        self.assertEqual([round(s.x) for s in slots], [49_000, 49_000, 48_000, 48_000])
        self.assertEqual([round(s.y) for s in slots], [300, -300, 300, -300])
        self.assertEqual([round(s.yaw) for s in slots], [0, 0, 0, 0])
        self.assertEqual([round(s.z) for s in slots], [20, 20, 20, 20])

    def test_pole_side_left_mirrors_the_lateral_offset(self):
        road = linear_road([(0.0, 0.0, 0.0), (STRAIGHT, 0.0, 0.0)])
        slots = grid(road, (50_000.0, 0.0, 0.0), (1.0, 0.0, 0.0), pole_side_right=False)
        self.assertEqual([round(s.y) for s in slots], [-300, 300, -300, 300])

    def test_start_line_facing_down_the_road_reverses_the_grid(self):
        road = linear_road([(0.0, 0.0, 0.0), (STRAIGHT, 0.0, 0.0)])
        slots = grid(road, (50_000.0, 0.0, 0.0), (-1.0, 0.0, 0.0), count=2)
        self.assertEqual([round(s.x) for s in slots], [51_000, 51_000])
        self.assertEqual([round(abs(s.yaw)) for s in slots], [180, 180])

    def test_reverse_starting_direction_seats_the_grid_on_the_other_side(self):
        """The flag moves the grid, it does not turn the cars around.

        ``reverse_starting_direction`` is documented as "the starting grid will
        be on the opposite side of the starting line" — so the rows go in front
        of the line and the cars still face the way they will drive.
        """
        road = linear_road([(0.0, 0.0, 0.0), (STRAIGHT, 0.0, 0.0)])
        slots = grid(
            road,
            (50_000.0, 0.0, 0.0),
            (1.0, 0.0, 0.0),
            count=2,
            reverse_starting_direction=True,
        )
        self.assertEqual([round(s.x) for s in slots], [51_000, 51_000])
        self.assertEqual([round(s.yaw) for s in slots], [0, 0])

    def test_offset_start_line_keeps_its_lateral_offset(self):
        road = linear_road([(0.0, 0.0, 0.0), (STRAIGHT, 0.0, 0.0)])
        # 250 cm right of the centreline (right of +X is +Y)
        slots = grid(road, (50_000.0, 250.0, 0.0), (1.0, 0.0, 0.0), count=2)
        self.assertEqual([round(s.y) for s in slots], [550, -50])

    def test_spline_height_drives_the_spawn_height(self):
        road = linear_road([(0.0, 0.0, 1000.0), (STRAIGHT, 0.0, 3000.0)])
        # road climbs 2000 cm over the road's length; 1000 cm back from the
        # anchor at 50_000 cm sits 20 cm lower, plus the 20 cm spawn lift
        slots = grid(road, (50_000.0, 0.0, 2000.0), (1.0, 0.0, 0.0), count=2)
        self.assertEqual([round(s.z) for s in slots], [2000, 2000])


class CurvedRoadGridTests(TestCase):
    def test_grid_follows_the_curve_instead_of_cutting_it(self):
        road = circle_road()
        anchor_arc = road.total_length * 0.25
        anchor = road.eval_arc(anchor_arc)
        forward = road.direction_arc(anchor_arc)
        slots = grid(road, anchor, forward, count=8)

        # every car stays on the road: only the lateral offset (+/- 300 cm) remains
        for slot in slots:
            _, distance = road.nearest_arc((slot.x, slot.y, slot.z))
            self.assertLess(distance, 400.0)

        # headings rotate with the road rather than staying pinned to the line
        yaw_spread = max(s.yaw for s in slots) - min(s.yaw for s in slots)
        self.assertGreater(yaw_spread, 15.0)

    def test_straight_layout_would_have_left_the_road(self):
        """Control: the old straight-line layout drifts off a curving road."""
        road = circle_road()
        anchor_arc = road.total_length * 0.25
        anchor = road.eval_arc(anchor_arc)
        forward = road.direction_arc(anchor_arc)
        back = 1000.0 + 3 * 1000.0
        legacy = (
            anchor[0] - forward[0] * back,
            anchor[1] - forward[1] * back,
            anchor[2],
        )
        _, legacy_distance = road.nearest_arc(legacy)
        self.assertGreater(legacy_distance, 1000.0)


class DegenerateGridTests(TestCase):
    def test_anchor_far_from_any_road_uses_the_straight_layout(self):
        road = linear_road([(0.0, 0.0, 0.0), (STRAIGHT, 0.0, 0.0)])
        anchor = (10_000_000.0, 10_000_000.0, 0.0)
        slots = grid(road, anchor, (0.0, 1.0, 0.0), count=4)
        # straight layout: rows step back along +Y, lateral offsets go along X
        self.assertEqual(
            [round(s.y) for s in slots],
            [9_999_000, 9_999_000, 9_998_000, 9_998_000],
        )
        self.assertEqual(
            [round(s.x) for s in slots],
            [9_999_700, 10_000_300, 9_999_700, 10_000_300],
        )
        self.assertEqual([round(s.yaw) for s in slots], [90, 90, 90, 90])

    def test_start_line_under_a_flyover_ignores_the_road_above_it(self):
        road = linear_road([(0.0, 0.0, 5000.0), (STRAIGHT, 0.0, 5000.0)])
        # direct hit in XY, 50 m below the road deck
        slots = grid(road, (50_000.0, 0.0, 0.0), (1.0, 0.0, 0.0), count=2)
        self.assertEqual([round(s.x) for s in slots], [49_000, 49_000])
        self.assertEqual([round(s.z) for s in slots], [20, 20])

    def test_falling_back_to_the_straight_layout_is_logged(self):
        road = linear_road([(0.0, 0.0, 0.0), (STRAIGHT, 0.0, 0.0)])
        with self.assertLogs("amc.grid_spline", level="WARNING") as logs:
            grid(road, (10_000_000.0, 10_000_000.0, 0.0), (0.0, 1.0, 0.0))
        self.assertIn("straight layout", " ".join(logs.output))

    def test_grid_longer_than_the_road_continues_straight(self):
        road = linear_road([(0.0, 0.0, 0.0), (3000.0, 0.0, 0.0)])
        slots = grid(road, (1000.0, 0.0, 0.0), (1.0, 0.0, 0.0), count=6)
        xs = [round(s.x) for s in slots[::2]]
        self.assertEqual(xs, [0, -1000, -2000])
        self.assertEqual(xs, sorted(xs, reverse=True))

    def test_no_players_no_slots(self):
        road = linear_road([(0.0, 0.0, 0.0), (STRAIGHT, 0.0, 0.0)])
        self.assertEqual(grid(road, (0.0, 0.0, 0.0), (1.0, 0.0, 0.0), count=0), [])

    def test_zero_forward_falls_back_to_plus_x(self):
        road = linear_road([(0.0, 0.0, 0.0), (STRAIGHT, 0.0, 0.0)])
        slots = compute_grid_slots(
            (10_000_000.0, 0.0, 0.0),
            (0.0, 0.0, 0.0),
            2,
            lateral_spacing=600.0,
            longitudinal_spacing=1000.0,
            initial_offset=1000.0,
            roads=(road,),
        )
        self.assertEqual([round(s.x) for s in slots], [9_999_000, 9_999_000])


class ShippedDatasetTests(TestCase):
    def test_dataset_loads_and_matches_the_nearest_road(self):
        roads = load_roads()
        self.assertGreater(len(roads), 400)
        for road in roads:
            self.assertGreaterEqual(len(road.points), 2)
            self.assertGreater(road.total_length, 0.0)

        # point taken from the shipped extraction (Jeju_World road centreline)
        match = match_road((264819.5648, 368900.0, -13753.3), roads)
        assert match is not None
        self.assertLess(match.distance, 100.0)
        self.assertTrue(match.road.label)


class HairpinFacingTests(TestCase):
    """Header must follow the road's travel direction, not the start vector.

    Once the road behind the start line bends past 90 degrees, the local tangent
    no longer agrees with the start line's own forward vector. Comparing the two
    (the pre-fix behaviour) flips the car 180 degrees and swaps the pole side.
    """

    def _assert_every_car_faces_travel(self, road, anchor_arc, count):
        anchor = road.eval_arc(anchor_arc)
        forward = road.direction_arc(anchor_arc)
        slots = grid(road, anchor, forward, count=count, longitudinal_spacing=1000.0)
        for slot in slots:
            heading = (
                math.cos(math.radians(slot.yaw)),
                math.sin(math.radians(slot.yaw)),
            )
            arc, _ = road.nearest_arc((slot.x, slot.y, slot.z))
            tangent = road.direction_arc(arc)
            forward_dot = heading[0] * tangent[0] + heading[1] * tangent[1]
            self.assertGreater(
                forward_dot,
                0.9,
                f"row car at ({slot.x:.0f}, {slot.y:.0f}) faces {slot.yaw:.0f} deg, "
                f"away from the road's travel direction",
            )
        return slots

    def test_grid_wrapping_a_tight_loop_still_faces_travel(self):
        # circumference ~6.3 km with 10 rows of 1 km: the grid wraps more than
        # half way round, where the tangent is opposite the start forward.
        road = circle_road(radius=1000.0, step_deg=10.0)
        self._assert_every_car_faces_travel(road, 0.0, count=20)

    def test_rows_keep_a_continuous_heading_through_a_uturn(self):
        road = circle_road(radius=1000.0, step_deg=10.0)
        slots = self._assert_every_car_faces_travel(road, 0.0, count=20)
        for previous, current in itertools.pairwise(slots):
            delta = (current.yaw - previous.yaw + 180.0) % 360.0 - 180.0
            self.assertLess(abs(delta), 90.0)


class GroundFloorTests(TestCase):
    """Slots are floored on the terrain, but a bridge deck stays put."""

    def test_cambered_road_never_spawns_underground(self):
        road = linear_road([(0.0, 0.0, 0.0), (STRAIGHT, 0.0, 0.0)])
        slots = grid(
            road,
            (50_000.0, 0.0, 0.0),
            (1.0, 0.0, 0.0),
            count=4,
            # terrain 500 cm higher than the centreline the slots follow
            ground_z=lambda x, y: 500.0,
        )
        self.assertEqual([round(s.z) for s in slots], [520, 520, 520, 520])

    def test_bridge_deck_is_not_dragged_down_to_the_terrain(self):
        road = linear_road([(0.0, 0.0, 5000.0), (STRAIGHT, 0.0, 5000.0)])
        slots = grid(
            road,
            (50_000.0, 0.0, 5000.0),
            (1.0, 0.0, 0.0),
            count=2,
            ground_z=lambda x, y: 0.0,
        )
        self.assertEqual([round(s.z) for s in slots], [5020, 5020])

    def test_straight_fallback_follows_the_terrain_instead_of_the_anchor(self):
        road = linear_road([(0.0, 0.0, 0.0), (STRAIGHT, 0.0, 0.0)])
        slots = grid(
            road,
            (10_000_000.0, 10_000_000.0, 100.0),
            (0.0, 1.0, 0.0),
            count=2,
            ground_z=lambda x, y: 1400.0,
        )
        self.assertEqual([round(s.z) for s in slots], [1420, 1420])

    def test_missing_terrain_leaves_the_height_alone(self):
        road = linear_road([(0.0, 0.0, 0.0), (STRAIGHT, 0.0, 0.0)])
        slots = grid(
            road,
            (50_000.0, 0.0, 0.0),
            (1.0, 0.0, 0.0),
            count=2,
            ground_z=lambda x, y: None,
        )
        self.assertEqual([round(s.z) for s in slots], [20, 20])
