from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0066_add_user_timezone"),
    ]

    operations = [
        migrations.AddField(
            model_name="userxmppsecuritysettings",
            name="xmpp_login_password_hash",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AddField(
            model_name="userxmppsecuritysettings",
            name="xmpp_login_password_set_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
