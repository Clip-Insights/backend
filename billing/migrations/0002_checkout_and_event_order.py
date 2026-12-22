import uuid

from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("billing", "0001_initial"),
        ("plans", "0005_plan_cloud_sync"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.CreateModel(
            name="CheckoutLease",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("user", models.OneToOneField(on_delete=models.CASCADE, to=settings.AUTH_USER_MODEL)),
                ("expires_at", models.DateTimeField()),
            ],
        ),
        migrations.CreateModel(
            name="SubscriptionEvent",
            fields=[
                ("event_id", models.CharField(max_length=64, primary_key=True, serialize=False)),
                ("user", models.ForeignKey(on_delete=models.CASCADE, to=settings.AUTH_USER_MODEL)),
                ("subscription_id", models.CharField(max_length=64)),
                ("occurred_at", models.DateTimeField()),
                ("status", models.CharField(choices=[
                    ("active", "Active"), ("trialing", "Trialing"), ("past_due", "Past due"),
                    ("paused", "Paused"), ("canceled", "Canceled"),
                ], max_length=16)),
                ("price_id", models.CharField(blank=True, default="", max_length=64)),
                ("plan", models.ForeignKey(null=True, on_delete=models.PROTECT, related_name="+", to="plans.plan")),
                ("billing_cycle", models.CharField(
                    blank=True, choices=[("monthly", "Monthly"), ("annual", "Annual")], default="", max_length=8)),
                ("customer_id", models.CharField(blank=True, default="", max_length=64)),
                ("current_period_end", models.DateTimeField(null=True)),
                ("cancel_at_period_end", models.BooleanField(default=False)),
            ],
        ),
    ]
