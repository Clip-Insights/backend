"""Sync rules: plan gating, quota, last-write-wins, tombstones, pull cursor.

See docs/NOTES_SYNC.md for the contract these functions implement.
"""
import base64
import binascii
import logging
import uuid
from datetime import datetime, timedelta

from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.utils.timezone import now
from rest_framework import status
from rest_framework.exceptions import APIException

from files.utils import storage_info
from integrations.registry import get_private_storage
from plans.models import Plan, UserPlan
from plans.services import LimitExceeded, get_plan_for, lock_user_storage
from utils.db import run_in_atomic_with_retry

from .deletions import (
    REASON_READ_ONLY_EXPIRED,
    REASON_SCREENSHOT_DELETED,
    REASON_UPLOAD_ABANDONED,
    drain_object_deletions,
    queue_object_deletions,
)
from .models import Insight, Note, ObjectDeletion, Screenshot, SyncState, live, visible_in_feed
from .serializers import MAX_SCREENSHOT_BYTES, TYPE_NOTE, TYPE_SCREENSHOT, item_payload

logger = logging.getLogger(__name__)

# Gating is the admin-editable Plan.cloud_sync flag (True for pro and premium).
MODE_ENABLED = "enabled"  # plan has cloud_sync: read and write
MODE_READ_ONLY = "read_only"  # no cloud_sync, but retained server data: read, export, delete
MODE_UNAVAILABLE = "unavailable"  # no cloud_sync and nothing stored

# How long synced data is kept after a user loses cloud_sync (downgrade or
# expiry) before cleanup_sync deletes it. Re-upgrading in time stops the clock.
READ_ONLY_RETENTION = timedelta(days=90)

UPLOAD_URL_TTL = timedelta(minutes=10)
DOWNLOAD_URL_TTL = timedelta(minutes=15)
# Pending uploads keep their quota reservation until upload_expires_at; the
# cleanup command waits this much longer so an in-flight commit is not raced.
PENDING_UPLOAD_GRACE = timedelta(hours=1)
TOMBSTONE_RETENTION = timedelta(days=90)
# Rows written within this window may still be joined by slower concurrent
# transactions with earlier timestamps, so the final cursor of a pull stays
# behind it. Clients re-receive those few rows; applying them is idempotent.
FEED_SETTLE = timedelta(seconds=10)

SYNC_MODELS = (Note, Screenshot, Insight)
ZERO_UUID = uuid.UUID(int=0)

STATUS_APPLIED = "applied"
STATUS_UNCHANGED = "unchanged"
STATUS_STALE = "stale"
STATUS_REJECTED = "rejected"


class SyncError(APIException):
    """Structured non-quota error: same `code/reason/message` shape as LimitExceeded."""

    def __init__(self, reason: str, message: str, status_code: int):
        self.status_code = status_code
        super().__init__(detail={"code": "sync_error", "reason": reason, "message": message})


