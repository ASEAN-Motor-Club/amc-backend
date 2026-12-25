from django.db import migrations, models


def apply_weekly_bonus(apps, schema_editor):
    """Weekly fire bonus: top 3 = 80k/60k/40k, every other responder = 10k."""
    BankPolicy = apps.get_model("amc_finance", "BankPolicy")
    BankPolicy.objects.filter(pk=1).update(
        fire_weekly_bonus_1=80_000,
        fire_weekly_bonus_2=60_000,
        fire_weekly_bonus_3=40_000,
        fire_weekly_bonus_rest=10_000,
    )


def restore_weekly_bonus(apps, schema_editor):
    BankPolicy = apps.get_model("amc_finance", "BankPolicy")
    BankPolicy.objects.filter(pk=1).update(
        fire_weekly_bonus_1=100_000,
        fire_weekly_bonus_2=60_000,
        fire_weekly_bonus_3=40_000,
        fire_weekly_bonus_rest=0,
    )


class Migration(migrations.Migration):
    dependencies = [
        ("amc_finance", "0016_fire_ubi_2x_and_reward_off"),
    ]

    operations = [
        migrations.AlterField(
            model_name="bankpolicy",
            name="fire_weekly_bonus_1",
            field=models.PositiveIntegerField(
                default=80_000,
                help_text="Weekly bonus for the #1 fire responder.",
            ),
        ),
        migrations.AddField(
            model_name="bankpolicy",
            name="fire_weekly_bonus_rest",
            field=models.PositiveIntegerField(
                default=10_000,
                help_text="Weekly bonus for every other fire responder "
                "(0 disables).",
            ),
        ),
        migrations.RunPython(apply_weekly_bonus, restore_weekly_bonus),
    ]
