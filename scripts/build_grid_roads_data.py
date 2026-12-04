#!/usr/bin/env python3
"""Build ``src/amc/data/jeju_roads.json.gz`` from the RaceCam spline extraction.

Input: ``jeju_roads.json`` — the offline MotorTownRoad extraction (497 road
actors, world-space Hermite control points with arrive/leave tangents). See the
``motortown-road-spline-extraction`` skill for how it is produced and for the
paths on the AMC hosts.

Output: a compact, gzipped JSON dataset used by ``amc.grid_spline`` to lay a
starting grid out along the road that the start line sits on.

    python3 scripts/build_grid_roads_data.py \
        /opt/data/workspace/amc-racecam/research/road-spline-static/jeju_roads.json \
        src/amc/data/jeju_roads.json.gz

Record shape (coordinates are centimetres, MotorTown world units):

    {"label": str,
     "closed": bool,
     "lane_width": float | null,
     "points": [[x, y, z, [ax, ay, az], [lx, ly, lz], mode], ...]}

``mode`` is the bare ``EInterpCurveMode`` enum name (``CIM_CurveUser``,
``CIM_CurveAuto``, ``CIM_Linear``, ``CIM_Constant``). Coordinates are rounded to
1 decimal (1 mm) — well under the tolerance of any grid or camera use.
"""

import gzip
import json
import sys
from pathlib import Path


def compact(roads):
    out = []
    for road in roads:
        points = []
        for p in road["points"]:
            mode = str(p.get("mode", "EInterpCurveMode::CIM_CurveUser")).split("::")[-1]
            points.append(
                [
                    round(p["x"], 1),
                    round(p["y"], 1),
                    round(p["z"], 1),
                    [round(v, 1) for v in p["arrive"]],
                    [round(v, 1) for v in p["leave"]],
                    mode,
                ]
            )
        out.append(
            {
                "label": road.get("label"),
                "closed": bool(road.get("closed", False)),
                "lane_width": road.get("lane_width"),
                "points": points,
            }
        )
    return out


def main(argv):
    if len(argv) != 3:
        print(__doc__)
        return 2
    src, dst = Path(argv[1]), Path(argv[2])
    roads = compact(json.loads(src.read_text(encoding="utf-8")))
    dst.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(roads, separators=(",", ":")).encode("utf-8")
    with gzip.open(dst, "wb", compresslevel=9) as fh:
        fh.write(payload)
    print(
        f"{len(roads)} roads -> {dst} "
        f"({dst.stat().st_size} B gzipped, {len(payload)} B raw)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
