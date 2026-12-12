"""Read routes for the admin-spawned static props.

The overlay's Static props panel lives in the game client, which cannot read an
object's id off the actor it is looking at: a spawned prop is a plain
`StaticMeshActor` made by the server and `AActor.Tags` is not replicated. So the
backend publishes what it spawned — id, alias, position, rotation, scale — and
the panel matches the one under the crosshair by where it stands.

Read-only and public, like the other `/api/v1` list routes the client reads
(vehicle enums, the player list): a distributed client DLL cannot carry a
secret.
"""

from ninja import Router

from amc.models import WorldObject
from amc.static_props import TAG_PREFIX, row_document

world_objects_router = Router()


@world_objects_router.get("/spawned/")
async def list_spawned_objects(request):
    """Every object `/spawn_object` placed, wherever it is.

    Deliberately not filtered by distance: the panel needs the whole list to
    resolve what is under the crosshair, the set is small (a few dozen objects
    at most), and a proximity filter would silently drop an object the moment
    it was scaled or moved past the radius.

    Houses, garages, world text and vehicles share `WorldObject`; only rows
    carrying the static-prop tag are listed, so nothing else is editable.
    """
    rows = [
        row
        async for row in WorldObject.objects.filter(
            tag__startswith=TAG_PREFIX
        ).order_by("pk")
    ]
    return {"objects": [row_document(row) for row in rows]}
