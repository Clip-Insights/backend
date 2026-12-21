"""Plan resolution and usage-limit enforcement.

The flow every gated endpoint follows:

    plan = get_plan_for(request.user)
    enforce_daily_limit(request.user, plan, UsageEvent.KIND_X)   # raises LimitExceeded (429)
    ... do the work ...
    record_usage(request.user, UsageEvent.KIND_X)                # only charge successes

Daily AI limits are a soft cap. The count is checked at admission and charged
on success, with nothing reserved in between, so requests admitted while a
credit remains may all finish and be charged. Overlapping requests can push
usage past the limit, bounded by how many were admitted at once; the next
request after those charges is refused with 429 before any provider call.

Guests (unauthenticated requests) never reach the enforcement step: gated views
use IsAuthenticated, so they receive 401 and the clients show a sign-up prompt.
"""
import logging
import time
from datetime import datetime, timedelta

from django.db.models import Count, Min
from django.utils.timezone import now
from rest_framework.exceptions import APIException

from .models import Plan, UsageEvent, UserPlan

logger = logging.getLogger(__name__)

USAGE_WINDOW = timedelta(hours=24)

# Plans change rarely (admin edits only), so a short in-process cache saves a
# DB round-trip on every gated request. Kept small on purpose: worst case an
# admin edit takes up to PLAN_CACHE_TTL seconds to reach a running instance.
PLAN_CACHE_TTL = 60.0
_plan_cache: dict[str, tuple[Plan, float]] = {}


def _get_plan(slug: str) -> Plan:
    cached = _plan_cache.get(slug)
    if cached and cached[1] > time.monotonic():
        return cached[0]
    plan = Plan.objects.get(slug=slug)
    _plan_cache[slug] = (plan, time.monotonic() + PLAN_CACHE_TTL)
    return plan

# Maps a usage kind to its limit column on Plan and a human message.
DAILY_LIMIT_FIELDS = {
    UsageEvent.KIND_SUMMARY: ("daily_summaries", "summaries"),
    UsageEvent.KIND_CHAT: ("daily_chat_messages", "chat messages"),
}


class LimitExceeded(APIException):
    """Structured 429 so clients can render the right CTA without guessing.

    `resets_at` is the UTC ISO-8601 instant at which the counted event reaches
    the window edge (event + USAGE_WINDOW). The window is inclusive, so a
    request at exactly `resets_at` is still refused and the allowance is
    available immediately after it. Clients render it in the viewer's local
    timezone. It is omitted (not null — DRF coerces None in detail dicts to
    the string 'None') when waiting doesn't help (feature not in the plan,
    storage full).
    """

    status_code = 429
    default_code = "limit_exceeded"

    def __init__(self, reason: str, message: str, cta: str = "upgrade", resets_at: datetime | None = None):
        detail = {"code": "limit_exceeded", "reason": reason, "message": message, "cta": cta}
        if resets_at:
            detail["resets_at"] = resets_at.isoformat()
        super().__init__(detail=detail)


def ensure_user_plan(user) -> UserPlan:
    """The user's UserPlan row, creating a free one if it doesn't exist yet.

    New users get their row from the post_save signal; this covers accounts
    created before the plans app existed, so their first authenticated request
    self-heals the missing row (and /plans/me/ shows real zeroed usage).
    """
    # Same cache `user.user_plan` uses, but filled with the plan in one query.
    rel = UserPlan.user.field.remote_field
    user_plan = rel.get_cached_value(user, default=None)  # None is cached after a failed lookup
    if user_plan is not None:
        return user_plan
    user_plan = UserPlan.objects.select_related("plan").filter(user=user).first()
    if user_plan is not None:
        rel.set_cached_value(user, user_plan)
    else:
        user_plan, _ = UserPlan.objects.get_or_create(
            user=user, defaults={"plan": _get_plan(Plan.FREE)}
        )
    return user_plan


def lock_user_storage(user) -> None:
    """Serialize storage-quota writes for `user` by locking only their UserPlan row.

    Must be called inside `transaction.atomic()`. Deliberately avoids joining
    `Plan` so unrelated users on the same plan never contend on the shared
    plan row.
    """
    locked = UserPlan.objects.select_for_update().only("id").filter(user=user).first()
    if locked is None:
        ensure_user_plan(user)
        UserPlan.objects.select_for_update().only("id").get(user=user)


