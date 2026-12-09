"""
Custom/modded vehicle parts detection.

Compares a vehicle's parts keys against the stock parts catalogue in the game
sqlite database to identify non-stock (custom/modded) parts.

Player part keys encode tuning parameters inline:
  - Damper200_200  = stock Damper200 with Rebound=2.0
  - BrakePower_200 = stock BrakePower with Multiplier=2.0
  - WheelSpacer_50 = stock WheelSpacer with Space=5.0
  - SmallRadiator_100 = stock SmallRadiator with CoolingPower=1.0

The stock key set includes both base RowNames and all valid tuned variants.

All stock keys are stored **lowercased** and player keys are compared in
lowercase to handle casing mismatches (e.g. game sends Bike_i4_160HP
but DataTable RowName is Bike_I4_160HP).
"""

import json
import logging
import os
import sqlite3
from collections import defaultdict
from pathlib import Path

from amc.enums import VehiclePartSlot, slot_display_name

log = logging.getLogger(__name__)

GAME_DB_PATH = os.environ.get("GAME_DB_PATH", "/var/lib/motortown/gamedata.db")

# Attachment slots (cosmetic) should not count as modded parts
ATTACHMENT_SLOT_MIN = VehiclePartSlot.Attachment0.value  # 217

# Part key prefixes whitelisted for characters on active police duty
POLICE_DUTY_WHITELIST: tuple[str, ...] = ("apf_", "pd_")

# Module-level caches — loaded once on first call
_stock_part_keys: set[str] | None = None
_part_compatible_types: dict[str, set[str]] | None = None
_vehicle_type_map: dict[str, str] | None = None
_part_restrictions: (
    dict[
        str,
        tuple[
            frozenset[str],
            frozenset[str],
            frozenset[str],
            tuple[str, ...],
            tuple[str, ...],
            tuple[str, ...],
        ],
    ]
    | None
) = None
_vehicle_truck_class: dict[str, str] | None = None


# Suffix encoding rules per part_type.
# Each rule: (struct_type, field_name, multiplier)
# Generates: f"{base_row_name}_{int(value * multiplier)}" for each unique value
SUFFIX_RULES: dict[str, list[tuple[str, str, int]]] = {
    "Suspension_Damper": [
        ("SuspensionDamper", "ReboundDampingRateMultiplier", 100),
    ],
    "BrakePower": [
        ("BrakePower", "BrakePowerMultiplier", 100),
    ],
    "CoolantRadiator": [
        ("CoolantRadiator", "CoolingPower", 100),
    ],
    "WheelSpacer": [
        ("WheelSpacer", "Space", 10),
    ],
    "AntiRollBar": [
        ("AntiRollBar", "AntiRollBarRateMultiplier", 100),
    ],
    "AngleKit": [
        ("AngleKit", "AngleIncreaseInDegree", 1),
    ],
}


