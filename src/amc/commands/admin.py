import asyncio
import logging
from datetime import timedelta
from decimal import Decimal
from typing import Optional
from django.db.models import F
from amc.command_framework import registry, CommandContext
from amc.mod_server import (
    show_popup,
    despawn_by_tag,
    set_asset_transform,
    spawn_garage,
    get_player,
    spawn_assets,
    spawn_vehicle,
    spawn_dealership,
    force_exit_vehicle,
    get_players as get_players_mod,
    teleport_player,
    transfer_money,
    get_vehicle_cargos,
    set_world_vehicle_decal,
    mute_player,
    unmute_player,
)
from amc.game_server import get_players, add_player_role, remove_player_role
from amc.vehicles import spawn_registered_vehicle, register_player_vehicles
from amc.models import (
    Character,
    CharacterVehicle,
    ExclusiveProgressionBreak,
    Player,
    VehicleDealership,
    WorldText,
    WorldObject,
    Garage,
    TeleportPoint,
)
from amc.enums import VehicleKey, VehicleKeyByLabel
from amc.spawnable_objects import (
    PAWN_GROUND_OFFSET_UNITS,
    SPAWNABLE_OBJECT_CATEGORIES,
    SPAWNABLE_OBJECTS,
    SpawnableObject,
    WATER_PUMP_ASSET_PATH,
)
from amc import static_props
from django.contrib.gis.geos import Point
from django.utils import timezone
from django.utils.translation import gettext as _, gettext_lazy
from amc.utils import fuzzy_find_player
from amc.player_tags import strip_all_tags, refresh_player_name
from amc.forced_name import log_forced_name_change
from amc.mute import persist_mute, clear_persistent_mute
from amc_finance.services import player_donation

logger = logging.getLogger(__name__)


@registry.register(
    "/apply_world_vehicles",
    description=gettext_lazy("Apply decals/parts to world vehicles"),
    category="Admin",
)
async def cmd_apply_world_vehicles(ctx: CommandContext):
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        return
    async for v in CharacterVehicle.objects.filter(is_world_vehicle=True):
        await set_world_vehicle_decal(
            ctx.http_client_mod,
            f"{v.config['VehicleName']}_C",
            customization=v.config["Customization"],
            decal=v.config["Decal"],
            parts=[{**p, "partKey": p["Key"]} for p in v.config["Parts"]],
        )
    await ctx.reply(_("World vehicle decals and parts applied."))


@registry.register(
    "/spawn_displays",
    description=gettext_lazy("Spawn display vehicles"),
    category="Admin",
)
async def cmd_spawn_displays(ctx: CommandContext, display_id: Optional[int] = None):
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        return
    qs = CharacterVehicle.objects.select_related("character").filter(
        spawn_on_restart=True
    )
    if display_id:
        qs = qs.filter(pk=display_id)

    async for v in qs:
        # Rental-marked rows re-materialize as rentals: rental tag + tags so
        # /unrental can still despawn them by tag after a restart.
        if v.rental:
            await despawn_by_tag(ctx.http_client_mod, f"rental-{v.id}")
            await spawn_registered_vehicle(
                ctx.http_client_mod,
                v,
                tag="rental_vehicles",
                tags=[f"rental-{v.id}"],
                extra_data={"drivable": True},
            )
            continue

        tags = [f"display-{v.id}"]
        if v.character:
            tags.extend([v.character.name, f"display-{v.character.guid}"])
        await despawn_by_tag(ctx.http_client_mod, f"display-{v.id}")
        await spawn_registered_vehicle(
            ctx.http_client_mod,
            v,
            tag="display_vehicles",
            extra_data={
                "companyName": f"{v.character.name}'s Display",
                "drivable": v.rental,
            }
            if v.character
            else {},
            tags=tags,
        )


@registry.register(
    "/spawn_dealerships",
    description=gettext_lazy("Spawn dealership vehicles"),
    category="Admin",
)
async def cmd_spawn_dealerships(ctx: CommandContext):
    if ctx.player_info and ctx.player_info.get("bIsAdmin"):
        async for vd in VehicleDealership.objects.filter(spawn_on_restart=True):
            await vd.spawn(ctx.http_client_mod)


@registry.register(
    "/spawn_dealership",
    description=gettext_lazy("Spawn a vehicle dealership at your position (Admin)"),
    category="Admin",
)
async def cmd_spawn_dealership(ctx: CommandContext, vehicle_label: Optional[str] = None):
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        await ctx.reply(_("Admin-only"))
        return

    if vehicle_label is None:
        await ctx.reply(
            _("<Title>Spawn Dealership</>\n\n") + "\n".join(VehicleKey.labels)
        )
        return

    vehicle_key = VehicleKeyByLabel.get(vehicle_label)
    if vehicle_key is None:
        await ctx.reply(
            _("<Title>Unknown vehicle</>\n\nUse /spawn to list vehicle labels.")
        )
        return

    # 0) Read the admin's facing (pawn Yaw) from the mod endpoint so the pad
    #    faces the same way the admin is looking (freeman 2026-09-02). The
    #    chat-context player_info (native API) carries Location but no
    #    Rotation, so this needs a fresh mod fetch. Falls back to 0.0 (the
    #    previous behaviour) if the fetch fails or has no Rotation.
    try:
        player_data = await get_player(
            ctx.http_client_mod, str(ctx.player.unique_id), force_refresh=True
        )
    except Exception:
        player_data = None
    rot = player_data.get("Rotation", {}) if player_data else {}
    yaw = rot.get("Yaw", 0.0)

    loc = ctx.player_info.get("Location")
    if not loc:
        await ctx.reply(_("<Title>No location</>\n\nCould not read your position."))
        return

    x, y, z = loc["X"], loc["Y"], loc["Z"]

    # 1) Teleport the admin straight up first. Verified live 2026-09-01: a
    #    player standing near the pad origin blocks the dealership spawn.
    try:
        await teleport_player(
            ctx.http_client_mod,
            str(ctx.player.unique_id),
            {"X": x, "Y": y, "Z": z + 1000},
        )
    except Exception:
        await ctx.reply(_("<Title>Teleport failed</>\n\nDealership not placed."))
        return

    # 2) Spawn IMMEDIATELY after the teleport — NO sleep here: gravity pulls
    #    the teleported player back down and a delay lets them re-enter the
    #    block radius (freeman 2026-09-01). The mod's _write_limiter serializes
    #    the two calls.
    # 3) Dealer plot Z = playerZ - 90 (freeman 2026-09-01: the game reports a
    #    player's position 100 above ground, but the pad origin sits best at
    #    -90; calibrated against working dealer pads).
    pad_z = z - 90
    await spawn_dealership(
        ctx.http_client_mod,
        vehicle_key,
        {"X": x, "Y": y, "Z": pad_z},
        yaw,
    )

    # 4) Persist so the plot respawns on server restart.
    dealership = await VehicleDealership.objects.acreate(
        vehicle_key=vehicle_key,
        location=Point(x, y, pad_z),
        yaw=yaw,
        spawn_on_restart=True,
        notes=f"/spawn_dealership by {ctx.character.name}",
    )
    await ctx.reply(
        _(
            "<Title>Dealership placed</>\n\n{vehicle} dealer at X={x:.0f} Y={y:.0f} (row {id}). Respawns on restart."
        ).format(vehicle=vehicle_label, x=x, y=y, id=dealership.id)
    )


