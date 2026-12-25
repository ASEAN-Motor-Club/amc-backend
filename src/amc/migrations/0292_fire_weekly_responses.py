from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("amc", "0291_fire_responses_counter"),
    ]

    operations = [
        migrations.CreateModel(
            name="FireWeeklyResponse",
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
                ("cells", models.PositiveBigIntegerField(default=0)),
                (
                    "awarded_rank",
                    models.PositiveSmallIntegerField(blank=True, null=True),
                ),
                ("awarded_amount", models.PositiveBigIntegerField(default=0)),
                (
                    "character",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="fire_weekly_responses",
                        to="amc.character",
                    ),
                ),
            ],
            options={
                "unique_together": {("character", "week_start")},
            },
        ),
        migrations.AddIndex(
            model_name="fireweeklyresponse",
            index=models.Index(
                fields=["week_start", "-responses"], name="fire_weekly_board_idx"
            ),
        ),
    ]
