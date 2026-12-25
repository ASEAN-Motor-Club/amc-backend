from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("amc", "0289_fire_responder_spray_reported"),
    ]

    operations = [
        migrations.AddField(
            model_name="fireincident",
            name="first_source",
            field=models.CharField(default="poll", max_length=16),
        ),
        migrations.AddField(
            model_name="fireincident",
            name="place",
            field=models.CharField(blank=True, default="", max_length=100),
        ),
        migrations.AddField(
            model_name="fireincident",
            name="spotted_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
