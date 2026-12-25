from django.db import migrations, models


# Backfill the coordinate→place lookup from the spotting announcements already in
# ServerLog: the game printed `Near <place>` together with the coordinates. Each
# sample is rounded to whole game units (~1 cm) so repeated announcements dedupe.
SEED_PLACE_SAMPLES_SQL = """
INSERT INTO amc_fireplacesample (place, x, y, z)
SELECT DISTINCT
    substring(text from 'Near (.+?) <mt_link') AS place,
    round(split_part(substring(text from 'value="([^"]+)"'), ',', 1)::numeric, 0)::float8 AS x,
    round(split_part(substring(text from 'value="([^"]+)"'), ',', 2)::numeric, 0)::float8 AS y,
    round(split_part(substring(text from 'value="([^"]+)"'), ',', 3)::numeric, 0)::float8 AS z
FROM amc_serverlog
WHERE text LIKE '%fire has been spotted%'
  AND text ~ 'Near .+ <mt_link'
ON CONFLICT DO NOTHING
"""


class Migration(migrations.Migration):
    dependencies = [
        ("amc", "0292_fire_weekly_responses"),
    ]

    operations = [
        migrations.CreateModel(
            name="FirePlaceSample",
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
                ("place", models.CharField(max_length=100)),
                ("x", models.FloatField()),
                ("y", models.FloatField()),
                ("z", models.FloatField()),
            ],
            options={
                "unique_together": {("place", "x", "y", "z")},
            },
        ),
        migrations.RunSQL(
            SEED_PLACE_SAMPLES_SQL,
            migrations.RunSQL.noop,
        ),
    ]
