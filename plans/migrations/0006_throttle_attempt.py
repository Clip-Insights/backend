"""Add ThrottleAttempt for shared cross-instance security endpoint throttling.

Additive table creation: existing Cloud Run revisions ignore this table, so
this migration is backwards-compatible (I3) and should be applied before
deploying code that reads or writes it.
"""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("plans", "0005_plan_cloud_sync"),
    ]

    operations = [
        migrations.CreateModel(
            name="ThrottleAttempt",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("scope", models.CharField(max_length=64)),
                ("cache_key", models.CharField(max_length=255)),
                ("created_at", models.DateTimeField()),
                ("expires_at", models.DateTimeField()),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["scope", "cache_key", "expires_at"],
                        name="plans_throt_scope_key_exp_idx",
                    ),
                    models.Index(fields=["expires_at"], name="plans_throt_exp_idx"),
                ],
            },
        ),
    ]
