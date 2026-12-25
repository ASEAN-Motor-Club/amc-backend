"""3D house viewer API — the club-side replacement for mt-map-extract's `house-server` POC.

The amc-web `/house/[housingKey]` page talks to three endpoints here (see its
`HANDOFF-house-viewer.md` for the spec, and the POC's `house-server/README.md` for how a model is
assembled):

- `GET /api/houses/{housingKey}` — who owns the plot and every building placed on it, each with
  a model URL.
- `GET /api/houses/models/{buildingKey}/{step}.glb` — the building as a GLB (glTF space:
  meters, Y-up, origin = actor root). Its base-color textures are externalised as
  `tex-<hash>.webp` files (`EXT_texture_webp`), shared across every building that uses them.
- `GET /api/houses/textures/{name}` — those shared `tex-<sha16>.webp` texture files.
- `GET /api/houses/ground/{color|normal}.webp` — the Jeju landscape grass the plot sits on
  (opaque lossy WebP, no alpha).

Both asset routes are static per game version, so they answer `immutable` for a year; the `?v=`
carries `HOUSE_MODELS_VERSION` and is what actually invalidates them after a regenerate.

Plot geometry (coord, size, yaw, cost) is deliberately not served: amc-web already ships the
game's own `out_house.json` and merges it client-side, so this API only carries what the site
cannot know — ownership, placement and the static assets.

Ownership and placed buildings come from the world save (`amc.save_file.get_world`), the same
dump `/api/world/` serves. Placement stays save-driven, but the published model set decides which
rows can be drawn, so a save row with no Buildings-table entry (an event item, say) is left out
instead of 404ing the viewer's loader.
- Models and ground textures are static per game version. Extracting them from the pak needs
  CUE4Parse, which is C# only, so this module serves the files instead of generating them:
  publish the mt-map-extract house-server's `out/house-server/glb-v<N>/` cache dir into
  `<DATA_PATH>/house-models/` (default `/srv/www/house-models/`). Bump `HOUSE_MODELS_VERSION`
  when the set is regenerated — it is the `?v=` on every model URL, so browsers drop their
  cached copies.
"""

import re
from pathlib import Path
from urllib.parse import quote

from django.conf import settings
from django.http import FileResponse, Http404
from ninja import Router

from amc.save_file import get_world, get_world_last_modified

house_router = Router()

# Building keys and ground texture kinds arrive in URLs; only ever open names that pass these.
BUILDING_KEY_RE = re.compile(r"^[A-Za-z0-9_]+$")
# Externalised, content-addressed shared textures written by the house-server exporter.
TEXTURE_NAME_RE = re.compile(r"^tex-[0-9a-f]{16}\.webp$")
GROUND_KINDS = {"color", "normal"}

# The world save is a ~7 MB encrypted JSON; /world/ re-reads it per request, but this endpoint is
# called once per page view, so keep the parsed copy until the save file changes.
_world_cache: tuple[float, dict] | None = None
# Published model names (`<buildingKey>_<step>`), keyed by the models dir's mtime.
_models_cache: tuple[float, set[str]] | None = None

# Models and ground textures only change when the set is republished, and every URL carries
# `?v=<HOUSE_MODELS_VERSION>`, so let browsers keep them for a year instead of re-downloading
# up to 76 MB per view. Bumping the version is the only way to evict them.
ASSET_CACHE_CONTROL = "public, max-age=31536000, immutable"


def load_world() -> dict:
    global _world_cache

    modified = get_world_last_modified()
    if _world_cache is not None and _world_cache[0] == modified:
        return _world_cache[1]

    world = get_world()
    _world_cache = (modified, world)
    return world


def published_models() -> set[str] | None:
    """`<buildingKey>_<step>` of every published GLB, or None when nothing is published yet."""
    global _models_cache

    directory = Path(settings.HOUSE_MODELS_PATH)
    try:
        modified = directory.stat().st_mtime
    except OSError:
        return None

    if _models_cache is not None and _models_cache[0] == modified:
        return _models_cache[1]

    models = {path.stem for path in directory.glob("*.glb")}
    if not models:
        return None

    _models_cache = (modified, models)
    return models


def _same(left: object, right: str) -> bool:
    return isinstance(left, str) and left.lower() == right.lower()


def _models_url() -> str:
    return settings.HOUSE_MODELS_URL.rstrip("/")


def _model_url(building_key: str, step: int) -> str:
    version = settings.HOUSE_MODELS_VERSION
    return (
        f"{_models_url()}/models/{quote(building_key, safe='')}/{step}.glb?v={version}"
    )


def _building(building: dict) -> dict | None:
    building_key = building.get("buildingKey")
    if not building_key:
        return None

    step = building.get("buildingStep") or 0
    return {
        "guid": building.get("guid"),
        "buildingKey": building_key,
        "buildingStep": step,
        "location": building.get("location"),
        "rotation": building.get("rotation"),
        "modelUrl": _model_url(building_key, step),
    }


@house_router.get("/models/{building_key}/{step}.glb")
def get_model(request, building_key: str, step: int):
    if not BUILDING_KEY_RE.match(building_key):
        raise Http404()

    path = Path(settings.HOUSE_MODELS_PATH) / f"{building_key}_{step}.glb"
    if not path.is_file():
        raise Http404()

    response = FileResponse(path.open("rb"), content_type="model/gltf-binary")
    response["Cache-Control"] = ASSET_CACHE_CONTROL
    return response


@house_router.get("/textures/{name}")
def get_texture(request, name: str):
    """A shared WebP texture referenced by the models (`tex-<sha256-16>.webp`). The name is
    content-addressed, so it can be cached like the models."""
    if not TEXTURE_NAME_RE.match(name):
        raise Http404()

    path = Path(settings.HOUSE_MODELS_PATH) / name
    if not path.is_file():
        raise Http404()

    response = FileResponse(path.open("rb"), content_type="image/webp")
    response["Cache-Control"] = ASSET_CACHE_CONTROL
    return response


@house_router.get("/ground/{kind}.webp")
def get_ground(request, kind: str):
    if kind not in GROUND_KINDS:
        raise Http404()

    path = Path(settings.HOUSE_MODELS_PATH) / f"ground_{kind}.webp"
    if not path.is_file():
        raise Http404()

    response = FileResponse(path.open("rb"), content_type="image/webp")
    response["Cache-Control"] = ASSET_CACHE_CONTROL
    return response


@house_router.get("/{housing_key}", response=dict)
def get_house(request, housing_key: str):
    world = load_world()
    models = published_models()

    # Any housing key is answered: the client owns the plot table, so an unknown key just comes
    # back empty instead of erroring the viewer.
    key = housing_key
    owner_name = None
    for housing in (world.get("housings") or {}).values():
        if _same(housing.get("housingKey"), housing_key):
            key = housing["housingKey"]
            owner_name = housing.get("ownerName")
            break

    buildings = []
    for row in world.get("buildings") or []:
        if not _same(row.get("housingKey"), housing_key):
            continue
        building = _building(row)
        if building is None:
            continue
        name = f"{building['buildingKey']}_{building['buildingStep']}"
        if models is not None and name not in models:
            continue
        buildings.append(building)

    # No ground texture URLs: the two PNGs are the same for every plot, so the client builds
    # their paths itself (`src/lib/api/houseViewer.ts`) instead of paying for them per call.
    return {
        "housingKey": key,
        "ownerName": owner_name,
        "buildings": buildings,
    }
