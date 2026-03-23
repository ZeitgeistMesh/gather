from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0057_usergatewaypro_elitism_tier"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="usergatewayprofile",
            name="elitism_tier",
        ),
    ]
