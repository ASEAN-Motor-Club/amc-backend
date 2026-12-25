from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("amc_finance", "0013_fire_salary_multiplier"),
    ]

    operations = [
        migrations.AddField(
            model_name="bankpolicy",
            name="fire_reward_per_cell",
            field=models.PositiveIntegerField(
                default=50,
                help_text="Club payout per burning cell of a completed fire.",
            ),
        ),
        migrations.AddField(
            model_name="bankpolicy",
            name="fire_reward_floor",
            field=models.PositiveIntegerField(
                default=4_000,
                help_text="Minimum fire response reward, regardless of size.",
            ),
        ),
        migrations.AddField(
            model_name="bankpolicy",
            name="fire_reward_ceiling",
            field=models.PositiveIntegerField(
                default=40_000,
                help_text="Maximum fire response reward for a single fire.",
            ),
        ),
    ]
