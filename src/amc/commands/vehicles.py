from typing import Optional
from amc.command_framework import registry, CommandContext
import asyncio
import itertools
import logging
from amc.mod_server import get_player, get_player_last_vehicle, get_player_last_vehicle_decals, get_player_last_vehicle_parts, despawn_by_tag, despawn_player_vehicle
from amc.game_server import get_players
from amc.vehicles import (
    format_vehicle_name,
    format_vehicle_part_game,
    final_drive_ratio_display,
    despawn_personal_vehicles,
    register_player_vehicles,
    spawn_registered_vehicle,
    format_key_string,
)
from amc.enums import VehiclePartSlot
from collections import Counter
from powercalc.vehicle_setup import compute_peak_hp, compute_popup_lines
from amc.mod_detection import (
    detect_custom_parts,
    detect_incompatible_parts,
    format_custom_parts_game,
    format_incompatible_parts_game,
    match_known_mod_parts,
    POLICE_DUTY_WHITELIST,
)
from amc.models import CharacterVehicle, PoliceSession
from django.contrib.gis.geos import Point
from django.db.models import Q
from amc.player_tags import refresh_player_name
from amc.utils import fuzzy_find_player
from amc.vehicle_weight import weight_popup_lines
from django.utils.translation import gettext as _, gettext_lazy


logger = logging.getLogger(__name__)


@registry.register(
    ["/despawn", "/d"],
    description=gettext_lazy("Despawn your vehicle"),
    category="Vehicle Management",
)
async def cmd_despawn(ctx: CommandContext, category: str = "all"):
    from amc.mod_server import despawn_player_vehicle

    if category == "personal":
        await despawn_personal_vehicles(ctx.http_client_mod, ctx.character)
        return

    try:
        await despawn_player_vehicle(
            ctx.http_client_mod,
            str(ctx.character.guid),
            category=category,
        )
    except Exception:
        pass


async def _police_whitelist(ctx: CommandContext) -> Optional[tuple[str, ...]]:
    """Mod-part prefixes to ignore while the caller is on active police duty.

    Single source of truth for /check_parts and /check_mods — both used to
    duplicate this lookup, so a change could land in one command only.
    """
    on_duty = await PoliceSession.objects.filter(
        character=ctx.character, ended_at__isnull=True
    ).aexists()
    return POLICE_DUTY_WHITELIST if on_duty else None


@registry.register(
    "/check_mods",
    description=gettext_lazy("Check a player's vehicle for custom parts"),
    category="Vehicle Management",
)
async def cmd_check_mods(ctx: CommandContext, target_player_name: Optional[str] = None):
    # Resolve target player ID (only admins can check other players)
    is_admin = ctx.player_info and ctx.player_info.get("bIsAdmin")
    checking_self = not (target_player_name and is_admin)
    if not checking_self:
        players = await get_players(ctx.http_client)
        target_pid = fuzzy_find_player(players, target_player_name)
        if not target_pid:
            await ctx.reply(
                _(
                    "<Title>Player not found</>"
                    "\n\nCould not find a player matching that name."
                )
            )
            return
        # Look up the target character GUID from the player data
        target_character_guid = None
        for pid, p_data in players:
            if pid == target_pid:
                target_character_guid = p_data.get("character_guid")
                break
    else:
        target_character_guid = str(ctx.character.guid)
        target_player_name = ctx.character.name

    # Fetch last vehicle and parts via new lightweight endpoints
    try:
        last_vehicle, parts_data = await asyncio.gather(
            get_player_last_vehicle(ctx.http_client_mod, target_character_guid),
            get_player_last_vehicle_parts(ctx.http_client_mod, target_character_guid, complete=False),
        )
    except Exception:
        await ctx.reply(
            _("<Title>Error</>\n\nFailed to fetch vehicle data. Is the player online?")
        )
        return

    vehicle = last_vehicle.get("vehicle")
    if not vehicle:
        await ctx.reply(
            _("<Title>No Vehicle</>\n\n{name} has no active vehicle.").format(
                name=target_player_name
            )
        )
        return

    vehicle_name = format_vehicle_name(vehicle["fullName"])
    parts = parts_data.get("parts", [])
    # Whitelist police parts for officers on active duty
    whitelist = await _police_whitelist(ctx)
    custom = detect_custom_parts(parts, whitelist=whitelist)
    incompatible = detect_incompatible_parts(parts, vehicle["fullName"])

    # Recalculate [MODS] tag when checking own vehicle
    if checking_self:
        await refresh_player_name(
            ctx.character,
            ctx.http_client_mod,
            has_custom_parts=bool(custom),
        )

    issues = []
    if custom:
        issues.append(
            _("\n{count} custom part(s):\n\n{parts}").format(
                count=len(custom),
                parts=format_custom_parts_game(custom),
            )
        )
    if incompatible:
        issues.append(
            _("\n{count} incompatible part(s):\n\n{parts}").format(
                count=len(incompatible),
                parts=format_incompatible_parts_game(incompatible),
            )
        )

    if issues:
        await ctx.reply(
            _(
                "<Title>Mod Check</>\n\n<Bold>{name}</> — {vehicle}{issues}"
            ).format(
                name=target_player_name,
                vehicle=vehicle_name,
                issues="\n".join(issues),
            )
        )
    else:
        await ctx.reply(
            _(
                "<Title>Parts Check</>"
                "\n\n<Bold>{name}</> — {vehicle}"
                "\n\nAll stock parts."
            ).format(
                name=target_player_name,
                vehicle=vehicle_name,
            )
        )