@registry.register(
    "/spawn_assets", description=gettext_lazy("Spawn world assets"), category="Admin"
)
async def cmd_spawn_assets(ctx: CommandContext):
    if ctx.player_info and ctx.player_info.get("bIsAdmin"):
        async for wt in WorldText.objects.all():
            await spawn_assets(ctx.http_client_mod, wt.generate_asset_data())
        async for wo in WorldObject.objects.all():
            await spawn_assets(ctx.http_client_mod, [wo.generate_asset_data()])


@registry.register(
    "/spawn_garages", description=gettext_lazy("Spawn garages"), category="Admin"
)
async def cmd_spawn_garages(ctx: CommandContext):
    if ctx.player_info and ctx.player_info.get("bIsAdmin"):
        async for g in Garage.objects.filter(spawn_on_restart=True):
            if g.config is None:
                continue
            # Despawn existing garage before spawning to avoid duplicates
            if g.tag:
                try:
                    await despawn_by_tag(ctx.http_client_mod, g.tag)
                except Exception:
                    pass
            resp = await spawn_garage(
                ctx.http_client_mod, g.config["Location"], g.config["Rotation"]
            )
            g.tag = resp.get("tag")
            await g.asave()


@registry.register(
    "/spawn_garage", description=gettext_lazy("Spawn a single garage"), category="Admin"
)
async def cmd_spawn_garage_single(ctx: CommandContext, name: str):
    if ctx.player_info and ctx.player_info.get("bIsAdmin"):
        loc = {**ctx.player_info["Location"]}
        loc["Z"] -= 100
        player_data = await get_player(
            ctx.http_client_mod, str(ctx.player.unique_id), force_refresh=True
        )
        rot = player_data.get("Rotation", {}) if player_data else {}
        resp = await spawn_garage(ctx.http_client_mod, loc, rot)
        tag = resp.get("tag")
        await Garage.objects.acreate(
            config={"Location": loc, "Rotation": rot},
            notes=name.strip(),
            tag=tag,
            hostname="asean-mt-server",
        )


async def _remove_nearby_tagged(
    ctx: CommandContext, rows, get_loc, *, noun: str, radius_m: int = 10
):
    """Despawn (by tag) and delete every row within radius_m meters of the caller.

    `get_loc` maps a row to its {X, Y, Z} location dict, or a falsy value to
    skip the row (e.g. a garage with no saved config). Distances compare raw
    game units: 1m = 100 units.
    """
    player_loc = ctx.player_info["Location"]
    px, py, pz = player_loc["X"], player_loc["Y"], player_loc["Z"]

    radius = radius_m * 100

    removed_count = 0
    failed_despawn_count = 0

    async for row in rows:
        loc = get_loc(row)
        if not loc:
            continue

        distance = (
            (px - loc["X"]) ** 2 + (py - loc["Y"]) ** 2 + (pz - loc["Z"]) ** 2
        ) ** 0.5
        if distance > radius:
            continue

        if row.tag:
            try:
                await despawn_by_tag(ctx.http_client_mod, row.tag)
            except Exception:
                failed_despawn_count += 1

        await row.adelete()
        removed_count += 1

    if removed_count > 0:
        msg = _(
            "<Title>{noun} Removed</>\n\nRemoved {count} {noun_lower}(s) near your location."
        ).format(noun=noun, noun_lower=noun.lower(), count=removed_count)
        if failed_despawn_count > 0:
            msg += _(
                "\n\n<Warning>Failed to despawn {count} {noun_lower}(s) from the game world. They were removed from the database only.</>"
            ).format(noun_lower=noun.lower(), count=failed_despawn_count)
        await ctx.reply(msg)
    else:
        await ctx.reply(
            _(
                "<Title>No {noun}s Found</>\n\nNo {noun_lower}s within {radius_m}m of your location."
            ).format(noun=noun, noun_lower=noun.lower(), radius_m=radius_m)
        )


@registry.register(
    "/remove_garage",
    description=gettext_lazy("Remove nearby garages (within 10m)"),
    category="Admin",
)
async def cmd_remove_garage(ctx: CommandContext):
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        return

    def garage_loc(garage):
        if garage.config is None:
            return None
        return garage.config.get("Location")

    await _remove_nearby_tagged(
        ctx, Garage.objects.all(), garage_loc, noun=_("Garage")
    )


FUEL_PUMP_ASSET_PATH = "/Game/Objects/Fuel/FuelPump_02.FuelPump_02_C"


@registry.register(
    "/spawn_fuel_pump",
    description=gettext_lazy("Spawn a fuel pump at your location"),
    category="Admin",
)
async def cmd_spawn_fuel_pump(ctx: CommandContext, name: str):
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        return

    loc = {**ctx.player_info["Location"]}
    loc["Z"] -= 90
    player_data = await get_player(
        ctx.http_client_mod, str(ctx.player.unique_id), force_refresh=True
    )
    rot = player_data.get("Rotation", {}) if player_data else {}

    wo = await WorldObject.objects.acreate(
        asset_path=FUEL_PUMP_ASSET_PATH,
        location_x=loc["X"],
        location_y=loc["Y"],
        location_z=loc["Z"],
        yaw=rot.get("Yaw", 0),
        notes=name.strip(),
    )
    # Deterministic tag so /remove_fuel_pump can despawn it, including after
    # restart respawns via /spawn_assets.
    wo.tag = f"fuel_pump_{wo.pk}"
    await wo.asave()

    await spawn_assets(ctx.http_client_mod, [wo.generate_asset_data()])
    await ctx.reply(
        _("<Title>Fuel Pump Spawned</>\n\n'{}' spawned at your location.").format(
            name.strip()
        )
    )


@registry.register(
    "/remove_fuel_pump",
    description=gettext_lazy("Remove nearby fuel pumps (within 10m)"),
    category="Admin",
)
async def cmd_remove_fuel_pump(ctx: CommandContext):
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        return

    def pump_loc(wo):
        return {"X": wo.location_x, "Y": wo.location_y, "Z": wo.location_z}

    await _remove_nearby_tagged(
        ctx,
        WorldObject.objects.filter(asset_path=FUEL_PUMP_ASSET_PATH),
        pump_loc,
        noun=_("Fuel Pump"),
    )


# Vanilla water dispenser — the asset path lives in spawnable_objects so the
# `/spawn_object water_pump` alias and this command cannot drift apart.


@registry.register(
    "/spawn_hydrant",
    description=gettext_lazy("Spawn a fire hydrant (water pump) at your location"),
    category="Admin",
)
async def cmd_spawn_hydrant(ctx: CommandContext, name: str | None = None):
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        return

    label = (name or "").strip()
    loc = {**ctx.player_info["Location"]}
    # Same ground correction the fuel pump uses: the reported Location is the
    # capsule centre, ~1 m above the road, so an unadjusted spawn floats.
    loc["Z"] -= PAWN_GROUND_OFFSET_UNITS
    player_data = await get_player(
        ctx.http_client_mod, str(ctx.player.unique_id), force_refresh=True
    )
    rot = player_data.get("Rotation", {}) if player_data else {}

    wo = await WorldObject.objects.acreate(
        asset_path=WATER_PUMP_ASSET_PATH,
        location_x=loc["X"],
        location_y=loc["Y"],
        location_z=loc["Z"],
        yaw=rot.get("Yaw", 0),
        notes=label or f"Hydrant {ctx.character.name}",
    )
    # Deterministic tag so /remove_hydrant can despawn it, including after
    # restart respawns via /spawn_assets.
    wo.tag = f"hydrant_{wo.pk}"
    await wo.asave()

    await spawn_assets(ctx.http_client_mod, [wo.generate_asset_data()])
    await ctx.reply(
        _("<Title>Hydrant Spawned</>\n\n'{}' spawned at your location.").format(
            wo.notes
        )
    )


