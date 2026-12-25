from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("amc_finance", "0014_fire_reward_curve"),
    ]

    operations = [
        migrations.AddField(
            model_name="bankpolicy",
            name="fire_weekly_bonus_1",
            field=models.PositiveIntegerField(
                default=100_000,
                help_text="Weekly bonus for the #1 fire responder.",
            ),
        ),
        migrations.AddField(
            model_name="bankpolicy",
            name="fire_weekly_bonus_2",
            field=models.PositiveIntegerField(
                default=60_000,
                help_text="Weekly bonus for the #2 fire responder.",
            ),
        ),
        migrations.AddField(
            model_name="bankpolicy",
            name="fire_weekly_bonus_3",
            field=models.PositiveIntegerField(
                default=40_000,
                help_text="Weekly bonus for the #3 fire responder.",
            ),
        ),
    ]
