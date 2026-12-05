"""Starting-grid placement along the shipped MotorTownRoad splines.

``/auto_grid`` used to lay every row out on one straight line behind the start
line, which pushes cars off the road (or through the inside of the corner)
whenever the start section curves. This module walks the road's own centreline
instead:

* the anchor (``RaceSetup`` waypoint 0) is matched to the nearest
  ``MotorTownRoad`` spline,
* each grid row is a point a fixed arc distance *behind* the start line along
  that spline, keeping the lateral distance the start line itself has from the
  centreline (so a start line drawn on the shoulder stays on the shoulder),
* every car faces the local road heading, so the grid curves with the road.

Data source: ``data/jeju_roads.json.gz``, the offline ``MotorTownRoad``
extraction (497 road actors, world-space Hermite control points with
arrive/leave tangents). Regenerate it with
``scripts/build_grid_roads_data.py`` — see the ``motortown-road-spline-extraction``
skill. Coordinates are centimetres (MotorTown world units) throughout.

The curve model mirrors ``mt_route`` (the RaceCam route builder): segment i
spans control points i -> i+1 with tangent ``leave[i]`` at the start and
``arrive[i+1]`` at the end, parameter s in [0, 1]; ``CIM_Linear`` lerps and
``CIM_Constant`` holds. Closed roads wrap. Arc-length queries binary-search a
per-segment table built at uniform s, so spacing along a strongly non-uniform
Hermite segment is still correct.
"""

from __future__ import annotations

import gzip
import json
import logging
import math
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

CENTERLINE_PATH = Path(__file__).parent / "data" / "jeju_roads.json.gz"

FINE_SUBDIV = 16  # Hermite subdivisions per segment for the arc-length tables
EPS = 1e-9
DEFAULT_MATCH_DISTANCE = 3000.0  # cm; a start line should sit on the road
DEFAULT_MATCH_HEIGHT = 1000.0  # cm; rejects a road on a flyover above the line
DEFAULT_GRID_LIFT = 20.0  # cm above the road surface, as the straight grid did

logger = logging.getLogger("amc.grid_spline")

Point = tuple[float, float, float]


# --- small vector helpers ---------------------------------------------------


def _sub(a: Point, b: Point) -> Point:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _add(a: Point, b: Point) -> Point:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _scale(a: Point, k: float) -> Point:
    return (a[0] * k, a[1] * k, a[2] * k)


def _dot(a: Point, b: Point) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _norm(a: Point) -> float:
    return math.sqrt(_dot(a, a))


