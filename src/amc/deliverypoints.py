import re

from django.utils import timezone
from django.contrib.gis.geos import Point
from amc.models import Cargo, DeliveryPoint, DeliveryPointStorage, DeliveryJobTemplate
from amc.game_server import get_deliverypoints
from amc.enums import CargoKey
from amc.utils import skip_if_running
from amc.trade_roles import trade_role_for_guid

cargo_key_by_label = {v: k for k, v in CargoKey.choices}


def normalise_inventory(inventory):
    cargo = inventory["cargo"]
    cargo_key = cargo_key_by_label.get(cargo["name"], cargo["name"])
    return {**inventory, "cargoKey": cargo_key}


def normalise_delivery(delivery):
    cargo_key = cargo_key_by_label.get(delivery["cargo_type"], delivery["cargo_type"])
    return {**delivery, "cargoKey": cargo_key}


def parse_location(location_str):
    """Parse 'X=... Y=... Z=...' into a Point(x, y, z)."""
    match = re.match(r"X=([-\d.]+)\s+Y=([-\d.]+)\s+Z=([-\d.]+)", location_str)
    if not match:
        return None
    return Point(
        float(match.group(1)), float(match.group(2)), float(match.group(3)), srid=3857
    )


# Points that never registered a GUID report all zeros. Several such sites then
# share one key, so they cannot be stored separately or referenced.
UNKNOWN_GUID = "0" * 32


def is_addressable_guid(guid):
    """Whether a delivery point GUID identifies a single point."""
    return bool(guid) and guid.strip("0") != ""


def storage_key(storage):
    """Conflict key of DeliveryPointStorage: one row per point+kind+cargo."""
    return (storage.delivery_point_id, storage.kind, storage.cargo_key)


# Reported once per change instead of every poll (the cron runs every 30s).
_reported_unaddressable_dps = set()