@registry.register(
    "/remove_hydrant",
    description=gettext_lazy("Remove nearby hydrants (within 10m)"),
    category="Admin",
)
async def cmd_remove_hydrant(ctx: CommandContext):
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        return

    def hydrant_loc(wo):
        return {"X": wo.location_x, "Y": wo.location_y, "Z": wo.location_z}

    await _remove_nearby_tagged(
        ctx,
        WorldObject.objects.filter(asset_path=WATER_PUMP_ASSET_PATH),
        hydrant_loc,
        noun="Hydrant",
    )


FIRETRUCK_VEHICLE_LABEL = "Brutus Fire Engine"

#: Cargo space on the Brutus that holds the water tank, and the loaded-item
#: enum value the game uses for water (``EMTCargoSpaceLoadedItemType.Water``).
FIRETRUCK_WATER_SPACE_INDEX = 0
CARGO_LOADED_ITEM_WATER = 3

#: Litres in a full water tank. Only used to ask for a full tank — the game
#: clamps to the space's real capacity, and ``/players/<guid>/vehicle_cargos``
#: reports what actually landed.
FIRETRUCK_WATER_LITRES = 500.0


@registry.register(
    "/firetruck",
    description=gettext_lazy("Spawn a fire engine with water in the tank"),
    category="Vehicle Management",
)
async def cmd_firetruck(ctx: CommandContext, label: str | None = None):
    if not ctx.player_info or not ctx.player_info.get("Location"):
        await ctx.reply(_("Player info not found"))
        return

    tag = (label or "").strip() or "firetruck"
    loc = {**ctx.player_info["Location"]}
    loc["Z"] -= 5  # vehicles sit on their wheels; /spawn uses the same offset

    await spawn_vehicle(
        ctx.http_client_mod,
        FIRETRUCK_VEHICLE_LABEL,
        loc,
        driver_guid=ctx.character.guid,
        tag=tag,
        extra_data={
            # A fire engine spawned without this arrives with an empty tank:
            # the native spawn params carry the cargo space contents, and the
            # mod drops the field unless it is sent.
            "CargoSpaces": [
                {
                    "CargoSpaceIndex": FIRETRUCK_WATER_SPACE_INDEX,
                    "LoadedItemType": CARGO_LOADED_ITEM_WATER,
                    "LoadedItemVolume": FIRETRUCK_WATER_LITRES,
                }
            ]
        },
    )
    await ctx.reply(
        _("<Title>Fire Truck</>\n\n'{}' spawned with water in the tank.").format(tag)
    )


@registry.register(
    "/spawn", description=gettext_lazy("Spawn a vehicle"), category="Admin"
)
async def cmd_spawn(ctx: CommandContext, vehicle_label: Optional[str] = None):
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        await ctx.reply(_("Admin-only"))
        return

    if not vehicle_label:
        await ctx.reply(_("<Title>Spawn Vehicle</>\n\n") + "\n".join(VehicleKey.labels))
    elif vehicle_label.isdigit():
        vehicle = await CharacterVehicle.objects.aget(pk=int(vehicle_label))
        loc = ctx.player_info["Location"]
        loc["Z"] -= 5
        await spawn_registered_vehicle(
            ctx.http_client_mod,
            vehicle,
            loc,
            driver_guid=ctx.character.guid,
            tags=["spawned_vehicles"],
        )
    else:
        await spawn_vehicle(
            ctx.http_client_mod,
            vehicle_label,
            ctx.player_info["Location"],
            driver_guid=ctx.character.guid,
        )


@registry.register(
    "/exit", description=gettext_lazy("Force exit vehicle (Admin)"), category="Admin"
)
async def cmd_exit(ctx: CommandContext, target_player_name: str):
    if ctx.player_info and ctx.player_info.get("bIsAdmin"):
        players = await get_players_mod(ctx.http_client_mod)
        if players is None:
            return
        target_guid = next(
            (
                p["CharacterGuid"]
                for p in players
                if p["PlayerName"] == target_player_name
                or strip_all_tags(p["PlayerName"]) == target_player_name
            ),
            None,
        )
        if target_guid:
            await force_exit_vehicle(ctx.http_client_mod, target_guid)


async def teleport_player_to_point(
    ctx: CommandContext, target_player_name: str, location_name: str
):
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        await ctx.reply(_("Admin-only"))
        return

    # Find the target player
    players = await get_players(ctx.http_client)
    target_pid = fuzzy_find_player(players, target_player_name)

    if not target_pid:
        asyncio.create_task(
            show_popup(
                ctx.http_client_mod,
                _(
                    "<Title>Player not found</>\n\nPlease make sure you typed the name correctly."
                ),
                character_guid=ctx.character.guid,
                player_id=str(ctx.player.unique_id),
            )
        )
        return

    if str(target_pid) == str(ctx.player.unique_id):
        await ctx.reply(
            _("You cannot teleport yourself with this command. Use /tp instead.")
        )
        return

    # Find the location
    try:
        teleport_point = await TeleportPoint.objects.aget(name__iexact=location_name)
        loc_obj = teleport_point.location
        location = {"X": loc_obj.x, "Y": loc_obj.y, "Z": loc_obj.z}
    except TeleportPoint.DoesNotExist:
        tp_points = TeleportPoint.objects.filter(character__isnull=True).order_by(
            "name"
        )
        tp_points_names = [tp.name async for tp in tp_points]
        asyncio.create_task(
            show_popup(
                ctx.http_client_mod,
                _(
                    "Teleport point not found\nChoose from one of the following locations:\n\n{locations}"
                ).format(locations="\n".join(tp_points_names)),
                character_guid=ctx.character.guid,
                player_id=str(ctx.player.unique_id),
            )
        )
        return

    # Teleport
    is_jail = teleport_point.name.lower() == "jail"

    if is_jail:
        try:
            await force_exit_vehicle(ctx.http_client_mod, str(target_pid))
            await asyncio.sleep(1.5)
        except Exception:
            pass

    await teleport_player(
        ctx.http_client_mod,
        str(target_pid),
        location,
        no_vehicles=is_jail,
        force=is_jail,
        reset_trailers=False,
        reset_carried_vehicles=False,
    )

    await show_popup(
        ctx.http_client_mod,
        _(
            "<Title>Teleported</>\n\nYou have been teleported to {location} by {admin}."
        ).format(location=location_name, admin=ctx.character.name),
        player_id=str(target_pid),
    )

    if is_jail:
        # Apply jail boundary enforcement for 60 seconds
        target_player_data = next(
            (p for pid, p in players if str(pid) == str(target_pid)), None
        )
        if target_player_data:
            try:
                target_character = await Character.objects.aget(
                    guid=target_player_data["character_guid"]
                )
                target_character.jailed_until = timezone.now() + timedelta(seconds=60)
                await target_character.asave(
                    update_fields=["jailed_until"]
                )
            except Character.DoesNotExist:
                pass

        await show_popup(
            ctx.http_client_mod,
            _(
                "<Title>Arrested</>\n<Warning>You have been jailed by an admin.</>\n"
                "You will be released in 60 seconds."
            ),
            player_id=str(target_pid),
        )

    await ctx.reply(
        _("Teleported {player} to {location}").format(
            player=target_player_name, location=location_name
        )
    )