def _dist_xy(a: Sequence[float], b: Sequence[float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


# --- Hermite road model -----------------------------------------------------


@dataclass(frozen=True)
class HermitePoint:
    pos: Point
    arrive: Point
    leave: Point
    mode: str  # 'user' | 'linear' | 'constant'


@dataclass
class HermiteRoad:
    label: str
    closed: bool
    lane_width: float | None
    points: list[HermitePoint]
    _seg_tables: list[list[tuple[float, Point]]] = field(
        default_factory=list, repr=False
    )
    _seg_lengths: list[float] = field(default_factory=list, repr=False)
    _bbox: tuple[float, float, float, float] | None = field(default=None, repr=False)

    @classmethod
    def from_record(cls, rec: dict) -> HermiteRoad:
        points = []
        for p in rec["points"]:
            x, y, z, arrive, leave, mode = p
            raw_mode = str(mode)
            if "Linear" in raw_mode:
                m = "linear"
            elif "Constant" in raw_mode:
                m = "constant"
            else:
                m = "user"
            points.append(
                HermitePoint(
                    (float(x), float(y), float(z)),
                    (float(arrive[0]), float(arrive[1]), float(arrive[2])),
                    (float(leave[0]), float(leave[1]), float(leave[2])),
                    m,
                )
            )
        if len(points) < 2:
            raise ValueError(f"road {rec.get('label')!r} has <2 control points")
        road = cls(
            label=str(rec.get("label", "")),
            closed=bool(rec.get("closed", False)),
            lane_width=rec.get("lane_width"),
            points=points,
        )
        road._build_tables()
        return road

    # -- arc-length tables ----------------------------------------------

    def _build_tables(self) -> None:
        self._seg_tables = []
        self._seg_lengths = []
        n_seg = len(self.points) if self.closed else len(self.points) - 1
        for i in range(n_seg):
            table = []
            total = 0.0
            prev = self.eval_segment(i, 0.0)
            table.append((0.0, prev))
            for k in range(1, FINE_SUBDIV + 1):
                s = k / FINE_SUBDIV
                pt = self.eval_segment(i, s)
                total += _dist_xy(prev, pt)
                table.append((total, pt))
                prev = pt
            self._seg_tables.append(table)
            self._seg_lengths.append(total)
        xs = [pt[0] for table in self._seg_tables for _, pt in table]
        ys = [pt[1] for table in self._seg_tables for _, pt in table]
        self._bbox = (min(xs), max(xs), min(ys), max(ys))

    def bbox_distance_xy(self, point: Sequence[float]) -> float:
        """Lower bound on the XY distance from ``point`` to this road."""
        if self._bbox is None:
            return 0.0
        min_x, max_x, min_y, max_y = self._bbox
        dx = max(min_x - point[0], 0.0, point[0] - max_x)
        dy = max(min_y - point[1], 0.0, point[1] - max_y)
        return math.hypot(dx, dy)

    # -- geometry --------------------------------------------------------

    @property
    def total_length(self) -> float:
        return sum(self._seg_lengths)

    def n_segments(self) -> int:
        return len(self._seg_lengths)

    def eval_segment(self, i: int, s: float) -> Point:
        i %= len(self.points)
        j = (i + 1) % len(self.points)
        p0, p1 = self.points[i], self.points[j]
        if p0.mode == "constant":
            return p0.pos
        s = min(max(s, 0.0), 1.0)
        if p0.mode == "linear":
            return _add(p0.pos, _scale(_sub(p1.pos, p0.pos), s))
        s2, s3 = s * s, s * s * s
        h00 = 2 * s3 - 3 * s2 + 1
        h10 = s3 - 2 * s2 + s
        h01 = -2 * s3 + 3 * s2
        h11 = s3 - s2
        return _add(
            _add(_scale(p0.pos, h00), _scale(p0.leave, h10)),
            _add(_scale(p1.pos, h01), _scale(p1.arrive, h11)),
        )

    def derivative_segment(self, i: int, s: float) -> Point:
        i %= len(self.points)
        j = (i + 1) % len(self.points)
        p0, p1 = self.points[i], self.points[j]
        if p0.mode == "constant":
            return (0.0, 0.0, 0.0)
        if p0.mode == "linear":
            return _sub(p1.pos, p0.pos)
        s2 = s * s
        dh00 = 6 * s2 - 6 * s
        dh10 = 3 * s2 - 4 * s + 1
        dh01 = -6 * s2 + 6 * s
        dh11 = 3 * s2 - 2 * s
        return _add(
            _add(_scale(p0.pos, dh00), _scale(p0.leave, dh10)),
            _add(_scale(p1.pos, dh01), _scale(p1.arrive, dh11)),
        )

    def wrap_arc(self, arc: float) -> float:
        length = self.total_length
        if self.closed and length > EPS:
            return arc % length
        return min(max(arc, 0.0), length)

    def _segment_of_arc(self, arc: float) -> tuple[int, float]:
        arc = self.wrap_arc(arc)
        acc = 0.0
        for i, seg_len in enumerate(self._seg_lengths):
            if arc <= acc + seg_len + EPS or i == self.n_segments() - 1:
                return i, max(0.0, arc - acc)
            acc += seg_len
        return self.n_segments() - 1, self._seg_lengths[-1]

    def _s_of_arc(self, i: int, arc_in_segment: float) -> float:
        table = self._seg_tables[i]
        if arc_in_segment <= table[0][0]:
            return 0.0
        hi = len(table) - 1
        if arc_in_segment >= table[hi][0]:
            return 1.0
        lo = 0
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if table[mid][0] <= arc_in_segment:
                lo = mid
            else:
                hi = mid
        a0, a1 = table[lo][0], table[hi][0]
        if a1 - a0 <= EPS:
            return hi / FINE_SUBDIV
        frac = (arc_in_segment - a0) / (a1 - a0)
        return (lo + frac) / FINE_SUBDIV

    def eval_arc(self, arc: float) -> Point:
        i, a = self._segment_of_arc(arc)
        return self.eval_segment(i, self._s_of_arc(i, a))

    def direction_arc(self, arc: float) -> Point:
        """Unit XY direction (z=0) of the road at an arc position."""
        i, a = self._segment_of_arc(arc)
        s = self._s_of_arc(i, a)
        d = self.derivative_segment(i, s)
        if math.hypot(d[0], d[1]) <= EPS:
            d = _sub(
                self.eval_segment(i, min(1.0, s + 0.01)),
                self.eval_segment(i, s),
            )
        if math.hypot(d[0], d[1]) <= EPS:
            d = _sub(self.points[(i + 1) % len(self.points)].pos, self.points[i].pos)
        length = math.hypot(d[0], d[1])
        if length <= EPS:
            return (1.0, 0.0, 0.0)
        return (d[0] / length, d[1] / length, 0.0)

    def nearest_arc(self, point: Sequence[float]) -> tuple[float, float]:
        """(arc, XY distance) of the nearest point on the road."""
        best_arc, best_dist = 0.0, float("inf")
        best_step = 250.0
        for i, table in enumerate(self._seg_tables):
            seg_start = sum(self._seg_lengths[:i])
            for k, (arc_in_segment, pt) in enumerate(table):
                d = _dist_xy(pt, point)
                if d < best_dist:
                    best_dist = d
                    best_arc = seg_start + arc_in_segment
                    neighbours = table[max(k - 1, 0) : k + 2]
                    if len(neighbours) > 1:
                        best_step = neighbours[-1][0] - neighbours[0][0]
        if best_dist == float("inf"):
            return 0.0, float("inf")
        # refine over the bracketing window (ternary search on arc position)
        window = max(best_step, 250.0)
        lo = max(0.0, best_arc - window)
        hi = min(self.total_length, best_arc + window)
        # ~(2/3)**40 of the bracket: sub-millimetre on any real segment length
        for _ in range(40):
            m1 = lo + (hi - lo) / 3.0
            m2 = hi - (hi - lo) / 3.0
            if _dist_xy(self.eval_arc(m1), point) < _dist_xy(self.eval_arc(m2), point):
                hi = m2
            else:
                lo = m1
        arc = self.wrap_arc((lo + hi) / 2.0)
        return arc, min(best_dist, _dist_xy(self.eval_arc(arc), point))


# --- dataset ----------------------------------------------------------------


@lru_cache(maxsize=1)
def load_roads(path: str | None = None) -> tuple[HermiteRoad, ...]:
    """Load (and cache) the shipped road centreline dataset."""
    data_path = Path(path) if path else CENTERLINE_PATH
    with gzip.open(data_path, "rb") as fh:
        records = json.loads(fh.read().decode("utf-8"))
    return tuple(HermiteRoad.from_record(rec) for rec in records)


@dataclass(frozen=True)
class RoadMatch:
    road: HermiteRoad
    arc: float
    distance: float


def match_road(
    point: Sequence[float], roads: Iterable[HermiteRoad]
) -> RoadMatch | None:
    """Nearest road for a world position, or None when there are no roads."""
    best: RoadMatch | None = None
    for road in roads:
        # bbox distance is a true lower bound; skip roads that cannot win
        if best is not None and road.bbox_distance_xy(point) >= best.distance:
            continue
        arc, distance = road.nearest_arc(point)
        if best is None or distance < best.distance:
            best = RoadMatch(road=road, arc=arc, distance=distance)
    return best


# --- grid layout ------------------------------------------------------------


@dataclass(frozen=True)
class GridSlot:
    """One grid position: world location (cm) and yaw (degrees)."""

    x: float
    y: float
    z: float
    yaw: float


def _right_of(direction: Point) -> Point:
    """Unit vector 90 degrees to the *right* of a travel direction (UE, Z up)."""
    return (-direction[1], direction[0], 0.0)


def compute_grid_slots(
    anchor: Sequence[float],
    forward: Sequence[float],
    count: int,
    *,
    lateral_spacing: float,
    longitudinal_spacing: float,
    initial_offset: float,
    pole_side_right: bool = True,
    reverse_starting_direction: bool = False,
    roads: Iterable[HermiteRoad] | None = None,
    max_match_distance: float = DEFAULT_MATCH_DISTANCE,
    max_match_height: float = DEFAULT_MATCH_HEIGHT,
    lift: float = DEFAULT_GRID_LIFT,
    ground_z: Callable[[float, float], float | None] | None = None,
) -> list[GridSlot]:
    """Place ``count`` cars in two-wide rows behind ``anchor``.

    ``anchor`` is ``RaceSetup`` waypoint 0 (the start line) and ``forward`` its
    forward direction in world space. Rows follow the road the start line sits
    on; if no road is close enough the old straight-line layout is used, and an
    open road that runs out simply continues straight.

    Road matching is XY-only, so ``max_match_height`` rejects a road that passes
    over or under the start line (a flyover) rather than laying the grid out on
    the wrong deck.

    ``forward`` is the RACE direction. Rows are laid out behind the start line
    and every car faces the road's travel direction — never the start line's own
    vector — because a road that bends more than 90 degrees behind the line
    stops agreeing with it.

    ``ground_z`` (optional) maps world X/Y to terrain height in cm. It is used as
    a floor so a slot can never sit under the terrain (cambered road, grid drawn
    on the shoulder, rows extrapolated past the end of a spline). A bridge deck
    is unaffected: the deck is above the terrain, so the maximum keeps it.
    """
    if count <= 0:
        return []
    anchor = (float(anchor[0]), float(anchor[1]), float(anchor[2]))
    fwd_len = math.hypot(forward[0], forward[1])
    if fwd_len <= EPS:
        forward = (1.0, 0.0, 0.0)
    else:
        forward = (forward[0] / fwd_len, forward[1] / fwd_len, 0.0)
    pole_multiplier = 1.0 if pole_side_right else -1.0

    match = None
    if max_match_distance > 0:
        match = match_road(anchor, roads if roads is not None else load_roads())
        if match is not None and match.distance > max_match_distance:
            match = None
        if match is not None:
            height = match.road.eval_arc(match.arc)[2] - anchor[2]
            if abs(height) > max_match_height:
                match = None
        if match is None:
            # A stale road dataset (map change) or an off-road start line lands
            # here; the grid still works, just without the centreline.
            logger.warning(
                "no usable road for grid anchor %s; using the straight layout",
                anchor,
            )

    if match is None:
        return [
            _straight_slot(
                anchor,
                forward,
                (
                    initial_offset + (i // 2) * longitudinal_spacing
                )
                * (-1.0 if reverse_starting_direction else 1.0),
                (1.0 if i % 2 == 0 else -1.0)
                * pole_multiplier
                * (lateral_spacing / 2.0),
                lift,
                ground_z,
            )
            for i in range(count)
        ]

    roadmap, anchor_arc = match.road, match.arc
    # ``direction_arc`` points along *increasing* arc; the race may run either
    # way along the road, so pick the sign that agrees with ``forward``.
    direction = roadmap.direction_arc(anchor_arc)
    travel_sign = 1.0 if _dot(direction, forward) >= 0 else -1.0
    # Heading is the road's travel direction at every row. It must NOT be
    # re-derived against the start line's ``forward``: once the road bends more
    # than 90 degrees behind the line the local tangent disagrees with it, and
    # the car would be rotated 180 degrees (and the pole side swapped).
    travel = _scale(direction, travel_sign)
    # Step along increasing arc (``-travel_sign``) to walk BACK from the start
    # line; ``reverse_starting_direction`` seats the grid on the other side.
    step_sign = -travel_sign
    if reverse_starting_direction:
        step_sign = -step_sign
    # Distance from the centreline to the start line, kept for every row, so a
    # grid drawn on the shoulder stays on the shoulder.
    anchor_normal = _right_of(travel)
    lateral_offset = _dot(_sub(anchor, roadmap.eval_arc(anchor_arc)), anchor_normal)

    slots: list[GridSlot] = []
    for i in range(count):
        row = i // 2
        side = 1.0 if i % 2 == 0 else -1.0
        back = initial_offset + row * longitudinal_spacing

        centre, heading = _position_at(
            roadmap, anchor_arc + step_sign * back, travel_sign
        )
        normal = _right_of(heading)
        offset = lateral_offset + side * pole_multiplier * (lateral_spacing / 2.0)
        x = centre[0] + normal[0] * offset
        y = centre[1] + normal[1] * offset
        z = centre[2] + lift
        if ground_z is not None:
            ground = ground_z(x, y)
            if ground is not None:
                z = max(z, ground + lift)
        slots.append(
            GridSlot(
                x=x,
                y=y,
                z=z,
                yaw=math.degrees(math.atan2(heading[1], heading[0])),
            )
        )
    return slots


def _position_at(
    road: HermiteRoad, arc: float, travel_sign: float
) -> tuple[Point, Point]:
    """Road point and travel-facing heading at ``arc``.

    ``travel_sign`` is ``+1`` when the race runs along increasing arc and
    ``-1`` when it runs the other way; the heading is the road tangent scaled by
    it, so the car always faces the way it will drive.

    Past the end of an *open* road the walk continues straight along the
    tangent, so a grid longer than the last road segment still lays out
    sensibly instead of piling every extra car on the road end.
    """
    length = road.total_length
    if road.closed:
        arc = road.wrap_arc(arc)
        return road.eval_arc(arc), _scale(road.direction_arc(arc), travel_sign)
    if -EPS <= arc <= length + EPS:
        return road.eval_arc(arc), _scale(road.direction_arc(arc), travel_sign)
    end_arc = 0.0 if arc < 0 else length
    end_pos = road.eval_arc(end_arc)
    tangent = road.direction_arc(end_arc)  # direction of increasing arc
    return (
        _add(end_pos, _scale(tangent, arc - end_arc)),
        _scale(tangent, travel_sign),
    )


def _straight_slot(
    anchor: Point,
    forward: Point,
    back: float,
    lateral: float,
    lift: float,
    ground_z: Callable[[float, float], float | None] | None = None,
) -> GridSlot:
    right = _right_of(forward)
    x = anchor[0] - forward[0] * back + right[0] * lateral
    y = anchor[1] - forward[1] * back + right[1] * lateral
    yaw = math.degrees(math.atan2(forward[1], forward[0]))
    # No road to follow, so the terrain is the only height reference: the old
    # frozen anchor Z floats the grid metres above a descending slope and
    # buries it on a climb.
    z = anchor[2] + lift
    if ground_z is not None:
        ground = ground_z(x, y)
        if ground is not None:
            z = ground + lift
    return GridSlot(x=x, y=y, z=z, yaw=yaw)
