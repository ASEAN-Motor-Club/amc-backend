"""Tests for road-snapped spawn placement (``amc.vehicle_placement``)."""

import math
from unittest import TestCase

from amc.grid_spline import HermiteRoad
from amc.vehicle_placement import (
    VehicleBounds,
    load_vehicle_bounds,
    snap_to_road,
    vehicle_bounds_for,
)

LENGTH = 100_000.0

SMALL = VehicleBounds(min_z=-80.0, max_z=160.0, half_length=220.0, half_width=95.0)
FIRE_ENGINE = VehicleBounds(min_z=-130.0, max_z=320.0, half_length=550.0, half_width=130.0)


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
    """Closed polygonal ring, so the tangent rotates predictably with arc length."""
    points = []
    angle = 0.0
    while angle < 360.0 - 1e-9:
        rad = math.radians(angle)
        points.append((radius * math.cos(rad), radius * math.sin(rad), 0.0))
        angle += step_deg
    return linear_road(points, closed=True, label="circle")


def snap(point, yaw, bounds=SMALL, *, roads, ground_z=None):
    """Placement for a case that must match; fails the test when it does not."""
    placement = snap_to_road(point, yaw, bounds, roads=roads, ground_z=ground_z)
    assert placement is not None, "expected a placement"
    return placement


class StraightRoadSnapTests(TestCase):
    def setUp(self):
        self.road = linear_road([(0.0, 0.0, 0.0), (LENGTH, 0.0, 0.0)])

    def test_snaps_to_the_centreline(self):
        placement = snap(
            (50_000.0, 1_500.0, 0.0), 0.0, SMALL, roads=(self.road,), ground_z=None
        )

        self.assertAlmostEqual(placement.x, 50_000.0, delta=1.0)
        self.assertAlmostEqual(placement.y, 0.0, delta=1.0)
        self.assertAlmostEqual(placement.yaw, 0.0, delta=0.1)
        self.assertAlmostEqual(placement.road_distance, 1_500.0, delta=1.0)

    def test_lifts_the_box_bottom_above_the_road(self):
        placement = snap((50_000.0, 0.0, 0.0), 0.0, SMALL, roads=(self.road,))

        # road at z=0, box hangs 80 cm below the origin, 5 cm margin
        self.assertAlmostEqual(placement.z, 85.0)

    def test_larger_vehicle_is_lifted_further(self):
        small = snap((50_000.0, 0.0, 0.0), 0.0, SMALL, roads=(self.road,))
        fire = snap((50_000.0, 0.0, 0.0), 0.0, FIRE_ENGINE, roads=(self.road,))

        self.assertAlmostEqual(fire.z - small.z, 50.0)

    def test_yaw_follows_the_player_when_facing_forward(self):
        placement = snap((50_000.0, 0.0, 0.0), 0.0, SMALL, roads=(self.road,))

        self.assertAlmostEqual(placement.yaw, 0.0)

    def test_yaw_flips_when_the_player_faces_the_other_way(self):
        placement = snap((50_000.0, 0.0, 0.0), 180.0, SMALL, roads=(self.road,))

        self.assertAlmostEqual(abs(placement.yaw), 180.0)

    def test_no_snap_when_the_road_is_beyond_20m(self):
        placement = snap_to_road((50_000.0, 2_100.0, 0.0), 0.0, SMALL, roads=(self.road,))

        self.assertIsNone(placement)

    def test_snaps_at_exactly_the_20m_boundary(self):
        placement = snap((50_000.0, 1_999.0, 0.0), 0.0, SMALL, roads=(self.road,))

        self.assertIsNotNone(placement)

    def test_no_snap_without_any_road(self):
        self.assertIsNone(snap_to_road((0.0, 0.0, 0.0), 0.0, SMALL, roads=()))


class CurveAndHeightTests(TestCase):
    def test_yaw_follows_the_road_tangent_through_a_bend(self):
        road = circle_road()
        # top of the ring: centreline point (0, 5000), tangent towards -X
        placement = snap((0.0, 5_600.0, 0.0), 180.0, SMALL, roads=(road,))

        self.assertAlmostEqual(abs(placement.yaw), 180.0, delta=8.0)

    def test_crest_lifts_the_spawn_above_the_centreline_height(self):
        # 20% grade: 100 cm of rise per 500 cm of run
        road = linear_road([(0.0, 0.0, 0.0), (10_000.0, 0.0, 2_000.0)])
        placement = snap((5_000.0, 0.0, 1_000.0), 0.0, FIRE_ENGINE, roads=(road,))

        # front of the body is ~max(550) cm up the grade: +110 cm over the centre
        self.assertGreater(placement.z, 1_000.0 + 130.0 + 100.0)

    def test_terrain_above_the_road_raises_the_spawn(self):
        road = linear_road([(0.0, 0.0, 0.0), (LENGTH, 0.0, 0.0)])
        placement = snap(
            (50_000.0, 0.0, 0.0),
            0.0,
            SMALL,
            roads=(road,),
            ground_z=lambda x, y: 250.0,
        )

        self.assertAlmostEqual(placement.z, 250.0 + 80.0 + 5.0)

    def test_terrain_below_the_road_does_not_lower_the_spawn(self):
        road = linear_road([(0.0, 0.0, 0.0), (LENGTH, 0.0, 0.0)])
        placement = snap(
            (50_000.0, 0.0, 0.0),
            0.0,
            SMALL,
            roads=(road,),
            ground_z=lambda x, y: -900.0,
        )

        self.assertAlmostEqual(placement.z, 85.0)

    def test_a_flyover_above_the_player_is_not_used(self):
        road = linear_road([(0.0, 0.0, 3_000.0), (LENGTH, 0.0, 3_000.0)])
        placement = snap_to_road((50_000.0, 0.0, 0.0), 0.0, SMALL, roads=(road,))

        self.assertIsNone(placement)


BOUNDS_TABLE = {
    "vehicles": {
        "/game/cars/models/tuscan/tuscan.tuscan_c": {
            "min_z": -70.0,
            "max_z": 150.0,
            "half_length": 210.0,
            "half_width": 92.0,
        }
    },
    "_fallback": {
        "Truck": {"min_z": -110.0, "max_z": 280.0, "half_length": 380.0, "half_width": 130.0},
        "default": {"min_z": -130.0, "max_z": 350.0, "half_length": 650.0, "half_width": 160.0},
    },
}


class VehicleBoundsTableTests(TestCase):
    def test_asset_entry_wins_and_is_case_insensitive(self):
        bounds = vehicle_bounds_for(
            "/Game/Cars/Models/Tuscan/Tuscan.Tuscan_C", "Truck", table=BOUNDS_TABLE
        )

        self.assertEqual(bounds.half_length, 210.0)

    def test_unknown_asset_falls_back_to_its_type(self):
        bounds = vehicle_bounds_for("/Game/Mods/Wrecker_C", "Truck", table=BOUNDS_TABLE)

        self.assertEqual(bounds.half_length, 380.0)

    def test_unknown_type_falls_back_to_default(self):
        bounds = vehicle_bounds_for("/Game/Mods/Wrecker_C", "Hovercraft", table=BOUNDS_TABLE)

        self.assertEqual(bounds.half_length, 650.0)

    def test_shipped_table_parses_and_covers_every_type(self):
        table = load_vehicle_bounds()

        for vehicle_type in ("Small", "Pickup", "Truck", "SemiTractor", "Bus", "default"):
            self.assertIn(vehicle_type, table["_fallback"])
            bounds = vehicle_bounds_for("/Game/Nothing_C", vehicle_type, table=table)
            self.assertLess(bounds.min_z, 0.0)
