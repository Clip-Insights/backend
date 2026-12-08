"""Add Plan.cloud_sync and turn it on for the paid plans.

Sync of extension notes and screenshots is a paid feature (see
docs/NOTES_SYNC.md); the flag is admin-editable afterwards.
"""
from django.db import migrations, models

CLOUD_SYNC_SLUGS = ["pro", "premium"]


def enable_cloud_sync(apps, schema_editor):
    Plan = apps.get_model("plans", "Plan")
    Plan.objects.filter(slug__in=CLOUD_SYNC_SLUGS).update(cloud_sync=True)


def disable_cloud_sync(apps, schema_editor):
    Plan = apps.get_model("plans", "Plan")
    Plan.objects.update(cloud_sync=False)


class Migration(migrations.Migration):

    dependencies = [
        ("plans", "0004_remove_transcription_limits"),
    ]

    operations = [
        migrations.AddField(
            model_name="plan",
            name="cloud_sync",
            field=models.BooleanField(
                default=False,
                help_text="Sync extension notes, screenshots, summaries and key points to the server",
            ),
        ),
        migrations.RunPython(enable_cloud_sync, disable_cloud_sync),
    ]