@registry.register(
    "/tp_player",
    description=gettext_lazy("Deprecated: use /tp <player> <location> (Admin)"),
    category="Admin",
    deprecated=True,
    deprecated_message=gettext_lazy(
        "<Title>Command Deprecated</>\nUse /tp <player_name> <location> instead."
    ),
)
async def cmd_tp_player(
    ctx: CommandContext, target_player_name: str, location_name: str
):
    await teleport_player_to_point(ctx, target_player_name, location_name)


BILL_AMOUNT = 50_000
BILL_MAX_LEVEL = 400


@registry.register(
    "/bill",
    description=gettext_lazy("Bill a player (Admin)"),
    category="Admin",
    deprecated=True,
)
async def cmd_bill(ctx: CommandContext, target_player_name: str):
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        return

    # Find the target player
    players = await get_players(ctx.http_client)
    target_pid = fuzzy_find_player(players, target_player_name)

    if not target_pid:
        asyncio.create_task(
            show_popup(
                ctx.http_client_mod,
                _(
                    "<Title>Player not found</>\n\nPlease make sure you typed the name correctly."
                ),
                character_guid=ctx.character.guid,
                player_id=str(ctx.player.unique_id),
            )
        )
        return

    # Look up the target character
    target_player_data = next(
        (p for pid, p in players if str(pid) == str(target_pid)), None
    )
    if not target_player_data:
        return

    try:
        target_character = await Character.objects.aget(
            guid=target_player_data["character_guid"]
        )
    except Character.DoesNotExist:
        await ctx.reply(_("Character not found in database."))
        return

    if not target_character.driver_level:
        await ctx.reply(
            _("Cannot bill {name}: no driver level.").format(name=target_character.name)
        )
        return

    # Scale amount by driver level (same formula as UBI)
    amount = int(
        min(
            Decimal(str(BILL_AMOUNT)),
            Decimal(str(target_character.driver_level))
            * Decimal(str(BILL_AMOUNT))
            / BILL_MAX_LEVEL,
        )
    )

    if amount <= 0:
        return

    # Deduct from player wallet
    await transfer_money(
        ctx.http_client_mod, -amount, "Public service bill", str(target_pid)
    )

    # Record as donation to treasury
    await player_donation(amount, target_character, description="Public service bill")

    # Record gov worker contribution
    target_character.gov_employee_contributions = (
        F("gov_employee_contributions") + amount
    )
    await target_character.asave(update_fields=["gov_employee_contributions"])

    await ctx.reply(
        _("Billed {name} for {amount:,} coins.").format(
            name=target_character.name, amount=amount
        )
    )
    await ctx.announce(
        _("{name} has been billed {amount:,} for public service.").format(
            name=target_character.name, amount=amount
        )
    )


@registry.register(
    "/cargo",
    description=gettext_lazy("Check cargo in a player's current vehicle (Admin)"),
    category="Admin",
)
async def cmd_cargo(ctx: CommandContext, target_player_name: Optional[str] = None):
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        await ctx.reply(_("Admin-only"))
        return

    # Resolve target character GUID
    if target_player_name:
        players = await get_players_mod(ctx.http_client_mod)
        if players is None:
            await ctx.reply(_("Could not fetch player list."))
            return
        target = next(
            (
                p
                for p in players
                if p.get("PlayerName") == target_player_name
                or strip_all_tags(p.get("PlayerName", "")) == target_player_name
            ),
            None,
        )
        if not target:
            await ctx.reply(
                _("Player '{name}' not found.").format(name=target_player_name)
            )
            return
        character_guid = target.get("CharacterGuid")
        display_name = target.get("PlayerName", target_player_name)
    else:
        character_guid = str(ctx.character.guid)
        display_name = ctx.character.name

    if not character_guid:
        await ctx.reply(_("Could not resolve character GUID."))
        return

    vehicles = await get_vehicle_cargos(ctx.http_client_mod, character_guid)

    if vehicles is None:
        await ctx.reply(
            _("<Title>No Vehicle</>\n\n{name} is not in a vehicle.").format(
                name=display_name
            )
        )
        return

    # Build a readable summary
    lines = [_("<Title>Vehicle Cargo — {name}</>").format(name=display_name)]
    total_items = 0

    for v_idx, vehicle in enumerate(vehicles):
        vehicle_name = vehicle.get("fullName", f"Vehicle {v_idx + 1}").split(" ")[0].replace("_C", "")
        cargo_spaces = vehicle.get("cargoSpaces", [])

        cargo_lines = []
        for space in cargo_spaces:
            cargos = space.get("cargos", [])
            for c in cargos:
                total_items += 1
                key = c.get("Net_CargoKey", "Unknown")
                weight = c.get("Net_Weight", 0)
                delivery_id = c.get("Net_DeliveryId", 0)
                damage = c.get("Net_Damage", 0)
                payment = c.get("Net_Payment") or {}
                pay_amount = payment.get("ShadowedValue") or payment.get("BaseValue", 0)
                is_empty = c.get("Net_bIsEmptyContainer", False)

                parts = [f"{key}"]
                if weight:
                    parts.append(f"{weight:.0f}kg")
                if delivery_id:
                    parts.append(_("Delivery #{id}").format(id=delivery_id))
                if pay_amount:
                    parts.append(f"${pay_amount:,}")
                if damage > 0:
                    parts.append(_("dmg:{d:.0f}%").format(d=damage * 100))
                if is_empty:
                    parts.append(_("(empty container)"))

                cargo_lines.append("  • " + " | ".join(parts))

        if cargo_lines:
            lines.append(f"\n[{vehicle_name}]")
            lines.extend(cargo_lines)
        else:
            lines.append(f"\n[{vehicle_name}] — " + _("empty"))

    if total_items == 0:
        lines.append(_("\nNo cargo loaded."))

    await ctx.reply("\n".join(lines))


