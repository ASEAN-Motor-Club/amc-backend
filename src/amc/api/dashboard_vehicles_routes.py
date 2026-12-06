"""Dashboard vehicles, catalog, rentals, and decals endpoints.

Endpoints: EP-15..EP-18, EP-47, EP-64..EP-68, plus GET /vehicles/catalog.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import logging
from typing import Any

import aiohttp
from django.conf import settings
from django.db.models import Q
from ninja import Query, Router, Schema

from amc.api.dashboard_deps import (
    ErrorResponse,
    require_member,
    resolve_character,
)
from amc.api.dashboard_write_support import (
    MAX_CHARACTER_GUID_LENGTH,
    record_audit,
    require_online_character,
)
from amc.enums import VEHICLE_DATA, VehicleKey, VehiclePartSlot
from amc.mod_detection import (
    POLICE_DUTY_WHITELIST,
    _slot_name,
    detect_custom_parts,
    detect_incompatible_parts,
    match_known_mod_parts,
    vehicle_type_for,
)
from amc.mod_server import (
    FAST_TIMEOUT,
    despawn_by_tag,
    despawn_player_vehicle,
    get_player as get_player_mod,
)
from amc.models import (
    CharacterVehicle,
    Company,
    PoliceSession,
    VehicleDealership,
    VehicleDecal,
)
from amc.vehicle_weight import (
    chassis_mass,
    compute_weight_summary,
    format_weight_lines,
    part_mass,
)
from amc.vehicles import (
    final_drive_ratio_display,
    format_key_string,
    spawn_registered_vehicle,
)
from amc_backend.dashboard_auth import DashboardJWTBearer
from powercalc import PartNotFound, compute_setup
from powercalc import data as pdata
from powercalc.model import W_PER_HP
from powercalc.vehicle_setup import compute_peak_hp, compute_popup_lines, resolve as resolve_power_setup

logger = logging.getLogger(__name__)

dashboard_vehicles_router = Router(tags=["dashboard-vehicles"])

MAX_ALIAS_LENGTH = 32

_VEHICLE_LABELS: dict[str, str] = dict(VehicleKey.choices)
_ASSET_PATH_TO_KEY: dict[str, str] = {
    str(data["asset_path"]).lower(): key
    for key, data in VEHICLE_DATA.items()
    if data.get("asset_path")
}
_OBJECT_NAME_TO_KEY: dict[str, str] = {
    str(data["object_name"]).removesuffix("_C").lower(): key
    for key, data in VEHICLE_DATA.items()
    if data.get("object_name")
}


def _is_valid_company_guid(guid: str | None) -> bool:
    return bool(guid and guid != "0000")


def _resolve_vehicle_key(config: dict[str, Any] | None) -> str | None:
    if not isinstance(config, dict):
        return None
    asset_path = str(config.get("AssetPath") or "").strip()
    if asset_path:
        hit = _ASSET_PATH_TO_KEY.get(asset_path.lower())
        if hit:
            return hit
    vehicle_name = str(config.get("VehicleName") or "").strip()
    if vehicle_name:
        if vehicle_name in VEHICLE_DATA or vehicle_name in _VEHICLE_LABELS:
            return vehicle_name
        hit = _OBJECT_NAME_TO_KEY.get(vehicle_name.removesuffix("_C").lower())
        if hit:
            return hit
        return vehicle_name
    return None


def _vehicle_label(vehicle_key: str | None, vehicle_name: str | None = None) -> str:
    if vehicle_key and vehicle_key in _VEHICLE_LABELS:
        return _VEHICLE_LABELS[vehicle_key]
    raw = vehicle_name or vehicle_key or ""
    if raw:
        return format_key_string(raw)
    return "Unknown Vehicle"


def _serialize_location(vehicle: CharacterVehicle) -> dict[str, float] | None:
    if vehicle.location is not None:
        return {
            "x": float(vehicle.location.x),
            "y": float(vehicle.location.y),
            "z": float(vehicle.location.z),
        }
    loc = (vehicle.config or {}).get("Location")
    if isinstance(loc, dict) and "X" in loc and "Y" in loc:
        return {
            "x": float(loc.get("X", 0.0)),
            "y": float(loc.get("Y", 0.0)),
            "z": float(loc.get("Z", 0.0)),
        }
    return None


def _serialize_vehicle_summary(
    vehicle: CharacterVehicle,
    *,
    company_names: dict[str, str] | None = None,
) -> dict[str, Any]:
    config = vehicle.config if isinstance(vehicle.config, dict) else {}
    vehicle_key = _resolve_vehicle_key(config)
    vehicle_name = config.get("VehicleName") or None
    company_guid = vehicle.company_guid if _is_valid_company_guid(vehicle.company_guid) else None
    company_name = config.get("CompanyName") or (
        company_names.get(company_guid) if (company_names and company_guid) else None
    )
    decal = config.get("Decal") if isinstance(config.get("Decal"), dict) else {}
    decal_layers = decal.get("DecalLayers") if isinstance(decal, dict) else None
    parts = config.get("Parts") if isinstance(config.get("Parts"), list) else []
    cost = VEHICLE_DATA.get(vehicle_key, {}).get("cost") if vehicle_key else None

    return {
        "id": vehicle.id,
        "vehicle_id": vehicle.vehicle_id,
        "vehicle_key": vehicle_key,
        "vehicle_name": vehicle_name,
        "label": _vehicle_label(vehicle_key, vehicle_name),
        "alias": vehicle.alias,
        "rental": bool(vehicle.rental),
        "for_sale": bool(vehicle.for_sale),
        "spawn_on_restart": bool(vehicle.spawn_on_restart),
        "is_company": bool(company_guid),
        "company_guid": company_guid,
        "company_name": company_name or None,
        "owner_name": vehicle.character.name if vehicle.character else None,
        "cost": cost,
        "parts_count": len(parts),
        "has_decal": bool(decal_layers),
        "location": _serialize_location(vehicle),
    }


def _serialize_vehicle_detail(
    vehicle: CharacterVehicle,
    *,
    character_guid: str | None = None,
    company_names: dict[str, str] | None = None,
) -> dict[str, Any]:
    summary = _serialize_vehicle_summary(vehicle, company_names=company_names)
    config = vehicle.config if isinstance(vehicle.config, dict) else {}
    decal = config.get("Decal") if isinstance(config.get("Decal"), dict) else {}
    decal_layers = decal.get("DecalLayers") if isinstance(decal, dict) else []
    customization = (
        config.get("Customization")
        if isinstance(config.get("Customization"), dict)
        else {}
    )
    body_colors = (
        customization.get("BodyColors")
        if isinstance(customization.get("BodyColors"), list)
        else []
    )
    owner_setting = (
        config.get("Net_VehicleOwnerSetting")
        if isinstance(config.get("Net_VehicleOwnerSetting"), dict)
        else {}
    )
    profit_share = owner_setting.get("VehicleOwnerProfitShare")

    return {
        **summary,
        "character_guid": character_guid,
        "asset_path": config.get("AssetPath"),
        "decal_layers_count": len(decal_layers) if isinstance(decal_layers, list) else 0,
        "body_colors": body_colors,
        "profit_share": int(profit_share) if isinstance(profit_share, (int, float)) else None,
        "can_manage": True,
    }


def _extract_decal_colors(config: Any) -> list[str]:
    if not isinstance(config, dict):
        return []
    layers = config.get("DecalLayers")
    if not isinstance(layers, list):
        layers = config.get("decalLayers")
    if not isinstance(layers, list):
        return []
    colors: list[str] = []
    seen: set[str] = set()
    for layer in layers:
        if not isinstance(layer, dict):
            continue
        color = layer.get("Color") or layer.get("color")
        if not isinstance(color, dict):
            continue
        r = int(color.get("R", color.get("r", 0)))
        g = int(color.get("G", color.get("g", 0)))
        b = int(color.get("B", color.get("b", 0)))
        hex_color = f"#{max(0, min(255, r)):02x}{max(0, min(255, g)):02x}{max(0, min(255, b)):02x}"
        if hex_color not in seen:
            seen.add(hex_color)
            colors.append(hex_color)
        if len(colors) >= 4:
            break
    return colors


def _decal_layers_count(config: Any) -> int:
    if not isinstance(config, dict):
        return 0
    layers = config.get("DecalLayers")
    if not isinstance(layers, list):
        layers = config.get("decalLayers")
    return len(layers) if isinstance(layers, list) else 0


@asynccontextmanager
async def _mod_client_session():
    mod_url = getattr(settings, "MOD_SERVER_API_URL", None)
    if not mod_url:
        yield None
        return
    async with aiohttp.ClientSession(base_url=mod_url, timeout=FAST_TIMEOUT) as session:
        yield session


async def _resolve_member_character(player, raw_guid: str | None):
    """Resolve an optional character GUID with strict player ownership."""
    if raw_guid is not None:
        stripped = raw_guid.strip()
        if not stripped or len(stripped) > MAX_CHARACTER_GUID_LENGTH:
            return None, (403, {"error": "invalid_character"})
        character = await resolve_character(player, stripped)
        if character is None:
            return None, (403, {"error": "invalid_character"})
        return character, None
    return await resolve_character(player, None), None


async def _owned_company_map(character) -> dict[str, str]:
    if character is None:
        return {}
    return {
        c.guid: c.name
        async for c in Company.objects.filter(
            owner=character, guid__isnull=False
        ).exclude(guid="")
    }


async def _player_company_owners(player) -> dict[str, Any]:
    return {
        c.guid: c.owner
        async for c in Company.objects.select_related("owner")
        .filter(owner__player=player, guid__isnull=False)
        .exclude(guid="")
    }


async def _authorize_vehicle_access(
    player,
    vehicle: CharacterVehicle,
    raw_guid: str | None,
) -> tuple[Any | None, dict[str, str], tuple[int, dict[str, str]] | None]:
    """Verify caller owns or manages ``vehicle`` via personal or owned-company ownership.

    When ``raw_guid`` is specified, ownership is strictly checked against that
    character (and companies owned by that character). When omitted, ownership
    matches the default character or any character owned by ``player``.
    """
    if raw_guid is not None:
        character, err = await _resolve_member_character(player, raw_guid)
        if err is not None:
            return None, {}, err
        if character is None:
            return None, {}, (403, {"error": "invalid_character"})
        companies = await _owned_company_map(character)
        is_personal = vehicle.character_id == character.id
        is_company_owner = bool(
            _is_valid_company_guid(vehicle.company_guid)
            and vehicle.company_guid in companies
        )
        if not (is_personal or is_company_owner):
            return character, companies, (403, {"error": "forbidden"})
        return character, companies, None

    default_char = await resolve_character(player, None)
    if vehicle.character_id is not None and vehicle.character is not None:
        if vehicle.character.player_id == player.pk:
            companies = await _owned_company_map(vehicle.character)
            return vehicle.character, companies, None

    if _is_valid_company_guid(vehicle.company_guid):
        company_owners = await _player_company_owners(player)
        owner_char = company_owners.get(vehicle.company_guid)
        if owner_char is not None:
            companies = await _owned_company_map(owner_char)
            return owner_char, companies, None

    return default_char, {}, (403, {"error": "forbidden"})


def _compute_parts_analysis(
    vehicle: CharacterVehicle,
    *,
    police_on_duty: bool,
) -> dict[str, Any]:
    config = vehicle.config if isinstance(vehicle.config, dict) else {}
    raw_parts = config.get("Parts") if isinstance(config.get("Parts"), list) else []
    parts = [p for p in raw_parts if isinstance(p, dict)]

    vehicle_name = str(config.get("VehicleName") or "").strip()
    vehicle_key = _resolve_vehicle_key(config)
    full_name = f"{vehicle_name}_C Default__{vehicle_name}" if vehicle_name else ""

    whitelist = POLICE_DUTY_WHITELIST if police_on_duty else None
    custom = detect_custom_parts(parts, whitelist=whitelist)
    known_mod = match_known_mod_parts(custom)
    known_mod_labels: dict[str, str] = {}
    for part, label in known_mod:
        known_mod_labels.setdefault(str(part.get("key") or "").lower(), label)

    custom_keys = {str(p.get("key") or "").lower() for p in custom}
    incompatible = (
        detect_incompatible_parts(parts, full_name) if full_name else []
    )
    incompat_keys = {str(p.get("key") or "").lower() for p in incompatible}
    incompat_reasons = {
        str(p.get("key") or "").lower(): str(p.get("reason"))
        for p in incompatible
        if p.get("reason")
    }

    enriched_parts: list[dict[str, Any]] = []
    for part in sorted(parts, key=lambda p: int(p.get("Slot", 0) or 0)):
        key = str(part.get("Key") or "")
        slot_val = int(part.get("Slot", 0) or 0)
        key_lower = key.lower()
        ratio = (
            final_drive_ratio_display(key)
            if slot_val == VehiclePartSlot.FinalDriveRatio.value
            else ""
        )
        mass = part_mass(key, slot_val)
        enriched_parts.append(
            {
                **part,
                "key": key,
                "slot": slot_val,
                "slot_name": _slot_name(slot_val),
                "display_name": format_key_string(key) if key else "",
                "final_drive_ratio": ratio or None,
                "mass_kg": mass,
                "damage": part.get("Damage"),
                "is_custom": key_lower in custom_keys,
                "mod_label": known_mod_labels.get(key_lower),
                "is_incompatible": key_lower in incompat_keys,
                "incompatible_reason": incompat_reasons.get(key_lower),
            }
        )

    peak_hp = compute_peak_hp(parts)
    power_lines = compute_popup_lines(parts)
    vs = resolve_power_setup(parts)
    power_breakdown: dict[str, Any] = {
        "peak_hp": round(peak_hp, 1) if peak_hp is not None else None,
        "peak_power_rpm": None,
        "peak_torque_nm": None,
        "peak_torque_rpm": None,
        "engine_key": vs.engine_key,
        "intake_key": vs.intake_key,
        "turbo_key": vs.turbo_key,
        "is_ev": vs.is_ev,
        "lines": power_lines,
    }
    if vs.engine_key and vs.engine_known:
        try:
            if vs.is_ev:
                asset = pdata.engine_asset(vs.engine_key)
                watts = (asset.get("MotorMaxPower") or 0.0) / 10.0
                power_breakdown["peak_hp"] = round(watts / W_PER_HP, 1)
            else:
                res = compute_setup(
                    vs.engine_key,
                    vs.intake_key if vs.intake_known else None,
                    vs.turbo_key if vs.turbo_known else None,
                )
                power_breakdown["peak_hp"] = round(res.peak_power_hp, 1)
                power_breakdown["peak_power_rpm"] = round(res.peak_power_rpm)
                power_breakdown["peak_torque_nm"] = round(res.peak_torque_nm, 1)
                power_breakdown["peak_torque_rpm"] = round(res.peak_torque_rpm)
        except PartNotFound:
            pass

    weight_summary = (
        compute_weight_summary(full_name, parts) if full_name else compute_weight_summary("", parts)
    )
    weight_lines = format_weight_lines(weight_summary, peak_hp)
    pwr = (
        round(peak_hp / (weight_summary.total_kg / 1000.0), 1)
        if (weight_summary.total_kg and peak_hp)
        else None
    )
    weight_breakdown = {
        "chassis_kg": weight_summary.chassis_kg,
        "parts_kg": weight_summary.parts_kg,
        "total_kg": weight_summary.total_kg,
        "resolved": weight_summary.resolved,
        "uncounted": weight_summary.uncounted,
        "pwr_hp_per_t": pwr,
        "lines": weight_lines,
    }

    return {
        "vehicle_id": vehicle.id,
        "in_game_vehicle_id": vehicle.vehicle_id,
        "vehicle_key": vehicle_key,
        "vehicle_label": _vehicle_label(vehicle_key, vehicle_name),
        "parts": enriched_parts,
        "modded": bool(custom),
        "custom_parts": custom,
        "incompatible_parts": incompatible,
        "power": power_breakdown,
        "weight": weight_breakdown,
    }


def _load_catalog_sync() -> list[dict[str, Any]]:
    dealership_counts: dict[str, int] = {}
    for vkey in VehicleDealership.objects.values_list("vehicle_key", flat=True):
        if vkey:
            dealership_counts[vkey] = dealership_counts.get(vkey, 0) + 1

    items: list[dict[str, Any]] = []
    for key, data in VEHICLE_DATA.items():
        object_name = str(data.get("object_name") or "")
        items.append(
            {
                "key": key,
                "label": _vehicle_label(key),
                "cost": int(data.get("cost", 0)),
                "asset_path": data.get("asset_path"),
                "object_name": object_name or None,
                "vehicle_type": vehicle_type_for(object_name) if object_name else None,
                "chassis_kg": chassis_mass(object_name) if object_name else None,
                "dealership_count": dealership_counts.get(key, 0),
            }
        )
    items.sort(key=lambda item: (item["cost"], item["label"]))
    return items


class VehicleSummaryOut(Schema):
    id: int
    vehicle_id: int | None = None
    vehicle_key: str | None = None
    vehicle_name: str | None = None
    label: str = ""
    alias: str | None = None
    rental: bool = False
    for_sale: bool = False
    spawn_on_restart: bool = False
    is_company: bool = False
    company_guid: str | None = None
    company_name: str | None = None
    owner_name: str | None = None
    cost: int | None = None
    parts_count: int = 0
    has_decal: bool = False
    location: dict[str, float] | None = None


class VehicleListResponse(Schema):
    character_guid: str | None = None
    character_name: str | None = None
    items: list[VehicleSummaryOut] = []


class VehicleDetailResponse(VehicleSummaryOut):
    character_guid: str | None = None
    asset_path: str | None = None
    decal_layers_count: int = 0
    body_colors: list[dict[str, Any]] = []
    profit_share: int | None = None
    can_manage: bool = True


class VehiclePartsResponse(Schema):
    vehicle_id: int
    in_game_vehicle_id: int | None = None
    vehicle_key: str | None = None
    vehicle_label: str = ""
    parts: list[dict[str, Any]] = []
    modded: bool = False
    custom_parts: list[dict[str, Any]] = []
    incompatible_parts: list[dict[str, Any]] = []
    power: dict[str, Any] = {}
    weight: dict[str, Any] = {}


class VehicleCatalogItemOut(Schema):
    key: str
    label: str
    cost: int
    asset_path: str | None = None
    object_name: str | None = None
    vehicle_type: str | None = None
    chassis_kg: float | None = None
    dealership_count: int = 0


class VehicleCatalogResponse(Schema):
    items: list[VehicleCatalogItemOut] = []


class DecalSummaryOut(Schema):
    id: int
    name: str
    hash: str = ""
    vehicle_key: str | None = None
    vehicle_label: str | None = None
    private: bool = True
    price: int = 0
    layers_count: int = 0
    preview_colors: list[str] = []
    created_at: datetime | None = None
    can_apply: bool = False


class DecalListResponse(Schema):
    items: list[DecalSummaryOut] = []


class RentalListResponse(Schema):
    character_guid: str | None = None
    character_name: str | None = None
    own: list[VehicleSummaryOut] = []
    market: list[VehicleSummaryOut] = []


class VehicleRentalToggleRequest(Schema):
    rental: bool | None = None
    character_guid: str | None = None


class VehicleRentRequest(Schema):
    character_guid: str | None = None


class VehicleDespawnRequest(Schema):
    character_guid: str | None = None


class VehicleAliasPatchRequest(Schema):
    alias: str | None = None
    character_guid: str | None = None


class ActionStatusResponse(Schema):
    status: str
    rental: bool | None = None


@dashboard_vehicles_router.get(
    "/vehicles",
    response={200: VehicleListResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Owned and managed company vehicles (EP-15)",
)
async def list_vehicles(request, character_guid: str | None = Query(None)):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    character, char_err = await _resolve_member_character(player, character_guid)
    if char_err is not None:
        return char_err
    if character is None:
        return 200, {"character_guid": None, "character_name": None, "items": []}

    companies = await _owned_company_map(character)
    filt = Q(character=character)
    if companies:
        filt = filt | Q(company_guid__in=list(companies.keys()))

    items = [
        _serialize_vehicle_summary(v, company_names=companies)
        async for v in CharacterVehicle.objects.select_related("character")
        .filter(filt)
        .order_by("-id")
    ]
    return 200, {
        "character_guid": character.guid,
        "character_name": character.name,
        "items": items,
    }


# Registered BEFORE /vehicles/{vehicle_id} so Ninja never parses "catalog" as int.
@dashboard_vehicles_router.get(
    "/vehicles/catalog",
    response={200: VehicleCatalogResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Dealership vehicle catalog with pricing and chassis stats",
)
async def get_vehicle_catalog(request):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}

    items = await asyncio.to_thread(_load_catalog_sync)
    return 200, {"items": items}


@dashboard_vehicles_router.get(
    "/vehicles/{vehicle_id}",
    response={200: VehicleDetailResponse, 403: ErrorResponse, 404: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Vehicle detail (EP-16)",
)
async def get_vehicle(
    request, vehicle_id: int, character_guid: str | None = Query(None)
):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    if character_guid is not None:
        _, char_err = await _resolve_member_character(player, character_guid)
        if char_err is not None:
            return char_err

    vehicle = (
        await CharacterVehicle.objects.select_related("character")
        .filter(pk=vehicle_id)
        .afirst()
    )
    if vehicle is None:
        return 404, {"error": "not_found"}

    character, companies, auth_err = await _authorize_vehicle_access(
        player, vehicle, character_guid
    )
    if auth_err is not None:
        return auth_err

    return 200, _serialize_vehicle_detail(
        vehicle,
        character_guid=character.guid if character else None,
        company_names=companies,
    )


@dashboard_vehicles_router.get(
    "/vehicles/{vehicle_id}/parts",
    response={200: VehiclePartsResponse, 403: ErrorResponse, 404: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Vehicle parts, power/weight, and mod detection (EP-17)",
)
async def get_vehicle_parts(
    request, vehicle_id: int, character_guid: str | None = Query(None)
):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    if character_guid is not None:
        _, char_err = await _resolve_member_character(player, character_guid)
        if char_err is not None:
            return char_err

    vehicle = (
        await CharacterVehicle.objects.select_related("character")
        .filter(pk=vehicle_id)
        .afirst()
    )
    if vehicle is None:
        return 404, {"error": "not_found"}

    character, _, auth_err = await _authorize_vehicle_access(
        player, vehicle, character_guid
    )
    if auth_err is not None:
        return auth_err

    police_on_duty = (
        await PoliceSession.objects.filter(
            character=character, ended_at__isnull=True
        ).aexists()
        if character is not None
        else False
    )
    analysis = await asyncio.to_thread(
        _compute_parts_analysis, vehicle, police_on_duty=police_on_duty
    )
    return 200, analysis


@dashboard_vehicles_router.get(
    "/decals",
    response={200: DecalListResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Player saved decals (EP-18)",
)
async def list_decals(request):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    items = [
        {
            "id": decal.id,
            "name": decal.name,
            "hash": decal.hash,
            "vehicle_key": decal.vehicle_key,
            "vehicle_label": (
                _vehicle_label(decal.vehicle_key) if decal.vehicle_key else None
            ),
            "private": bool(decal.private),
            "price": int(decal.price),
            "layers_count": _decal_layers_count(decal.config),
            "preview_colors": _extract_decal_colors(decal.config),
            "created_at": None,
            "can_apply": bool(decal.config),
        }
        async for decal in VehicleDecal.objects.filter(player=player).order_by("-id")
    ]
    return 200, {"items": items}


@dashboard_vehicles_router.get(
    "/rentals",
    response={200: RentalListResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Own and market rental vehicles (EP-47)",
)
async def list_rentals(request, character_guid: str | None = Query(None)):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    character, char_err = await _resolve_member_character(player, character_guid)
    if char_err is not None:
        return char_err

    companies = await _owned_company_map(character)
    own: list[dict[str, Any]] = []
    market: list[dict[str, Any]] = []

    async for v in (
        CharacterVehicle.objects.select_related("character")
        .filter(rental=True)
        .order_by("-id")
    ):
        is_own = False
        if character is not None:
            is_own = v.character_id == character.id or (
                _is_valid_company_guid(v.company_guid) and v.company_guid in companies
            )
        serialized = _serialize_vehicle_summary(
            v, company_names=companies if is_own else None
        )
        if is_own:
            own.append(serialized)
        else:
            market.append(serialized)

    return 200, {
        "character_guid": character.guid if character else None,
        "character_name": character.name if character else None,
        "own": own,
        "market": market,
    }


@dashboard_vehicles_router.post(
    "/vehicles/{vehicle_id}/rental",
    response={200: ActionStatusResponse, 403: ErrorResponse, 404: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Mark or unmark a vehicle as rental (EP-64)",
)
async def toggle_vehicle_rental(
    request, vehicle_id: int, payload: VehicleRentalToggleRequest | None = None
):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    requested_guid = payload.character_guid if payload else None
    if requested_guid is not None:
        _, char_err = await _resolve_member_character(player, requested_guid)
        if char_err is not None:
            return char_err

    vehicle = (
        await CharacterVehicle.objects.select_related("character")
        .filter(pk=vehicle_id)
        .afirst()
    )
    if vehicle is None:
        await record_audit(
            player,
            None,
            "vehicle.rental_toggle",
            target_kind="vehicle",
            target_id=str(vehicle_id),
            outcome="not_found",
            request=request,
        )
        return 404, {"error": "not_found"}

    character, _, auth_err = await _authorize_vehicle_access(
        player, vehicle, requested_guid
    )
    if auth_err is not None:
        await record_audit(
            player,
            character,
            "vehicle.rental_toggle",
            target_kind="vehicle",
            target_id=str(vehicle.id),
            outcome="forbidden",
            request=request,
        )
        return auth_err

    previous_rental = bool(vehicle.rental)
    target_rental = (
        not previous_rental
        if (payload is None or payload.rental is None)
        else bool(payload.rental)
    )

    if not target_rental and previous_rental:
        async with _mod_client_session() as mod_session:
            if mod_session is not None:
                try:
                    await despawn_by_tag(mod_session, f"rental-{vehicle.id}")
                except Exception:
                    logger.debug(
                        "Best-effort rental despawn skipped for vehicle %s",
                        vehicle.id,
                        exc_info=True,
                    )

    vehicle.rental = target_rental
    vehicle.spawn_on_restart = target_rental
    await vehicle.asave(update_fields=["rental", "spawn_on_restart"])

    await record_audit(
        player,
        character,
        "vehicle.rental_toggle",
        target_kind="vehicle",
        target_id=str(vehicle.id),
        outcome="ok",
        detail={
            "vehicle_id": vehicle.id,
            "previous_rental": previous_rental,
            "rental": target_rental,
        },
        request=request,
    )
    return 200, {
        "status": "rental_enabled" if target_rental else "rental_disabled",
        "rental": target_rental,
    }


@dashboard_vehicles_router.post(
    "/vehicles/{vehicle_id}/rent",
    response={
        200: ActionStatusResponse,
        403: ErrorResponse,
        404: ErrorResponse,
        409: ErrorResponse,
        502: ErrorResponse,
        503: ErrorResponse,
    },
    exclude_none=True,
    auth=DashboardJWTBearer(),
    summary="Spawn a rented vehicle online (EP-65)",
)
async def rent_vehicle(
    request, vehicle_id: int, payload: VehicleRentRequest | None = None
):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    requested_guid = payload.character_guid if payload else None

    async with _mod_client_session() as mod_session:
        character, online_err = await require_online_character(
            player, requested_guid, session=mod_session
        )
        if online_err is not None:
            status_code, err_body = online_err
            await record_audit(
                player,
                None,
                "vehicle.rent",
                target_kind="vehicle",
                target_id=str(vehicle_id),
                outcome=err_body.get("error", "rejected"),
                request=request,
            )
            return status_code, err_body
        assert character is not None

        vehicle = (
            await CharacterVehicle.objects.select_related("character")
            .filter(pk=vehicle_id)
            .afirst()
        )
        if vehicle is None:
            await record_audit(
                player,
                character,
                "vehicle.rent",
                target_kind="vehicle",
                target_id=str(vehicle_id),
                outcome="not_found",
                request=request,
            )
            return 404, {"error": "not_found"}

        if not vehicle.rental:
            await record_audit(
                player,
                character,
                "vehicle.rent",
                target_kind="vehicle",
                target_id=str(vehicle.id),
                outcome="not_for_rental",
                request=request,
            )
            return 409, {"error": "not_for_rental"}

        if mod_session is None:
            await record_audit(
                player,
                character,
                "vehicle.rent",
                target_kind="vehicle",
                target_id=str(vehicle.id),
                outcome="mod_unavailable",
                request=request,
            )
            return 503, {"error": "mod_unavailable"}

        loc: dict[str, Any] | None = None
        try:
            mod_player = await get_player_mod(
                mod_session, str(player.unique_id), force_refresh=True
            )
            if isinstance(mod_player, dict) and isinstance(
                mod_player.get("Location"), dict
            ):
                raw_loc = mod_player["Location"]
                loc = {
                    **raw_loc,
                    "Z": float(raw_loc.get("Z", 0)) - 100,
                }
        except Exception:
            logger.debug(
                "Could not fetch live location for %s during /rent",
                character.guid,
                exc_info=True,
            )

        try:
            await spawn_registered_vehicle(
                mod_session,
                vehicle,
                loc,
                driver_guid=character.guid,
                tags=[character.name, "rental_vehicles", f"rental-{vehicle.id}"],
            )
        except Exception:
            logger.warning(
                "Failed to spawn rental vehicle %s for %s",
                vehicle.id,
                character.guid,
                exc_info=True,
            )
            await record_audit(
                player,
                character,
                "vehicle.rent",
                target_kind="vehicle",
                target_id=str(vehicle.id),
                outcome="spawn_failed",
                request=request,
            )
            return 502, {"error": "spawn_failed"}

    await record_audit(
        player,
        character,
        "vehicle.rent",
        target_kind="vehicle",
        target_id=str(vehicle.id),
        outcome="ok",
        detail={"vehicle_id": vehicle.id, "character_guid": character.guid},
        request=request,
    )
    return 200, {"status": "rented"}


@dashboard_vehicles_router.post(
    "/vehicles/{vehicle_id}/despawn",
    response={
        200: ActionStatusResponse,
        403: ErrorResponse,
        404: ErrorResponse,
        409: ErrorResponse,
        502: ErrorResponse,
        503: ErrorResponse,
    },
    exclude_none=True,
    auth=DashboardJWTBearer(),
    summary="Despawn an owned vehicle online (EP-66)",
)
async def despawn_vehicle(
    request, vehicle_id: int, payload: VehicleDespawnRequest | None = None
):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    requested_guid = payload.character_guid if payload else None
    if requested_guid is not None:
        _, char_err = await _resolve_member_character(player, requested_guid)
        if char_err is not None:
            await record_audit(
                player,
                None,
                "vehicle.despawn",
                target_kind="vehicle",
                target_id=str(vehicle_id),
                outcome="invalid_character",
                request=request,
            )
            return char_err

    vehicle = (
        await CharacterVehicle.objects.select_related("character")
        .filter(pk=vehicle_id)
        .afirst()
    )
    if vehicle is None:
        await record_audit(
            player,
            None,
            "vehicle.despawn",
            target_kind="vehicle",
            target_id=str(vehicle_id),
            outcome="not_found",
            request=request,
        )
        return 404, {"error": "not_found"}

    character, _, auth_err = await _authorize_vehicle_access(
        player, vehicle, requested_guid
    )
    if auth_err is not None:
        await record_audit(
            player,
            character,
            "vehicle.despawn",
            target_kind="vehicle",
            target_id=str(vehicle.id),
            outcome="forbidden",
            request=request,
        )
        return auth_err
    assert character is not None

    async with _mod_client_session() as mod_session:
        online_char, online_err = await require_online_character(
            player, character.guid, session=mod_session
        )
        if online_err is not None:
            status_code, err_body = online_err
            await record_audit(
                player,
                character,
                "vehicle.despawn",
                target_kind="vehicle",
                target_id=str(vehicle.id),
                outcome=err_body.get("error", "offline"),
                request=request,
            )
            return status_code, err_body
        assert online_char is not None

        if mod_session is None:
            await record_audit(
                player,
                online_char,
                "vehicle.despawn",
                target_kind="vehicle",
                target_id=str(vehicle.id),
                outcome="mod_unavailable",
                request=request,
            )
            return 503, {"error": "mod_unavailable"}

        try:
            await despawn_player_vehicle(mod_session, str(online_char.guid))
        except Exception:
            logger.warning(
                "Failed to despawn vehicle %s for %s",
                vehicle.id,
                online_char.guid,
                exc_info=True,
            )
            await record_audit(
                player,
                online_char,
                "vehicle.despawn",
                target_kind="vehicle",
                target_id=str(vehicle.id),
                outcome="despawn_failed",
                request=request,
            )
            return 502, {"error": "despawn_failed"}

        if vehicle.rental:
            try:
                await despawn_by_tag(mod_session, f"rental-{vehicle.id}")
            except Exception:
                logger.debug(
                    "Rental tag despawn failed for vehicle %s",
                    vehicle.id,
                    exc_info=True,
                )

    await record_audit(
        player,
        online_char,
        "vehicle.despawn",
        target_kind="vehicle",
        target_id=str(vehicle.id),
        outcome="ok",
        detail={"vehicle_id": vehicle.id, "character_guid": online_char.guid},
        request=request,
    )
    return 200, {"status": "despawned"}


@dashboard_vehicles_router.patch(
    "/vehicles/{vehicle_id}",
    response={
        200: VehicleDetailResponse,
        403: ErrorResponse,
        404: ErrorResponse,
        422: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Update vehicle alias (EP-67)",
)
async def patch_vehicle(
    request, vehicle_id: int, payload: VehicleAliasPatchRequest | None = None
):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    requested_guid = payload.character_guid if payload else None
    if requested_guid is not None:
        _, char_err = await _resolve_member_character(player, requested_guid)
        if char_err is not None:
            return char_err

    vehicle = (
        await CharacterVehicle.objects.select_related("character")
        .filter(pk=vehicle_id)
        .afirst()
    )
    if vehicle is None:
        await record_audit(
            player,
            None,
            "vehicle.alias_update",
            target_kind="vehicle",
            target_id=str(vehicle_id),
            outcome="not_found",
            request=request,
        )
        return 404, {"error": "not_found"}

    character, companies, auth_err = await _authorize_vehicle_access(
        player, vehicle, requested_guid
    )
    if auth_err is not None:
        await record_audit(
            player,
            character,
            "vehicle.alias_update",
            target_kind="vehicle",
            target_id=str(vehicle.id),
            outcome="forbidden",
            request=request,
        )
        return auth_err

    raw_alias = payload.alias if payload is not None else None
    if raw_alias is not None:
        cleaned = raw_alias.strip()
        if len(cleaned) > MAX_ALIAS_LENGTH:
            await record_audit(
                player,
                character,
                "vehicle.alias_update",
                target_kind="vehicle",
                target_id=str(vehicle.id),
                outcome="alias_too_long",
                request=request,
            )
            return 422, {"error": "alias_too_long"}
        new_alias: str | None = cleaned if cleaned else None
    else:
        new_alias = None

    previous_alias = vehicle.alias
    vehicle.alias = new_alias
    await vehicle.asave(update_fields=["alias"])

    await record_audit(
        player,
        character,
        "vehicle.alias_update",
        target_kind="vehicle",
        target_id=str(vehicle.id),
        outcome="ok",
        detail={
            "vehicle_id": vehicle.id,
            "previous_alias": previous_alias,
            "alias": new_alias,
        },
        request=request,
    )
    return 200, _serialize_vehicle_detail(
        vehicle,
        character_guid=character.guid if character else None,
        company_names=companies,
    )


@dashboard_vehicles_router.delete(
    "/decals/{decal_id}",
    response={200: ActionStatusResponse, 403: ErrorResponse, 404: ErrorResponse},
    exclude_none=True,
    auth=DashboardJWTBearer(),
    summary="Delete a saved decal (EP-68)",
)
async def delete_decal(request, decal_id: int):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    decal = await VehicleDecal.objects.filter(pk=decal_id).afirst()
    if decal is None:
        await record_audit(
            player,
            None,
            "decal.delete",
            target_kind="decal",
            target_id=str(decal_id),
            outcome="not_found",
            request=request,
        )
        return 404, {"error": "not_found"}

    if decal.player_id != player.pk:
        await record_audit(
            player,
            None,
            "decal.delete",
            target_kind="decal",
            target_id=str(decal.id),
            outcome="forbidden",
            request=request,
        )
        return 403, {"error": "forbidden"}

    deleted_name = decal.name
    deleted_hash = decal.hash
    await decal.adelete()

    await record_audit(
        player,
        None,
        "decal.delete",
        target_kind="decal",
        target_id=str(decal_id),
        outcome="ok",
        detail={
            "decal_id": decal_id,
            "name": deleted_name,
            "hash": deleted_hash,
        },
        request=request,
    )
    return 200, {"status": "deleted"}