@registry.register(
    "/check_parts",
    description=gettext_lazy("List all parts on a player's vehicle"),
    category="Vehicle Management",
)
async def cmd_check_parts(ctx: CommandContext, target_player_name: Optional[str] = None):
    is_admin = ctx.player_info and ctx.player_info.get("bIsAdmin")
    checking_self = not (target_player_name and is_admin)
    if not checking_self:
        players = await get_players(ctx.http_client)
        target_pid = fuzzy_find_player(players, target_player_name)
        if not target_pid:
            await ctx.reply(
                _(
                    "<Title>Player not found</>"
                    "\n\nCould not find a player matching that name."
                )
            )
            return
        target_character_guid = None
        for pid, p_data in players:
            if pid == target_pid:
                target_character_guid = p_data.get("character_guid")
                break
    else:
        target_character_guid = str(ctx.character.guid)
        target_player_name = ctx.character.name

    try:
        last_vehicle, parts_data = await asyncio.gather(
            get_player_last_vehicle(ctx.http_client_mod, target_character_guid),
            get_player_last_vehicle_parts(ctx.http_client_mod, target_character_guid, complete=False),
        )
    except Exception:
        await ctx.reply(
            _("<Title>Error</>\n\nFailed to fetch vehicle data. Is the player online?")
        )
        return

    vehicle = last_vehicle.get("vehicle")
    if not vehicle:
        await ctx.reply(
            _("<Title>No Vehicle</>\n\n{name} has no active vehicle.").format(
                name=target_player_name
            )
        )
        return

    vehicle_name = format_vehicle_name(vehicle["fullName"])
    parts = parts_data.get("parts", [])

    if not parts:
        await ctx.reply(
            _(
                "<Title>Parts List</>"
                "\n\n<Bold>{name}</> — {vehicle}"
                "\n\nNo parts found."
            ).format(
                name=target_player_name,
                vehicle=vehicle_name,
            )
        )
        return

    # Custom/incompatible detection — same semantics as /check_mods
    whitelist = await _police_whitelist(ctx)
    custom = detect_custom_parts(parts, whitelist=whitelist)
    incompatible = detect_incompatible_parts(parts, vehicle["fullName"])
    # Second detection layer: parts unknown to the stock catalogue may belong
    # to a known client-side mod (e.g. More Tuning) — label them instead of
    # the generic [unknown] marker. They stay inside `custom`, so the [MODS]
    # tag semantics are unchanged.
    known_mod = match_known_mod_parts(custom)
    known_mod_labels: dict[str, str] = {}
    matched_keys: set[str] = set()
    for part, label in known_mod:
        known_mod_labels.setdefault(part["key"].lower(), label)
        matched_keys.add(part["key"].lower())
    unknown_parts = [p for p in custom if p["key"].lower() not in matched_keys]

    # Re-sync the [MODS] tag when checking own vehicle (same as /check_mods)
    if checking_self:
        await refresh_player_name(
            ctx.character,
            ctx.http_client_mod,
            has_custom_parts=bool(custom),
        )

    # Power + weight blocks from the installed parts — the compute sweep and
    # gamedata loads run in a thread so they never block the shared loop
    def _compute_power_weight():
        return compute_popup_lines(parts), weight_popup_lines(
            vehicle["fullName"], parts, compute_peak_hp(parts)
        )

    power_lines, weight_lines = await asyncio.to_thread(_compute_power_weight)

    custom_keys = {p["key"].lower() for p in unknown_parts}
    incompat_keys = {p["key"].lower() for p in incompatible}
    incompat_reasons = {
        p["key"].lower(): p["reason"] for p in incompatible if p.get("reason")
    }

    def _part_line(part):
        line = format_vehicle_part_game(part)
        if part.get("Slot") == VehiclePartSlot.FinalDriveRatio.value:
            ratio = final_drive_ratio_display(part.get("Key") or "")
            if ratio:
                line += f" ({ratio})"
        key_lower = (part.get("Key") or "").lower()
        if key_lower in known_mod_labels:
            line += f" [{known_mod_labels[key_lower]}]"
        elif key_lower in custom_keys:
            line += " [unknown]"
        if key_lower in incompat_keys:
            reason = incompat_reasons.get(key_lower)
            line += f" [incompatible: {reason}]" if reason else " [incompatible]"
        return line

    sorted_parts = sorted(parts, key=lambda p: p.get("Slot", 0))
    parts_lines = "\n".join(_part_line(p) for p in sorted_parts)

    flag_bits = []
    label_counts = Counter(label for _part, label in known_mod)
    for label in sorted(label_counts):
        flag_bits.append(f"{label_counts[label]} {label} part(s)")
    if unknown_parts:
        flag_bits.append(f"{len(unknown_parts)} unknown part(s)")
    if incompatible:
        flag_bits.append(f"{len(incompatible)} incompatible part(s)")
    flags_line = (
        "\n\n<Small>" + ", ".join(flag_bits) + "</>" if flag_bits else ""
    )

    msg = _(
        "<Title>Parts Check</>"
        "\n\n<Bold>{name}</> — {vehicle}"
    ).format(name=target_player_name, vehicle=vehicle_name)
    if power_lines:
        msg += "\n\n" + "\n".join(power_lines)
    if weight_lines:
        msg += "\n\n" + "\n".join(weight_lines)
    msg += "\n\n" + parts_lines + flags_line
    await ctx.reply(msg)


