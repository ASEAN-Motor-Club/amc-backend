"""Measure per-vehicle spawn boxes from a running game server.

Calls the MTDediMod probe endpoint ``POST /vehicles/bounds`` — it spawns the
vehicle class far above the map, reads its component bounding box, destroys the
actor and returns the box — for every vehicle in ``amc.enums.VEHICLE_DATA``
(plus anything passed with ``--asset``), then writes
``src/amc/data/vehicle_bounds.json``.

Run it once per game version, against a quiet server:

    python scripts/measure_vehicle_bounds.py --base-url http://127.0.0.1:5001

``/spawn`` road snapping reads the resulting table to lift a vehicle by its own
box; vehicles missing from it fall back to their ``vehicle_type`` bucket.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from amc.enums import VEHICLE_DATA

BOUNDS_PATH = ROOT / "src" / "amc" / "data" / "vehicle_bounds.json"
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)


async def measure(session: aiohttp.ClientSession, asset_path: str) -> dict | None:
    async with session.post("/vehicles/bounds", json={"AssetPath": asset_path}) as resp:
        if resp.status != 200:
            print(f"  FAILED {asset_path}: HTTP {resp.status} {await resp.text()}")
            return None
        payload = await resp.json()
    bounds = payload.get("bounds")
    if not bounds:
        print(f"  FAILED {asset_path}: no bounds in response")
        return None
    return {**bounds, "source": "measured"}


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:5001")
    parser.add_argument(
        "--asset",
        action="append",
        default=[],
        help="extra asset path to measure (modded vehicles); repeatable",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the asset list, measure nothing"
    )
    parser.add_argument("--out", default=str(BOUNDS_PATH))
    args = parser.parse_args()

    targets = {
        data["asset_path"]: key for key, data in VEHICLE_DATA.items() if data.get("asset_path")
    }
    for asset in args.asset:
        targets.setdefault(asset, asset)
    print(f"{len(targets)} vehicle assets to measure via {args.base_url}")
    if args.dry_run:
        for asset in sorted(targets):
            print(asset)
        return 0

    measured: dict[str, dict] = {}
    async with aiohttp.ClientSession(base_url=args.base_url, timeout=REQUEST_TIMEOUT) as session:
        for index, asset in enumerate(sorted(targets), start=1):
            bounds = await measure(session, asset)
            if bounds is not None:
                measured[asset.lower()] = bounds
                print(
                    f"[{index}/{len(targets)}] {asset} min_z={bounds['min_z']:.0f} "
                    f"len={bounds['half_length'] * 2:.0f} wid={bounds['half_width'] * 2:.0f}"
                )

    out_path = Path(args.out)
    table = json.loads(out_path.read_text(encoding="utf-8")) if out_path.exists() else {}
    table.setdefault("vehicles", {})
    table["vehicles"].update(measured)
    out_path.write_text(
        json.dumps(table, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(f"wrote {len(measured)} measured boxes to {out_path}")
    return 0 if len(measured) == len(targets) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