@registry.register(
    "/mute",
    description=gettext_lazy("Mute a player (Admin)"),
    category="Admin",
)
async def cmd_mute(ctx: CommandContext, target_player_name: str, duration: Optional[str] = None):
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        await ctx.reply(_("Admin-only"))
        return

    players = await get_players_mod(ctx.http_client_mod)
    if players is None:
        await ctx.reply(_("Could not fetch player list."))
        return
    target = next(
        (
            p
            for p in players
            if p.get("PlayerName") == target_player_name
            or strip_all_tags(p.get("PlayerName", "")) == target_player_name
        ),
        None,
    )
    if not target:
        await ctx.reply(_("Player '{name}' not found.").format(name=target_player_name))
        return

    target_unique_id = target.get("UniqueID")
    display_name = target.get("PlayerName", target_player_name)

    if not target_unique_id:
        await ctx.reply(_("Could not resolve player ID."))
        return

    if duration is None:
        mute_for = True
    elif duration.isdigit():
        mute_for = int(duration)
    else:
        await ctx.reply(_("Invalid duration. Use a number of seconds or omit for permanent."))
        return

    try:
        await mute_player(ctx.http_client_mod, target_unique_id, mute_for=mute_for)
    except Exception as e:
        await ctx.reply(_("Failed to mute player: {error}").format(error=str(e)))
        return

    # Persist the mute so it survives a server restart (re-applied on login).
    try:
        player_row, _created_flag = await Player.objects.aget_or_create(
            unique_id=target_unique_id
        )
        await persist_mute(player_row, mute_for)
    except Exception as e:  # noqa: BLE001 - mute already applied live
        logger.warning(
            "Mute applied live but failed to persist for %s: %s",
            target_unique_id,
            e,
        )

    # Reflect the mute in the display-name tag immediately (no-op if the
    # character can't be resolved, e.g. stale mod roster entry).
    try:
        from amc.models import Character

        target_character = await Character.objects.filter(
            guid=target.get("CharacterGuid")
        ).afirst()
        if target_character is not None:
            await refresh_player_name(target_character, ctx.http_client_mod)
    except Exception as e:  # noqa: BLE001 - the tag is cosmetic, never fail the mute
        logger.warning(
            "Mute applied but failed to refresh name tag for %s: %s",
            target_unique_id,
            e,
        )

    if mute_for is True:
        duration_text = _("permanently")
    else:
        duration_text = _("for {seconds}s").format(seconds=mute_for)

    await ctx.reply(
        _("<Title>Player Muted</>\n\n{name} has been muted {duration}.").format(
            name=display_name, duration=duration_text
        )
    )


@registry.register(
    "/unmute",
    description=gettext_lazy("Unmute a player (Admin)"),
    category="Admin",
)
async def cmd_unmute(ctx: CommandContext, target_player_name: str):
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        await ctx.reply(_("Admin-only"))
        return

    players = await get_players_mod(ctx.http_client_mod)
    if players is None:
        await ctx.reply(_("Could not fetch player list."))
        return
    target = next(
        (
            p
            for p in players
            if p.get("PlayerName") == target_player_name
            or strip_all_tags(p.get("PlayerName", "")) == target_player_name
        ),
        None,
    )
    if not target:
        await ctx.reply(_("Player '{name}' not found.").format(name=target_player_name))
        return

    target_unique_id = target.get("UniqueID")
    display_name = target.get("PlayerName", target_player_name)

    if not target_unique_id:
        await ctx.reply(_("Could not resolve player ID."))
        return

    try:
        await unmute_player(ctx.http_client_mod, target_unique_id)
    except Exception as e:
        await ctx.reply(_("Failed to unmute player: {error}").format(error=str(e)))
        return

    # Clear the persisted mute so it stays unmuted across restarts.
    try:
        player_row, _created_flag = await Player.objects.aget_or_create(
            unique_id=target_unique_id
        )
        await clear_persistent_mute(player_row)
    except Exception as e:  # noqa: BLE001 - unmute already applied live
        logger.warning(
            "Unmute applied live but failed to clear persistence for %s: %s",
            target_unique_id,
            e,
        )

    # Drop the mute tag from the display name immediately (no-op if the
    # character can't be resolved).
    try:
        from amc.models import Character

        target_character = await Character.objects.filter(
            guid=target.get("CharacterGuid")
        ).afirst()
        if target_character is not None:
            await refresh_player_name(target_character, ctx.http_client_mod)
    except Exception as e:  # noqa: BLE001 - the tag is cosmetic, never fail the unmute
        logger.warning(
            "Unmute applied but failed to refresh name tag for %s: %s",
            target_unique_id,
            e,
        )

    await ctx.reply(
        _("<Title>Player Unmuted</>\n\n{name} has been unmuted.").format(name=display_name)
    )


@registry.register(
    "/spawn_asset",
    description=gettext_lazy("Spawn an asset at your location (Admin)"),
    category="Admin",
)
async def cmd_spawn_asset(ctx: CommandContext, asset_path: str):
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        await ctx.reply(_("Admin-only"))
        return

    player_data = await get_player(
        ctx.http_client_mod, str(ctx.player.unique_id), force_refresh=True
    )
    view_loc = player_data.get("ViewLocation") if player_data else None
    if view_loc:
        loc = {'X': view_loc['X'], 'Y': view_loc['Y'], 'Z': view_loc['Z']}
    else:
        loc = {
            'X': ctx.player_info["Location"]['X'],
            'Y': ctx.player_info["Location"]['Y'],
            'Z': ctx.player_info["Location"]['Z'] - 30,
        }
    rot = player_data.get("Rotation", {}) if player_data else {}
    yaw = rot.get("Yaw", 0.0)

    await spawn_assets(
        ctx.http_client_mod,
        [{"AssetPath": asset_path, "Location": loc, "Rotation": rot}],
    )

    world_obj = await WorldObject.objects.acreate(
        asset_path=asset_path,
        location_x=loc['X'],
        location_y=loc['Y'],
        location_z=loc['Z'],
        yaw=yaw,
    )
    await ctx.reply(
        _("Spawned asset: {path} (#{id})").format(
            path=asset_path, id=world_obj.pk
        )
    )


# ---------------------------------------------------------------- static props
#
# The Static props panel in the overlay (egui) spawns through these three
# commands. Every object it places is a `WorldObject` row, and that row's pk is
# the `<id>` the transform and delete commands take: the actor in game carries
# `amcobj_<id>` as a tag, so the mod can find it again, and the row is what a
# restart re-creates. See `amc/static_props.py` for the tag and row shapes.


def _static_prop_reply_id(row) -> str:
    return f"#{row.pk}"


async def _static_prop_row(obj_id: int):
    """The spawned static prop with this id, or None.

    Scoped to tagged rows: `/delete_object 7` must not reach a house or a
    garage that happens to share the pk.
    """
    return await WorldObject.objects.filter(
        pk=obj_id, tag__startswith=static_props.TAG_PREFIX
    ).afirst()


async def _spawn_object_at(
    ctx: CommandContext,
    obj: SpawnableObject,
    loc: dict,
    rot: dict,
):
    """Create the row, tag it, then spawn the actor from the row.

    Row first because the tag carries the pk, and the tag has to reach the
    actor at spawn time or the object cannot be moved or deleted afterwards.
    Spawning through `generate_asset_data()` keeps one description of an object
    shared by this command and the restart task.
    """
    world_obj = await WorldObject.objects.acreate(
        asset_path=obj.asset_path,
        location_x=loc["X"],
        location_y=loc["Y"],
        location_z=loc["Z"],
        yaw=rot.get("Yaw", 0.0),
        pitch=rot.get("Pitch", 0.0),
        roll=rot.get("Roll", 0.0),
        scale=1.0,
        scale_x=1.0,
        scale_y=1.0,
        scale_z=1.0,
    )
    world_obj.tag = static_props.tag_for(world_obj.pk)
    await world_obj.asave(update_fields=["tag"])
    await spawn_assets(ctx.http_client_mod, [world_obj.generate_asset_data()])
    return world_obj