def get_stock_part_keys() -> set[str]:
    """
    Load all stock part keys from the game database, including
    all valid tuned-name variants.

    For suffix-encoded parts (Damper, BrakePower, etc.), generates
    valid keys by combining each base RowName with ALL known tuning
    values of that part type.

    For tire/LSD parts, generates valid keys by combining each base
    RowName with blueprint variant suffixes from the game pak.

    Results are cached in-memory after first call.
    """
    global _stock_part_keys
    if _stock_part_keys is not None:
        return _stock_part_keys

    try:
        conn = sqlite3.connect(
            f"file:{GAME_DB_PATH}?mode=ro",
            uri=True,
            timeout=5,
        )
        cursor = conn.cursor()

        # Load base part IDs and types
        parts_by_type: dict[str, set[str]] = defaultdict(set)
        all_part_ids = set()
        for row in cursor.execute("SELECT id, part_type FROM vehicle_parts"):
            part_id, part_type = row[0], row[1] or ""
            all_part_ids.add(part_id)
            parts_by_type[part_type].add(part_id)

        # Collect all unique tuning values per (part_type, struct_type, field_name)
        # Uses part_type_values table which preserves all values from duplicate RowNames
        values_by_type: dict[str, dict[tuple[str, str], set[float]]] = defaultdict(
            lambda: defaultdict(set)
        )
        try:
            for row in cursor.execute(
                "SELECT part_type, struct_type, field_name, field_value FROM part_type_values"
            ):
                part_type, struct_type, field_name, value = row
                values_by_type[part_type][(struct_type, field_name)].add(value)
        except sqlite3.OperationalError:
            # Fallback for old DB without part_type_values table
            pass

        # Load blueprint variant suffixes (tire/LSD pak asset variants)
        # Maps (asset_type, base_name) -> set of variant_name
        bp_variants: dict[str, dict[str, set[str]]] = defaultdict(
            lambda: defaultdict(set)
        )
        try:
            for row in cursor.execute(
                "SELECT base_name, variant_name, asset_type FROM blueprint_variants"
            ):
                base_name, variant_name, asset_type = row
                bp_variants[asset_type][base_name].add(variant_name)
        except sqlite3.OperationalError:
            pass

        conn.close()

        # Build valid keys
        _stock_part_keys = {k.lower() for k in all_part_ids}

        # Suffix rules for tuning-encoded parts (Damper, BrakePower, etc.)
        for part_type, rules in SUFFIX_RULES.items():
            base_ids = parts_by_type.get(part_type, set())
            type_values = values_by_type.get(part_type, {})
            for base_id in base_ids:
                for struct_type, field_name, multiplier in rules:
                    values = type_values.get((struct_type, field_name), set())
                    for value in values:
                        suffix_val = int(value * multiplier)
                        _stock_part_keys.add(f"{base_id}_{suffix_val}".lower())

        # Tire blueprint variant suffixes
        # Extract unique suffix values from TirePhysics variants only
        tire_suffix_values: set[int] = set()
        for base_name, variants in bp_variants.get("TirePhysics", {}).items():
            for variant_name in variants:
                suffix = variant_name[len(base_name) :]
                for part in suffix.lstrip("_").split("_"):
                    if part.isdigit():
                        tire_suffix_values.add(int(part))

        for part_id in parts_by_type.get("Tire", set()):
            for val in tire_suffix_values:
                _stock_part_keys.add(f"{part_id}_{val}".lower())

        # LSD blueprint variant suffixes
        # Extract unique suffix values from LSD variants only
        lsd_suffix_values: set[int] = set()
        for base_name, variants in bp_variants.get("LSD", {}).items():
            for variant_name in variants:
                suffix = variant_name[len(base_name) :]
                for part in suffix.split("_"):
                    if part.isdigit():
                        lsd_suffix_values.add(int(part))

        for part_id in parts_by_type.get("LSD", set()):
            for val in lsd_suffix_values:
                _stock_part_keys.add(f"{part_id}_{val}".lower())
                # Double suffix for 1.5-way (accel + brake)
                for val2 in lsd_suffix_values:
                    _stock_part_keys.add(f"{part_id}_{val}_{val2}".lower())

        tuned_count = len(_stock_part_keys) - len(all_part_ids)
        log.info(
            "Loaded %d stock part keys (%d base + %d tuned variants) from game database",
            len(_stock_part_keys),
            len(all_part_ids),
            tuned_count,
        )
    except Exception as e:
        log.error(f"Failed to load stock part keys: {e}")
        _stock_part_keys = set()

    return _stock_part_keys


_final_drive_ratios: dict[str, float] | None = None


