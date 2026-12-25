from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("amc", "0290_fire_incident_identity"),
    ]

    operations = [
        migrations.AddField(
            model_name="character",
            name="fire_responses",
            field=models.PositiveBigIntegerField(default=0),
        ),
    ]
