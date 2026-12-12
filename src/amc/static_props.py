"""Static props: the objects `/spawn_object` places and the overlay panel edits.

One ``WorldObject`` row per spawn IS the object's identity. The ``<id>`` that
``/transform_object`` and ``/delete_object`` take is that row's pk, and the
actor in game carries the tag ``amcobj_<id>`` so the mod can find it again
without the backend tracking actor references (which do not survive a restart
or an actor respawn).

The client cannot read that tag back off the actor it is looking at: a spawned
prop is a plain ``StaticMeshActor`` and ``AActor.Tags`` is not replicated, so a
client's copy carries nothing that names it. What the client CAN see is where
the actor stands, so the read route
(``GET /api/v1/world_objects/spawned/``) publishes each object's id, alias and
transform, and the overlay matches the one under the crosshair by position.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from amc.spawnable_objects import SPAWNABLE_OBJECTS

if TYPE_CHECKING:
    from amc.models import WorldObject

#: Tag prefix on every spawned static prop actor. The pk follows it.
TAG_PREFIX = "amcobj_"

#: `/transform_object … scale` is clamped to this range, the same one the
#: overlay's panel applies to its own fields.
SCALE_MIN = 0.05
SCALE_MAX = 10.0

#: The three `/transform_object` modes, and the value each one sets.
MODES = ("pos", "rot", "scale")

def clamp_scale(value: float) -> float:
    """`/transform_object … scale` is clamped here, so a bad line can never
    write a degenerate scale into a row and then into the game."""
    return max(SCALE_MIN, min(SCALE_MAX, value))


def tag_for(object_id: int) -> str:
    """The actor tag a spawned object carries while it exists."""
    return f"{TAG_PREFIX}{object_id}"


def alias_for_asset_path(asset_path: str) -> str:
    """The `/spawn_object` alias for an asset path, or "" when it has none.

    The alias list is keyed by alias, and the two directions must agree: an
    object spawned from a raw asset path (or by an older build) has no alias,
    and the panel shows those as unknown rather than editing the wrong model.
    """
    for alias, obj in SPAWNABLE_OBJECTS.items():
        if obj.asset_path == asset_path:
            return alias
    return ""


def transform_payload(
    tag: str,
    *,
    location: dict | None = None,
    rotation: dict | None = None,
    scale: dict | None = None,
) -> dict:
    """The body `POST /assets/transform` takes: only the parts being set."""
    data: dict = {"Tag": tag}
    if location is not None:
        data["Location"] = location
    if rotation is not None:
        data["Rotation"] = rotation
    if scale is not None:
        data["Scale"] = scale
    return data


def row_document(row: WorldObject, alias: str | None = None) -> dict:
    """One object as the overlay's panel reads it.

    Coordinates are game world cm (what `/spawn_object` and `/transform_object`
    take), not metres: the panel converts once, in one place.
    """
    if alias is None:
        alias = alias_for_asset_path(row.asset_path)
    return {
        "id": row.pk,
        "alias": alias,
        "asset_path": row.asset_path,
        "x": row.location_x,
        "y": row.location_y,
        "z": row.location_z,
        "yaw": row.yaw,
        "pitch": row.pitch if row.pitch is not None else 0.0,
        "roll": row.roll if row.roll is not None else 0.0,
        "sx": row.scale_x if row.scale_x is not None else row.scale,
        "sy": row.scale_y if row.scale_y is not None else row.scale,
        "sz": row.scale_z if row.scale_z is not None else row.scale,
    }