def get_final_drive_ratios() -> dict[str, float]:
    """Map of FinalDriveRatio part id -> ratio (ids lowercased), cached.

    Covers the numeric preset rows (101-112) and the FD_x.y named rows, whose
    `final_drive_ratio` column is populated. The generated FD{int}_{frac} rows
    have NULL ratio in the DB — their ratio is encoded in the id and parsed at
    display time instead (see amc.vehicles.final_drive_ratio_display).
    """
    global _final_drive_ratios
    if _final_drive_ratios is None:
        out: dict[str, float] = {}
        try:
            conn = sqlite3.connect(
                f"file:{GAME_DB_PATH}?mode=ro",
                uri=True,
                timeout=5,
            )
            try:
                for part_id, ratio in conn.execute(
                    "SELECT id, final_drive_ratio FROM vehicle_parts "
                    "WHERE part_type='FinalDriveRatio'"
                ):
                    if ratio is not None and ratio > 0:
                        out[str(part_id).lower()] = float(ratio)
            finally:
                conn.close()
        except Exception as e:  # noqa: BLE001 — degrade to empty, display falls back to id
            log.error(f"Failed to load final drive ratios: {e}")
            out = {}
        _final_drive_ratios = out
    return _final_drive_ratios


def _slot_name(slot_value: int) -> str:
    """Get human-readable slot name; never raises for unknown slots."""
    return slot_display_name(slot_value)


# --- Known client-mod part registry (second detection layer) -----------------
# Parts unknown to the stock catalogue may belong to known client-side mods
# (e.g. More Tuning). Those are listed in a separate data file so the popup
# can show a mod label instead of the generic [unknown] marker. The stock
# catalogue in gamedata.db stays untouched.
KNOWN_MOD_PARTS_PATH = Path(__file__).parent / "data" / "known_mod_parts.json"
KNOWN_PART_RESTRICTIONS_PATH = (
    Path(__file__).parent / "data" / "vehicle_part_restrictions.json"
)

_known_mod_parts: dict[str, dict] | None = None


def load_known_mod_parts() -> dict[str, dict]:
    """Load the known-mod part registry from the packaged JSON file, cached.

    Returns {mod_id: {"label": str, "keys": set[str] (lowercased),
    "prefixes": tuple[str, ...] (lowercased)}}. Degrades to {} with a warning
    when the file is missing or invalid — detection keeps working, unknown
    parts just stay [unknown].
    """
    global _known_mod_parts
    if _known_mod_parts is None:
        registry: dict[str, dict] = {}
        try:
            with open(KNOWN_MOD_PARTS_PATH, encoding="utf-8") as f:
                raw = json.load(f)
            for mod_id, entry in raw.items():
                if not isinstance(entry, dict):
                    continue
                registry[mod_id] = {
                    "label": str(entry.get("label") or mod_id),
                    "keys": {str(k).lower() for k in entry.get("keys", [])},
                    "prefixes": tuple(
                        str(p).lower() for p in entry.get("prefixes", [])
                    ),
                }
        except (OSError, ValueError) as e:
            log.warning(f"Failed to load known-mod part registry: {e}")
        _known_mod_parts = registry
    return _known_mod_parts


def match_known_mod_parts(parts: list[dict]) -> list[tuple[dict, str]]:
    """Second detection layer: match stock-unknown parts against known
    client-mod part keys.

    `parts` should be the output of detect_custom_parts (entries with 'key'
    in original case) — only parts the stock catalogue doesn't know can be
    mod parts. Returns [(part, mod_label), ...] in input order; unmatched
    parts are simply absent. Matching is case-insensitive on exact keys,
    plus optional per-mod key prefixes; an EXACT key always wins over another
    entry's prefix, so a broad prefix (e.g. GATE's ``amc_``) cannot swallow
    another pack's exact key of the same shape.
    """
    registry = load_known_mod_parts()
    if not registry or not parts:
        return []
    matched: list[tuple[dict, str]] = []
    for part in parts:
        key = str(part.get("key") or "").lower()
        if not key:
            continue
        label = next(
            (entry["label"] for entry in registry.values() if key in entry["keys"]),
            None,
        )
        if label is None:
            label = next(
                (
                    entry["label"]
                    for entry in registry.values()
                    if entry["prefixes"] and key.startswith(entry["prefixes"])
                ),
                None,
            )
        if label is not None:
            matched.append((part, label))
    return matched


