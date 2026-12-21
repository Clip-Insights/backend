"""Request validation and response payloads for the sync API.

Timestamps cross the wire as integer epoch milliseconds, the unit the
extension already stores (`createdAt`), and are converted exactly (no float
rounding) so last-write-wins comparisons are stable across round trips.
"""
from datetime import UTC, datetime, timedelta

from django.utils.timezone import now
from drf_spectacular.extensions import OpenApiSerializerExtension
from drf_spectacular.utils import PolymorphicProxySerializer, extend_schema_field
from rest_framework import serializers

from core.api_schema import PlainFieldErrorsSerializer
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


# --------------------------------------------------------------------------- #
# Response envelopes for the OpenAPI document only (never used to render bodies)
# --------------------------------------------------------------------------- #
class SyncErrorSerializer(serializers.Serializer):
    """Structured non-quota sync error from sync.services.SyncError."""

    code = serializers.ChoiceField(choices=["sync_error"])
    reason = serializers.CharField()
    message = serializers.CharField()


SyncBadRequestSerializer = PolymorphicProxySerializer(
    component_name="SyncBadRequest",
    serializers=[SyncErrorSerializer, PlainFieldErrorsSerializer],
    resource_type_field_name=None,
)


class SyncStorageSerializer(serializers.Serializer):
    used_space = serializers.FloatField(min_value=0)
    screenshot_space = serializers.IntegerField(min_value=0)
    allowed_space = serializers.IntegerField(min_value=0)
    remaining_space = serializers.FloatField(min_value=0)


class SyncLimitsSerializer(serializers.Serializer):
    max_note_chars = serializers.IntegerField(min_value=0)
    max_notes_per_video = serializers.IntegerField(min_value=0)
    max_screenshots_per_video = serializers.IntegerField(min_value=0)
    max_screenshot_bytes = serializers.IntegerField(min_value=0)


class SyncStatusResponseSerializer(serializers.Serializer):
    mode = serializers.ChoiceField(choices=["enabled", "read_only", "unavailable"])
    plan = serializers.SlugField()
    read_only_since = serializers.DateTimeField(allow_null=True)
    delete_after = serializers.DateTimeField(allow_null=True)
    storage = SyncStorageSerializer()
    limits = SyncLimitsSerializer()


class SyncedNoteSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=[TYPE_NOTE])
    client_id = serializers.UUIDField()
    platform = serializers.ChoiceField(choices=SyncedItem.PLATFORM_CHOICES)
    content_id = serializers.CharField()
    updated_at = serializers.IntegerField(min_value=0)
    deleted = serializers.BooleanField()
    text = serializers.CharField(allow_blank=True)
    video_timestamp = serializers.FloatField(min_value=0)
    created_at = serializers.IntegerField(min_value=0)


class SyncedScreenshotSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=[TYPE_SCREENSHOT])
    client_id = serializers.UUIDField()
    platform = serializers.ChoiceField(choices=SyncedItem.PLATFORM_CHOICES)
    content_id = serializers.CharField()
    updated_at = serializers.IntegerField(min_value=0)
    deleted = serializers.BooleanField()
    video_timestamp = serializers.FloatField(min_value=0)
    width = serializers.IntegerField(min_value=0)
    height = serializers.IntegerField(min_value=0)
    created_at = serializers.IntegerField(min_value=0)
    content_type = serializers.CharField()
    size_bytes = serializers.IntegerField(min_value=0)
    status = serializers.ChoiceField(choices=[Screenshot.STATUS_PENDING, Screenshot.STATUS_COMMITTED])
    image_url = serializers.CharField(allow_null=True)


class SyncedInsightSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=[Insight.KIND_SUMMARY, Insight.KIND_KEYPOINTS])
    client_id = serializers.UUIDField(allow_null=True)
    platform = serializers.ChoiceField(choices=SyncedItem.PLATFORM_CHOICES)
    content_id = serializers.CharField()
    updated_at = serializers.IntegerField(min_value=0)
    deleted = serializers.BooleanField()
    text = serializers.CharField(allow_blank=True)


SyncedItemSerializer = PolymorphicProxySerializer(
    component_name="SyncedItem",
    serializers=[SyncedNoteSerializer, SyncedScreenshotSerializer, SyncedInsightSerializer],
    resource_type_field_name=None,
)


@extend_schema_field(SyncedItemSerializer)
class SyncedItemField(serializers.Field):
    pass


class SyncChangesResponseSerializer(serializers.Serializer):
    items = serializers.ListField(child=SyncedItemField())
    next_cursor = serializers.CharField()
    has_more = serializers.BooleanField()


class SyncContentResponseSerializer(serializers.Serializer):
    items = serializers.ListField(child=SyncedItemField())


class PushAcceptedResultSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=ITEM_TYPES)
    client_id = serializers.UUIDField(allow_null=True)
    content_id = serializers.CharField()
    status = serializers.ChoiceField(choices=["applied", "unchanged", "stale"])
    item = SyncedItemField()


class PushRejectedResultSerializer(serializers.Serializer):
    type = serializers.CharField(allow_null=True)
    client_id = serializers.CharField(allow_null=True)
    content_id = serializers.CharField(allow_null=True)
    status = serializers.ChoiceField(choices=["rejected"])
    reason = serializers.CharField()
    message = serializers.CharField()
    errors = serializers.DictField(required=False)


PushResultSerializer = PolymorphicProxySerializer(
    component_name="PushResult",
    serializers=[PushAcceptedResultSerializer, PushRejectedResultSerializer],
    resource_type_field_name=None,
)


@extend_schema_field(PushResultSerializer)
class PushResultField(serializers.Field):
    pass


class PushResponseSerializer(serializers.Serializer):
    results = serializers.ListField(child=PushResultField())


class ScreenshotUploadHeadersSerializer(serializers.Serializer):
    def get_fields(self):
        return {"Content-Type": serializers.CharField()}


class ScreenshotUploadInstructionSerializer(serializers.Serializer):
    method = serializers.ChoiceField(choices=["PUT"])
    url = serializers.CharField()
    headers = ScreenshotUploadHeadersSerializer()
    expires_in = serializers.IntegerField(min_value=0)


class _NullableUploadInstructionExtension(OpenApiSerializerExtension):
    """OpenAPI 3.0 forbids `nullable` beside `$ref`, so drf-spectacular wraps nullable
    nested serializers in `allOf: [{$ref}]`. OAS30ReadValidator requires the referenced
    component itself to be nullable for `null` to satisfy `allOf`."""

    target_class = "sync.serializers.ScreenshotUploadInstructionSerializer"

    def map_serializer(self, auto_schema, direction):
        schema = auto_schema._map_serializer(self.target, direction, bypass_extensions=True)
        schema["nullable"] = True
        return schema


class ScreenshotUploadURLResponseSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=["upload_required", "already_committed"])
    screenshot = SyncedScreenshotSerializer()
    upload = ScreenshotUploadInstructionSerializer(allow_null=True)


class ScreenshotCommitResponseSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=["committed", "already_committed"])
    screenshot = SyncedScreenshotSerializer()


class ScreenshotImageURLResponseSerializer(serializers.Serializer):
    image_url = serializers.CharField()
    expires_in = serializers.IntegerField(min_value=0)