@registry.register(
    "/unrental",
    description=gettext_lazy("Stop renting out your vehicle"),
    category="Vehicle Management",
)
async def cmd_unrental(ctx: CommandContext, category: str = ""):
    category = category.strip()
    if category == "all":
        vehicles = [v async for v in CharacterVehicle.objects.filter(character=ctx.character, rental=True)]
    elif category.isdigit():
        vehicles = [v async for v in CharacterVehicle.objects.filter(character=ctx.character, pk=int(category))]
    else:
        vehicles = await register_player_vehicles(ctx.http_client_mod, ctx.character, ctx.player, active=True)

    if not vehicles:
        await ctx.reply(_("<Title>Removing rentals</>\nUsage: /unrental, /unrental 2345, /unrental all"))
        return

    for v in vehicles:
        if v.rental:
            await despawn_by_tag(ctx.http_client_mod, f"rental-{v.id}")
            v.rental = False
            v.spawn_on_restart = False
            await v.asave()
    await ctx.reply(_("Rentals removed"))


@registry.register(
    "/rental",
    description=gettext_lazy("Mark vehicle as for rental"),
    category="Vehicle Management",
)
async def _relocate_rental_copy(ctx, mod_player) -> bool:
    """Re-run /rental while sitting in a rental COPY (a spawned copy has no
    vehicleId of its own, so register_player_vehicles can't identify it).

    Moves the caller's single rental registration to the copy's current
    position: despawn the tag copy, then place a fresh rental there. Returns
    True when handled (caller's reply already sent).
    """
    try:
        last, decals_data, parts_data = await asyncio.gather(
            get_player_last_vehicle(ctx.http_client_mod, str(ctx.character.guid)),
            get_player_last_vehicle_decals(
                ctx.http_client_mod, str(ctx.character.guid)
            ),
            get_player_last_vehicle_parts(
                ctx.http_client_mod, str(ctx.character.guid), complete=True
            ),
        )
        vehicle = last["vehicle"]
        position = vehicle["position"]
        rotation = vehicle.get("rotation", {})
    except Exception:
        return False

    own_company_guid = None
    if mod_player:
        guid = mod_player.get("OwnCompanyGuid")
        if guid and guid != "0000":
            own_company_guid = guid

    rows = []
    async for v in CharacterVehicle.objects.filter(
        Q(character=ctx.character, rental=True)
        | Q(company_guid=own_company_guid, rental=True)
    ):
        rows.append(v)

    if not rows:
        return False
    if len(rows) > 1:
        # Ambiguous: can't tell which copy they are sitting in.
        await ctx.reply(
            _(
                "<Title>Rental System</>\nYou have multiple rentals. Sit in the "
                "original vehicle and run /rental to move it."
            )
        )
        return True

    v = rows[0]
    # Re-capture the full config, not just the location: the vehicle may
    # have changed between the /rental calls (parts, customization, owner
    # settings, even the model itself).
    vehicle_name = vehicle["fullName"].split(" ")[0].replace("_C", "")
    asset_path = vehicle["classFullName"].split(" ")[1]
    v.config = {
        **v.config,
        "CompanyGuid": vehicle.get("companyGuid"),
        "CompanyName": vehicle.get("companyName", ""),
        "Customization": decals_data.get("customization"),
        "Decal": decals_data.get("decal"),
        "Parts": parts_data.get("parts", []),
        "Location": position,
        "Rotation": rotation,
        "Net_VehicleOwnerSetting": vehicle.get("Net_VehicleOwnerSetting"),
        "VehicleName": vehicle_name,
        "AssetPath": asset_path,
    }
    v.location = Point(
        position["X"], position["Y"], position.get("Z", 0), srid=0
    )
    v.rental = True
    v.spawn_on_restart = True
    await v.asave()

    await despawn_by_tag(ctx.http_client_mod, f"rental-{v.id}")
    try:
        await spawn_registered_vehicle(
            ctx.http_client_mod,
            v,
            tag="rental_vehicles",
            tags=[f"rental-{v.id}"],
            extra_data={"drivable": True},
        )
    except Exception:
        logger.warning(
            "Failed to respawn relocated rental copy for vehicle #%s", v.id,
            exc_info=True,
        )
    await ctx.reply(
        _(
            "<Title>Rental System</>\n#{id} - {name} moved to your current "
            "position."
        ).format(id=v.id, name=v.config["VehicleName"])
    )
    return True