def detect_custom_parts(
    parts: list[dict],
    whitelist: tuple[str, ...] | None = None,
) -> list[dict]:
    """
    Detect custom/modded parts in a vehicle's parts list.

    Args:
        parts: List of part dicts with at least 'Key' and 'Slot' fields.
        whitelist: Optional tuple of lowercased key prefixes to skip.

    Returns:
        List of dicts for each custom part found:
        [{'key': str, 'slot': str, 'slot_value': int}]
    """
    stock_keys = get_stock_part_keys()
    if not stock_keys:
        log.warning("Stock parts cache is empty — skipping detection")
        return []

    custom = []
    for part in parts:
        key = part.get("Key", "")
        slot_value = part.get("Slot", 0)
        if not key:
            continue
        # Skip attachment slots — cosmetic items, not performance mods
        if slot_value >= ATTACHMENT_SLOT_MIN:
            continue
        key_lower = key.lower()
        base_id = _strip_part_suffix(key, stock_keys)
        if base_id in stock_keys:
            continue
        if whitelist and key_lower.startswith(whitelist):
            continue
        custom.append(
            {
                "key": key,
                "slot": _slot_name(slot_value),
                "slot_value": slot_value,
            }
        )

    return custom


def _load_part_restrictions() -> None:
    """Load per-part vehicle restrictions from the packaged 0.7.20 data file.

    The gamedata `part_compatible_types` table only covers a minor slice of the
    catalogue (210 part ids on a coarse 14-value class map) and has no rows for
    whole families such as TrailerHitch / Bullbar / Winch / Horn. Motor Town decides
    compatibility from the part row's own `VehicleKeys`,
    `TruckClasses` and `VehicleTypes`; a vehicle carrying a part outside those
    lists gets the native "Incompatible Parts" popup, which is what players
    report as "<slot> is a invalid part" (gooseneck on a non-Duro = 239,
    backup beeper on a pickup = 240). Our gamedata slice covered 210 of 1405
    part ids and no attachment families at all.

    Cached as
    {part_id_lower: (keys_lc, classes_lc, types_lc, keys, classes, types)}
    with lowercased frozensets for matching and the original casing for the
    user-facing reason ("only fits Duro"). Degrades to {} when the file is
    missing.
    """
    global _part_restrictions
    if _part_restrictions is not None:
        return

    restrictions: dict[
        str,
        tuple[
            frozenset[str],
            frozenset[str],
            frozenset[str],
            tuple[str, ...],
            tuple[str, ...],
            tuple[str, ...],
        ],
    ] = {}
    try:
        with open(KNOWN_PART_RESTRICTIONS_PATH, encoding="utf-8") as f:
            raw = json.load(f)
        for part_id, entry in (raw.get("parts") or {}).items():
            keys = tuple(entry.get("keys", ()))
            classes = tuple(entry.get("classes", ()))
            types = tuple(entry.get("types", ()))
            if not keys and not classes and not types:
                continue
            restrictions[part_id.lower()] = (
                frozenset(k.lower() for k in keys),
                frozenset(c.lower() for c in classes),
                frozenset(t.lower() for t in types),
                tuple(sorted(keys)),
                tuple(sorted(classes)),
                tuple(sorted(types)),
            )
    except FileNotFoundError:
        log.warning("Part restriction data missing: %s", KNOWN_PART_RESTRICTIONS_PATH)
    except (OSError, ValueError) as e:
        log.error("Failed to load part restrictions: %s", e)

    _part_restrictions = restrictions
    log.info("Loaded part restrictions: %d parts", len(restrictions))


