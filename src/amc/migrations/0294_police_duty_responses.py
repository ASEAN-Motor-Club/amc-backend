from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


class Migration(migrations.Migration):
    dependencies = [
        ("amc", "0293_fire_place_samples"),
    ]

    operations = [
        migrations.AddField(
            model_name="character",
            name="police_responses",
            field=models.PositiveBigIntegerField(default=0),
        ),
        migrations.CreateModel(
            name="PoliceResponse",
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
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("patrol", "Patrol point"),
                            ("pullover", "Pull-over"),
                        ],
                        max_length=16,
                    ),
                ),
                ("patrol_point_id", models.IntegerField(blank=True, null=True)),
                ("source_id", models.BigIntegerField(blank=True, null=True)),
                (
                    "credited_at",
                    models.DateTimeField(default=django.utils.timezone.now),
                ),
                (
                    "character",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="police_response_log",
                        to="amc.character",
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["character", "patrol_point_id", "credited_at"],
                        name="police_resp_point_idx",
                    ),
                    models.Index(
                        fields=["credited_at"], name="police_resp_time_idx"
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="PoliceWeeklyResponse",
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
                ("week_start", models.DateField()),
                ("responses", models.PositiveIntegerField(default=0)),
                (
                    "awarded_rank",
                    models.PositiveSmallIntegerField(blank=True, null=True),
                ),
                ("awarded_amount", models.PositiveBigIntegerField(default=0)),
                (
                    "character",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="police_weekly_responses",
                        to="amc.character",
                    ),
                ),
            ],
            options={
                "unique_together": {("character", "week_start")},
            },
        ),
        migrations.AddIndex(
            model_name="policeweeklyresponse",
            index=models.Index(
                fields=["week_start", "-responses"], name="police_weekly_board_idx"
            ),
        ),
    ]
