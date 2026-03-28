from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0062_dataentryentrytag_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="usergatewayprofile",
            name="settings",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
