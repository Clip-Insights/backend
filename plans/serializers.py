from rest_framework import serializers

from .models import Plan

# Every limit clients need; a single list keeps the public and /me payloads identical.
LIMIT_FIELDS = [
    "daily_summaries",
    "daily_chat_messages",
    "max_chat_query_chars",
    "transcript_token_budget",
    "storage_limit_mb",
    "max_file_size_mb",
    "max_note_chars",
    "max_notes_per_video",
    "max_screenshots_per_video",
    "cloud_sync",
]


class PlanSerializer(serializers.ModelSerializer):
    """Output only. Every field is always emitted, so mark each one required: the OpenAPI
    document would otherwise inherit the model defaults as optional fields."""

    monthly_price_usd = serializers.FloatField()

    class Meta:
        model = Plan
        fields = ["slug", "name", "description", "monthly_price_usd", *LIMIT_FIELDS]
        extra_kwargs = {field: {"required": True} for field in fields}


# Response envelopes for the OpenAPI document. The views build these bodies by hand
# (usage counters keep Python's `+00:00` timestamps), so these never render one.


class PlanListResponseSerializer(serializers.Serializer):
    plans = PlanSerializer(many=True)


class UsageCounterSerializer(serializers.Serializer):
    used = serializers.IntegerField(min_value=0)
    limit = serializers.IntegerField(min_value=0)
    remaining = serializers.IntegerField(min_value=0, help_text="max(0, limit - used)")
    resets_at = serializers.DateTimeField(
        allow_null=True,
        help_text="UTC ISO-8601 (`+00:00`) moment the oldest counted use leaves the rolling "
        "24-hour window; null when nothing is counted.",
    )


class UsageSerializer(serializers.Serializer):
    summary = UsageCounterSerializer()
    chat = UsageCounterSerializer()


class MyPlanResponseSerializer(serializers.Serializer):
    plan = PlanSerializer()
    usage = UsageSerializer()
