"""Permanent vehicle displays (``/display``, ``/undisplay``).

A display is a ``CharacterVehicle`` row with ``spawn_on_restart=True`` and
``rental=False``: the post-restart task (``tasks.spawn_display_vehicles``) and
the admin ``/spawn_displays`` command re-materialize it as a non-drivable world
actor at its registered position.

The cap is per CHARACTER (``Character.max_display_vehicles``, default 1), so a
player can keep at most one vehicle on display unless an admin raises the field
on that character. Rental rows also carry ``spawn_on_restart`` but are counted
and cleared by the rental system, never by these commands.
"""

import logging

from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from amc.command_framework import CommandContext, registry
from amc.mod_server import despawn_by_tag, despawn_player_vehicle
from amc.models import CharacterVehicle
from amc.vehicles import register_player_vehicles, spawn_registered_vehicle

logger = logging.getLogger(__name__)

DISPLAY_TAG = "display_vehicles"


def _display_tag(vehicle_id) -> str:
    return f"display-{vehicle_id}"


async def _display_rows(character) -> list[CharacterVehicle]:
    """Every row this character currently keeps on display (rentals excluded)."""
    return [
        v
        async for v in CharacterVehicle.objects.filter(
            character=character,
            spawn_on_restart=True,
            rental=False,
        )
    ]


def _may_display(ctx: CommandContext) -> bool:
    """``/display`` is open to admins and to players flagged ``displayer``
    (livery artists, showcase builds)."""
    if ctx.player_info and ctx.player_info.get("bIsAdmin"):
        return True
    player = getattr(ctx, "player", None)
    return bool(player and getattr(player, "displayer", False))


async def _spawn_display(ctx: CommandContext, vehicle) -> None:
    """Place the non-drivable display actor for ``vehicle`` at its registered
    position, replacing any previous copy of the same row."""
    # ctx.character is the row's owner (cmd_display refuses company rows), so
    # never touch vehicle.character here - a lazy FK read raises in async code.
    tags = [
        _display_tag(vehicle.id),
        DISPLAY_TAG,
        ctx.character.name,
        f"display-{ctx.character.guid}",
    ]
    await despawn_by_tag(ctx.http_client_mod, _display_tag(vehicle.id))
    await spawn_registered_vehicle(
        ctx.http_client_mod,
        vehicle,
        tag=DISPLAY_TAG,
        # Match the post-restart shape (tasks.spawn_display_vehicles): the
        # actor belongs to no real company, carries the owner's display name
        # and is not drivable.
        extra_data={
            "companyGuid": "1" * 32,
            "companyName": f"{ctx.character.name}'s Display",
            "drivable": False,
        },
        tags=tags,
    )


@registry.register(
    "/display",
    description=gettext_lazy("Permanently display a vehicle"),
    category="Vehicle Management",
)
async def cmd_display(ctx: CommandContext):
    if not _may_display(ctx):
        await ctx.reply(
            _(
                "<Title>Display System</>\n"
                "<Small>Displaying vehicles is limited to admins and approved "
                "display artists. Ask an admin if you should have access.</>"
            )
        )
        return

    vehicles = await register_player_vehicles(
        ctx.http_client_mod, ctx.character, ctx.player
    )
    if not vehicles:
        await ctx.reply(
            _(
                "<Title>Display System</>\n"
                "<Small>Sit in the vehicle you want to display, then run "
                "/display.</>"
            )
        )
        return

    vehicle = vehicles[0]

    if vehicle.character_id != ctx.character.id:
        await ctx.reply(
            _(
                "<Title>Display System</>\n"
                "<Small>Only your own vehicles can be put on display. Company "
                "vehicles are shared - sit in a personal vehicle and run "
                "/display.</>"
            )
        )
        return

    if vehicle.rental:
        await ctx.reply(
            _(
                "<Title>Display System</>\n"
                "<Small>This vehicle is marked as a rental. Run /unrental "
                "first.</>"
            )
        )
        return

    limit = max(0, int(ctx.character.max_display_vehicles or 0))
    existing = await _display_rows(ctx.character)
    already = [v for v in existing if v.pk == vehicle.pk]

    if not already and len(existing) >= limit:
        # Plain lines inside the one <Small> block: game popup tags must not
        # nest, so no inner <Small> per row here.
        current = "\n".join(
            f"#{v.id} - {v.config.get('VehicleName', '')}" for v in existing
        )
        await ctx.reply(
            _(
                "<Title>Display limit reached</>\n"
                "<Small>This character can keep {limit} vehicle(s) on display. "
                "Already on display:\n{current}\n\n"
                "Use /undisplay to clear them, or /undisplay [id] for one "
                "vehicle.</>"
            ).format(limit=limit, current=current)
        )
        return

    vehicle.spawn_on_restart = True
    await vehicle.asave(update_fields=["spawn_on_restart"])

    # Convert in place like the rental flow: drop the car they are sitting in,
    # then place the static display where it stood. Skipping the despawn when
    # it fails (no current vehicle) avoids stacking the display on the parked
    # original.
    despawn_ok = True
    try:
        await despawn_player_vehicle(ctx.http_client_mod, str(ctx.character.guid))
    except Exception:
        logger.warning(
            "Could not despawn %s's vehicle during /display",
            ctx.character.name,
            exc_info=True,
        )
        despawn_ok = False

    note = ""
    if despawn_ok:
        try:
            await _spawn_display(ctx, vehicle)
        except Exception:
            logger.warning(
                "Failed to spawn display for vehicle #%s", vehicle.id, exc_info=True
            )
            note = _("\n\n<Small>It will appear the next time the server restarts.</>")
    else:
        note = _(
            "\n\n<Small>Sit in the vehicle and run /display to place it in "
            "place.</>"
        )

    used = len(existing) + (0 if already else 1)
    await ctx.reply(
        _(
            "<Title>Marked as display</>\n"
            "<Small>#{id} - {name} will spawn here whenever the server "
            "restarts.\n\nDisplays used: {used}/{limit}. Use /undisplay to "
            "clear them.</>{note}"
        ).format(
            id=vehicle.id,
            name=vehicle.config.get("VehicleName", ""),
            used=used,
            limit=limit,
            note=note,
        )
    )


@registry.register(
    "/undisplay",
    description=gettext_lazy("Remove displayed vehicles"),
    category="Vehicle Management",
)
async def cmd_undisplay(ctx: CommandContext, vehicle_id: str = ""):
    if not _may_display(ctx):
        await ctx.reply(
            _(
                "<Title>Display System</>\n"
                "<Small>Displaying vehicles is limited to admins and approved "
                "display artists. Ask an admin if you should have access.</>"
            )
        )
        return

    qs = CharacterVehicle.objects.filter(
        character=ctx.character,
        spawn_on_restart=True,
        rental=False,
    )
    vehicle_id = vehicle_id.strip()
    if vehicle_id.isdigit():
        qs = qs.filter(pk=int(vehicle_id))

    rows = [v async for v in qs]
    if not rows:
        await ctx.reply(
            _("<Title>Display System</>\n<Small>No displays to remove.</>")
        )
        return

    cleared = []
    for v in rows:
        try:
            await despawn_by_tag(ctx.http_client_mod, _display_tag(v.id))
        except Exception:
            logger.warning(
                "Failed to despawn display tag for vehicle #%s", v.id, exc_info=True
            )
        v.spawn_on_restart = False
        await v.asave(update_fields=["spawn_on_restart"])
        cleared.append(f"<Small>#{v.id} - {v.config.get('VehicleName', '')}</>")

    await ctx.reply(
        _("<Title>Displays removed</>\n{names}").format(names="\n".join(cleared))
    )
