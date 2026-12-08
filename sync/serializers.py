"""Request validation and response payloads for the sync API.

Timestamps cross the wire as integer epoch milliseconds, the unit the
extension already stores (`createdAt`), and are converted exactly (no float
rounding) so last-write-wins comparisons are stable across round trips.
"""
from datetime import UTC, datetime, timedelta

from django.utils.timezone import now
from rest_framework import serializers

from plans.models import MB

from .models import Insight, Note, Screenshot, SyncedItem

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
ONE_MS = timedelta(milliseconds=1)

# A client clock this far ahead of the server would win every future conflict.
MAX_CLOCK_SKEW = timedelta(minutes=10)
MAX_INSIGHT_CHARS = 50_000
MAX_SCREENSHOT_BYTES = 5 * MB
MAX_DIMENSION = 10_000
IMAGE_CONTENT_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}

TYPE_NOTE = "note"
TYPE_SCREENSHOT = "screenshot"
ITEM_TYPES = [TYPE_NOTE, TYPE_SCREENSHOT, Insight.KIND_SUMMARY, Insight.KIND_KEYPOINTS]


def to_millis(value: datetime) -> int:
    return (value - EPOCH) // ONE_MS


def from_millis(value: int) -> datetime:
    return EPOCH + timedelta(milliseconds=value)


class EpochMillisField(serializers.Field):
    default_error_messages = {"invalid": "Expected an integer number of milliseconds since the epoch."}

    def to_internal_value(self, data):
        if isinstance(data, bool) or not isinstance(data, (int, float)):
            self.fail("invalid")
        if data < 0 or data > 32503680000000:  # year 3000
            self.fail("invalid")
        return from_millis(int(data))

    def to_representation(self, value):
        return to_millis(value)


class UpdatedAtField(EpochMillisField):
    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        if value > now() + MAX_CLOCK_SKEW:
            raise serializers.ValidationError("updated_at is in the future; check the device clock.")
        return value


class ItemKeySerializer(serializers.Serializer):
    platform = serializers.ChoiceField(choices=SyncedItem.PLATFORM_CHOICES, default=SyncedItem.PLATFORM_YOUTUBE)
    content_id = serializers.CharField(max_length=512, trim_whitespace=False)
    updated_at = UpdatedAtField()
    deleted = serializers.BooleanField(default=False)

    def validate_content_id(self, value):
        if not value.strip():
            raise serializers.ValidationError("content_id cannot be blank.")
        return value


class NoteInSerializer(ItemKeySerializer):
    client_id = serializers.UUIDField()
    # Length against the plan's max_note_chars is checked in services, where
    # the plan is known, so it reports a plan-limit reason.
    text = serializers.CharField(allow_blank=True, trim_whitespace=False, default="", max_length=MAX_INSIGHT_CHARS)
    video_timestamp = serializers.FloatField(min_value=0, default=0)
    created_at = EpochMillisField(required=False)

    def validate(self, attrs):
        attrs.setdefault("created_at", attrs["updated_at"])
        return attrs


class InsightInSerializer(ItemKeySerializer):
    text = serializers.CharField(allow_blank=True, trim_whitespace=False, default="", max_length=MAX_INSIGHT_CHARS)


class ScreenshotDeleteSerializer(ItemKeySerializer):
    """Screenshots are immutable; the only push for one is its delete."""

    client_id = serializers.UUIDField()

    def validate_deleted(self, value):
        if not value:
            raise serializers.ValidationError(
                "Screenshots are created through screenshots/upload-url/ and screenshots/commit/."
            )
        return value


PUSH_SERIALIZERS = {
    TYPE_NOTE: NoteInSerializer,
    TYPE_SCREENSHOT: ScreenshotDeleteSerializer,
    Insight.KIND_SUMMARY: InsightInSerializer,
    Insight.KIND_KEYPOINTS: InsightInSerializer,
}


class PushSerializer(serializers.Serializer):
    items = serializers.ListField(child=serializers.DictField(), allow_empty=False, max_length=100)


class UploadRequestSerializer(serializers.Serializer):
    client_id = serializers.UUIDField()
    platform = serializers.ChoiceField(choices=SyncedItem.PLATFORM_CHOICES, default=SyncedItem.PLATFORM_YOUTUBE)
    content_id = serializers.CharField(max_length=512, trim_whitespace=False)
    video_timestamp = serializers.FloatField(min_value=0, default=0)
    width = serializers.IntegerField(min_value=1, max_value=MAX_DIMENSION)
    height = serializers.IntegerField(min_value=1, max_value=MAX_DIMENSION)
    created_at = EpochMillisField()
    updated_at = UpdatedAtField(required=False)
    content_type = serializers.ChoiceField(choices=sorted(IMAGE_CONTENT_TYPES), default="image/jpeg")
    size_bytes = serializers.IntegerField(min_value=1)

    def validate_content_id(self, value):
        if not value.strip():
            raise serializers.ValidationError("content_id cannot be blank.")
        return value

    def validate(self, attrs):
        attrs.setdefault("updated_at", attrs["created_at"])
        return attrs


class CommitSerializer(serializers.Serializer):
    client_id = serializers.UUIDField()


class ContentQuerySerializer(serializers.Serializer):
    platform = serializers.ChoiceField(choices=SyncedItem.PLATFORM_CHOICES, default=SyncedItem.PLATFORM_YOUTUBE)
    content_id = serializers.CharField(max_length=512, trim_whitespace=False)


class ChangesQuerySerializer(serializers.Serializer):
    since = serializers.CharField(required=False, allow_blank=True, max_length=200)
    limit = serializers.IntegerField(min_value=1, max_value=500, default=200)


# --------------------------------------------------------------------------- #
# Response payloads
# --------------------------------------------------------------------------- #
def _base(obj: SyncedItem) -> dict:
    return {
        "platform": obj.platform,
        "content_id": obj.content_id,
        "updated_at": to_millis(obj.client_updated_at),
        "deleted": obj.is_deleted,
    }


def item_payload(obj, image_url: str | None = None) -> dict:
    """Wire form of a synced row. `image_url` is a presigned GET (screenshots)."""
    if isinstance(obj, Note):
        return {
            "type": TYPE_NOTE,
            "client_id": str(obj.client_id),
            **_base(obj),
            "text": obj.text,
            "video_timestamp": obj.video_timestamp,
            "created_at": to_millis(obj.created_at),
        }
    if isinstance(obj, Screenshot):
        return {
            "type": TYPE_SCREENSHOT,
            "client_id": str(obj.client_id),
            **_base(obj),
            "video_timestamp": obj.video_timestamp,
            "width": obj.width,
            "height": obj.height,
            "created_at": to_millis(obj.created_at),
            "content_type": obj.content_type,
            "size_bytes": obj.size_bytes,
            "status": obj.status,
            "image_url": image_url,
        }
    return {"type": obj.kind, "client_id": None, **_base(obj), "text": obj.text}