def _load_compatibility_data():
    """Load part-vehicle type compatibility data from the game database.

    Populates these caches (each loaded once):
    - _part_restrictions: part_id -> (allowed keys, classes, vehicle types)
    - _part_compatible_types: part_id -> set of allowed vehicle_type strings
    - _vehicle_type_map: vehicle blueprint name -> vehicle_type
    - _vehicle_truck_class: vehicle blueprint name -> truck_class
    """
    global _part_compatible_types, _vehicle_type_map, _vehicle_truck_class
    if _part_compatible_types is not None:
        return

    _load_part_restrictions()

    try:
        conn = sqlite3.connect(
            f"file:{GAME_DB_PATH}?mode=ro",
            uri=True,
            timeout=5,
        )
        cursor = conn.cursor()

        # part_id -> set of allowed vehicle types
        compat: dict[str, set[str]] = defaultdict(set)
        try:
            for row in cursor.execute(
                "SELECT part_id, vehicle_type FROM part_compatible_types"
            ):
                compat[row[0].lower()].add(row[1])
        except sqlite3.OperationalError:
            pass

        # vehicle blueprint name -> vehicle_type
        vtype_map: dict[str, str] = {}
        try:
            rows = list(
                cursor.execute("SELECT id, vehicle_type, blueprint_path FROM vehicles")
            )
        except sqlite3.OperationalError:
            # Older gamedata DBs without the blueprint_path column.
            rows = list(cursor.execute("SELECT id, vehicle_type FROM vehicles"))
        for row in rows:
            vtype_map[row[0]] = row[1]
            # Vehicles with numeric DataTable RowNames ('1' = Hana, '2' =
            # Stinger, '3' = Maity, '4' = Spider) are keyed by RowName, but
            # the runtime vehicle fullName carries the blueprint asset name
            # (e.g. "Hana_C Default__Hana" -> "Hana"). Index the blueprint
            # asset as an alias so vehicle_type_for() can resolve them;
            # without it those vehicles fail the TT vehicle-type check with
            # "Vehicle type could not be verified" (FreyFrey's Hana,
            # 2026-10-10).
            asset = ""
            if len(row) > 2 and row[2]:
                asset = row[2].rsplit("/", 1)[-1].removesuffix("_C")
            if asset:
                vtype_map.setdefault(asset, row[1])

        # vehicle blueprint name -> truck_class (LightDuty/MediumDuty/HeavyDuty).
        # Needed by key-based restrictions for parts that carry TruckClasses but
        # no explicit VehicleKeys (tires, brake pads). 'None' means the vehicle
        # declares no truck class, so class restrictions cannot be judged.
        tclass_map: dict[str, str] = {}
        try:
            for vid, tclass, bp in cursor.execute(
                "SELECT id, truck_class, blueprint_path FROM vehicles"
            ):
                if not tclass or tclass == "None":
                    continue
                tclass_map[vid] = tclass
                if bp:
                    asset = bp.rsplit("/", 1)[-1].removesuffix("_C")
                    if asset:
                        tclass_map.setdefault(asset, tclass)
        except sqlite3.OperationalError:
            pass

        conn.close()

        _part_compatible_types = dict(compat)
        _vehicle_type_map = vtype_map
        _vehicle_truck_class = tclass_map
        log.info(
            "Loaded compatibility data: %d parts with type restrictions,"
            " %d vehicles, %d with truck class",
            len(_part_compatible_types),
            len(_vehicle_type_map),
            len(_vehicle_truck_class),
        )
    except Exception as e:
        log.error(f"Failed to load compatibility data: {e}")
        _part_compatible_types = {}
        _vehicle_type_map = {}
        _vehicle_truck_class = {}


def _strip_part_suffix(key: str, stock_keys: set[str]) -> str:
    """Strip tuning suffixes from a player part key to get the base part ID.

    Player keys like 'Damper200_200' or 'BasicTire_65' encode tuning values
    as trailing underscore-separated numbers. This progressively strips
    trailing _N segments until a stock base ID is found.

    Both key and candidates are compared in lowercase since stock_keys
    are stored lowercased.
    """
    key_lower = key.lower()
    if key_lower in stock_keys:
        return key_lower
    parts = key_lower.split("_")
    # Try removing trailing numeric segments one at a time
    for i in range(len(parts) - 1, 0, -1):
        if not parts[i].lstrip("-").isdigit():
            break
        candidate = "_".join(parts[:i])
        if candidate in stock_keys:
            return candidate
    return key_lower