async def cmd_rental(ctx: CommandContext, name: str = ""):
    vehicles = await register_player_vehicles(ctx.http_client_mod, ctx.character, ctx.player, active=True)

    # Company-vehicle ownership proof must come from the MOD player payload:
    # the chat command path carries the normalized game-API player_info,
    # which never includes OwnCompanyGuid (it was read from there before,
    # so company vehicles could never be marked). GuidToString serializes a
    # null guid as the literal "0000".
    own_company_guid = None
    try:
        mod_player = await get_player(ctx.http_client_mod, str(ctx.player.unique_id))
    except Exception:
        logger.debug("Failed to fetch mod player info for /rental", exc_info=True)
        mod_player = None
    if mod_player:
        guid = mod_player.get("OwnCompanyGuid")
        if guid and guid != "0000":
            own_company_guid = guid

    if not vehicles:
        # Register can't identify the vehicle when the player is sitting in a
        # spawned rental COPY (no vehicleId of its own). If they own exactly
        # one rental row, treat their current position as the new spot.
        if await _relocate_rental_copy(ctx, mod_player):
            return
        await ctx.reply(
            _(
                "<Title>Rental System</>\nNo rentable vehicle found. Sit in your vehicle and run /rental."
            )
        )
        return

    vehicles = [
        v
        for v in vehicles
        if v.character_id == ctx.character.id
        or (v.company_guid and v.company_guid == own_company_guid)
    ]

    if not vehicles:
        # A vehicle was registered but it is not the caller's to rent out:
        # a company vehicle driven by a non-owner (employee or other company).
        await ctx.reply(
            _(
                "<Title>Rental System</>\nOnly the company owner can rent out corporation vehicles."
            )
        )
        return

    rental_name = name.strip()[:30]
    for v in vehicles:
        if not v.rental:
            v.rental = True
        # Keep the in-place copy across server restarts: the restart-spawn
        # flow re-materializes rental rows with their rental tag.
        v.spawn_on_restart = True
        if rental_name:
            v.alias = rental_name
        await v.asave()

    # Convert in place like the display flow: despawn the player's current
    # vehicle (the marked one they were sitting in), then place the drivable
    # rental copy at its registered position. Despawn-first also refreshes the
    # copy on re-mark instead of stacking. If there is no current vehicle to
    # despawn (they already exited), skip the placement entirely so the copy
    # never stacks on the parked original.
    despawn_ok = True
    try:
        await despawn_player_vehicle(ctx.http_client_mod, str(ctx.character.guid))
    except Exception:
        logger.warning(
            "Could not despawn %s's vehicle during /rental", ctx.character.name, exc_info=True
        )
        despawn_ok = False

    if despawn_ok:
        for v in vehicles:
            await despawn_by_tag(ctx.http_client_mod, f"rental-{v.id}")
            try:
                await spawn_registered_vehicle(
                    ctx.http_client_mod,
                    v,
                    tag="rental_vehicles",
                    tags=[f"rental-{v.id}"],
                    extra_data={"drivable": True},
                )
            except Exception:
                logger.warning(
                    "Failed to spawn in-place rental copy for vehicle #%s", v.id, exc_info=True
                )

    note = (
        ""
        if despawn_ok
        else "\n\n<Small>Sit in the vehicle and run /rental to convert it in place.</>"
    )
    names = "\n".join(
        [f"<Small>#{v.id} - {v.config['VehicleName']}</>" for v in vehicles if v.rental]
    )
    await ctx.reply(
        _("<Title>Marked as rental</>\nPlayers can /rent these:\n\n{names}{note}").format(
            names=names, note=note
        )
    )


