from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("amc_finance", "0017_fire_weekly_bonus_rest"),
    ]

    operations = [
        migrations.AddField(
            model_name="bankpolicy",
            name="police_weekly_bonus_1",
            field=models.PositiveIntegerField(
                default=80_000,
                help_text="Weekly bonus for the #1 police responder.",
            ),
        ),
        migrations.AddField(
            model_name="bankpolicy",
            name="police_weekly_bonus_2",
            field=models.PositiveIntegerField(
                default=60_000,
                help_text="Weekly bonus for the #2 police responder.",
            ),
        ),
        migrations.AddField(
            model_name="bankpolicy",
            name="police_weekly_bonus_3",
            field=models.PositiveIntegerField(
                default=40_000,
                help_text="Weekly bonus for the #3 police responder.",
            ),
        ),
        migrations.AddField(
            model_name="bankpolicy",
            name="police_weekly_bonus_rest",
            field=models.PositiveIntegerField(
                default=10_000,
                help_text="Weekly bonus for every other police responder (0 disables).",
            ),
        ),
    ]
