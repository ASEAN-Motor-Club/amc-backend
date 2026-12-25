"""Read-only parts/mod report for in-game clients (the egui report modal).

The overlay cannot render a chat reply, so ``/check_parts`` and ``/check_mods``
are unusable from a panel button. This module renders the SAME content the
popups produce, as a document the client can display:

    {"title": ..., "subtitle": ..., "sections": [{"heading", "lines"}], "footer": ...,
     "curve": {"available": bool, "points": [{"rpm", "torque_nm", "power_hp"}], ...}}

:func:`build_document` is pure (parts in, document out) so it is unit-testable
without a database, and it reuses the exact functions the popups call —
``summarize_parts``, ``detect_custom_parts``, ``detect_incompatible_parts``,
``match_known_mod_parts`` — so the modal can never disagree with chat.

Deliberate differences from the interactive commands:

* No side effects. ``/check_parts`` on your own vehicle refreshes the ``[MODS]``
  name tag; a read-only report does not, and says so in the footer.
* No caller. The police-duty whitelist (``apf_``/``pd_`` part prefixes) depends
  on who is asking, which an unauthenticated read cannot know, so the report is
  computed without it and the footer states that.

The ``curve`` key carries the torque/power sweep from the same powercalc
resolution as the Power line (``compute_curve``), so the overlay can draw the
dyno graph the Discord ``/power setup show_curve`` chart plots without
reimplementing the model client-side.
"""

from amc.enums import VehiclePartSlot
from amc.mod_detection import (
    detect_custom_parts,
    detect_incompatible_parts,
    match_known_mod_parts,
)
from amc.parts_audit import summarize_parts
from amc.vehicles import (
    final_drive_ratio_display,
    format_vehicle_name,
    format_vehicle_part_game,
)
from powercalc.vehicle_setup import compute_curve

#: Rendered when `mode` asks for the mod-only view.
MODE_PARTS = "parts"
MODE_MODS = "mods"


def _key(part: dict) -> str:
    return (part.get("Key") or "").lower()


def _part_line(
    part: dict, known_mod: dict[str, str], unknown: set[str], incompat: set[str]
) -> str:
    """One installed part, mirroring the /check_parts popup formatting."""
    line = format_vehicle_part_game(part)
    if part.get("Slot") == VehiclePartSlot.FinalDriveRatio.value:
        ratio = final_drive_ratio_display(part.get("Key") or "")
        if ratio:
            line += f" ({ratio})"
    key = _key(part)
    if key in known_mod:
        line += f" [{known_mod[key]}]"
    elif key in unknown:
        line += " [unknown]"
    if key in incompat:
        line += " [incompatible]"
    return line


def build_document(
    *,
    character_name: str,
    vehicle_full_name: str,
    parts: list[dict],
    mode: str = MODE_PARTS,
) -> dict:
    """Render the parts report. Never raises on odd data; states what is unknown."""
    vehicle_name = format_vehicle_name(vehicle_full_name)

    notes: list[str] = []
    try:
        custom = detect_custom_parts(parts)
        incompatible = detect_incompatible_parts(parts, vehicle_full_name)
        known_pairs = match_known_mod_parts(custom)
    except Exception:  # noqa: BLE001 — missing gamedata must not 500 the report
        custom, incompatible, known_pairs = [], [], []
        notes.append("Part detection unavailable (gamedata not loaded).")
    known_mod: dict[str, str] = {}
    for part, label in known_pairs:
        known_mod.setdefault(_key(part), label)
    unknown = {_key(p) for p in custom if _key(p) not in known_mod}
    incompat_keys = {_key(p) for p in incompatible}

    summary: list[str] = []
    try:
        summary = summarize_parts(parts, vehicle_full_name)
    except Exception:  # noqa: BLE001 — a report must never 500 on bad gamedata
        summary = []

    sections: list[dict] = []
    if summary:
        sections.append({"heading": "Summary", "lines": summary})

    if mode != MODE_MODS:
        lines = [
            _part_line(part, known_mod, unknown, incompat_keys)
            for part in sorted(parts, key=lambda p: p.get("Slot", 0))
        ]
        sections.append({"heading": f"Parts ({len(parts)})", "lines": lines})
    else:
        flagged = [
            _part_line(part, known_mod, unknown, incompat_keys)
            for part in sorted(parts, key=lambda p: p.get("Slot", 0))
            if _key(part) in unknown or _key(part) in incompat_keys
        ]
        sections.append(
            {
                "heading": "Flagged parts",
                "lines": flagged or ["None — all installed parts are stock."],
            }
        )

    bits: list[str] = []
    labels: dict[str, int] = {}
    for _part, label in known_pairs:
        labels[label] = labels.get(label, 0) + 1
    for label in sorted(labels):
        bits.append(f"{labels[label]} {label} part(s)")
    if unknown:
        bits.append(f"{len(unknown)} unknown part(s)")
    if incompat_keys:
        bits.append(f"{len(incompat_keys)} incompatible part(s)")

    notes += [
        "Read-only report: the [MODS] name tag is only refreshed by /check_mods in game.",
        "Police-duty whitelist (apf_/pd_) not applied — no caller identity.",
    ]
    if not parts:
        notes.insert(0, "No installed parts reported for this vehicle.")

    # The torque/power sweep for the SAME resolution the Power line above uses
    # (powercalc.vehicle_setup.compute_curve), so the overlay can draw the dyno
    # graph without reimplementing the model.
    try:
        curve = compute_curve(parts)
    except Exception:  # noqa: BLE001 — a report must never 500 on bad gamedata
        curve = {
            "available": False,
            "reason": "Power curve unavailable (gamedata not loaded).",
        }

    return {
        "title": f"{vehicle_name} — {character_name}",
        "subtitle": " · ".join(bits) if bits else "No modded parts detected",
        "sections": sections,
        "footer": " ".join(notes),
        "curve": curve,
    }


def no_vehicle_document(character_name: str) -> dict:
    """The report for a character with no vehicle on record.

    Not an error: a player on foot, or one who has not driven since the server
    started, is a normal state. Returning a document instead of a 404 means the
    overlay renders it like any other report instead of an error banner, and a
    404 stays what it should be — a wrong URL.
    """
    return {
        "title": f"{character_name} — no active vehicle",
        "subtitle": "On foot or not connected",
        "sections": [],
        "footer": (
            "No vehicle on record for this character: they are on foot, or have "
            "not driven since the server started. The report fills in once they "
            "get into a vehicle."
        ),
    }


def unknown_character_document(guid: str) -> dict:
    """The report for a GUID the server has never seen."""
    return {
        "title": "Unknown character",
        "subtitle": str(guid),
        "sections": [],
        "footer": (
            "No character with this GUID has joined this server — the client is "
            "most likely holding a stale ID from an older session."
        ),
    }