@registry.register(
    "/spawn_object",
    description=gettext_lazy(
        "Spawn a garage/world object by alias at a point, in game coordinates"
    ),
    category="Admin",
)
async def cmd_spawn_object_at(
    ctx: CommandContext, alias: str, x: int, y: int, z: int
):
    """`/spawn_object <alias> <x> <y> <z>` — the overlay panel's form.

    Registered BEFORE the bare form so an argument count that matches neither
    (`/spawn_object cone 1 2`) reports this usage line, which is the form that
    carries coordinates.
    """
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        await ctx.reply(_("Admin-only"))
        return

    obj = SPAWNABLE_OBJECTS.get(alias.strip().lower())
    if obj is None:
        await ctx.reply(
            _(
                "<Title>Unknown Alias</>\n\n"
                "No spawnable object named {alias}.\n"
                "Use /spawn_object to list available aliases."
            ).format(alias=alias)
        )
        return

    try:
        player_data = await get_player(
            ctx.http_client_mod, str(ctx.player.unique_id), force_refresh=True
        )
    except Exception:  # a failed yaw fetch must not abort the spawn
        logger.warning("spawn_object: get_player failed, falling back", exc_info=True)
        player_data = None
    rot = player_data.get("Rotation", {}) if player_data else {}

    # The point is on a surface (the crosshair hit, or the caller's own feet),
    # and the actor's origin goes exactly there: the object sits ON the
    # surface, with no height offset of the kind a camera position needs.
    loc = {"X": float(x), "Y": float(y), "Z": float(z)}
    world_obj = await _spawn_object_at(ctx, obj, loc, rot)
    await ctx.reply(
        _(
            "<Title>Object Spawned</>\n\n"
            "{desc} (<Bold>{alias}</>) spawned at {x}, {y}, {z} ({id})."
        ).format(
            desc=obj.description,
            alias=obj.alias,
            x=x,
            y=y,
            z=z,
            id=_static_prop_reply_id(world_obj),
        )
    )


@registry.register(
    "/spawn_object",
    description=gettext_lazy(
        "Spawn a garage/world object by alias at your location (Admin)"
    ),
    category="Admin",
)
async def cmd_spawn_object(ctx: CommandContext, alias: str | None = None):
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        await ctx.reply(_("Admin-only"))
        return

    # The framework's last string argument swallows the rest of the line, so a
    # malformed coordinate form (`/spawn_object cone 1 2`) lands here instead of
    # falling through to the usage reply. An alias is one token: anything longer
    # is numbers the caller meant to place the object with.
    if alias and len(alias.split()) != 1:
        await ctx.reply(
            _(
                "<Title>Usage</>\n\n"
                "/spawn_object <alias> [x y z]\n\n"
                "Either the alias alone, to place it at your crosshair, or the "
                "alias and a point in game coordinates."
            )
        )
        return

    if not alias:
        lines = ["<Title>Spawnable Objects</>"]
        for category in SPAWNABLE_OBJECT_CATEGORIES:
            objs = [
                o
                for o in SPAWNABLE_OBJECTS.values()
                if o.category == category
            ]
            lines.append("")
            lines.append(f"<Bold>{category}</>")
            lines.extend(f"{o.alias} — {o.description}" for o in objs)
        await ctx.reply("\n".join(lines))
        return

    obj = SPAWNABLE_OBJECTS.get(alias.strip().lower())
    if obj is None:
        await ctx.reply(
            _(
                "<Title>Unknown Alias</>\n\n"
                "No spawnable object named {alias}.\n"
                "Use /spawn_object to list available aliases."
            ).format(alias=alias)
        )
        return

    try:
        player_data = await get_player(
            ctx.http_client_mod, str(ctx.player.unique_id), force_refresh=True
        )
    except Exception:  # a failed yaw fetch must not abort the spawn
        logger.warning("spawn_object: get_player failed, falling back", exc_info=True)
        player_data = None

    view_loc = player_data.get("ViewLocation") if player_data else None
    if obj.at_pawn:
        # Drive-up interactables sit on the ground where the caller stands;
        # the camera-relative point floats them.
        pawn_loc = ctx.player_info["Location"]
        loc = {
            "X": pawn_loc["X"],
            "Y": pawn_loc["Y"],
            "Z": pawn_loc["Z"] - PAWN_GROUND_OFFSET_UNITS,
        }
    elif view_loc:
        loc = {"X": view_loc["X"], "Y": view_loc["Y"], "Z": view_loc["Z"]}
    else:
        loc = {
            "X": ctx.player_info["Location"]["X"],
            "Y": ctx.player_info["Location"]["Y"],
            "Z": ctx.player_info["Location"]["Z"] - 30,
        }
    rot = player_data.get("Rotation", {}) if player_data else {}

    world_obj = await _spawn_object_at(ctx, obj, loc, rot)
    await ctx.reply(
        _("<Title>Object Spawned</>\n\n{desc} (<Bold>{alias}</>) spawned ({id}).").format(
            desc=obj.description,
            alias=obj.alias,
            id=_static_prop_reply_id(world_obj),
        )
    )


@registry.register(
    "/transform_object",
    description=gettext_lazy(
        "Move, rotate or scale a spawned object: /transform_object <id> "
        "pos|rot|scale <a> <b> <c> (Admin)"
    ),
    category="Admin",
)
async def cmd_transform_object(
    ctx: CommandContext,
    obj_id: int,
    mode: str,
    a: float,
    b: float,
    c: float,
):
    r"""`/transform_object <id> pos|rot|scale <a> <b> <c>`.

    One registration for all three modes, with float arguments: the framework
    captures a mode word with `\S+`, so three separate registrations would each
    match the other's lines and the first one would reject a valid mode.
    Each call carries the WHOLE new value, never a step, so a dropped line
    cannot leave an object half-moved.
    """
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        await ctx.reply(_("Admin-only"))
        return

    mode = mode.strip().lower()
    if mode not in static_props.MODES:
        await ctx.reply(
            _("<Title>Usage</>\n\n/transform_object <id> pos|rot|scale <a> <b> <c>")
        )
        return

    row = await _static_prop_row(obj_id)
    if row is None:
        await ctx.reply(
            _("<Title>No Object</>\n\nNo object #{id}.").format(id=obj_id)
        )
        return

    fields: list[str] = []
    if mode == "pos":
        row.location_x, row.location_y, row.location_z = a, b, c
        fields = ["location_x", "location_y", "location_z"]
        body = {"location": {"X": a, "Y": b, "Z": c}}
        detail = f"{a:.0f}, {b:.0f}, {c:.0f}"
        heading = _("Object Moved")
    elif mode == "rot":
        row.yaw, row.pitch, row.roll = a, b, c
        fields = ["yaw", "pitch", "roll"]
        body = {"rotation": {"Yaw": a, "Pitch": b, "Roll": c}}
        detail = f"{a:.0f}°, {b:.0f}°, {c:.0f}°"
        heading = _("Object Rotated")
    else:
        sx = static_props.clamp_scale(a)
        sy = static_props.clamp_scale(b)
        sz = static_props.clamp_scale(c)
        row.scale_x, row.scale_y, row.scale_z = sx, sy, sz
        fields = ["scale_x", "scale_y", "scale_z"]
        body = {"scale": {"X": sx, "Y": sy, "Z": sz}}
        detail = f"{sx:.2f} × {sy:.2f} × {sz:.2f}"
        heading = _("Object Scaled")

    # The row is the durable record: save it even when the actor is not in the
    # game right now (spawned before a restart, or already despawned), so the
    # next restore brings it back at the new transform.
    await row.asave(update_fields=fields)
    actor_found = True
    try:
        actor_found = await set_asset_transform(ctx.http_client_mod, row.tag, **body)
    except Exception as e:  # noqa: BLE001 - the row is saved; say the actor is not
        logger.warning("transform_object: mod rejected the transform: %s", e)
        actor_found = False

    alias = static_props.alias_for_asset_path(row.asset_path) or row.asset_path
    note = "" if actor_found else _("\n\nSaved; it is not spawned right now.")
    await ctx.reply(
        _("<Title>{heading}</>\n\n<Bold>{alias}</> #{id} → {detail}{note}").format(
            heading=heading, alias=alias, id=obj_id, detail=detail, note=note
        )
    )