def vehicle_type_for(vehicle_name: str | None) -> str | None:
    """Map a vehicle fullName to its gamedata vehicle_type (public helper).

    Blueprint extraction follows detect_incompatible_parts:
    'Jemusi_C Default__Jemusi' -> 'Jemusi' -> type from the vehicles table.
    Returns None when the name is empty or the blueprint is not in the DB.
    """
    if not vehicle_name:
        return None
    _load_compatibility_data()
    if not _vehicle_type_map:
        return None
    blueprint_name = vehicle_name.split(" ")[0].replace("_C", "")
    return _vehicle_type_map.get(blueprint_name)


def detect_incompatible_parts(parts: list[dict], vehicle_name: str) -> list[dict]:
    """Check if parts are compatible with the vehicle type.

    Precedence, cheapest first:
    1. Per-part `VehicleKeys` allowlist (packaged 0.7.20 data) — an explicit
       list of vehicle RowNames the part fits. This is what the game itself
       uses, and what drives the native "Incompatible Parts" popup.
    2. Per-part `TruckClasses` allowlist, resolved through the vehicle's
       truck_class. Skipped when the vehicle declares none.
    3. Per-part `VehicleTypes` allowlist, resolved through the vehicle's
       vehicle_type. This is the only constraint on slots like BackupBeeper
       (reverse beeper, slot 240) and on most tires.
    4. The legacy `part_compatible_types` class map (coarse vehicle_type).

    Parts with no data in any layer are still skipped — they may be universal
    or from a mod we do not model.

    Maps the vehicle blueprint name to a vehicle_type, then checks each
    part's allowed vehicle types. Parts with no compatibility data in the
    DB are skipped (they may be universal or unknown).

    Args:
        parts: List of part dicts with at least 'Key' and 'Slot' fields.
        vehicle_name: The vehicle's fullName from the mod server
                      (e.g. 'Jemusi_C Default__Jemusi').

    Returns:
        List of dicts for each incompatible part found:
        [{'key': str, 'slot': str, 'slot_value': int,
          'vehicle_type': str, 'allowed_types': list[str],
          'reason': str, 'allowed_keys': list[str]?,
          'allowed_classes': list[str]?}]
    """
    _load_compatibility_data()
    restrictions = _part_restrictions or {}
    compat_by_type = _part_compatible_types or {}
    type_map = _vehicle_type_map or {}
    class_map = _vehicle_truck_class or {}
    if not compat_by_type and not restrictions:
        return []

    # Extract blueprint name: 'Jemusi_C Default__Jemusi' -> 'Jemusi'
    blueprint_name = vehicle_name.split(" ")[0].replace("_C", "")
    vehicle_type = type_map.get(blueprint_name)
    vehicle_key = blueprint_name.lower()
    truck_class = class_map.get(blueprint_name)
    truck_class_key = truck_class.lower() if truck_class else None
    if not vehicle_type and not truck_class_key:
        return []

    stock_keys = get_stock_part_keys()
    incompatible = []
    for part in parts:
        key = part.get("Key", "")
        slot_value = part.get("Slot", 0)
        if not key:
            continue

        base_id = _strip_part_suffix(key, stock_keys)

        # 1-3. Key, truck-class and vehicle-type allowlists from the part table.
        # All three are allowlists and the game checks each one that is set, so
        # a part must satisfy every populated list. Reported reason names the
        # narrowest constraint (keys beat classes beat types).
        restriction = restrictions.get(base_id) if restrictions else None
        if restriction is not None:
            (
                allowed_keys,
                allowed_classes,
                allowed_types_restriction,
                keys_disp,
                classes_disp,
                types_disp,
            ) = restriction
            if allowed_keys and vehicle_key not in allowed_keys:
                incompatible.append(
                    {
                        "key": key,
                        "slot": _slot_name(slot_value),
                        "slot_value": slot_value,
                        "vehicle_type": vehicle_type or blueprint_name,
                        "allowed_types": list(keys_disp),
                        "allowed_keys": list(keys_disp),
                        "reason": "only fits " + ", ".join(keys_disp),
                    }
                )
                continue
            if (
                allowed_classes
                and truck_class_key is not None
                and truck_class_key not in allowed_classes
            ):
                incompatible.append(
                    {
                        "key": key,
                        "slot": _slot_name(slot_value),
                        "slot_value": slot_value,
                        "vehicle_type": vehicle_type or blueprint_name,
                        "allowed_types": list(classes_disp),
                        "allowed_classes": list(classes_disp),
                        "reason": "only fits " + "/".join(classes_disp) + " trucks",
                    }
                )
                continue
            if (
                allowed_types_restriction
                and vehicle_type
                and vehicle_type.lower() not in allowed_types_restriction
            ):
                incompatible.append(
                    {
                        "key": key,
                        "slot": _slot_name(slot_value),
                        "slot_value": slot_value,
                        "vehicle_type": vehicle_type,
                        "allowed_types": list(types_disp),
                        "reason": "only fits " + "/".join(types_disp),
                    }
                )
                continue

        # 3. Legacy coarse vehicle_type map.
        allowed = compat_by_type.get(base_id)
        if allowed is not None and vehicle_type and vehicle_type not in allowed:
            incompatible.append(
                {
                    "key": key,
                    "slot": _slot_name(slot_value),
                    "slot_value": slot_value,
                    "vehicle_type": vehicle_type,
                    "allowed_types": sorted(allowed),
                }
            )

    return incompatible


