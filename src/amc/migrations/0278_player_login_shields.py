from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("amc", "0277_jobpostingconfig_trade_priority"),
    ]

    operations = [
        migrations.AddField(
            model_name="player",
            name="login_shields_used",
            field=models.PositiveIntegerField(default=0),
        ),
    ]
