from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("amc", "0281_dashboard_chat_send"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="serverstatus",
            index=models.Index(
                fields=["-timestamp"], name="amc_serverstatus_ts_desc_idx"
            ),
        ),
    ]