@registry.register(
    "/delete_object",
    description=gettext_lazy("Delete a spawned object by id (Admin)"),
    category="Admin",
)
async def cmd_delete_object(ctx: CommandContext, obj_id: int):
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        await ctx.reply(_("Admin-only"))
        return

    row = await _static_prop_row(obj_id)
    if row is None:
        await ctx.reply(
            _("<Title>No Object</>\n\nNo object #{id}.").format(id=obj_id)
        )
        return

    alias = static_props.alias_for_asset_path(row.asset_path) or row.asset_path
    tag = row.tag
    # Delete the row first: the durable record going away is what stops a
    # restart from bringing the object back. The actor despawn is best-effort.
    await row.adelete()
    try:
        await despawn_by_tag(ctx.http_client_mod, tag)
    except Exception as e:  # noqa: BLE001 - a gone actor is not a failed delete
        logger.warning("delete_object: despawn by tag failed: %s", e)

    await ctx.reply(
        _("<Title>Object Removed</>\n\n<Bold>{alias}</> #{id} deleted.").format(
            alias=alias, id=obj_id
        )
    )


@registry.register(
    "/admin",
    description=gettext_lazy("Toggle admin status (test server only)"),
    category="Admin",
)
async def cmd_admin(ctx: CommandContext):
    from django.conf import settings

    if not settings.IS_TEST_SERVER:
        return

    is_admin = ctx.player_info and ctx.player_info.get("bIsAdmin", False)
    unique_id = str(ctx.player.unique_id)

    if is_admin:
        await remove_player_role(ctx.http_client, unique_id, "admin")
        await ctx.reply(
            _("<Title>Admin Removed</>\n\nYou are no longer an admin.")
        )
    else:
        await add_player_role(ctx.http_client, unique_id, "admin")
        await ctx.reply(
            _("<Title>Admin Granted</>\n\nYou are now an admin.")
        )


@registry.register(
    "/save_vehicle",
    description=gettext_lazy("Save your current vehicle with a name (Admin)"),
    category="Admin",
)
async def cmd_save_vehicle(ctx: CommandContext, name: str = None):
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        await ctx.reply(_("Admin-only"))
        return

    if not name:
        await ctx.reply(_("<Title>Usage</>\n\n/save_vehicle [name]"))
        return

    results = await register_player_vehicles(
        ctx.http_client_mod, ctx.character, ctx.player
    )
    if not results:
        await ctx.reply(_("<Title>No Vehicle</>\n\nNo vehicle found to save."))
        return

    v = results[0]
    v.alias = name.strip()
    await v.asave(update_fields=["alias"])
    await ctx.reply(
        _("<Title>Vehicle Saved</>\n\n{vehicle_name} saved as <Bold>{alias}</> (#{id})").format(
            vehicle_name=v.config.get("VehicleName", "Vehicle"),
            alias=v.alias,
            id=v.id,
        )
    )


@registry.register(
    "/spawn_vehicle",
    description=gettext_lazy("Spawn a saved vehicle by name (Admin)"),
    category="Admin",
)
async def cmd_spawn_vehicle(ctx: CommandContext, name: str = None):
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        await ctx.reply(_("Admin-only"))
        return

    if not name:
        await ctx.reply(_("<Title>Usage</>\n\n/spawn_vehicle [name]"))
        return

    v = await CharacterVehicle.objects.filter(
        character=ctx.character, alias__iexact=name.strip()
    ).afirst()
    if not v:
        await ctx.reply(
            _("<Title>Not Found</>\n\nNo saved vehicle with that name.")
        )
        return

    loc = {**ctx.player_info["Location"]}
    loc["Z"] -= 100
    await spawn_registered_vehicle(
        ctx.http_client_mod,
        v,
        loc,
        driver_guid=ctx.character.guid,
        tags=[ctx.character.name, "saved_vehicles"],
    )
    await ctx.reply(
        _("<Title>Vehicle Spawned</>\n\n{vehicle_name} (<Bold>{alias}</>)").format(
            vehicle_name=v.config.get("VehicleName", "Vehicle"),
            alias=v.alias,
        )
    )


def _validate_forced_name(new_name: str) -> str | None:
    """Return the cleaned forced name, or None if invalid."""
    clean = strip_all_tags(new_name).strip()
    # Reject empty / tag-only results too — a falsy forced_name would save
    # an inert lock ('') that neither blocks /rename nor reports via
    # /clear_forced_name, silently defeating the feature.
    if not clean or len(clean) > 20 or "(" in clean:
        return None
    return clean


async def _resolve_online_character_by_name(mod_session, target_player_name):
    """Find the online Character whose display name matches target_player_name."""
    players = await get_players_mod(mod_session)
    if not players:
        return None, None
    for p in players:
        pname = p.get("PlayerName") or ""
        if pname == target_player_name or strip_all_tags(pname) == target_player_name:
            guid = p.get("CharacterGuid")
            if not guid:
                continue
            try:
                character = await (
                    Character.objects.select_related("player").aget(guid=guid)
                )
            except Character.DoesNotExist:
                continue
            return character, p
    return None, None


async def _resolve_offline_player_by_name(target_player_name):
    """DB-only lookup of a Player by stored character name (exact or stripped).

    Dedupes by Player: if more than one distinct player account shares the
    given name, returns (None, None) rather than silently locking whichever
    character happened to sort first — an admin should not lock the wrong
    account on an ambiguous name.
    """
    stripped = strip_all_tags(target_player_name).strip()
    if not stripped:
        return None, None

    matched_player_ids = set()
    matched_characters = []

    async for character in (
        Character.objects.select_related("player").filter(name__iexact=stripped)
    ):
        matched_player_ids.add(character.player_id)
        matched_characters.append(character)

    if not matched_characters:
        matches = (
            Character.objects.select_related("player")
            .filter(name__icontains=stripped)
            .order_by("id")[:50]
        )
        async for character in matches:
            if strip_all_tags(character.name).lower() == stripped.lower():
                matched_player_ids.add(character.player_id)
                matched_characters.append(character)

    if len(matched_player_ids) != 1:
        # Ambiguous (or missing) — refuse to guess.
        return None, None

    player = await Player.objects.aget(pk=next(iter(matched_player_ids)))
    # Return the most recently stored matching character for that player.
    for character in reversed(matched_characters):
        if character.player_id == player.pk:
            return player, character
    return player, None


