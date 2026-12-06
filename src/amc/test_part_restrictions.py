"""Per-part vehicle restrictions drive the game's "Incompatible Parts" popup.

The gamedata `part_compatible_types` table covers only 210 of 1405 part ids on a
coarse 14-value class map, and has no rows at all for the TrailerHitch / Bullbar
/ Winch / Horn families. Motor Town itself validates against each part row's
`VehicleKeys` / `TruckClasses`, so a vehicle carrying the 0.7.20 Duro gooseneck
(VehicleKeys=['Duro']) in slot 239 was flagged by the client ("239 is a invalid
part", leaderboard disabled) while /check_parts reported nothing.

These tests pin the packaged restriction layer and its precedence over the
legacy class map.
"""

import json
import sqlite3

import pytest

from amc import mod_detection

RESTRICTIONS = {
    "game_version": "0.7.20",
    "parts": {
        "TrailerHitch_Gooseneck_Duro": {
            "keys": ["Duro"],
            "classes": ["LightDuty", "MediumDuty"],
        },
        "Duro_Bullbar_01": {"keys": ["Duro"]},
        "BasicHeavyDutyFrontTire": {"classes": ["HeavyDuty", "MediumDuty"]},
        # Type-only restriction: the 0.7.20 reverse beeper (slot 240) is
        # VehicleTypes-only, so no key or class check can catch it.
        "BackupBeeper_01": {
            "types": ["Bus", "HeavyMachinery", "SemiTractor", "Truck"]
        },
    },
}


@pytest.fixture
def gamedata(tmp_path, monkeypatch):
    db = tmp_path / "gamedata.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE vehicles (id TEXT, vehicle_type TEXT, truck_class TEXT,"
        " blueprint_path TEXT)"
    )
    con.executemany(
        "INSERT INTO vehicles VALUES (?,?,?,?)",
        [
            ("Duro", "Pickup", "LightDuty", "Duro_C"),
            ("Jemusi", "Truck", "HeavyDuty", "Jemusi_C"),
            ("Muhan", "Pickup", "None", "Muhan_C"),
        ],
    )
    con.execute("CREATE TABLE vehicle_parts (id TEXT PRIMARY KEY, part_type TEXT)")
    con.executemany(
        "INSERT INTO vehicle_parts VALUES (?,?)",
        [
            ("TrailerHitch_Gooseneck_Duro", "TrailerHitch"),
            ("Duro_Bullbar_01", "Bullbar"),
            ("BasicHeavyDutyFrontTire", "Wheel"),
            ("BackupBeeper_01", "BackupBeeper"),
        ],
    )
    con.commit()
    con.close()

    data_file = tmp_path / "vehicle_part_restrictions.json"
    data_file.write_text(json.dumps(RESTRICTIONS), encoding="utf-8")

    monkeypatch.setattr(mod_detection, "GAME_DB_PATH", str(db))
    monkeypatch.setattr(mod_detection, "KNOWN_PART_RESTRICTIONS_PATH", data_file)
    _reset_caches()
    yield db
    _reset_caches()


def _reset_caches():
    for name in (
        "_stock_part_keys",
        "_part_compatible_types",
        "_vehicle_type_map",
        "_part_restrictions",
        "_vehicle_truck_class",
    ):
        setattr(mod_detection, name, None)


def _part(key, slot=239):
    return {"Key": key, "Slot": slot, "Damage": 0}


def test_gooseneck_on_duro_is_compatible(gamedata):
    parts = [_part("TrailerHitch_Gooseneck_Duro")]
    assert mod_detection.detect_incompatible_parts(parts, "Duro_C Default__Duro") == []


def test_gooseneck_on_other_vehicle_is_flagged_with_reason(gamedata):
    parts = [_part("TrailerHitch_Gooseneck_Duro")]
    found = mod_detection.detect_incompatible_parts(parts, "Jemusi_C Default__Jemusi")
    assert len(found) == 1
    entry = found[0]
    assert entry["key"] == "TrailerHitch_Gooseneck_Duro"
    assert entry["slot_value"] == 239
    assert entry["reason"] == "only fits Duro"
    assert entry["allowed_keys"] == ["Duro"]


def test_vehicle_key_match_beats_class_restriction(gamedata):
    # Duro is LightDuty and the part allows LightDuty, but the explicit key
    # match is what makes it valid — a HeavyDuty Duro would still fit.
    parts = [_part("Duro_Bullbar_01", slot=216)]
    assert mod_detection.detect_incompatible_parts(parts, "Duro_C Default__Duro") == []
    found = mod_detection.detect_incompatible_parts(parts, "Muhan_C Default__Muhan")
    assert [p["reason"] for p in found] == ["only fits Duro"]


def test_truck_class_restriction_flagged_for_wrong_class(gamedata):
    parts = [_part("BasicHeavyDutyFrontTire", slot=20)]
    # Muhan declares truck_class 'None' -> class cannot be judged, no flag.
    assert (
        mod_detection.detect_incompatible_parts(parts, "Muhan_C Default__Muhan") == []
    )
    # Duro is LightDuty, the part only fits HeavyDuty/MediumDuty.
    found = mod_detection.detect_incompatible_parts(parts, "Duro_C Default__Duro")
    assert len(found) == 1
    assert found[0]["allowed_classes"] == ["HeavyDuty", "MediumDuty"]
    assert found[0]["reason"] == "only fits HeavyDuty/MediumDuty trucks"
    # Jemusi is HeavyDuty -> fine.
    assert (
        mod_detection.detect_incompatible_parts(parts, "Jemusi_C Default__Jemusi") == []
    )


def test_vehicle_type_only_restriction_flags_wrong_type(gamedata):
    """BackupBeeper (slot 240) carries VehicleTypes only — the case that drove
    the third layer. A truck may have it; a pickup may not."""
    parts = [_part("BackupBeeper_01", slot=240)]
    # Jemusi is a Truck -> allowed.
    assert (
        mod_detection.detect_incompatible_parts(parts, "Jemusi_C Default__Jemusi")
        == []
    )
    found = mod_detection.detect_incompatible_parts(parts, "Duro_C Default__Duro")
    assert len(found) == 1
    assert found[0]["slot_value"] == 240
    assert found[0]["allowed_types"] == ["Bus", "HeavyMachinery", "SemiTractor", "Truck"]
    assert found[0]["reason"] == "only fits Bus/HeavyMachinery/SemiTractor/Truck"


def test_missing_restriction_file_degrades_to_legacy(gamedata, tmp_path, monkeypatch):
    monkeypatch.setattr(
        mod_detection,
        "KNOWN_PART_RESTRICTIONS_PATH",
        tmp_path / "nope.json",
    )
    _reset_caches()
    # No crash, and legacy map (absent here) simply reports nothing.
    assert (
        mod_detection.detect_incompatible_parts(
            [_part("TrailerHitch_Gooseneck_Duro")], "Jemusi_C Default__Jemusi"
        )
        == []
    )
