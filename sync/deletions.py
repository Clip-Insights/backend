"""Durable deletion of storage objects (screenshots and PDFs).

Callers queue keys inside the transaction that removes the database rows.
The deletes are attempted right after that transaction commits; failures stay
queued with their error, and `cleanup_sync` retries them. A failing bucket
therefore never blocks a user-facing delete, and no key is forgotten.
"""
import logging

from django.db import transaction

from integrations.registry import get_private_storage, get_storage

from .models import ObjectDeletion

logger = logging.getLogger(__name__)

STORAGE_GETTERS = {
    ObjectDeletion.STORAGE_DOCUMENTS: get_storage,
    ObjectDeletion.STORAGE_PRIVATE: get_private_storage,
}

REASON_SCREENSHOT_DELETED = "screenshot_deleted"
REASON_UPLOAD_ABANDONED = "upload_abandoned"
REASON_UPLOAD_REJECTED = "upload_rejected"
REASON_READ_ONLY_EXPIRED = "read_only_expired"
REASON_ACCOUNT_DELETED = "account_deleted"


def queue_object_deletions(storage: str, keys, reason: str) -> list:
    """Queue `keys` for deletion from `storage`; attempt them after commit."""
    keys = [key for key in keys if key]
    if not keys:
        return []
    rows = ObjectDeletion.objects.bulk_create(
        [ObjectDeletion(storage=storage, key=key, reason=reason) for key in keys]
    )
    ids = [row.id for row in rows]
    transaction.on_commit(lambda: drain_object_deletions(ids=ids))
    return ids


def drain_object_deletions(ids=None, limit: int = 1000) -> dict:
    """Try queued deletes (all, or just `ids`); remove each row that succeeds."""
    queryset = ObjectDeletion.objects.order_by("created_at")
    if ids is not None:
        queryset = queryset.filter(id__in=ids)
    counts = {"deleted": 0, "failed": 0}
    for row in list(queryset[:limit]):
        try:
            STORAGE_GETTERS[row.storage]().delete(row.key)
        except Exception as exc:
            counts["failed"] += 1
            row.attempts += 1
            row.last_error = str(exc)[:1000]
            row.save(update_fields=["attempts", "last_error", "updated_at"])
            logger.warning("Object delete failed (%s:%s, attempt %d): %s", row.storage, row.key, row.attempts, exc)
            continue
        row.delete()
        counts["deleted"] += 1
    return counts
