from drf_spectacular.extensions import OpenApiSerializerExtension
from rest_framework import serializers


class CheckoutInputSerializer(serializers.Serializer):
    plan_code = serializers.SlugField()
    billing_cycle = serializers.ChoiceField(choices=["monthly", "annual"], default="monthly")


class CatalogEntrySerializer(serializers.Serializer):
    plan_slug = serializers.SlugField()
    monthly_price_usd = serializers.FloatField()
    annual_price_usd = serializers.FloatField()
    paddle_price_id_monthly = serializers.CharField(
        allow_blank=True, help_text="Empty until the plan is synced to Paddle; checkout is then unavailable."
    )
    paddle_price_id_annual = serializers.CharField(
        allow_blank=True, help_text="Empty until the plan is synced to Paddle; checkout is then unavailable."
    )


class BillingCatalogResponseSerializer(serializers.Serializer):
    catalog = CatalogEntrySerializer(many=True)


class SubscriptionStateSerializer(serializers.Serializer):
    plan_slug = serializers.SlugField()
    status = serializers.ChoiceField(choices=["active", "trialing", "past_due", "paused", "canceled"])
    billing_cycle = serializers.ChoiceField(choices=["monthly", "annual"])
    current_period_end = serializers.DateTimeField(allow_null=True)
    cancel_at_period_end = serializers.BooleanField()


class _NullableSubscriptionStateExtension(OpenApiSerializerExtension):
    """As for sync's upload instruction: OpenAPI 3.0 needs the component itself to be nullable."""

    target_class = "billing.serializers.SubscriptionStateSerializer"

    def map_serializer(self, auto_schema, direction):
        schema = auto_schema._map_serializer(self.target, direction, bypass_extensions=True)
        schema["nullable"] = True
        return schema


class SubscriptionResponseSerializer(serializers.Serializer):
    checkout_pending = serializers.BooleanField(help_text="A checkout was started and has not finished or expired.")
    subscription = SubscriptionStateSerializer(allow_null=True)


class CheckoutConfigResponseSerializer(serializers.Serializer):
    checkout_id = serializers.UUIDField()
    environment = serializers.CharField()
    client_token = serializers.CharField(allow_blank=True)
    price_id = serializers.CharField()
    email = serializers.EmailField()
    user_id = serializers.UUIDField()


class CheckoutConflictSerializer(serializers.Serializer):
    code = serializers.ChoiceField(choices=["subscription_active", "checkout_pending"])
    error = serializers.CharField()


class PortalSessionResponseSerializer(serializers.Serializer):
    overview_url = serializers.URLField()
    update_payment_method_url = serializers.URLField()


class WebhookAcceptedSerializer(serializers.Serializer):
    ok = serializers.BooleanField()
