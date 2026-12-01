from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("amc", "0278_player_login_shields"),
    ]

    operations = [
        # Existing rows predate channel tracking. They are left at the default
        # (0) so the dashboard's public feed only needs one filter; the live
        # ingesters now record the real category.
        migrations.AddField(
            model_name="playerchatlog",
            name="category",
            field=models.SmallIntegerField(db_index=True, default=0),
        ),
        migrations.CreateModel(
            name="ChatTranslation",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("source_hash", models.CharField(db_index=True, max_length=64)),
                ("source_language", models.CharField(blank=True, max_length=16)),
                ("language", models.CharField(max_length=16)),
                ("text", models.TextField()),
                ("model", models.CharField(blank=True, max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("source_hash", "language"),
                        name="chat_translation_unique_source_lang",
                    )
                ],
            },
        ),
    ]
