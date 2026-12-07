"""Part-slot naming must never raise.

Slot 239 (`TrailerHitch_02`) and 240 (`BackupBeeper`) exist in Motor Town
0.7.20 but were missing from our `VehiclePartSlot` enum, which ended at the
`EMTVehiclePartSlot_MAX` sentinel (238). `VehiclePartSlot(240)` raised
`ValueError: 240 is not a valid VehiclePartSlot`, and because
`command_framework` replies with `str(e)`, players saw that Python text as
the in-game "<Title>Error</>" dialog every time /check_parts ran on a vehicle
carrying those slots.
"""

import pytest

from amc.enums import VehiclePartSlot, slot_display_name


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (237, "AttachmentMax"),
        (238, "Horn"),
        (239, "TrailerHitch_02"),
        (240, "BackupBeeper"),
    ],
)
def test_known_slots_have_names(value, expected):
    assert VehiclePartSlot(value).name == expected
    assert slot_display_name(value) == expected


@pytest.mark.parametrize("value", [242, 999, -1])
def test_unknown_slots_degrade_instead_of_raising(value):
    with pytest.raises(ValueError):
        VehiclePartSlot(value)
    assert slot_display_name(value) == f"Slot {value}"


@pytest.mark.parametrize("value", [None, "240", 240.0])
def test_coerces_and_tolerates_junk(value):
    # Mod payloads are JSON: ints arrive as floats and keys as strings.
    assert slot_display_name(value).startswith(("Horn", "TrailerHitch", "Backup", "Slot"))


def test_sentinel_is_past_the_last_real_slot():
    real = [s for s in VehiclePartSlot if s.name != "EMTVehiclePartSlot_MAX"]
    assert VehiclePartSlot.EMTVehiclePartSlot_MAX.value == max(s.value for s in real) + 1


def test_part_formatters_render_new_slots():
    """The two /check_parts formatters must render 239/240 instead of raising."""
    pytest.importorskip("deepdiff")  # amc.models dependency; CI has it
    from amc.vehicles import (
        format_vehicle_part,
        format_vehicle_part_game,
        format_vehicle_parts,
    )

    gooseneck = {"Key": "TrailerHitch_Gooseneck_Duro", "Slot": 239}
    beeper = {"Key": "BackupBeeper_03", "Slot": 240}
    horn = {"Key": "Horn_Truck_08_238ef723", "Slot": 238}

    assert format_vehicle_part_game(gooseneck) == (
        "TrailerHitch_02: Trailer Hitch Gooseneck Duro"
    )
    assert format_vehicle_part_game(beeper) == "BackupBeeper: Backup Beeper 03"
    # Horns used to print the MAX sentinel name.
    assert format_vehicle_part_game(horn).startswith("Horn: Horn Truck 08")

    assert format_vehicle_part(beeper) == "**BackupBeeper**: Backup Beeper 03"
    rendered = format_vehicle_parts([beeper, horn, gooseneck])
    assert [line.split(":")[0] for line in rendered.splitlines()] == [
        "**Horn**",
        "**TrailerHitch_02**",
        "**BackupBeeper**",
    ]

    # An unknown future slot still renders.
    assert format_vehicle_part_game({"Key": "Future_Part", "Slot": 999}) == (
        "Slot 999: Future Part"
    )
