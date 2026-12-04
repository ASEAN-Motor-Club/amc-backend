from decimal import Decimal

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("amc_finance", "0012_dashboard_withdrawal"),
    ]

    operations = [
        migrations.AddField(
            model_name="bankpolicy",
            name="fire_salary_multiplier",
            field=models.DecimalField(
                decimal_places=3,
                default=Decimal("1.750"),
                help_text="UBI multiplier applied to Fire Department Salary for "
                "on-duty /fireduty players (default 1.75 = 1.75x UBI; kept below "
                "the gov/police 2x because firefighting already pays in game).",
                max_digits=6,
            ),
        ),
    ]