def format_custom_parts(custom_parts: list[dict]) -> str:
    """Format custom parts list for display."""
    if not custom_parts:
        return "✅ All stock parts"
    lines = [f"**{p['slot']}**: {p['key']}" for p in custom_parts]
    return "\n".join(lines)


def format_custom_parts_plain(custom_parts: list[dict]) -> str:
    """Format custom parts list for plain text (management command)."""
    if not custom_parts:
        return "All stock parts"
    lines = [f"  {p['slot']}: {p['key']}" for p in custom_parts]
    return "\n".join(lines)


def format_custom_parts_game(custom_parts: list[dict]) -> str:
    """Format custom parts list for in-game popup (Motor Town markup)."""
    if not custom_parts:
        return "All stock parts"
    lines = [f"<Bold>{p['slot']}</> {p['key']}" for p in custom_parts]
    return "\n".join(lines)


def format_incompatible_parts(incompatible_parts: list[dict]) -> str:
    """Format incompatible parts list for Discord display."""
    if not incompatible_parts:
        return ""
    lines = [
        f"**{p['slot']}**: {p['key']} (allowed: {', '.join(p['allowed_types'])})"
        for p in incompatible_parts
    ]
    return "\n".join(lines)


def format_incompatible_parts_plain(incompatible_parts: list[dict]) -> str:
    """Format incompatible parts list for plain text (management command)."""
    if not incompatible_parts:
        return ""
    lines = [
        f"  {p['slot']}: {p['key']} (allowed: {', '.join(p['allowed_types'])})"
        for p in incompatible_parts
    ]
    return "\n".join(lines)


def format_incompatible_parts_game(incompatible_parts: list[dict]) -> str:
    """Format incompatible parts list for in-game popup (Motor Town markup)."""
    if not incompatible_parts:
        return ""
    lines = [
        f"<Bold>{p['slot']}</> {p['key']} (allowed: {', '.join(p['allowed_types'])})"
        for p in incompatible_parts
    ]
    return "\n".join(lines)
