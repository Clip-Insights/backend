"""Server copies of the extension's study items, for paid-plan sync.

The extension stays local-first: it writes to IndexedDB, then uploads in the
background. Every synced row carries:

- `platform` + `content_id`: what the item belongs to (for YouTube the watch
  URL, the extension's `videoUrl`), so other platforms fit later.
- `client_updated_at`: the client's last-modified clock. Conflicts are
  last-write-wins on this value (see docs/NOTES_SYNC.md).
- `server_updated_at`: when the server last changed the row. It is the
  incremental-pull cursor, never the conflict clock.
- `deleted_at`: tombstone. Deleted rows stay (with their content cleared) so
  other devices learn about the delete on their next pull.
"""
import uuid

from django.conf import settings
from django.db import models
from django.db.models import Sum
from django.utils.timezone import now


class SyncedItem(models.Model):
    PLATFORM_YOUTUBE = "youtube"
    PLATFORM_CHOICES = [(PLATFORM_YOUTUBE, "YouTube")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    platform = models.CharField(max_length=20, choices=PLATFORM_CHOICES, default=PLATFORM_YOUTUBE)
    content_id = models.CharField(max_length=512, help_text="Platform content key; the watch URL for YouTube")
    client_updated_at = models.DateTimeField(help_text="Client clock of the last accepted write (LWW)")
    server_updated_at = models.DateTimeField(default=now, help_text="Pull cursor; set on every server change")
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        abstract = True

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None

    def touch(self) -> None:
        self.server_updated_at = now()


class Note(SyncedItem):
    client_id = models.UUIDField(help_text="Client-generated id; idempotency key per user")
    text = models.TextField(blank=True)
    video_timestamp = models.FloatField(default=0, help_text="Seconds into the content")
    created_at = models.DateTimeField(help_text="Client creation time")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "client_id"], name="sync_note_user_client_id")]
        indexes = [
            models.Index(fields=["user", "server_updated_at", "id"], name="sync_note_cursor"),
            models.Index(fields=["user", "platform", "content_id"], name="sync_note_content"),
        ]

    def __str__(self):
        return f"Note {self.client_id} ({self.user_id})"


class Screenshot(SyncedItem):
    """Metadata row for a screenshot whose JPEG lives in private object storage.

    Created `pending` when an upload URL is issued; becomes `committed` once
    the server has verified the object's size. Only committed (or tombstoned)
    screenshots appear in pulls, and only committed bytes count as used
    storage. Pending rows reserve their declared size against the quota until
    `upload_expires_at`; the cleanup command removes them afterwards.
    """

    STATUS_PENDING = "pending"
    STATUS_COMMITTED = "committed"
    STATUS_CHOICES = [(STATUS_PENDING, "Pending upload"), (STATUS_COMMITTED, "Committed")]

    client_id = models.UUIDField(help_text="Client-generated id; idempotency key per user")
    video_timestamp = models.FloatField(default=0)
    width = models.PositiveIntegerField(default=0)
    height = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(help_text="Client creation time")
    content_type = models.CharField(max_length=50, default="image/jpeg")
    size_bytes = models.BigIntegerField(default=0, help_text="Declared size while pending; verified size once committed")
    storage_key = models.CharField(
        max_length=255, blank=True, help_text="Object key; blank once the object has been deleted"
    )
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING)
    upload_expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "client_id"], name="sync_screenshot_user_client_id")
        ]
        indexes = [
            models.Index(fields=["user", "server_updated_at", "id"], name="sync_screenshot_cursor"),
            models.Index(fields=["user", "platform", "content_id"], name="sync_screenshot_content"),
            models.Index(fields=["status", "upload_expires_at"], name="sync_screenshot_pending"),
        ]

    def __str__(self):
        return f"Screenshot {self.client_id} ({self.user_id})"

    @classmethod
    def committed_bytes(cls, user_id) -> int:
        """Bytes this user's live synced screenshots occupy in storage."""
        return (
            cls.objects.filter(user_id=user_id, status=cls.STATUS_COMMITTED, deleted_at__isnull=True)
            .aggregate(total=Sum("size_bytes"))["total"]
            or 0
        )


class Insight(SyncedItem):
    """One summary or key-points text per content per user.

    Identified by its natural key (user, platform, content_id, kind) rather
    than a client id, because two devices generating a summary for the same
    video must converge on one row.
    """

    KIND_SUMMARY = "summary"
    KIND_KEYPOINTS = "keypoints"
    KIND_CHOICES = [(KIND_SUMMARY, "Summary"), (KIND_KEYPOINTS, "Key points")]

    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    text = models.TextField(blank=True, help_text="Summary text, or the stringified key-points list")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "platform", "content_id", "kind"], name="sync_insight_natural_key"
            )
        ]
        indexes = [models.Index(fields=["user", "server_updated_at", "id"], name="sync_insight_cursor")]

    def __str__(self):
        return f"{self.kind} {self.content_id} ({self.user_id})"


class SyncState(models.Model):
    """Per-user sync bookkeeping: the read-only (downgrade) retention clock.

    `read_only_since` is set when a user who has synced data is no longer on a
    plan with `cloud_sync`, and cleared when they are again. 90 days after it,
    cleanup_sync deletes the user's synced data. See docs/NOTES_SYNC.md.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, primary_key=True, related_name="sync_state"
    )
    read_only_since = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.user_id} read-only since {self.read_only_since}"


class ObjectDeletion(models.Model):
    """Durable queue of storage objects to delete.

    Rows are written in the same transaction that removes the database
    records, so a key is never lost: the delete is attempted right after
    commit, and cleanup_sync retries whatever failed. It has no FK to the
    user on purpose: the user may be gone.
    """

    STORAGE_DOCUMENTS = "documents"  # integrations.registry.get_storage (PDFs)
    STORAGE_PRIVATE = "private"  # integrations.registry.get_private_storage (screenshots)
    STORAGE_CHOICES = [(STORAGE_DOCUMENTS, "Documents"), (STORAGE_PRIVATE, "Private")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    storage = models.CharField(max_length=10, choices=STORAGE_CHOICES)
    key = models.CharField(max_length=1024)
    reason = models.CharField(max_length=40)
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.storage}:{self.key} ({self.reason})"


def live(queryset):
    """Rows that are not tombstoned (and, for screenshots, are committed)."""
    queryset = queryset.filter(deleted_at__isnull=True)
    if queryset.model is Screenshot:
        queryset = queryset.filter(status=Screenshot.STATUS_COMMITTED)
    return queryset


def visible_in_feed(queryset):
    """Rows clients may see in pulls: everything except uploads still pending.

    Screenshot tombstones are stored as committed rows, so they stay visible.
    """
    if queryset.model is Screenshot:
        return queryset.filter(status=Screenshot.STATUS_COMMITTED)
    return queryset
