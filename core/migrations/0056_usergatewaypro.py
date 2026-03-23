from __future__ import annotations

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0055_add_session_log_entry_type"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="UserGatewayProfile",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("elitist_mode", models.BooleanField(default=False, help_text="When enabled, all gateway feedback is reduced to a single dot. Gatherer descriptions still appear. You know what you are doing.")),
                ("show_expert_tips", models.BooleanField(default=True, help_text="Show extended tips in gateway responses until you have built up experience.")),
                ("expertise_score", models.FloatField(default=0.0, help_text="Internal score tracking gateway command proficiency. Drives help verbosity.")),
                ("help_boost_until", models.DateTimeField(blank=True, help_text="Timestamp until which full help is shown (set by .help invocations).", null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("user", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name="gateway_profile", to=settings.AUTH_USER_MODEL)),
            ],
            options={"verbose_name": "user gateway profile", "verbose_name_plural": "user gateway profiles"},
        ),
    ]
