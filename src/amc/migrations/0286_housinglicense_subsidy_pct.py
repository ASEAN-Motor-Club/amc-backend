"""Housing licenses can carry a flat subsidy.

``rebate_pct`` caps how much of the rent the character's own delivery earnings
may offset, so a permit holder with no recent deliveries still pays full rent.
``subsidy_pct`` is a guaranteed percentage off the rent that applies no matter
what the earnings are; the larger of the two rebates wins and the total can
never exceed the rent.

Default 0 keeps every existing licence behaving exactly as before.
"""

import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("amc", "0285_vehicle_types_default_allow_all"),
    ]

    operations = [
        migrations.AddField(
            model_name="housinglicense",
            name="subsidy_pct",
            field=models.DecimalField(
                decimal_places=2,
                default=0,
                max_digits=5,
                validators=[
                    django.core.validators.MinValueValidator(0),
                    django.core.validators.MaxValueValidator(100),
                ],
                help_text=(
                    "Guaranteed rebate percentage (0–100) granted regardless of "
                    "delivery earnings. The larger of this and the earnings-based "
                    "rebate applies."
                ),
            ),
        ),
        migrations.AddConstraint(
            model_name="housinglicense",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("subsidy_pct__gte", 0), ("subsidy_pct__lte", 100)
                ),
                name="housing_license_subsidy_pct_between_0_100",
            ),
        ),
    ]