@skip_if_running
async def monitor_deliverypoints(ctx):
    session = ctx["http_client"]

    dps_info = await get_deliverypoints(session)
    dps_data = dps_info.get("data", {})

    cargo_by_key = {
        cargo.key: cargo async for cargo in Cargo.objects.select_related("type").all()
    }

    # Points with a zero/blank GUID cannot be told apart — several sites then
    # share one key and the storage upsert would hit the same row twice in one
    # statement (Postgres: "ON CONFLICT DO UPDATE cannot affect row a second
    # time"), failing the whole poll. Skip them, keep the rest of the board live.
    api_points = []
    unaddressable_names = set()
    for dp_info in dps_data.values():
        guid = (dp_info.get("guid") or "").lower()
        if not is_addressable_guid(guid):
            unaddressable_names.add(dp_info.get("name") or "(unnamed)")
            continue
        api_points.append((guid, dp_info))

    # Prefetch all existing delivery points in one query
    existing_dps = {
        dp.guid: dp
        async for dp in DeliveryPoint.objects.filter(
            guid__in={guid for guid, _dp_info in api_points}
        )
    }

    seen_guids = set()
    # Collect storage rows keyed by conflict key so one batch never carries the
    # same (point, kind, cargo) twice.
    storage_upserts = {}
    # Collect delivery points that need their data field updated
    dps_to_update_data = []
    # Collect delivery points that need name/removed synced
    dps_to_sync = []

    for guid, dp_info in api_points:
        if guid in seen_guids:
            # Same guid twice in one payload — first entry wins.
            continue
        seen_guids.add(guid)

        dp = existing_dps.get(guid)
        if dp:
            # Sync name, coord, removed if changed
            updated = False
            if dp.name != dp_info["name"]:
                dp.name = dp_info["name"]
                updated = True
            if dp.removed:
                dp.removed = False
                updated = True
            new_coord = parse_location(dp_info.get("location", ""))
            if new_coord and dp.coord.coords != new_coord.coords:
                dp.coord = new_coord
                updated = True
            if updated:
                dps_to_sync.append(dp)
        else:
            # Auto-create new delivery point
            coord = parse_location(dp_info.get("location", ""))
            if not coord:
                print(
                    f"Could not parse location for {dp_info['guid']}: {dp_info.get('location')}"
                )
                continue
            dp = await DeliveryPoint.objects.acreate(
                guid=guid,
                name=dp_info["name"],
                coord=coord,
                trade_role=trade_role_for_guid(guid),
            )
            # Storages are written by the single upsert below; creating them
            # here as well duplicated the rows and could raise on a point whose
            # inventory lists the same cargo in two slots.
            print(f"Created delivery point: {dp_info['name']} ({guid})")

        # Update live data
        dp.data = {
            "inputInventory": [
                normalise_inventory(inv)
                for inv in dp_info.get("InputInventory", {}).values()
                if "cargo" in inv
            ],
            "outputInventory": [
                normalise_inventory(inv)
                for inv in dp_info.get("OutputInventory", {}).values()
                if "cargo" in inv
            ],
            "deliveries": list(
                map(normalise_delivery, dp_info.get("Deliveries", {}).values())
            ),
        }
        dps_to_update_data.append(dp)

        # Collect storage upserts for batch operation
        for inventory in dp.data["inputInventory"]:
            cargo = cargo_by_key.get(inventory["cargoKey"])
            storage = DeliveryPointStorage(
                delivery_point=dp,
                kind=DeliveryPointStorage.Kind.INPUT,
                cargo_key=inventory["cargoKey"],
                cargo=cargo,
                amount=inventory["amount"],
            )
            storage_upserts[storage_key(storage)] = storage

        for inventory in dp.data["outputInventory"]:
            cargo = cargo_by_key.get(inventory["cargoKey"])
            storage = DeliveryPointStorage(
                delivery_point=dp,
                kind=DeliveryPointStorage.Kind.OUTPUT,
                cargo_key=inventory["cargoKey"],
                cargo=cargo,
                amount=inventory["amount"],
            )
            storage_upserts[storage_key(storage)] = storage

    # Batch sync name/removed changes
    if dps_to_sync:
        await DeliveryPoint.objects.abulk_update(
            dps_to_sync, ["name", "coord", "removed", "last_updated"]
        )

    # Batch save data field updates
    if dps_to_update_data:
        now = timezone.now()
        for dp in dps_to_update_data:
            dp.last_updated = now
        await DeliveryPoint.objects.abulk_update(
            dps_to_update_data, ["data", "last_updated"]
        )

    # Batch upsert all storage records
    if storage_upserts:
        await DeliveryPointStorage.objects.abulk_create(
            list(storage_upserts.values()),
            update_conflicts=True,
            unique_fields=["delivery_point", "kind", "cargo_key"],
            update_fields=["cargo", "amount"],
        )

    if unaddressable_names != _reported_unaddressable_dps:
        _reported_unaddressable_dps.clear()
        _reported_unaddressable_dps.update(unaddressable_names)
        if unaddressable_names:
            print(
                f"Skipped {len(unaddressable_names)} delivery point(s) without a "
                f"usable GUID: {', '.join(sorted(unaddressable_names))}"
            )

    # Mark removed: DB entries not seen in the API
    newly_removed = []
    async for dp in DeliveryPoint.objects.filter(removed=False).exclude(
        guid__in=seen_guids
    ):
        dp.removed = True
        await dp.asave(update_fields=["removed", "last_updated"])
        newly_removed.append(dp)

    # Disable templates referencing newly removed points
    if newly_removed:
        removed_guids = [dp.guid for dp in newly_removed]
        templates_to_disable = DeliveryJobTemplate.objects.filter(
            enabled=True,
        ).filter(
            source_points__guid__in=removed_guids,
        ) | DeliveryJobTemplate.objects.filter(
            enabled=True,
        ).filter(
            destination_points__guid__in=removed_guids,
        )
        async for template in templates_to_disable.distinct():
            template.enabled = False
            await template.asave(update_fields=["enabled"])
            print(
                f"Disabled template: {template.name} (id={template.id}) — references removed delivery point"
            )
