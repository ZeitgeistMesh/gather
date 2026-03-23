from __future__ import annotations

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0056_usergatewaypro"),
    ]

    operations = [
        migrations.AddField(
            model_name="usergatewayprofile",
            name="elitism_tier",
            field=models.IntegerField(
                default=0,
                choices=[
                    (0, "Off — normal verbosity"),
                    (1, "Tier 1 — values only"),
                    (2, "Tier 2 — values and errors"),
                    (3, "Tier 3 — values, errors, and persist confirmations"),
                ],
                help_text=(
                    "Controls how terse gateway feedback is. "
                    "0 = normal; 1 = values only (dot for all else); "
                    "2 = values + errors; 3 = values + errors + persist confirmations."
                ),
            ),
        ),
    ]
