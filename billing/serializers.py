from rest_framework import serializers


class CheckoutInputSerializer(serializers.Serializer):
    plan_code = serializers.SlugField()  # plans.Plan.slug
    billing_cycle = serializers.ChoiceField(choices=["monthly", "annual"], default="monthly")



# Response envelope for the OpenAPI document; BillingCatalogView builds the body by hand.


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
