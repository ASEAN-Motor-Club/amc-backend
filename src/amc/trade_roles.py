"""Static classification of Motor Town import/export delivery points by GUID.

The game Host Web API exposes no import/export flag and ``DeliveryPoint.type``
is only a coarse category, so the client pak's class types are the source of
truth. Keyed by GUID (never name): 0.7.20 renamed point ``92a83a07…`` and the
*current* Overseas Imports Company (``fd89d273…``) is a WarehouseDoor_C, so
name-based matching would misclassify it.

This module is pure Python (no Django imports) so the live delivery-point sync
can classify newly discovered points. The initial backfill lives in migration
``0276`` as a FROZEN copy of these sets (migrations must not import live state);
if the map below changes, ship a new data migration to reclassify.
"""

IMPORT_GUIDS = frozenset(
    {
        "9456d1a04f860d2733dfe6a0d5392985",  # Dasa Coal Import
        "889a69004c7d2d9a9486e1ad466238ef",  # Dasa Iron Ore Import
    }
)

EXPORT_GUIDS = frozenset(
    {
        "539345ab47a72bfeccfe249143a245d6",  # Dasa Coal Export
        "e8295a9d4ff492092483ebbc66ae9080",  # Jeju Coal Export
        "6596fda643e30bc19e6cb6af2bec2bc7",  # Dasa General Cargo Export
        "604c378e4b5672274c5ce0b00c91fdcc",  # Jeju General Cargo Export
        "22797b7a4bfa353bfbb06a80bbc2ea9a",  # Dasa Grain Export
        "125e8a29474dccd0f8e7bcae4219e188",  # Jeju Grain Export
        "ee0baf554278fd5d3148e8aa53e25362",  # Dasa Log Export
        "c0ab0d5145bbaa802461509da46f1ced",  # Jeju Log Export
    }
)

BOTH_GUIDS = frozenset(
    {
        "b386b05247268725b924ba9aa5d1e387",  # Jeju Container Terminal 1
        "40d01fc4486e461eb445d796c388196c",  # Jeju Container Terminal 2
        "92a83a0749cdc9826df78296e83129f7",  # Container Export Import (renamed in 0.7.20)
        "147a83c049b74779b88aea89d40abd74",  # Dasa Container Terminal
    }
)

GUID_TO_TRADE_ROLE = {
    **{guid: "IM" for guid in IMPORT_GUIDS},
    **{guid: "EX" for guid in EXPORT_GUIDS},
    **{guid: "BO" for guid in BOTH_GUIDS},
}


def trade_role_for_guid(guid: str) -> str:
    """Return the seeded trade-role code for a delivery point GUID."""
    return GUID_TO_TRADE_ROLE.get(guid.lower(), "NONE")
