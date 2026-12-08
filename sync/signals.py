"""Keep sync state consistent with account and plan changes.

- Account deletion: rows go with the user (ON DELETE CASCADE). Object storage
  has no cascade, so the user's screenshot keys are queued for deletion in the
  same transaction (see deletions.py); failures are retried by cleanup_sync.
- Plan changes: every UserPlan save (Paddle webhooks, admin edits, signup)
  starts or clears the read-only retention clock at once. Entitlements that
  merely expire are caught on the user's next sync request or by the
  cleanup_sync sweep.
"""
from django.conf import settings
from django.db.models.signals import post_save, pre_delete
from django.dispatch import receiver

from plans.models import UserPlan


@receiver(pre_delete, sender=settings.AUTH_USER_MODEL, dispatch_uid="sync.delete_user_objects")
def delete_user_objects(sender, instance, **kwargs):
    from .deletions import REASON_ACCOUNT_DELETED, queue_object_deletions
    from .models import ObjectDeletion
    from .services import storage_keys_for_user

    queue_object_deletions(ObjectDeletion.STORAGE_PRIVATE, storage_keys_for_user(instance), REASON_ACCOUNT_DELETED)


@receiver(post_save, sender=UserPlan, dispatch_uid="sync.update_read_only_clock")
def update_read_only_clock(sender, instance, raw=False, **kwargs):
    if raw:
        return
    from django.contrib.auth import get_user_model

    from plans.services import get_plan_for

    from .services import read_only_clock

    # A fresh user instance: the caller's may cache the previous UserPlan.
    user = get_user_model().objects.get(pk=instance.user_id)
    read_only_clock(user, get_plan_for(user))
