"""Dashboard power calculator endpoints.

Endpoints: EP-43..EP-46 (member-gated, D6) plus ``GET /power/vehicles``
to populate the vehicle and TT-class selectors.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from ninja import Query, Router, Schema

from amc.api.dashboard_deps import ErrorResponse, require_member
from amc.enums import VEHICLE_DATA, VehicleKey
from amc.models import TTClass
from amc.vehicle_weight import chassis_mass, part_mass
from amc_backend.dashboard_auth import DashboardJWTBearer
from powercalc import (
    PartNotFound,
    compute_setup,
    data as pdata,
    data_version,
    list_engines,
    list_parts,
    model as pmodel,
    model_version,
    provenance,
    search as powercalc_search,
)

logger = logging.getLogger(__name__)

dashboard_power_router = Router(tags=["dashboard-power"])

_MEMBER_RESPONSES = {
    403: ErrorResponse,
    404: ErrorResponse,
    422: ErrorResponse,
    503: ErrorResponse,
}

_VALID_CATEGORIES = frozenset({"car", "pickup", "truck", "bike"})
_BRANCH_ALIASES = {
    "any": "all",
    "all": "all",
    "na": "na",
    "turbo": "turbo",
    "eco": "eco",
    "ev": "ev",
}
_VALID_SORTS = frozenset({"closeness", "torque", "cost"})
_SLOT_ENGINE = 2
_SLOT_INTAKE = 5
_SLOT_TURBO = 7


class PowerVehicleOut(Schema):
    id: str
    name: str
    default_engine: str
    category: str | None = None
    fuel: str = "Petrol"
    chassis_kg: float | None = None


class PowerClassOut(Schema):
    id: int
    name: str
    max_hp: int


class PowerVehiclesResponse(Schema):
    vehicles: list[PowerVehicleOut] = []
    classes: list[PowerClassOut] = []


class PowerPartsResponse(Schema):
    vehicle: str | None = None
    vehicle_name: str | None = None
    default_engine: str | None = None
    chassis_kg: float | None = None
    parts: list[dict[str, Any]] = []
    engines: list[dict[str, Any]] = []
    intakes: list[dict[str, Any]] = []
    turbochargers: list[dict[str, Any]] = []
    provenance: dict[str, Any] = {}


class PowerSetupResponse(Schema):
    vehicle: str | None = None
    vehicle_name: str | None = None
    engine_part: str
    engine_asset: str
    intake_part: str | None = None
    turbo_part: str | None = None
    fuel: str = "Petrol"
    is_ev: bool = False
    max_rpm: int = 0
    hp: float | None = None
    peak_power_kw: float | None = None
    peak_power_rpm: int | None = None
    peak_torque_nm: float | None = None
    peak_torque_rpm: int | None = None
    engine_mass_kg: float | None = None
    chassis_kg: float | None = None
    parts_kg: float | None = None
    weight_kg: float | None = None
    power_to_weight: float | None = None
    cost: int | None = None
    model_version: str = ""
    data_version: str = ""
    curve_points: list[dict[str, float]] = []


class PowerRecommendResponse(Schema):
    vehicle: str | None = None
    target_hp: float
    target_class: str | None = None
    tolerance: float = 4.0
    results: list[dict[str, Any]] = []


class PowerVersionResponse(Schema):
    model_version: str = ""
    data_version: str = ""
    generated: str = ""
    validation: dict[str, Any] = {}
    validation_integra: dict[str, Any] = {}
    sources: dict[str, Any] = {}


class SnapshotUnavailableError(RuntimeError):
    """Raised when the powercalc snapshot or provenance file cannot be loaded."""


def _load_snapshot() -> dict[str, Any]:
    try:
        return pdata._snapshot()
    except (FileNotFoundError, OSError, json.JSONDecodeError, KeyError) as exc:
        logger.warning("Powercalc snapshot unavailable: %s", exc)
        raise SnapshotUnavailableError("powercalc_unavailable") from exc


def _load_provenance() -> dict[str, Any]:
    try:
        return provenance()
    except (FileNotFoundError, OSError, json.JSONDecodeError) as exc:
        logger.warning("Powercalc provenance unavailable: %s", exc)
        raise SnapshotUnavailableError("powercalc_unavailable") from exc


def _vehicle_labels() -> dict[str, str]:
    return {str(k): str(v) for k, v in VehicleKey.choices}


def _resolve_vehicle_id(raw_vehicle: str, snap: dict[str, Any]) -> str | None:
    vde: dict[str, str] = snap.get("vehicle_default_engine") or {}
    clean = raw_vehicle.strip()
    if not clean:
        return None
    if clean in vde:
        return clean
    lowered = {k.lower(): k for k in vde}
    if clean.lower() in lowered:
        return lowered[clean.lower()]
    labels = _vehicle_labels()
    by_label = {label.lower(): key for key, label in labels.items() if key in vde}
    return by_label.get(clean.lower())


def _vehicle_chassis_kg(vehicle_id: str | None) -> float | None:
    if not vehicle_id:
        return None
    vdata = VEHICLE_DATA.get(vehicle_id)
    if vdata and vdata.get("object_name"):
        mass = chassis_mass(str(vdata["object_name"]))
        if mass is not None:
            return mass
    return chassis_mass(vehicle_id)


def _engine_meta(engine_id: str, snap: dict[str, Any]) -> tuple[str | None, str]:
    """Return (category, fuel) for an engine_parts id or EV engine asset."""
    ep_row = (snap.get("engine_parts") or {}).get(engine_id)
    if ep_row:
        asset_name = ep_row.get("engine_asset") or ""
        asset = (snap.get("engines") or {}).get(asset_name) or {}
        fuel = str(asset.get("FuelType") or "Petrol")
        return ep_row.get("category"), fuel
    asset = (snap.get("engines") or {}).get(engine_id) or {}
    if asset:
        return "car", str(asset.get("FuelType") or "Petrol")
    return None, "Petrol"


def _resolve_engine_id(raw_engine: str, snap: dict[str, Any]) -> str | None:
    clean = raw_engine.strip()
    if not clean:
        return None
    engine_parts = snap.get("engine_parts") or {}
    if clean in engine_parts:
        return clean
    lower_ep = {k.lower(): k for k in engine_parts}
    if clean.lower() in lower_ep:
        return lower_ep[clean.lower()]
    engines = snap.get("engines") or {}
    if clean in engines and (engines[clean].get("FuelType") or "").lower() == "electric":
        return clean
    lower_ev = {
        k.lower(): k
        for k, v in engines.items()
        if (v.get("FuelType") or "").lower() == "electric"
    }
    return lower_ev.get(clean.lower())


def _resolve_part_id(raw_part: str | None, part_type: str, snap: dict[str, Any]) -> str | None:
    if raw_part is None:
        return None
    clean = raw_part.strip()
    if not clean or clean in ("(stock)", "(none)", "stock", "none"):
        return None
    parts = snap.get("parts") or {}
    row = parts.get(clean)
    if row and row.get("type") == part_type:
        return clean
    lower = {
        k.lower(): k
        for k, v in parts.items()
        if v.get("type") == part_type
    }
    hit = lower.get(clean.lower())
    if hit is not None:
        return hit
    raise PartNotFound(clean)


def _compute_setup_sync(
    engine_id: str,
    intake_id: str | None,
    turbo_id: str | None,
    *,
    keep_points: bool,
):
    snap = _load_snapshot()
    if engine_id in (snap.get("engine_parts") or {}):
        return compute_setup(
            engine_id,
            intake_part=intake_id,
            turbo_part=turbo_id,
            keep_points=keep_points,
        )
    asset = pdata.engine_asset(engine_id)
    if (asset.get("FuelType") or "").lower() == "electric":
        if intake_id or turbo_id:
            raise ValueError("ev_no_induction")
        return pmodel.compute(
            asset,
            None,
            None,
            engine_part=engine_id,
            keep_points=keep_points,
        )
    raise PartNotFound(engine_id)


def _downsample_curve(curve_points: list[tuple[float, float, float]], max_points: int = 51) -> list[dict[str, float]]:
    if not curve_points:
        return []
    n = len(curve_points)
    if n <= max_points:
        indices = list(range(n))
    else:
        indices = sorted({round(i * (n - 1) / (max_points - 1)) for i in range(max_points)})
    return [
        {
            "rpm": round(curve_points[idx][0]),
            "torque_nm": round(curve_points[idx][1], 1),
            "power_hp": round(curve_points[idx][2] * pmodel.KW_TO_HP, 1),
        }
        for idx in indices
    ]


@dashboard_power_router.get(
    "/power/vehicles",
    response={200: PowerVehiclesResponse, **_MEMBER_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="List vehicles and TT classes for the power calculator",
)
async def power_vehicles(request, q: str | None = Query(None)):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}

    try:
        snap = await asyncio.to_thread(_load_snapshot)
    except SnapshotUnavailableError:
        return 503, {"error": "powercalc_unavailable"}

    labels = _vehicle_labels()
    query = (q or "").strip().lower()
    vde: dict[str, str] = snap.get("vehicle_default_engine") or {}

    vehicles: list[dict[str, Any]] = []
    for vid, default_engine in vde.items():
        name = labels.get(vid, vid.replace("_", " "))
        if query and query not in vid.lower() and query not in name.lower():
            continue
        category, fuel = _engine_meta(default_engine, snap)
        vehicles.append(
            {
                "id": vid,
                "name": name,
                "default_engine": default_engine,
                "category": category,
                "fuel": fuel,
                "chassis_kg": _vehicle_chassis_kg(vid),
            }
        )
    vehicles.sort(key=lambda item: (item["name"].lower(), item["id"].lower()))

    classes = [
        {"id": row.id, "name": row.name, "max_hp": row.max_hp}
        async for row in TTClass.objects.order_by("max_hp", "name")
    ]
    return 200, {"vehicles": vehicles, "classes": classes}


@dashboard_power_router.get(
    "/power/parts",
    response={200: PowerPartsResponse, **_MEMBER_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="List powercalc parts for a vehicle (EP-43)",
)
async def power_parts(
    request,
    vehicle: str | None = Query(None),
    category: str | None = Query(None),
):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}

    clean_category = category.strip().lower() if category and category.strip() else None
    if clean_category is not None and clean_category not in _VALID_CATEGORIES:
        return 422, {"error": "invalid_category"}

    try:
        snap = await asyncio.to_thread(_load_snapshot)
        prov = await asyncio.to_thread(_load_provenance)
    except SnapshotUnavailableError:
        return 503, {"error": "powercalc_unavailable"}

    resolved_vehicle: str | None = None
    vehicle_name: str | None = None
    default_engine: str | None = None
    chassis_kg: float | None = None
    vehicle_is_ev = False

    if vehicle is not None and vehicle.strip():
        resolved_vehicle = _resolve_vehicle_id(vehicle, snap)
        if resolved_vehicle is None:
            return 404, {"error": "unknown_vehicle"}
        labels = _vehicle_labels()
        vehicle_name = labels.get(resolved_vehicle, resolved_vehicle.replace("_", " "))
        default_engine = snap["vehicle_default_engine"][resolved_vehicle]
        chassis_kg = _vehicle_chassis_kg(resolved_vehicle)
        _, fuel = _engine_meta(default_engine, snap)
        vehicle_is_ev = fuel.lower() == "electric"

    raw_engines = await asyncio.to_thread(list_engines, category=clean_category)
    engines_out: list[dict[str, Any]] = []
    seen_engines: set[str] = set()
    for row in raw_engines:
        eid = row["engine_part"]
        seen_engines.add(eid)
        _, fuel = _engine_meta(eid, snap)
        engines_out.append(
            {
                "id": eid,
                "slot": "engine",
                "type": "Engine",
                "engine_asset": row.get("engine_asset"),
                "category": row.get("category"),
                "mass_kg": row.get("mass_kg"),
                "cost": row.get("cost"),
                "fuel": fuel,
                "is_default": eid == default_engine,
            }
        )

    # Include EV default engines (which live under snap["engines"] rather than engine_parts).
    if default_engine and default_engine not in seen_engines:
        ev_asset = (snap.get("engines") or {}).get(default_engine)
        if ev_asset:
            engines_out.insert(
                0,
                {
                    "id": default_engine,
                    "slot": "engine",
                    "type": "Engine",
                    "engine_asset": ev_asset.get("name", default_engine),
                    "category": "ev",
                    "mass_kg": None,
                    "cost": 0,
                    "fuel": str(ev_asset.get("FuelType") or "Electric"),
                    "is_default": True,
                },
            )

    parts_data = await asyncio.to_thread(list_parts)
    intakes_out: list[dict[str, Any]] = []
    turbos_out: list[dict[str, Any]] = []

    if not vehicle_is_ev:
        for pid, row in sorted(parts_data.get("Intake", {}).items()):
            intake = row.get("intake") or {}
            intakes_out.append(
                {
                    "id": pid,
                    "slot": "intake",
                    "type": "Intake",
                    "cost": int(row.get("cost") or 0),
                    "slope": intake.get("Slope", 0.0),
                    "base_rpm_ratio": intake.get("BaseRPMRatio", 0.5),
                    "mass_kg": part_mass(pid, _SLOT_INTAKE),
                }
            )
        for pid, row in sorted(parts_data.get("Turbocharger", {}).items()):
            turbo = row.get("turbocharger") or {}
            if not turbo.get("bIsValid", True):
                continue
            turbos_out.append(
                {
                    "id": pid,
                    "slot": "turbocharger",
                    "type": "Turbocharger",
                    "cost": int(row.get("cost") or 0),
                    "torque_multiplier": turbo.get("TorqueMultiplier", 1.0),
                    "base_torque_multiplier": turbo.get("BaseTorqueMultiplier", 1.0),
                    "is_eco": "Eco" in pid,
                    "mass_kg": part_mass(pid, _SLOT_TURBO),
                }
            )

    flat_parts = [*engines_out, *intakes_out, *turbos_out]
    return 200, {
        "vehicle": resolved_vehicle,
        "vehicle_name": vehicle_name,
        "default_engine": default_engine,
        "chassis_kg": chassis_kg,
        "parts": flat_parts,
        "engines": engines_out,
        "intakes": intakes_out,
        "turbochargers": turbos_out,
        "provenance": {
            "model_version": str(prov.get("model_version", "unknown")),
            "data_version": str(prov.get("data_version", "unknown")),
            "generated": str(prov.get("generated", "")),
        },
    }


@dashboard_power_router.get(
    "/power/setup",
    response={200: PowerSetupResponse, **_MEMBER_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Compute powercalc setup stats (EP-44)",
)
async def power_setup(
    request,
    vehicle: str | None = Query(None),
    engine: str | None = Query(None),
    intake: str | None = Query(None),
    turbo: str | None = Query(None),
    include_curve: bool = Query(False),
):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}

    try:
        snap = await asyncio.to_thread(_load_snapshot)
    except SnapshotUnavailableError:
        return 503, {"error": "powercalc_unavailable"}

    resolved_vehicle: str | None = None
    vehicle_name: str | None = None
    if vehicle is not None and vehicle.strip():
        resolved_vehicle = _resolve_vehicle_id(vehicle, snap)
        if resolved_vehicle is None:
            return 404, {"error": "unknown_vehicle"}
        labels = _vehicle_labels()
        vehicle_name = labels.get(resolved_vehicle, resolved_vehicle.replace("_", " "))

    raw_engine = (engine or "").strip()
    if not raw_engine:
        if resolved_vehicle is None:
            return 422, {"error": "vehicle_or_engine_required"}
        raw_engine = snap["vehicle_default_engine"][resolved_vehicle]

    resolved_engine = _resolve_engine_id(raw_engine, snap)
    if resolved_engine is None:
        return 404, {"error": "unknown_part"}

    try:
        resolved_intake = _resolve_part_id(intake, "Intake", snap)
        resolved_turbo = _resolve_part_id(turbo, "Turbocharger", snap)
    except PartNotFound:
        return 404, {"error": "unknown_part"}

    try:
        result = await asyncio.to_thread(
            _compute_setup_sync,
            resolved_engine,
            resolved_intake,
            resolved_turbo,
            keep_points=include_curve,
        )
    except ValueError as exc:
        if str(exc) == "ev_no_induction":
            return 422, {"error": "ev_no_induction"}
        return 422, {"error": "invalid_setup"}
    except PartNotFound:
        return 404, {"error": "unknown_part"}

    hp = round(result.peak_power_hp, 1)
    engine_mass_kg = float(result.mass_kg) if result.mass_kg is not None else None
    chassis_kg = _vehicle_chassis_kg(resolved_vehicle)

    parts_mass_total = 0.0
    if engine_mass_kg is not None:
        parts_mass_total += engine_mass_kg
    if resolved_intake:
        intake_m = part_mass(resolved_intake, _SLOT_INTAKE)
        if intake_m is not None:
            parts_mass_total += intake_m
    if resolved_turbo:
        turbo_m = part_mass(resolved_turbo, _SLOT_TURBO)
        if turbo_m is not None:
            parts_mass_total += turbo_m

    weight_kg: float | None = None
    power_to_weight: float | None = None
    if chassis_kg is not None:
        weight_kg = round(chassis_kg + parts_mass_total, 1)
        if weight_kg > 0:
            power_to_weight = round(hp / (weight_kg / 1000.0), 1)
    elif engine_mass_kg is not None:
        weight_kg = round(parts_mass_total, 1)

    total_cost = int(result.cost or 0)
    if resolved_intake:
        total_cost += pdata.part_cost(resolved_intake)
    if resolved_turbo:
        total_cost += pdata.part_cost(resolved_turbo)

    return 200, {
        "vehicle": resolved_vehicle,
        "vehicle_name": vehicle_name,
        "engine_part": result.engine_part,
        "engine_asset": result.engine_asset,
        "intake_part": result.intake_part,
        "turbo_part": result.turbo_part,
        "fuel": result.fuel,
        "is_ev": result.is_ev,
        "max_rpm": result.max_rpm,
        "hp": hp,
        "peak_power_kw": round(result.peak_power_kw, 1),
        "peak_power_rpm": round(result.peak_power_rpm),
        "peak_torque_nm": round(result.peak_torque_nm, 1),
        "peak_torque_rpm": round(result.peak_torque_rpm),
        "engine_mass_kg": engine_mass_kg,
        "chassis_kg": chassis_kg,
        "parts_kg": round(parts_mass_total, 1) if (engine_mass_kg is not None or parts_mass_total > 0) else None,
        "weight_kg": weight_kg,
        "power_to_weight": power_to_weight,
        "cost": total_cost if total_cost > 0 else result.cost,
        "model_version": model_version(),
        "data_version": data_version(),
        "curve_points": _downsample_curve(result.curve_points) if include_curve else [],
    }


@dashboard_power_router.get(
    "/power/recommend",
    response={200: PowerRecommendResponse, **_MEMBER_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Recommend powercalc builds for a target class or HP (EP-45)",
)
async def power_recommend(
    request,
    vehicle: str | None = Query(None),
    target_hp: float | None = Query(None),
    target_class: str | None = Query(None),
    branch: str | None = Query(None),
    category: str | None = Query(None),
    min_mass: float | None = Query(None),
    max_mass: float | None = Query(None),
    sort: str = Query("closeness"),
    tolerance: float = Query(4.0),
    limit: int = Query(15),
):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}

    try:
        snap = await asyncio.to_thread(_load_snapshot)
    except SnapshotUnavailableError:
        return 503, {"error": "powercalc_unavailable"}

    resolved_vehicle: str | None = None
    if vehicle is not None and vehicle.strip():
        resolved_vehicle = _resolve_vehicle_id(vehicle, snap)
        if resolved_vehicle is None:
            return 404, {"error": "unknown_vehicle"}

    matched_class: str | None = None
    effective_hp = target_hp
    if target_class is not None and target_class.strip():
        tt_class = await TTClass.objects.filter(name__iexact=target_class.strip()).afirst()
        if tt_class is None:
            return 404, {"error": "unknown_target_class"}
        matched_class = tt_class.name
        effective_hp = float(tt_class.max_hp)

    if effective_hp is None:
        return 422, {"error": "target_hp_or_class_required"}
    if effective_hp < 5 or effective_hp > 5000:
        return 422, {"error": "invalid_target_hp"}

    if tolerance <= 0 or tolerance > 100:
        return 422, {"error": "invalid_tolerance"}

    if min_mass is not None and min_mass < 0:
        return 422, {"error": "invalid_weight_filter"}
    if max_mass is not None and max_mass < 0:
        return 422, {"error": "invalid_weight_filter"}
    if min_mass is not None and max_mass is not None and min_mass > max_mass:
        return 422, {"error": "invalid_weight_filter"}

    branch_value: str | None = None
    if branch is not None and branch.strip():
        branch_value = _BRANCH_ALIASES.get(branch.strip().lower())
        if branch_value is None:
            return 422, {"error": "invalid_branch"}

    categories: tuple[str, ...] | None = None
    if category is not None and category.strip():
        clean_cat = category.strip().lower()
        if clean_cat not in _VALID_CATEGORIES:
            return 422, {"error": "invalid_category"}
        categories = (clean_cat,)

    clean_sort = sort.strip().lower()
    if clean_sort not in _VALID_SORTS:
        return 422, {"error": "invalid_sort"}

    clamped_limit = max(1, min(50, limit))

    hits = await asyncio.to_thread(
        powercalc_search,
        float(effective_hp),
        tolerance=float(tolerance),
        branch=branch_value,
        categories=categories,
        min_mass=min_mass,
        max_mass=max_mass,
        limit=clamped_limit,
        sort=clean_sort,
    )

    return 200, {
        "vehicle": resolved_vehicle,
        "target_hp": float(effective_hp),
        "target_class": matched_class,
        "tolerance": float(tolerance),
        "results": [hit.as_dict() for hit in hits],
    }


@dashboard_power_router.get(
    "/power/version",
    response={200: PowerVersionResponse, **_MEMBER_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Powercalc snapshot provenance and validation metadata (EP-46)",
)
async def power_version(request):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}

    try:
        prov = await asyncio.to_thread(_load_provenance)
    except SnapshotUnavailableError:
        return 503, {"error": "powercalc_unavailable"}

    raw_sources = prov.get("sources") or {}
    sources_summary = {
        key: {
            "mod": val.get("mod"),
            "game_version": val.get("game_version"),
            "workshop_file": val.get("workshop_file"),
            "note": val.get("note") or val.get("adds"),
        }
        for key, val in raw_sources.items()
        if isinstance(val, dict)
    }

    return 200, {
        "model_version": str(prov.get("model_version", "unknown")),
        "data_version": str(prov.get("data_version", "unknown")),
        "generated": str(prov.get("generated", "")),
        "validation": prov.get("validation") or {},
        "validation_integra": prov.get("validation_integra") or {},
        "sources": sources_summary,
    }