def get_plan_for(user) -> Plan:
    """Effective plan: guest for anonymous, the user's active unexpired plan, else free."""
    if user is None or not getattr(user, "is_authenticated", False):
        return _get_plan(Plan.GUEST)

    user_plan = ensure_user_plan(user)
    if user_plan.plan.is_active:
        if user_plan.expires_at is None or user_plan.expires_at > now():
            return user_plan.plan
    return _get_plan(Plan.FREE)


def usage_in_window(user, kind: str) -> int:
    """Events of `kind` in the rolling window `[now - USAGE_WINDOW, now]`.

    Inclusive: an event still counts at exactly USAGE_WINDOW old and drops out
    1 µs later.
    """
    return UsageEvent.objects.filter(user=user, kind=kind, created_at__gte=now() - USAGE_WINDOW).count()


def limit_resets_at(user, kind: str, skip: int = 0) -> datetime | None:
    """UTC instant the next allowance for `kind` is reached: an event + USAGE_WINDOW.

    Allowances come back one at a time as each counted event ages out. The
    window is inclusive, so the event still counts at the returned instant and
    the allowance is usable immediately after it.

    `skip` ignores that many oldest events — used when consumption exceeds the
    current limit (an admin lowered it, or overlapping requests overshot the
    soft cap), because the surplus events must expire before the first free
    slot appears. None when nothing is counted.
    """
    oldest = list(
        UsageEvent.objects.filter(user=user, kind=kind, created_at__gte=now() - USAGE_WINDOW)
        .order_by("created_at")
        .values_list("created_at", flat=True)[skip : skip + 1]
    )
    return oldest[0] + USAGE_WINDOW if oldest else None


def enforce_daily_limit(user, plan: Plan, kind: str) -> None:
    """Raise LimitExceeded when the user has no allowance left for `kind`.

    Admission check only: it reserves nothing. Concurrent requests that pass
    it while one credit remains are all charged by `record_usage` (soft cap).
    """
    field, label = DAILY_LIMIT_FIELDS[kind]
    limit = getattr(plan, field)
    if limit == 0:
        raise LimitExceeded(
            reason=f"{kind}_not_available",
            message=f"Your {plan.name} plan does not include {label}. Upgrade to unlock this feature.",
        )
    used = usage_in_window(user, kind)
    if used >= limit:
        cta = "upgrade" if plan.slug != Plan.PREMIUM else "wait"
        raise LimitExceeded(
            reason=f"daily_{kind}_limit",
            message=f"You have used all {limit} {label} available in a 24-hour period."
            + (" Upgrade your plan for more." if cta == "upgrade" else ""),
            cta=cta,
            resets_at=limit_resets_at(user, kind, skip=used - limit),
        )


def record_usage(user, kind: str) -> None:
    """Charge one completed request. Not re-checked against the limit (soft cap)."""
    UsageEvent.objects.create(user=user, kind=kind)


def remaining(user, plan: Plan, kind: str) -> int:
    field, _ = DAILY_LIMIT_FIELDS[kind]
    return max(0, getattr(plan, field) - usage_in_window(user, kind))


def usage_summary(user, plan: Plan) -> dict:
    """Per-kind {used, limit, remaining, resets_at} map for /plans/me/.

    `resets_at` (UTC ISO-8601, null when nothing is counted) is when `used`
    next decreases, so clients can show when a depleted limit unblocks.
    """
    # One grouped query for all kinds; the oldest event in the window is when
    # the next allowance returns (same as limit_resets_at with skip=0).
    rows = (
        UsageEvent.objects.filter(user=user, created_at__gte=now() - USAGE_WINDOW)
        .values("kind")
        .annotate(used=Count("id"), oldest=Min("created_at"))
    )
    stats = {row["kind"]: row for row in rows}
    summary = {}
    for kind, (field, _) in DAILY_LIMIT_FIELDS.items():
        limit = getattr(plan, field)
        row = stats.get(kind)
        used = row["used"] if row else 0
        resets_at = row["oldest"] + USAGE_WINDOW if row else None
        summary[kind] = {
            "used": used,
            "limit": limit,
            "remaining": max(0, limit - used),
            "resets_at": resets_at.isoformat() if resets_at else None,
        }
    return summary
