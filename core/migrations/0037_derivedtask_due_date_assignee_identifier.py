from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0036_memoryitem_memorychangerequest_knowledgearticle_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="derivedtask",
            name="due_date",
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="derivedtask",
            name="assignee_identifier",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
    ]
