from django.db.models import Sum

from plans.services import get_plan_for
from sync.models import Screenshot

from .models import File


def storage_info(user):
    """Used/remaining/allowed storage in bytes, with the cap taken from the user's plan.

    Used space is uploaded files plus synced screenshots: both share the plan's
    storage limit. Pending (not yet committed) screenshot uploads are not
    counted here; the sync upload flow reserves them separately.
    """
    file_space = File.objects.filter(user_id=user.id).aggregate(total=Sum("size"))["total"] or 0
    screenshot_space = Screenshot.committed_bytes(user.id)
    used_space = file_space + screenshot_space
    allowed_space = get_plan_for(user).storage_limit_bytes
    return {
        "used_space": used_space,
        "file_space": file_space,
        "screenshot_space": screenshot_space,
        "allowed_space": allowed_space,
        "remaining_space": max(0, allowed_space - used_space),
    }
