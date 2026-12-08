"""Tests for the depot resupply subsidy handler."""

from asgiref.sync import async_to_sync

import amc.handlers.depot_resupply  # noqa: F401  (registers the handler)
from amc.config import DEPOT_RESTOCK_SUBSIDY_AMOUNT
from amc.handlers import dispatch


def _event(**overrides):
    event = {
        "hook": "DepotResupply",
        "BuildingGuid": "820A45824DF0711EEF0101B224A3E6CA",
        "PlotGuid": "51448C00B0FB38C7B6C005C5034B135D",
        "DepotName": "DOT Headquarters",
        "Pallets": 1,
        "CargoKeys": ["BoxPallete_03"],
        "Payment": 0,
        "FillAfter": 0.63,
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


def test_pays_flat_subsidy_per_drop():
    result = _dispatch(_event(), character=_CharacterStub())
    assert result == (0, DEPOT_RESTOCK_SUBSIDY_AMOUNT, 0, 0)


def test_several_pallets_in_one_drop_still_pays_once():
    """The mod groups a truckload into one event; the payout must not scale."""
    result = _dispatch(_event(Pallets=6, CargoKeys=["BoxPallete_03"] * 6), character=_CharacterStub())
    assert result == (0, DEPOT_RESTOCK_SUBSIDY_AMOUNT, 0, 0)


def test_no_pallets_pays_nothing():
    assert _dispatch(_event(Pallets=0), character=_CharacterStub()) == (0, 0, 0, 0)
    assert _dispatch(_event(Pallets=None), character=_CharacterStub()) == (0, 0, 0, 0)


def test_unresolved_character_pays_nothing():
    """A delivery that cannot be attributed to a character must not pay."""
    assert _dispatch(_event(), character=None) == (0, 0, 0, 0)
