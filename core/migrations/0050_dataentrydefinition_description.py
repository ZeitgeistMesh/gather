from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0049_dataentrydefinition_dataentryentry_dataentryfragment_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="dataentrydefinition",
            name="description",
            field=models.TextField(blank=True, default=""),
        ),
    ]
