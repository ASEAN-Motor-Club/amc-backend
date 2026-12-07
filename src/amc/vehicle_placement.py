"""Road-snapped spawn placement for the ``/spawn`` command.

``/spawn`` drops a vehicle on the admin's own position, which puts it in the
ditch, in a hedge, or nose-down on a curve whenever the admin is not standing on
the tarmac.  This module moves the spawn onto the nearest ``MotorTownRoad``
centreline (when one is within :data:`SPAWN_SNAP_DISTANCE`), faces it along the
road in the direction that agrees with the admin's own facing, and lifts it by
the vehicle's own bounding box so a large vehicle cannot spawn with its chassis
inside the road.

Data sources:

* ``amc.grid_spline`` — the shipped Hermite road centreline dataset (497 roads),
  the same one ``/auto_grid`` walks.
* ``data/vehicle_bounds.json`` — per-asset actor boxes (``min_z``/``max_z`` and
  half extents in cm, relative to the actor origin at yaw 0).  Measured from the
  live server per game version; a per-``VehicleType`` fallback covers modded and
  not-yet-measured vehicles.

Coordinates are MotorTown world units (centimetres) throughout, and yaw is
degrees in UE convention (0 = +X, positive = towards +Y).
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from amc.grid_spline import HermiteRoad, load_roads, match_road

BOUNDS_PATH = Path(__file__).parent / "data" / "vehicle_bounds.json"

SPAWN_SNAP_DISTANCE = 2000.0  # cm; "snap if the road is within 20 m of the player"
SPAWN_MAX_HEIGHT = 1000.0  # cm; rejects a road flying over/under the player
SPAWN_LIFT_MARGIN = 5.0  # cm; clearance above the sampled ground
DEFAULT_ASSET = "default"

logger = logging.getLogger("amc.vehicle_placement")


@dataclass(frozen=True)
class VehicleBounds:
    """Actor-local box of a spawned vehicle, in cm, relative to its origin.

    ``min_z`` is negative when the box hangs below the actor origin (a chassis
    over its wheels), which is exactly the amount the spawn must be lifted by.
    """

    min_z: float = -130.0
    max_z: float = 350.0
    half_length: float = 500.0
    half_width: float = 160.0


@dataclass(frozen=True)
class SpawnPlacement:
    """One spawn position: world location (cm) and yaw (degrees)."""

    x: float
    y: float
    z: float
    yaw: float
    road_label: str
    road_distance: float


def _normalize_asset(asset_path: object) -> str:
    return str(asset_path or "").strip().lower()


@lru_cache(maxsize=1)
def load_vehicle_bounds(path: str | None = None) -> dict:
    """Load (and cache) the vehicle box table."""
    data_path = Path(path) if path else BOUNDS_PATH
    try:
        with open(data_path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        # A missing data file must not break spawning: the per-type defaults in
        # :class:`VehicleBounds` are already conservative.
        logger.warning("vehicle bounds table %s is missing; using built-in defaults", data_path)
        return {"vehicles": {}, "_fallback": {}}


def _bounds_from_entry(entry: dict | None) -> VehicleBounds:
    if not entry:
        return VehicleBounds()
    return VehicleBounds(
        min_z=float(entry.get("min_z", VehicleBounds.min_z)),
        max_z=float(entry.get("max_z", VehicleBounds.max_z)),
        half_length=float(entry.get("half_length", VehicleBounds.half_length)),
        half_width=float(entry.get("half_width", VehicleBounds.half_width)),
    )


def vehicle_bounds_for(
    asset_path: object,
    vehicle_type: str | None = None,
    *,
    table: dict | None = None,
) -> VehicleBounds:
    """Box for one asset, falling back to its ``vehicle_type`` then ``default``."""
    bounds_table = table if table is not None else load_vehicle_bounds()
    vehicles = bounds_table.get("vehicles", {}) or {}
    entry = vehicles.get(_normalize_asset(asset_path))
    if entry is None:
        fallbacks = bounds_table.get("_fallback", {}) or {}
        entry = fallbacks.get(vehicle_type or DEFAULT_ASSET) or fallbacks.get(DEFAULT_ASSET)
    return _bounds_from_entry(entry)


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def snap_to_road(
    point: Sequence[float],
    yaw: float,
    bounds: VehicleBounds | None = None,
    *,
    roads: Iterable[HermiteRoad] | None = None,
    max_distance: float = SPAWN_SNAP_DISTANCE,
    max_height: float = SPAWN_MAX_HEIGHT,
    ground_z: Callable[[float, float], float | None] | None = None,
    margin: float = SPAWN_LIFT_MARGIN,
) -> SpawnPlacement | None:
    """Place a vehicle of ``bounds`` on the road nearest ``point``.

    Returns ``None`` when there is no usable road, in which case the caller must
    fall back to spawning at the player's own position.

    * The XY position is the road centreline at the nearest arc position — the
      player's own lateral offset is not kept (``/spawn`` snaps to the spline).
    * The yaw follows the road's local tangent, with the sign taken ONCE from the
      player's facing so the car ends up pointing the way they are looking along
      the road, through any number of bends.
    * The height clears the highest ground under the vehicle's footprint: the road
      at the front and rear of the body (a crest), the terrain under all four
      corners (a camber or shoulder), lifted by ``-bounds.min_z`` so the actor's
      box bottom sits on that surface.
    """
    bounds = bounds or VehicleBounds()
    road_set = roads if roads is not None else load_roads()
    match = match_road(point, road_set)
    if match is None or match.distance > max_distance:
        return None

    road = match.road
    arc = match.arc
    centre = road.eval_arc(arc)
    if abs(centre[2] - point[2]) > max_height:
        # A road passing over or under the player (flyover): the XY match is
        # meaningless there, so spawn at the player instead of on the wrong deck.
        return None

    direction = road.direction_arc(arc)
    forward = (math.cos(math.radians(yaw)), math.sin(math.radians(yaw)), 0.0)
    travel_sign = 1.0 if _dot(direction, forward) >= 0 else -1.0
    travel = (direction[0] * travel_sign, direction[1] * travel_sign, 0.0)
    right = (-travel[1], travel[0], 0.0)

    # Highest surface under the footprint. The road is sampled at the front and
    # rear of the body because a crest lifts one end above the centreline; the
    # terrain is sampled at the corners because the shoulder can sit above the
    # road. ``max`` keeps a bridge deck (above the terrain) and lifts anything
    # that would otherwise spawn under it.
    heights = [centre[2], road.eval_arc(arc + travel_sign * bounds.half_length)[2]]
    heights.append(road.eval_arc(arc - travel_sign * bounds.half_length)[2])
    if ground_z is not None:
        for along in (bounds.half_length, -bounds.half_length):
            for across in (bounds.half_width, -bounds.half_width):
                sample_z = ground_z(
                    centre[0] + travel[0] * along + right[0] * across,
                    centre[1] + travel[1] * along + right[1] * across,
                )
                if sample_z is not None:
                    heights.append(sample_z)
    ground = max(heights)

    return SpawnPlacement(
        x=centre[0],
        y=centre[1],
        z=ground - bounds.min_z + margin,
        yaw=math.degrees(math.atan2(travel[1], travel[0])),
        road_label=road.label,
        road_distance=match.distance,
    )
