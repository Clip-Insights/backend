"""Remove a user's screenshot objects from storage when the account is deleted.

The database rows go with the user through ON DELETE CASCADE; object storage
has no cascade, so the keys are collected before the delete and removed once
it commits. Failures are logged; the objects are then unreferenced and need a
manual sweep of the user's `sync/<user_id>/` prefix (see docs/NOTES_SYNC.md).
"""
import logging

from django.conf import settings
from django.db import transaction
from django.db.models.signals import pre_delete
from django.dispatch import receiver

logger = logging.getLogger(__name__)


@receiver(pre_delete, sender=settings.AUTH_USER_MODEL, dispatch_uid="sync.delete_user_objects")
def delete_user_objects(sender, instance, **kwargs):
    from integrations.registry import get_private_storage

    from .services import storage_keys_for_user

    keys = storage_keys_for_user(instance)
    if not keys:
        return

    user_id = instance.pk

    def _delete():
        try:
            storage = get_private_storage()
        except Exception:
            logger.exception("Private storage unavailable; %d objects of deleted user %s remain", len(keys), user_id)
            return
        for key in keys:
            try:
                storage.delete(key)
            except Exception:
                logger.exception("Could not delete %s for deleted user %s", key, user_id)

    transaction.on_commit(_delete)
