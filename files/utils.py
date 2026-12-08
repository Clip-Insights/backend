from django.db.models import Sum

from plans.services import get_plan_for
from sync.models import Screenshot

from .models import File


def storage_key_from_path(path: str) -> str:
    """Object key of a stored PDF, from the public URL saved in File.path."""
    return path.split(".com/")[1]


def storage_info(user):
    """Used/remaining/allowed storage in bytes, with the cap taken from the user's plan.

    Used space is uploaded files plus synced screenshots: both share the plan's
    storage limit. Screenshots count only while the plan has cloud_sync, so
    data retained read-only after a downgrade never blocks PDF uploads. Pending
    (not yet committed) uploads are not counted here; the sync upload flow
    reserves them separately.
    """
    plan = get_plan_for(user)
    file_space = File.objects.filter(user_id=user.id).aggregate(total=Sum("size"))["total"] or 0
    screenshot_space = Screenshot.committed_bytes(user.id) if plan.cloud_sync else 0
    used_space = file_space + screenshot_space
    allowed_space = plan.storage_limit_bytes
    return {
        "used_space": used_space,
        "file_space": file_space,
        "screenshot_space": screenshot_space,
        "allowed_space": allowed_space,
        "remaining_space": max(0, allowed_space - used_space),
    }
