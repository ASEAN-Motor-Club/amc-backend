# House costs for the plots introduced in Motor Town 0.7.21.
# Source: 0.7.21 client pak extraction -> out_house.json (name -> cost).
# Without these rows an in-game rent on the plot is unpriced: the game charges
# the player's wallet and the backend cannot quote or refund the charge.

from django.db import migrations

PLOTS_0721 = [
    ("Ara_02", 200000),
    ("Dasa_01", 150000),
]


def add_plots(apps, schema_editor):
    House = apps.get_model("amc", "House")
    House.objects.bulk_create(
        [House(key=key, cost=cost) for key, cost in PLOTS_0721],
        ignore_conflicts=True,
    )


def remove_plots(apps, schema_editor):
    House = apps.get_model("amc", "House")
    House.objects.filter(key__in=[key for key, _ in PLOTS_0721]).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("amc", "0286_worldobject_transform"),
    ]

    operations = [
        migrations.RunPython(add_plots, remove_plots),
    ]
