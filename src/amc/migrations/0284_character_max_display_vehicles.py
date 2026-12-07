from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("amc", "0283_discord_chat_message"),
    ]

    operations = [
        migrations.AddField(
            model_name="character",
            name="max_display_vehicles",
            field=models.PositiveIntegerField(
                default=1,
                help_text=(
                    "Maximum number of vehicles this character may keep marked "
                    "as permanent world displays via /display. Raise per "
                    "character to allow more; 0 blocks /display entirely."
                ),
            ),
        ),
    ]