class ItemRejected(Exception):
    """A single pushed item cannot be applied; the rest of the batch continues."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason
        self.message = message


# --------------------------------------------------------------------------- #
# Plan gating
# --------------------------------------------------------------------------- #
def has_retained_data(user) -> bool:
    return any(live(model.objects.filter(user=user)).exists() for model in SYNC_MODELS)


def _cloud_sync_lapsed_at(user) -> datetime:
    """Best known moment the user stopped having cloud_sync.

    When an expired entitlement is the cause, that is its expiry time; any
    other change (webhook downgrade, admin edit, plan flag turned off) is
    noticed when it happens, so "now" is accurate to within the sweep period.
    """
    user_plan = UserPlan.objects.filter(user=user).select_related("plan").first()
    if user_plan and user_plan.plan.cloud_sync and user_plan.expires_at and user_plan.expires_at <= now():
        return user_plan.expires_at
    return now()


def read_only_clock(user, plan: Plan, persist: bool = True) -> datetime | None:
    """Return `read_only_since` after reconciling it with the effective plan.

    Set when the user has live synced data but `plan` lacks cloud_sync;
    cleared when the plan has cloud_sync again or no data is left. Called on
    every sync request, whenever a UserPlan is saved (signals.py) and by the
    cleanup_sync sweep, so expiry-driven downgrades without any save are
    still caught.
    """
    state = SyncState.objects.filter(user=user).first()
    since = state.read_only_since if state else None
    if plan.cloud_sync or not has_retained_data(user):
        if since and persist:
            SyncState.objects.filter(user=user).update(read_only_since=None, updated_at=now())
        return None
    if since is None:
        since = _cloud_sync_lapsed_at(user)
        if persist:
            SyncState.objects.update_or_create(user=user, defaults={"read_only_since": since})
    return since


def sync_mode(user, plan: Plan | None = None) -> str:
    plan = plan or get_plan_for(user)
    since = read_only_clock(user, plan)
    if plan.cloud_sync:
        return MODE_ENABLED
    return MODE_READ_ONLY if since else MODE_UNAVAILABLE


def _not_available() -> LimitExceeded:
    return LimitExceeded(
        reason="sync_not_available",
        message="Cloud sync is included with paid plans. "
        "Upgrade to keep your notes and screenshots across devices.",
    )


def _read_only_message() -> str:
    return (
        "Your plan no longer includes cloud sync. Your synced items are kept for 90 days, and you "
        "can still view, export or delete them. Upgrade to sync new changes."
    )


def require_mode(user, *, write: bool) -> tuple[Plan, str]:
    """Return (plan, mode) or raise the structured 429 clients already handle."""
    plan = get_plan_for(user)
    mode = sync_mode(user, plan)
    if mode == MODE_UNAVAILABLE:
        raise _not_available()
    if write and mode != MODE_ENABLED:
        raise LimitExceeded(reason="sync_read_only", message=_read_only_message())
    return plan, mode


# --------------------------------------------------------------------------- #
# Quota
# --------------------------------------------------------------------------- #
def pending_reserved_bytes(user, exclude_id=None) -> int:
    queryset = Screenshot.objects.filter(
        user=user,
        status=Screenshot.STATUS_PENDING,
        deleted_at__isnull=True,
        upload_expires_at__gt=now(),
    )
    if exclude_id is not None:
        queryset = queryset.exclude(id=exclude_id)
    return queryset.aggregate(total=Sum("size_bytes"))["total"] or 0


def _storage_full(plan: Plan) -> LimitExceeded:
    # Same reason and wording as the PDF upload path in files/views.py.
    return LimitExceeded(
        reason="storage_limit",
        message=f"You have used your {plan.storage_limit_mb} MB of storage. "
        "Delete some files or upgrade your plan.",
    )


def max_screenshot_bytes(plan: Plan) -> int:
    return min(MAX_SCREENSHOT_BYTES, plan.max_file_size_bytes)


# --------------------------------------------------------------------------- #
# Push: last-write-wins upserts and tombstones
# --------------------------------------------------------------------------- #
def _check_note_limits(user, plan: Plan, data: dict, existing: Note | None) -> None:
    if len(data["text"]) > plan.max_note_chars:
        raise ItemRejected("note_too_long", f"Notes on your plan can be up to {plan.max_note_chars} characters.")
    becoming_live = existing is None or existing.is_deleted
    if becoming_live:
        count = live(Note.objects.filter(user=user, platform=data["platform"], content_id=data["content_id"])).count()
        if count >= plan.max_notes_per_video:
            raise ItemRejected(
                "notes_per_video_limit",
                f"Your plan allows {plan.max_notes_per_video} notes per video.",
            )


def _check_same_content(existing, data: dict) -> None:
    if existing.platform != data["platform"] or existing.content_id != data["content_id"]:
        raise ItemRejected("content_mismatch", "An item cannot move to different content.")


def _lww_outcome(existing, data: dict, fields: tuple[str, ...]) -> str | None:
    """None when the incoming write wins; otherwise the no-op status to report."""
    if data["updated_at"] > existing.client_updated_at:
        return None
    same = existing.is_deleted == data["deleted"] and all(getattr(existing, f) == data[f] for f in fields)
    return STATUS_UNCHANGED if same else STATUS_STALE


def _apply_note(user, plan: Plan, data: dict) -> tuple[str, Note]:
    note = Note.objects.select_for_update().filter(user=user, client_id=data["client_id"]).first()
    if note is not None:
        _check_same_content(note, data)
        fields = () if data["deleted"] else ("text", "video_timestamp")
        outcome = _lww_outcome(note, data, fields)
        if outcome:
            return outcome, note
    if not data["deleted"]:
        _check_note_limits(user, plan, data, note)

    if note is None:
        # A delete for a note the server never saw still leaves a tombstone,
        # so a stale create arriving later loses the LWW comparison.
        note = Note(user=user, client_id=data["client_id"], platform=data["platform"], content_id=data["content_id"])
        note.created_at = data["created_at"]
    if data["deleted"]:
        note.text = ""  # tombstones keep no content
        note.deleted_at = note.deleted_at or now()
    else:
        note.text = data["text"]
        note.video_timestamp = data["video_timestamp"]
        note.deleted_at = None
    note.client_updated_at = data["updated_at"]
    note.touch()
    note.save()
    return STATUS_APPLIED, note


def _apply_insight(user, plan: Plan, kind: str, data: dict) -> tuple[str, Insight]:
    key = {"user": user, "platform": data["platform"], "content_id": data["content_id"], "kind": kind}
    insight = Insight.objects.select_for_update().filter(**key).first()
    if insight is not None:
        outcome = _lww_outcome(insight, data, () if data["deleted"] else ("text",))
        if outcome:
            return outcome, insight
    else:
        insight = Insight(**key)
    # Unlike screenshots, a newer write revives a deleted insight: regenerating
    # a summary after clearing it must sync.
    insight.text = "" if data["deleted"] else data["text"]
    insight.deleted_at = (insight.deleted_at or now()) if data["deleted"] else None
    insight.client_updated_at = data["updated_at"]
    insight.touch()
    insight.save()
    return STATUS_APPLIED, insight


def _tombstone_screenshot(screenshot: Screenshot, updated_at: datetime) -> None:
    # The bytes are deleted through the durable queue once this commits.
    queue_object_deletions(ObjectDeletion.STORAGE_PRIVATE, [screenshot.storage_key], REASON_SCREENSHOT_DELETED)
    screenshot.storage_key = ""
    screenshot.deleted_at = now()
    screenshot.status = Screenshot.STATUS_COMMITTED  # tombstones must reach the feed
    screenshot.upload_expires_at = None
    screenshot.client_updated_at = max(screenshot.client_updated_at, updated_at)
    screenshot.touch()
    screenshot.save()


def _apply_screenshot_delete(user, plan: Plan, data: dict) -> tuple[str, Screenshot]:
    # Screenshots are immutable, so there is no newer edit a delete could
    # overwrite: a delete always wins and the tombstone is final.
    screenshot = Screenshot.objects.select_for_update().filter(user=user, client_id=data["client_id"]).first()
    if screenshot is not None:
        _check_same_content(screenshot, data)
        if screenshot.is_deleted:
            return STATUS_UNCHANGED, screenshot
    else:
        screenshot = Screenshot(
            user=user,
            client_id=data["client_id"],
            platform=data["platform"],
            content_id=data["content_id"],
            created_at=data["updated_at"],
            client_updated_at=data["updated_at"],
        )
    _tombstone_screenshot(screenshot, data["updated_at"])
    return STATUS_APPLIED, screenshot


def apply_push_item(user, plan: Plan, mode: str, item_type: str, data: dict) -> tuple[str, object]:
    """Apply one validated item atomically. Raises ItemRejected."""
    if mode != MODE_ENABLED and not data["deleted"]:
        raise ItemRejected("sync_read_only", _read_only_message())

    for attempt in range(2):
        try:
            with transaction.atomic():
                if item_type == TYPE_NOTE:
                    return _apply_note(user, plan, data)
                if item_type == TYPE_SCREENSHOT:
                    return _apply_screenshot_delete(user, plan, data)
                return _apply_insight(user, plan, item_type, data)
        except IntegrityError:
            # Two requests created the same row concurrently; the retry finds
            # the winner's row and applies last-write-wins against it.
            if attempt:
                raise
    raise AssertionError("unreachable")


# --------------------------------------------------------------------------- #
# Screenshot upload: request URL -> client PUTs to bucket -> commit
# --------------------------------------------------------------------------- #
def screenshot_key(user, client_id) -> str:
    # Stable per screenshot (no extension), so a retried request with another
    # content type overwrites the same object instead of orphaning one.
    return f"sync/{user.id}/screenshots/{client_id}"


def request_screenshot_upload(user, data: dict) -> dict:
    plan, _ = require_mode(user, write=True)
    limit = max_screenshot_bytes(plan)
    if data["size_bytes"] > limit:
        raise LimitExceeded(
            reason="max_file_size",
            message=f"This screenshot exceeds the {limit // (1024 * 1024)} MB per-screenshot limit.",
        )

    def _reserve() -> tuple[bool, Screenshot]:
        lock_user_storage(user)
        screenshot = (
            Screenshot.objects.select_for_update().filter(user=user, client_id=data["client_id"]).first()
        )
        if screenshot is not None:
            _check_upload_target(screenshot, data)
            if screenshot.status == Screenshot.STATUS_COMMITTED:
                return True, screenshot

        others = Screenshot.objects.filter(
            user=user, platform=data["platform"], content_id=data["content_id"], deleted_at__isnull=True
        ).filter(Q(status=Screenshot.STATUS_COMMITTED) | Q(upload_expires_at__gt=now()))
        if screenshot is not None:
            others = others.exclude(id=screenshot.id)
        if others.count() >= plan.max_screenshots_per_video:
            raise LimitExceeded(
                reason="screenshots_per_video_limit",
                message=f"Your plan allows {plan.max_screenshots_per_video} screenshots per video.",
            )

        available = storage_info(user)["remaining_space"] - pending_reserved_bytes(
            user, exclude_id=screenshot.id if screenshot else None
        )
        if data["size_bytes"] > available:
            raise _storage_full(plan)

        if screenshot is None:
            screenshot = Screenshot(user=user, client_id=data["client_id"])
        screenshot.platform = data["platform"]
        screenshot.content_id = data["content_id"]
        screenshot.video_timestamp = data["video_timestamp"]
        screenshot.width = data["width"]
        screenshot.height = data["height"]
        screenshot.created_at = data["created_at"]
        screenshot.client_updated_at = data["updated_at"]
        screenshot.content_type = data["content_type"]
        screenshot.size_bytes = data["size_bytes"]
        screenshot.storage_key = screenshot_key(user, data["client_id"])
        screenshot.status = Screenshot.STATUS_PENDING
        screenshot.upload_expires_at = now() + UPLOAD_URL_TTL
        screenshot.touch()
        screenshot.save()
        return False, screenshot

    already_committed, screenshot = run_in_atomic_with_retry(_reserve)
    if already_committed:
        return {"status": "already_committed", "screenshot": screenshot, "upload": None}

    ttl = int(UPLOAD_URL_TTL.total_seconds())
    url = get_private_storage().presigned_put_url(screenshot.storage_key, screenshot.content_type, ttl)
    return {
        "status": "upload_required",
        "screenshot": screenshot,
        "upload": {
            "method": "PUT",
            "url": url,
            "headers": {"Content-Type": screenshot.content_type},
            "expires_in": ttl,
        },
    }


def _check_upload_target(screenshot: Screenshot, data: dict) -> None:
    if screenshot.is_deleted:
        raise SyncError("screenshot_deleted", "This screenshot was deleted.", status.HTTP_409_CONFLICT)
    if screenshot.platform != data["platform"] or screenshot.content_id != data["content_id"]:
        raise SyncError("content_mismatch", "An item cannot move to different content.", status.HTTP_409_CONFLICT)


def _discard_upload(screenshot: Screenshot, storage) -> None:
    """Drop rejected bytes and end the row's quota reservation.

    The row stays pending but expired, so the client may request a fresh URL
    for the same client_id; otherwise cleanup_sync removes it.
    """
    try:
        storage.delete(screenshot.storage_key)
    except Exception:
        logger.exception("Could not delete rejected upload %s; cleanup_sync will retry", screenshot.storage_key)
    Screenshot.objects.filter(id=screenshot.id).update(upload_expires_at=now() - timedelta(seconds=1))


def commit_screenshot(user, client_id) -> dict:
    plan, _ = require_mode(user, write=True)
    storage = get_private_storage()

    # Check the object size outside any DB transaction/lock so slow storage I/O
    # never holds a row lock.
    existing = Screenshot.objects.filter(user=user, client_id=client_id).first()
    if existing is None:
        raise SyncError("not_found", "No upload was requested for this screenshot.", status.HTTP_404_NOT_FOUND)
    if existing.is_deleted:
        raise SyncError("screenshot_deleted", "This screenshot was deleted.", status.HTTP_409_CONFLICT)
    if existing.status == Screenshot.STATUS_COMMITTED:
        return {"status": "already_committed", "screenshot": existing}

    size = storage.object_size(existing.storage_key)
    if size is None:
        raise SyncError(
            "upload_missing",
            "The image has not been uploaded yet. Upload it with the issued URL, then commit again.",
            status.HTTP_409_CONFLICT,
        )

    def _commit() -> tuple[str, Screenshot, APIException | None]:
        lock_user_storage(user)
        screenshot = Screenshot.objects.select_for_update().filter(user=user, client_id=client_id).first()
        if screenshot is None:
            raise SyncError("not_found", "No upload was requested for this screenshot.", status.HTTP_404_NOT_FOUND)
        if screenshot.is_deleted:
            raise SyncError("screenshot_deleted", "This screenshot was deleted.", status.HTTP_409_CONFLICT)
        if screenshot.status == Screenshot.STATUS_COMMITTED:
            return "already_committed", screenshot, None

        if size > screenshot.size_bytes or size > max_screenshot_bytes(plan):
            return (
                "rejected",
                screenshot,
                SyncError(
                    "upload_size_mismatch",
                    "The uploaded image is larger than declared. Request a new upload URL.",
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                ),
            )
        # Committed usage excludes this row, so this is the authoritative check.
        if size > storage_info(user)["remaining_space"]:
            return "rejected", screenshot, _storage_full(plan)

        screenshot.size_bytes = size
        screenshot.status = Screenshot.STATUS_COMMITTED
        screenshot.upload_expires_at = None
        screenshot.touch()
        screenshot.save()
        return "committed", screenshot, None

    outcome, screenshot, rejection = run_in_atomic_with_retry(_commit)
    if rejection is not None:
        # Outside the atomic block so the reservation release is not rolled back.
        _discard_upload(screenshot, storage)
        raise rejection
    return {"status": outcome, "screenshot": screenshot}


def image_url(screenshot: Screenshot, storage=None) -> str | None:
    if screenshot.is_deleted or screenshot.status != Screenshot.STATUS_COMMITTED or not screenshot.storage_key:
        return None
    storage = storage or get_private_storage()
    return storage.presigned_get_url(screenshot.storage_key, int(DOWNLOAD_URL_TTL.total_seconds()))


def payload(obj, storage=None) -> dict:
    url = image_url(obj, storage) if isinstance(obj, Screenshot) else None
    return item_payload(obj, image_url=url)


# --------------------------------------------------------------------------- #
# Pull: keyset feed over (server_updated_at, id) across all item tables
# --------------------------------------------------------------------------- #
class InvalidCursor(SyncError):
    def __init__(self):
        super().__init__("invalid_cursor", "The sync cursor is not valid.", status.HTTP_400_BAD_REQUEST)


class CursorExpired(SyncError):
    def __init__(self):
        super().__init__(
            "cursor_expired",
            "This cursor is older than tombstone retention. Pull again without `since` to resync.",
            status.HTTP_410_GONE,
        )


def encode_cursor(at: datetime, item_id: uuid.UUID) -> str:
    raw = f"{at.isoformat()}|{item_id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        at, item_id = raw.split("|")
        parsed = datetime.fromisoformat(at)
        if parsed.tzinfo is None:
            raise ValueError("naive cursor")
        return parsed, uuid.UUID(item_id)
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise InvalidCursor()


def changes_since(user, cursor: str | None, limit: int) -> dict:
    after = decode_cursor(cursor) if cursor else None
    if after and after[0] < now() - TOMBSTONE_RETENTION:
        raise CursorExpired()

    rows = []
    for model in SYNC_MODELS:
        queryset = visible_in_feed(model.objects.filter(user=user))
        if after:
            at, item_id = after
            queryset = queryset.filter(Q(server_updated_at__gt=at) | Q(server_updated_at=at, id__gt=item_id))
        rows.extend(queryset.order_by("server_updated_at", "id")[: limit + 1])
    rows.sort(key=lambda row: (row.server_updated_at, row.id))

    has_more = len(rows) > limit
    page = rows[:limit]
    position = (page[-1].server_updated_at, page[-1].id) if page else after
    if not has_more:
        settle = (now() - FEED_SETTLE, ZERO_UUID)
        position = min(position, settle) if position else settle

    storage = get_private_storage()
    return {
        "items": [payload(row, storage) for row in page],
        "next_cursor": encode_cursor(*position),
        "has_more": has_more,
    }


def content_items(user, platform: str, content_id: str) -> list[dict]:
    storage = get_private_storage()
    items = []
    for model in SYNC_MODELS:
        queryset = live(model.objects.filter(user=user, platform=platform, content_id=content_id))
        items.extend(payload(row, storage) for row in queryset.order_by("server_updated_at", "id"))
    return items


def status_payload(user) -> dict:
    plan = get_plan_for(user)
    mode = sync_mode(user, plan)
    since = read_only_clock(user, plan, persist=False) if mode == MODE_READ_ONLY else None
    info = storage_info(user)
    return {
        "mode": mode,
        "plan": plan.slug,
        "read_only_since": since.isoformat() if since else None,
        "delete_after": (since + READ_ONLY_RETENTION).isoformat() if since else None,
        "storage": {
            "used_space": info["used_space"],
            "screenshot_space": info["screenshot_space"],
            "allowed_space": info["allowed_space"],
            "remaining_space": info["remaining_space"],
        },
        "limits": {
            "max_note_chars": plan.max_note_chars,
            "max_notes_per_video": plan.max_notes_per_video,
            "max_screenshots_per_video": plan.max_screenshots_per_video,
            "max_screenshot_bytes": max_screenshot_bytes(plan),
        },
    }


# --------------------------------------------------------------------------- #
# Cleanup (management command), downgrade retention and account deletion
# --------------------------------------------------------------------------- #
def storage_keys_for_user(user) -> list[str]:
    return list(Screenshot.objects.filter(user=user).exclude(storage_key="").values_list("storage_key", flat=True))


@transaction.atomic
def purge_user_sync_data(user, reason: str) -> int:
    """Delete every synced row of `user` (tombstones included) and queue the objects."""
    queue_object_deletions(ObjectDeletion.STORAGE_PRIVATE, storage_keys_for_user(user), reason)
    removed = sum(model.objects.filter(user=user).delete()[0] for model in SYNC_MODELS)
    SyncState.objects.filter(user=user).delete()
    return removed


def _users_to_check_for_retention():
    from django.contrib.auth import get_user_model

    user_ids = set(SyncState.objects.filter(read_only_since__isnull=False).values_list("user_id", flat=True))
    for model in SYNC_MODELS:
        user_ids.update(live(model.objects.all()).values_list("user_id", flat=True).distinct())
    return get_user_model().objects.filter(pk__in=user_ids)


def cleanup(dry_run: bool = False) -> dict:
    counts = {
        "expired_uploads": 0,
        "read_only_started": 0,
        "read_only_purged": 0,
        "purged_tombstones": 0,
        "objects_deleted": 0,
        "object_errors": 0,
    }

    # 1. Upload URLs never committed: drop the row, queue the (maybe) uploaded object.
    expired = Screenshot.objects.filter(
        status=Screenshot.STATUS_PENDING, upload_expires_at__lt=now() - PENDING_UPLOAD_GRACE
    )
    for screenshot in expired.iterator():
        counts["expired_uploads"] += 1
        if not dry_run:
            with transaction.atomic():
                queue_object_deletions(
                    ObjectDeletion.STORAGE_PRIVATE, [screenshot.storage_key], REASON_UPLOAD_ABANDONED
                )
                screenshot.delete()

    # 2. Read-only retention: start clocks missed by request-time checks (an
    #    entitlement that simply expired), clear them for re-upgraded users,
    #    and delete data whose 90 days have passed. The plan is re-resolved
    #    here, so a user who re-upgraded is never purged.
    horizon = now() - READ_ONLY_RETENTION
    for user in _users_to_check_for_retention():
        had_clock = SyncState.objects.filter(user=user, read_only_since__isnull=False).exists()
        since = read_only_clock(user, get_plan_for(user), persist=not dry_run)
        if since and not had_clock:
            counts["read_only_started"] += 1
        if since and since <= horizon:
            counts["read_only_purged"] += 1
            if not dry_run:
                purge_user_sync_data(user, REASON_READ_ONLY_EXPIRED)

    # 3. Tombstones past retention (clients with older cursors get 410).
    tombstone_horizon = now() - TOMBSTONE_RETENTION
    for model in SYNC_MODELS:
        stale = model.objects.filter(deleted_at__lt=tombstone_horizon)
        counts["purged_tombstones"] += stale.count() if dry_run else stale.delete()[0]

    # 4. Queued object deletes (screenshots and PDFs), including retries.
    if dry_run:
        counts["objects_deleted"] = ObjectDeletion.objects.count()
    else:
        drained = drain_object_deletions()
        counts["objects_deleted"], counts["object_errors"] = drained["deleted"], drained["failed"]
    return counts
