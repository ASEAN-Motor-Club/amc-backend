import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("amc", "0287_add_house_plots_0721"),
    ]

    operations = [
        migrations.AddField(
            model_name="character",
            name="fire_cells_extinguished",
            field=models.PositiveBigIntegerField(default=0),
        ),
        migrations.CreateModel(
            name="FireDutySession",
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
                ("started_at", models.DateTimeField(auto_now_add=True)),
                ("ended_at", models.DateTimeField(blank=True, null=True)),
                (
                    "character",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="fire_duty_sessions",
                        to="amc.character",
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["character", "ended_at"], name="fire_duty_char_idx"
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="FireIncident",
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
                ("fire_id", models.BigIntegerField(db_index=True)),
                ("x", models.FloatField()),
                ("y", models.FloatField()),
                ("z", models.FloatField()),
                ("peak_cells", models.PositiveIntegerField(default=0)),
                ("first_seen", models.DateTimeField()),
                ("last_seen", models.DateTimeField()),
                ("closed_at", models.DateTimeField(blank=True, null=True)),
                (
                    "closed_reason",
                    models.CharField(blank=True, default="", max_length=16),
                ),
                ("reward_total", models.PositiveBigIntegerField(default=0)),
            ],
            options={
                "indexes": [
                    models.Index(fields=["closed_at"], name="fire_incident_closed_idx")
                ],
            },
        ),
        migrations.CreateModel(
            name="FireIncidentResponder",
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
                ("first_seen", models.DateTimeField()),
                ("last_seen", models.DateTimeField()),
                ("rewarded", models.BooleanField(default=False)),
                ("declared", models.BooleanField(default=False)),
                ("observed", models.BooleanField(default=False)),
                (
                    "character",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="fire_incident_responses",
                        to="amc.character",
                    ),
                ),
                (
                    "incident",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="responders",
                        to="amc.fireincident",
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["character", "rewarded"],
                        name="fire_response_char_idx",
                    )
                ],
                "unique_together": {("incident", "character")},
            },
        ),
    ]
