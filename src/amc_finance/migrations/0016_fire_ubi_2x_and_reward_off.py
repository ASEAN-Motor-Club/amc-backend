from decimal import Decimal

from django.db import migrations, models


def apply_fire_policy(apps, schema_editor):
    """On-duty fire UBI 2x; response reward off until the club re-enables it."""
    BankPolicy = apps.get_model("amc_finance", "BankPolicy")
    BankPolicy.objects.filter(pk=1).update(
        fire_salary_multiplier=Decimal("2.000"),
        fire_reward_per_cell=0,
        fire_reward_floor=0,
        fire_reward_ceiling=0,
    )


def restore_fire_policy(apps, schema_editor):
    BankPolicy = apps.get_model("amc_finance", "BankPolicy")
    BankPolicy.objects.filter(pk=1).update(
        fire_salary_multiplier=Decimal("1.750"),
        fire_reward_per_cell=50,
        fire_reward_floor=4_000,
        fire_reward_ceiling=40_000,
    )


class Migration(migrations.Migration):
    dependencies = [
        ("amc_finance", "0015_fire_weekly_bonus"),
    ]

    operations = [
        migrations.AlterField(
            model_name="bankpolicy",
            name="fire_salary_multiplier",
            field=models.DecimalField(
                decimal_places=3,
                default=Decimal("2.000"),
                help_text="UBI multiplier applied to Fire Department Salary for "
                "on-duty /fireduty players (default 2 = 2x UBI).",
                max_digits=6,
            ),
        ),
        migrations.AlterField(
            model_name="bankpolicy",
            name="fire_reward_per_cell",
            field=models.PositiveIntegerField(
                default=0,
                help_text="Club payout per burning cell of a completed fire "
                "(0 disables the response reward).",
            ),
        ),
        migrations.AlterField(
            model_name="bankpolicy",
            name="fire_reward_floor",
            field=models.PositiveIntegerField(
                default=0,
                help_text="Minimum fire response reward, regardless of size.",
            ),
        ),
        migrations.AlterField(
            model_name="bankpolicy",
            name="fire_reward_ceiling",
            field=models.PositiveIntegerField(
                default=0,
                help_text="Maximum fire response reward for a single fire.",
            ),
        ),
        migrations.RunPython(apply_fire_policy, restore_fire_policy),
    ]