@registry.register(
    "/rent",
    description=gettext_lazy("Rent a vehicle"),
    category="Vehicle Management",
)
async def cmd_rent(ctx: CommandContext, vehicle_id: str = ""):
    if not vehicle_id or not vehicle_id.isdigit():
        vehicles = [
            v
            async for v in CharacterVehicle.objects.select_related("character").filter(
                rental=True
            )
        ]
        if vehicle_id.strip():
            search = vehicle_id.strip().lower()
            vehicles = [
                v
                for v in vehicles
                if search in format_key_string(v.config["VehicleName"]).lower()
            ]

        if not vehicles:
            await ctx.reply(_("<Title>Rentals</>\nNo rentals found."))
            return

        def rental_label(v):
            if v.alias:
                return v.alias
            if company := v.config.get("CompanyName"):
                return company
            if v.character:
                return f"{v.character.name}'s rentals"
            return "Independent"

        vehicles.sort(key=rental_label)

        lines: list[str] = []
        for label, group in itertools.groupby(vehicles, key=rental_label):
            lines.append(f"<Bold>{label}</>")
            for v in group:
                lines.append(f" <Small>#{v.id} - {v.config['VehicleName']}</>")
            lines.append("")

        names = "\n".join(lines)
        await ctx.reply(
            _("<Title>Available Rentals</>\nType /rent [id] to rent.\n\n{names}").format(names=names)
        )
    else:
        try:
            v = await CharacterVehicle.objects.select_related("character").aget(
                pk=vehicle_id, rental=True
            )
            if not ctx.player_info:
                await ctx.reply(_("Player info not found"))
                return
            loc = ctx.player_info["Location"]
            loc["Z"] -= 100
            await spawn_registered_vehicle(
                ctx.http_client_mod,
                v,
                loc,
                driver_guid=ctx.character.guid,
                tags=[ctx.character.name, "rental_vehicles", f"rental-{v.id}"],
            )
            await ctx.reply(
                _("Brought to you by {company}").format(
                    company=v.config.get("CompanyName")
                    or (v.character.name if v.character else "")
                )
            )
        except CharacterVehicle.DoesNotExist:
            await ctx.reply(_("Rental not found"))