async def _resolve_player_for_force_rename(mod_session, target_player_name):
    """Resolve a Player (and an online Character, if any) for a force-rename.

    Tries the online mod player list first, then falls back to a DB lookup by
    stored character name so that offline players can still be locked.
    Shared by both the in-game and Discord admin commands.
    """
    character, _entry = await _resolve_online_character_by_name(
        mod_session, target_player_name
    )
    if character is not None:
        return character.player, character
    # Offline: resolve the account from the DB but return NO character —
    # callers only push name updates to online characters; an offline lock
    # is applied on next login instead.
    player, _offline_character = await _resolve_offline_player_by_name(
        target_player_name
    )
    return player, None


@registry.register(
    "/force_rename",
    description=gettext_lazy(
        "Force rename a player (locked vs /rename & character switch) (Admin)"
    ),
    category="Admin",
)
async def cmd_force_rename(ctx: CommandContext, target_player_name: str, new_name: str):
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        await ctx.reply(_("Admin-only"))
        return

    clean_name = _validate_forced_name(new_name)
    if clean_name is None:
        await ctx.reply(
            _(
                "<Title>Invalid Name</>\n\nNames must be at most 20 characters and cannot contain '('."
            )
        )
        return

    target_player, character = await _resolve_player_for_force_rename(
        ctx.http_client_mod, target_player_name
    )
    if target_player is None:
        await ctx.reply(
            _("Player '{name}' not found.").format(name=target_player_name)
        )
        return

    old_name = target_player.forced_name
    target_player.forced_name = clean_name
    await target_player.asave(update_fields=["forced_name"])

    await log_forced_name_change(
        target_player,
        action="set",
        old_name=old_name,
        new_name=clean_name,
        actor_character=ctx.character,
        actor_player=ctx.player,
    )

    # Re-apply immediately so the change is visible without a re-login
    # (no-op if the player is offline).
    if character is not None:
        await refresh_player_name(character, ctx.http_client_mod)

    await ctx.reply(
        _(
            "<Title>Forced Rename</>\n\n{old} is now forced to the name <Bold>{new}</>. They cannot change it via /rename or by switching characters."
        ).format(new=clean_name, old=target_player_name)
    )
    await ctx.announce(
        _("{admin} force-renamed {player} to {name}.").format(
            admin=ctx.character.name, player=target_player_name, name=clean_name
        )
    )


@registry.register(
    "/clear_forced_name",
    description=gettext_lazy("Remove an admin-imposed name lock (Admin)"),
    category="Admin",
)
async def cmd_clear_forced_name(ctx: CommandContext, target_player_name: str):
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        await ctx.reply(_("Admin-only"))
        return

    target_player, character = await _resolve_player_for_force_rename(
        ctx.http_client_mod, target_player_name
    )
    if target_player is None:
        await ctx.reply(
            _("Player '{name}' not found.").format(name=target_player_name)
        )
        return

    if not target_player.forced_name:
        await ctx.reply(
            _("{name} does not have a forced name.").format(name=target_player_name)
        )
        return

    old_name = target_player.forced_name
    target_player.forced_name = None
    await target_player.asave(update_fields=["forced_name"])

    await log_forced_name_change(
        target_player,
        action="clear",
        old_name=old_name,
        new_name=None,
        actor_character=ctx.character,
        actor_player=ctx.player,
    )

    # Restore their chosen name (no-op if offline).
    if character is not None:
        await refresh_player_name(character, ctx.http_client_mod)

    await ctx.reply(
        _("<Title>Name Lock Removed</>\n\n{name} can now choose their own name again.").format(
            name=target_player_name
        )
    )
    await ctx.announce(
        _("{admin} removed the forced name on {player}.").format(
            admin=ctx.character.name, player=target_player_name
        )
    )


@registry.register(
    "/exclusive_unbreak",
    description=gettext_lazy(
        "Re-arm a character's exclusive-progression flag (Admin)"
    ),
    category="Admin",
)
async def cmd_exclusive_unbreak(ctx: CommandContext, target_player_name: str):
    """Re-arm a broken exclusive-progression flag after manual review.

    Breaks are recorded in ExclusiveProgressionBreak (who/when/old→new);
    consult that history before re-arming.  Re-arming means "this character's
    progression is trusted again" — the next login burst re-judges from the
    then-current stored levels.
    """
    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        await ctx.reply(_("Admin-only"))
        return

    target_player, target_character = await _resolve_offline_player_by_name(
        target_player_name
    )
    if target_character is None:
        await ctx.reply(
            _(
                "<Title>Not Found</>\n\nNo unambiguous character named "
                "{name} — exact names only when several players share it."
            ).format(name=target_player_name)
        )
        return

    previous = target_character.exclusive_progression
    if previous is True:
        await ctx.reply(
            _(
                "<Title>Already Armed</>\n\n{name}'s exclusive-progression "
                "flag is already True — nothing to do."
            ).format(name=target_character.name)
        )
        return

    await Character.objects.filter(pk=target_character.pk).aupdate(
        exclusive_progression=True
    )
    logger.info(
        "Exclusive progression re-armed by %s for %s (unique_id=%s, "
        "previous flag=%s; break history: %s)",
        ctx.character.name if ctx.character else "?",
        target_character.name,
        target_player.unique_id if target_player else "?",
        previous,
        [
            b
            async for b in ExclusiveProgressionBreak.objects.filter(
                character=target_character
            ).values_list("level_field", "stored_level", "seen_level")
        ],
    )

    await ctx.reply(
        _(
            "<Title>Progression Re-armed</>\n\n{name}'s exclusive-progression "
            "flag is True again (was {previous})."
        ).format(name=target_character.name, previous=previous)
    )


@registry.register(
    ["/noteleport", "/nt"],
    description=gettext_lazy(
        "Toggle the invisible server-side no-teleport lock on a player (Admin)"
    ),
    category="Admin",
)
async def cmd_noteleport(ctx: CommandContext, target_player_name: str):
    """Toggle the mod-side invisible no-teleport flag for a player.

    Unlike the [R] name tag, the flag reveals nothing — the mod blocks the
    character/vehicle teleport + respawn RPCs for the flagged GUID. Persisted
    on Character.no_teleport and re-asserted on every login.
    """
    from amc.no_teleport import FULL_BLOCKS, push_no_teleport

    if not ctx.player_info or not ctx.player_info.get("bIsAdmin"):
        return

    players = await get_players(ctx.http_client)
    target_pid = fuzzy_find_player(players, target_player_name)
    if not target_pid:
        await ctx.reply(
            _(
                "<Title>Player not found</>\n\n"
                "Please make sure you typed the name correctly."
            )
        )
        return

    target_player_data = next(
        (p for pid, p in players if str(pid) == str(target_pid)), None
    )
    if not target_player_data or not target_player_data.get("character_guid"):
        await ctx.reply(_("Cannot resolve the target's character GUID."))
        return

    try:
        target_character = await Character.objects.aget(
            guid=target_player_data["character_guid"]
        )
    except Character.DoesNotExist:
        await ctx.reply(_("Character not found in database."))
        return

    target_character.no_teleport = not target_character.no_teleport
    await target_character.asave(update_fields=["no_teleport"])
    await push_no_teleport(
        target_character,
        ctx.http_client_mod,
        FULL_BLOCKS if target_character.no_teleport else None,
    )

    state = _("locked") if target_character.no_teleport else _("unlocked")
    await ctx.reply(
        _("<Title>No-Teleport {state}</>\n\n{name} is now teleport-{state}.").format(
            state=state, name=target_character.name
        )
    )
