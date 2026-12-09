"""Tests for the depot resupply subsidy handler."""

from asgiref.sync import async_to_sync

import amc.handlers.depot_resupply  # noqa: F401  (registers the handler)
from amc.config import DEPOT_RESTOCK_SUBSIDY_AMOUNT, DEPOT_RESTOCK_SUBSIDY_MINIMUM
from amc.handlers import dispatch
from amc.handlers.depot_resupply import subsidy_for_storage

FULL = DEPOT_RESTOCK_SUBSIDY_AMOUNT
FLOOR = DEPOT_RESTOCK_SUBSIDY_MINIMUM


def _payload(**overrides):
    data = {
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
    data.update(overrides)
    return data


def _event(**overrides):
    """The frame the SSE consumer really hands to `dispatch`.

    Production events are envelopes — fields live under ``data``. A fixture that
    flattens the payload cannot catch a handler reading the wrong level, which is
    exactly how the depot subsidy shipped paying nothing.
    """
    return {
        "hook": "DepotResupply",
        "timestamp": 1796810251,
        "data": _payload(**overrides),
        "_seq": 17900,
        "_epoch": 1796636722,
    }


def _flat_event(**overrides):
    """Bare payload, no envelope — still accepted for a direct call."""
    event = _payload(**overrides)
    event["hook"] = "DepotResupply"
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


def test_full_depot_pays_the_floor_not_nothing():
    """A top-up into an already-full depot still pays for the trip."""
    assert subsidy_for_storage(1.0) == FLOOR


def test_ramp_is_linear_above_the_floor():
    assert subsidy_for_storage(0.25) == FULL * 3 // 4
    assert subsidy_for_storage(0.5) == FULL // 2
    assert subsidy_for_storage(0.75) == FULL // 4


def test_low_ramp_flattens_to_the_floor():
    """Below 75% the ramp wins; above it the floor holds the line."""
    assert subsidy_for_storage(0.8) == FLOOR
    assert subsidy_for_storage(0.88) == FLOOR
    assert subsidy_for_storage(0.95) == FLOOR


def test_out_of_range_levels_are_clamped():
    assert subsidy_for_storage(-0.4) == FULL
    assert subsidy_for_storage(1.6) == FLOOR


def test_unknown_level_falls_back_to_flat_standard():
    """A missing field must not silently stop the subsidy."""
    assert subsidy_for_storage(None) == FULL
    assert subsidy_for_storage("not-a-number") == FULL
    assert subsidy_for_storage(float("nan")) == FULL


def test_numeric_string_is_accepted():
    assert subsidy_for_storage("0.5") == FULL // 2


# --- through dispatch, with the production envelope ------------------------


def test_envelope_handover_pays_the_ramp():
    """Regression: the handler must read `data`, not the envelope's top level.

    Pre-fix this returned (0, 0, 0, 0) for every real event because
    `event.get("Pallets")` is None one level above the payload.
    """
    assert _dispatch(_event(StorageLevel=0.0), character=_CharacterStub()) == (0, FULL, 0, 0)
    assert _dispatch(_event(StorageLevel=0.5), character=_CharacterStub()) == (0, FULL // 2, 0, 0)
    assert _dispatch(_event(StorageLevel=1.0), character=_CharacterStub()) == (0, FLOOR, 0, 0)


def test_live_ham_hq_handover_pays_the_slope():
    """Live prod event: 1 pallet into Ham HQ at fill 0.4897858500480652."""
    result = _dispatch(_event(StorageLevel=0.4897858500480652), character=_CharacterStub())
    assert result == (0, 5102, 0, 0)


def test_live_freyco_handover_pays_the_slope():
    """Live prod event: 1 pallet into FreyCo Depot at fill 0.6176592707633972."""
    result = _dispatch(_event(StorageLevel=0.6176592707633972), character=_CharacterStub())
    assert result == (0, 3823, 0, 0)


def test_operator_drop_two_pallets_at_88pct_pays_the_floor():
    """Live case: 2 pallets into DOT Headquarters at 0.87892."""
    assert _dispatch(_event(StorageLevel=0.87891727685928, Pallets=2), character=_CharacterStub()) == (0, FLOOR, 0, 0)


def test_several_pallets_in_one_drop_still_pays_once():
    """The mod groups a truckload into one event; the payout must not scale with it."""
    result = _dispatch(
        _event(Pallets=6, CargoKeys=["BoxPallete_03"] * 6, StorageLevel=0.0),
        character=_CharacterStub(),
    )
    assert result == (0, FULL, 0, 0)


def test_envelope_missing_pallets_pays_nothing():
    assert _dispatch(_event(Pallets=0), character=_CharacterStub()) == (0, 0, 0, 0)
    assert _dispatch(_event(Pallets=None), character=_CharacterStub()) == (0, 0, 0, 0)


def test_envelope_with_empty_data_pays_nothing():
    """An envelope with no payload must not fall back to the envelope itself."""
    assert _dispatch({"hook": "DepotResupply", "data": {}}, character=_CharacterStub()) == (0, 0, 0, 0)


def test_unresolved_character_pays_nothing():
    """A delivery that cannot be attributed to a character must not pay."""
    assert _dispatch(_event(), character=None) == (0, 0, 0, 0)


def test_flat_payload_is_still_accepted():
    """A direct call without the envelope keeps working."""
    assert _dispatch(_flat_event(StorageLevel=0.5), character=_CharacterStub()) == (0, FULL // 2, 0, 0)


def test_unregistered_hook_pays_nothing():
    """Guard on the registry itself: an unimported handler returns zero."""
    event = _event()
    event["hook"] = "NotARealHook"
    assert _dispatch(event, character=_CharacterStub()) == (0, 0, 0, 0)
