"""Empty allowed_vehicle_types means "no restriction" (Yuuka 2026-12-08).

The old default was ``["Small", "Pickup"]`` for both ``TTClass`` and
``ScheduledEvent``, which DQ'd every modded vehicle at the start line: modded
vehicles carry no ``vehicle_type`` in their data table, so the type lookup
returned ``None`` and failed closed.

New rule: an empty list allows every vehicle type and skips the check
entirely.  Set a list to restrict.

This migration only rewrites rows that still carry EXACTLY the old default.
Deliberate restrictions (e.g. a bus-only or truck-only override) are left
alone.
"""

import amc.models
import django.contrib.postgres.fields
from django.db import migrations, models

OLD_DEFAULT = ["Small", "Pickup"]


def clear_seeded_vehicle_type_defaults(apps, schema_editor):
    ScheduledEvent = apps.get_model("amc", "ScheduledEvent")
    TTClass = apps.get_model("amc", "TTClass")
    for model in (ScheduledEvent, TTClass):
        model.objects.filter(allowed_vehicle_types=OLD_DEFAULT).update(
            allowed_vehicle_types=[]
        )


class Migration(migrations.Migration):
    dependencies = [
        ("amc", "0284_character_max_display_vehicles"),
    ]

    operations = [
        migrations.AlterField(
            model_name="ttclass",
            name="allowed_vehicle_types",
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.CharField(max_length=32),
                blank=True,
                default=amc.models._default_underground_vehicle_types,
                help_text=(
                    "Vehicle types allowed in races of this class. Values are "
                    "gamedata vehicle_type strings (Small, Pickup, Truck, "
                    "SemiTractor, SemiTrailer, Bus, SmallTrailer, Bike, Kart, "
                    "HeavyMachinery, Racecar, Motorhome). Empty = no "
                    "restriction (every vehicle type allowed). When set, "
                    "fail-closed: an unmapped vehicle type is a violation."
                ),
                size=None,
            ),
        ),
        migrations.AlterField(
            model_name="scheduledevent",
            name="allowed_vehicle_types",
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.CharField(max_length=32),
                blank=True,
                default=amc.models._default_underground_vehicle_types,
                help_text=(
                    "Allowed vehicle types. Empty = no restriction (every "
                    "vehicle type allowed, including modded vehicles with no "
                    "vehicle_type); otherwise this list overrides the pinned "
                    "HP class's list."
                ),
                null=True,
                size=None,
            ),
        ),
        migrations.RunPython(
            clear_seeded_vehicle_type_defaults,
            migrations.RunPython.noop,
        ),
    ]
