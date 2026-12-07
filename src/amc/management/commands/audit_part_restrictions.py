"""Audit the part-restriction dataset against EVERY vehicle, not one car.

`/check_parts` only ever evaluates the vehicle in front of the player, so a
restriction row that is impossible, contradictory or references a vehicle that
does not exist stays invisible until someone fits that part and complains.
This command builds the full vehicle x part matrix once and reports the rows
that can never behave sensibly.

Run it after every game-data refresh (and before shipping a re-baked
`vehicle_part_restrictions.json`):

    python manage.py audit_part_restrictions
    python manage.py audit_part_restrictions --fail-on-issues   # CI / cron

Exit codes: 0 = clean (or issues present without --fail-on-issues), 1 = issues
found while --fail-on-issues was passed.
"""

import json
import os
import sqlite3
from pathlib import Path

from django.core.management.base import BaseCommand

DEFAULT_RULES = Path(__file__).resolve().parents[2] / "data" / "vehicle_part_restrictions.json"
DEFAULT_GAME_DB = os.environ.get("GAME_DB_PATH", "/var/lib/motortown/gamedata.db")


def _vehicle_key_candidates(vehicle_id, name, blueprint_path):
    keys = {(vehicle_id or "").lower()}
    if blueprint_path:
        bp = blueprint_path.split(".")[-1]
        if bp.startswith("Default__"):
            bp = bp[len("Default__") :]
        if bp.endswith("_C"):
            bp = bp[:-2]
        keys.add(bp.lower())
    if name:
        keys.add(str(name).split(" ")[0].lower())
    keys.discard("")
    return keys


def load_vehicles(game_db):
    con = sqlite3.connect(f"file:{game_db}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT id, name, vehicle_type, truck_class, blueprint_path FROM vehicles"
        ).fetchall()
    finally:
        con.close()
    vehicles = []
    for vehicle_id, name, vehicle_type, truck_class, blueprint_path in rows:
        vehicles.append(
            {
                "id": vehicle_id,
                "keys": _vehicle_key_candidates(vehicle_id, name, blueprint_path),
                "type": (vehicle_type or "").lower() or None,
                "class": (truck_class or "").lower() or None,
            }
        )
    return vehicles


def audit(rules, vehicles):
    """Return (stats, dead, contradictions, unresolved)."""
    known_types = {v["type"] for v in vehicles if v["type"]}
    known_classes = {v["class"] for v in vehicles if v["class"]}
    all_keys = set()
    for vehicle in vehicles:
        all_keys |= vehicle["keys"]

    dead, contradictions, unresolved = [], [], {}
    fits = {}
    evaluations = 0

    for part_id, rule in rules.items():
        keys = {k.lower() for k in rule.get("keys") or []}
        classes = {c.lower() for c in rule.get("classes") or []}
        types = {t.lower() for t in rule.get("types") or []}
        allowed = 0
        evaluations += len(vehicles)
        for vehicle in vehicles:
            ok = True
            if keys and not (vehicle["keys"] & keys):
                ok = False
            if ok and classes and vehicle["class"] not in classes:
                ok = False
            if ok and types and vehicle["type"] not in types:
                ok = False
            if ok:
                allowed += 1
            elif keys and (vehicle["keys"] & keys):
                # The part names this vehicle, then a second axis excludes it.
                if classes and vehicle["class"] not in classes:
                    contradictions.append(
                        {
                            "part": part_id,
                            "vehicle": vehicle["id"],
                            "axis": "class",
                            "vehicle_value": vehicle["class"],
                            "allowed": sorted(classes),
                        }
                    )
                if types and vehicle["type"] not in types:
                    contradictions.append(
                        {
                            "part": part_id,
                            "vehicle": vehicle["id"],
                            "axis": "type",
                            "vehicle_value": vehicle["type"],
                            "allowed": sorted(types),
                        }
                    )
        fits[allowed] = fits.get(allowed, 0) + 1
        if allowed == 0:
            dead.append({"part": part_id, "rule": rule})
        for kind, values, known in (
            ("key", keys, all_keys),
            ("class", classes, known_classes),
            ("type", types, known_types),
        ):
            for value in values:
                if value not in known:
                    unresolved.setdefault((kind, value), []).append(part_id)

    stats = {
        "vehicles": len(vehicles),
        "parts": len(rules),
        "evaluations": evaluations,
        "fit_distribution": dict(sorted(fits.items())),
        "unrestricted_parts": fits.get(len(vehicles), 0),
    }
    return stats, dead, contradictions, unresolved


class Command(BaseCommand):
    help = "Build the full vehicle x part restriction matrix and report impossible rows."

    def add_arguments(self, parser):
        parser.add_argument(
            "--rules",
            default=str(DEFAULT_RULES),
            help="Restriction dataset to audit (default: the packaged one).",
        )
        parser.add_argument(
            "--game-db",
            default=DEFAULT_GAME_DB,
            help="gamedata sqlite database providing the vehicles table.",
        )
        parser.add_argument(
            "--fail-on-issues",
            action="store_true",
            help="Exit non-zero when dead parts, contradictions or unknown values exist.",
        )
        parser.add_argument("--json", action="store_true", help="Emit JSON instead of text.")

    def handle(self, *args, **options):
        rules_path = Path(options["rules"])
        payload = json.loads(rules_path.read_text())
        rules = payload.get("parts", payload)
        vehicles = load_vehicles(options["game_db"])
        if not vehicles:
            raise SystemExit(f"no vehicles found in {options['game_db']}")

        stats, dead, contradictions, unresolved = audit(rules, vehicles)
        unresolved_rows = [
            {"kind": kind, "value": value, "parts": sorted(parts)[:5], "count": len(parts)}
            for (kind, value), parts in sorted(unresolved.items(), key=lambda kv: -len(kv[1]))
        ]

        if options["json"]:
            self.stdout.write(
                json.dumps(
                    {
                        "rules": str(rules_path),
                        "game_db": options["game_db"],
                        "dataset_version": payload.get("game_version"),
                        "stats": stats,
                        "dead_parts": dead,
                        "contradictions": contradictions,
                        "unknown_values": unresolved_rows,
                    },
                    indent=2,
                )
            )
        else:
            self.stdout.write(
                f"rules: {rules_path} (game_version={payload.get('game_version')})"
            )
            self.stdout.write(f"game db: {options['game_db']}")
            self.stdout.write(
                f"vehicles: {stats['vehicles']} | parts: {stats['parts']} | "
                f"evaluations: {stats['evaluations']}"
            )
            self.stdout.write("\nvehicles that accept the part -> part count:")
            for count, parts in stats["fit_distribution"].items():
                self.stdout.write(f"  {count:3d}: {parts}")
            self.stdout.write(f"\nparts no vehicle accepts: {len(dead)}")
            for row in dead[:10]:
                self.stdout.write(f"  {row['part']} {row['rule']}")
            self.stdout.write(f"self-contradictions: {len(contradictions)}")
            for row in contradictions[:10]:
                self.stdout.write(
                    f"  {row['part']} vs {row['vehicle']}: {row['axis']} "
                    f"{row['vehicle_value']} not in {row['allowed']}"
                )
            self.stdout.write(f"allowlist values matching no vehicle: {len(unresolved_rows)}")
            for row in unresolved_rows[:10]:
                self.stdout.write(
                    f"  {row['kind']}={row['value']}: {row['count']} parts "
                    f"(e.g. {', '.join(row['parts'])})"
                )

        issues = len(dead) + len(contradictions) + len(unresolved_rows)
        if issues and options["fail_on_issues"]:
            raise SystemExit(1)
