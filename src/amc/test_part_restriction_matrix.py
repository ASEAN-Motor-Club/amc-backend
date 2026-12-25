"""The vehicle x part matrix audit must catch rules that can never work.

`/check_parts` only evaluates the car in front of the player, so a restriction
row that names a vehicle and then excludes it on another axis (or names a
vehicle that does not exist) is invisible until somebody fits that part.
"""

import sqlite3

import pytest

from amc.management.commands.audit_part_restrictions import audit, load_vehicles


@pytest.fixture
def game_db(tmp_path):
    db = tmp_path / "gamedata.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE vehicles (id TEXT, name TEXT, vehicle_type TEXT,"
        " truck_class TEXT, blueprint_path TEXT)"
    )
    con.executemany(
        "INSERT INTO vehicles VALUES (?,?,?,?,?)",
        [
            ("Duro", "Duro Default__Duro", "Pickup", "LightDuty",
             "/Game/Cars/Models/Duro/Duro/Duro_C.Duro_C"),
            ("Jemusi", "Jemusi Default__Jemusi", "Truck", "MediumDuty",
             "/Game/Cars/Models/Jemusi/Jemusi/Jemusi_C.Jemusi_C"),
            ("SchoolBus_01", "School Bus", "Bus", "None", None),
        ],
    )
    con.commit()
    con.close()
    return db


def test_load_vehicles_builds_key_aliases(game_db):
    vehicles = {v["id"]: v for v in load_vehicles(game_db)}
    assert "duro" in vehicles["Duro"]["keys"]          # blueprint basename
    assert vehicles["Duro"]["type"] == "pickup"
    assert vehicles["Duro"]["class"] == "lightduty"


def test_clean_restriction_is_not_reported(game_db):
    vehicles = load_vehicles(game_db)
    stats, dead, contradictions, unresolved = audit(
        {"TruckOnly_01": {"keys": [], "classes": [], "types": ["Truck"]}}, vehicles
    )
    assert dead == [] and contradictions == [] and unresolved == {}
    assert stats["fit_distribution"] == {1: 1}


def test_key_allowed_but_class_denied_is_a_contradiction(game_db):
    """Gooseneck-shaped row: names the vehicle, then excludes its class.

    With a single named vehicle the row fits nothing at all, so it is dead as
    well as self-contradictory - that combination is exactly what the audit is
    for.
    """
    vehicles = load_vehicles(game_db)
    _, dead, contradictions, _ = audit(
        {"Hitch": {"keys": ["Duro"], "classes": ["MediumDuty"], "types": []}}, vehicles
    )
    assert [row["part"] for row in dead] == ["Hitch"]
    assert len(contradictions) == 1
    assert contradictions[0]["vehicle"] == "Duro"
    assert contradictions[0]["axis"] == "class"


def test_contradictory_but_still_usable_row_is_not_dead(game_db):
    """Two named vehicles: one is excluded by class, the other one survives."""
    vehicles = load_vehicles(game_db)
    stats, dead, contradictions, _ = audit(
        {"Hitch2": {"keys": ["Duro", "Jemusi"], "classes": ["MediumDuty"], "types": []}},
        vehicles,
    )
    assert dead == []
    assert stats["fit_distribution"] == {1: 1}
    assert [(row["vehicle"], row["axis"]) for row in contradictions] == [("Duro", "class")]


def test_key_allowed_but_type_denied_is_a_contradiction(game_db):
    vehicles = load_vehicles(game_db)
    _, _, contradictions, _ = audit(
        {"Beeper": {"keys": ["Duro"], "classes": [], "types": ["Bus", "Truck"]}}, vehicles
    )
    assert [row["axis"] for row in contradictions] == ["type"]


def test_part_no_vehicle_accepts_is_dead_and_unknown_key_is_reported(game_db):
    vehicles = load_vehicles(game_db)
    _, dead, contradictions, unresolved = audit(
        {"Ghost_01": {"keys": ["Ghost"], "classes": [], "types": []}}, vehicles
    )
    assert [row["part"] for row in dead] == ["Ghost_01"]
    assert contradictions == []
    assert unresolved[("key", "ghost")] == ["Ghost_01"]


def test_unknown_vehicle_type_is_reported(game_db):
    """Caravan has no vehicles row - the real dataset has this today."""
    vehicles = load_vehicles(game_db)
    _, _, _, unresolved = audit(
        {"BrakePad": {"keys": [], "classes": [], "types": ["Caravan", "Truck"]}}, vehicles
    )
    assert unresolved[("type", "caravan")] == ["BrakePad"]
