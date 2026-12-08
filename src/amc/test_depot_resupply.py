"""Tests for the depot resupply subsidy handler."""

from asgiref.sync import async_to_sync

import amc.handlers.depot_resupply  # noqa: F401  (registers the handler)
from amc.config import DEPOT_RESTOCK_SUBSIDY_AMOUNT
from amc.handlers import dispatch
from amc.handlers.depot_resupply import subsidy_for_storage

FULL = DEPOT_RESTOCK_SUBSIDY_AMOUNT


def _event(**overrides):
    event = {
        "hook": "DepotResupply",
        "BuildingGuid": "820A45824DF0711EEF0101B224A3E6CA",
        "PlotGuid": "51448C00B0FB38C7B6C005C5034B135D",
        "DepotName": "DOT Headquarters",
        "BuildingKey": "Depot_01",
        "Pallets": 1,
        "CargoKeys": ["BoxPallete_03"],
        "Payment": 0,
        "StorageLevel": 0.0,
        "PlayerId": "76561198039953945",
        "MatchedBy": "destination",
    }
    event.update(overrides)
    return event


class _CharacterStub:
    """Only what the handler touches: identity for the audit log."""

    pk = 1


def _dispatch(event, character):
    return async_to_sync(dispatch)(event["hook"], event, None, character, None)


# --- the ramp itself -------------------------------------------------------


def test_empty_depot_pays_full_subsidy():
    assert subsidy_for_storage(0.0) == FULL


def test_half_full_depot_pays_half():
    assert subsidy_for_storage(0.5) == FULL // 2


def test_full_depot_pays_nothing():
    assert subsidy_for_storage(1.0) == 0


def test_ramp_is_linear():
    assert subsidy_for_storage(0.25) == FULL * 3 // 4
    assert subsidy_for_storage(0.75) == FULL // 4
    assert subsidy_for_storage(0.9) == int(round(FULL * 0.1))


def test_out_of_range_levels_are_clamped():
    assert subsidy_for_storage(-0.4) == FULL
    assert subsidy_for_storage(1.6) == 0


def test_unknown_level_falls_back_to_flat_standard():
    """A missing field must not silently stop the subsidy."""
    assert subsidy_for_storage(None) == FULL
    assert subsidy_for_storage("not-a-number") == FULL
    assert subsidy_for_storage(float("nan")) == FULL


def test_numeric_string_is_accepted():
    assert subsidy_for_storage("0.5") == FULL // 2


# --- through dispatch ------------------------------------------------------


def test_empty_depot_handover_pays_full():
    result = _dispatch(_event(StorageLevel=0.0), character=_CharacterStub())
    assert result == (0, FULL, 0, 0)


def test_half_full_depot_handover_pays_half():
    result = _dispatch(_event(StorageLevel=0.35), character=_CharacterStub())
    assert result == (0, subsidy_for_storage(0.35), 0, 0)


def test_full_depot_handover_pays_nothing():
    assert _dispatch(_event(StorageLevel=1.0), character=_CharacterStub()) == (0, 0, 0, 0)


def test_several_pallets_in_one_drop_still_pays_once():
    """The mod groups a truckload into one event; the payout must not scale with it."""
    result = _dispatch(
        _event(Pallets=6, CargoKeys=["BoxPallete_03"] * 6, StorageLevel=0.0),
        character=_CharacterStub(),
    )
    assert result == (0, FULL, 0, 0)


def test_no_pallets_pays_nothing():
    assert _dispatch(_event(Pallets=0), character=_CharacterStub()) == (0, 0, 0, 0)
    assert _dispatch(_event(Pallets=None), character=_CharacterStub()) == (0, 0, 0, 0)


def test_unresolved_character_pays_nothing():
    """A delivery that cannot be attributed to a character must not pay."""
    assert _dispatch(_event(), character=None) == (0, 0, 0, 0)
