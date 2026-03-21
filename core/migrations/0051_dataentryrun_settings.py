from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0050_dataentrydefinition_description"),
    ]

    operations = [
        migrations.AddField(
            model_name="dataentryrun",
            name="settings",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
