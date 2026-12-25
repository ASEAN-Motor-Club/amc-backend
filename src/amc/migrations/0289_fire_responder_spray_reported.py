from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("amc", "0288_fire_department"),
    ]

    operations = [
        migrations.AddField(
            model_name="fireincidentresponder",
            name="spray_reported",
            field=models.BooleanField(
                default=False,
                help_text="The game listed this character in the fire's "
                "extinguishing_players (exact spray attribution).",
            ),
        ),
    ]
