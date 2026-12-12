from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("amc", "0285_vehicle_types_default_allow_all"),
    ]

    operations = [
        migrations.AddField(
            model_name="worldobject",
            name="pitch",
            field=models.FloatField(
                blank=True, help_text="Rotation in degrees", null=True
            ),
        ),
        migrations.AddField(
            model_name="worldobject",
            name="roll",
            field=models.FloatField(
                blank=True, help_text="Rotation in degrees", null=True
            ),
        ),
        migrations.AddField(
            model_name="worldobject",
            name="scale_x",
            field=models.FloatField(
                blank=True, help_text="Length scale factor", null=True
            ),
        ),
        migrations.AddField(
            model_name="worldobject",
            name="scale_y",
            field=models.FloatField(
                blank=True, help_text="Width scale factor", null=True
            ),
        ),
        migrations.AddField(
            model_name="worldobject",
            name="scale_z",
            field=models.FloatField(
                blank=True, help_text="Height scale factor", null=True
            ),
        ),
    ]
