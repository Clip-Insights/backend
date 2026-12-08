"""Remove a deleted user's PDFs and folders.

`File` and `Folder` store `user_id` as a plain UUID, not a foreign key, so
nothing cascades. On user deletion the rows are deleted in the same
transaction and the PDF objects are queued for durable deletion (retried by
`cleanup_sync` if the bucket call fails).
"""
import logging

from django.conf import settings
from django.db.models.signals import pre_delete
from django.dispatch import receiver

logger = logging.getLogger(__name__)


@receiver(pre_delete, sender=settings.AUTH_USER_MODEL, dispatch_uid="files.delete_user_files")
def delete_user_files(sender, instance, **kwargs):
    from sync.deletions import REASON_ACCOUNT_DELETED, queue_object_deletions
    from sync.models import ObjectDeletion

    from .models import File, Folder
    from .utils import storage_key_from_path

    files = File.objects.filter(user_id=instance.pk)
    keys = []
    for path in files.values_list("path", flat=True):
        try:
            keys.append(storage_key_from_path(path))
        except IndexError:
            logger.error("Cannot derive storage key from %r of deleted user %s; object left in place", path, instance.pk)
    queue_object_deletions(ObjectDeletion.STORAGE_DOCUMENTS, keys, REASON_ACCOUNT_DELETED)
    files.delete()
    Folder.objects.filter(user_id=instance.pk).delete()
