from rest_framework import serializers


class ChatInputSerializer(serializers.Serializer):
    youtube_url = serializers.CharField(required=True)
    query = serializers.CharField(required=True)
    transcription = serializers.CharField(required=False, allow_blank=True)
    chat_history = serializers.ListField(child=serializers.DictField(), required=False, default=list)


class SummaryInputSerializer(serializers.Serializer):
    youtube_url = serializers.CharField(required=True)
    transcription = serializers.CharField(required=True)
    slice_time = serializers.IntegerField(required=False, default=-1)


# Response envelopes for the OpenAPI document only (never used to render bodies).


class SummaryResponseSerializer(serializers.Serializer):
    success = serializers.BooleanField()
    message = serializers.CharField()
    youtube_url = serializers.CharField()
    summary = serializers.CharField(allow_blank=True)
    keypoints = serializers.ListField(child=serializers.CharField())
    slice_time = serializers.IntegerField()


class SummaryInternalErrorSerializer(serializers.Serializer):
    """500 response from SummaryView: `generate_summary` errors include `success` and
    `message`, while uncaught view exceptions return only `error`."""

    error = serializers.CharField()
    success = serializers.BooleanField(required=False)
    message = serializers.CharField(required=False)


class TokenLimitResponseSerializer(serializers.Serializer):
    tokens = serializers.IntegerField(min_value=0)
    charPerToken = serializers.IntegerField(min_value=1)
