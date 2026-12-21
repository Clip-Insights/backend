"""Webhook → entitlement synchronisation.

Paddle is the source of truth for payment state. Verified `subscription.*`
events land here and are projected into two rows:

- `plans.UserPlan`   — the entitlement the limit system reads (plan + expiry)
- `billing.Subscription` — the Paddle-side mirror (ids, status, period end)

`UserPlan.expires_at` gets a small grace window past the billing period so a
late renewal webhook doesn't bounce a paying user to the free plan.
"""
import logging
from datetime import timedelta
from uuid import UUID

from django.contrib.auth import get_user_model
from django.utils.dateparse import parse_datetime
from django.utils.timezone import is_naive, now

from billing.models import CheckoutLease, PaddlePlanMap, Subscription, SubscriptionEvent
from plans.models import Plan, UserPlan
from utils.db import run_in_atomic_with_retry

logger = logging.getLogger(__name__)

RENEWAL_GRACE = timedelta(days=2)


def plan_for_price_id(price_id: str):
    """Map a Paddle price id back to (plans.Plan, billing_cycle)."""
    mapping = PaddlePlanMap.objects.filter(paddle_price_id_monthly=price_id).select_related("plan").first()
    if mapping:
        return mapping.plan, "monthly"
    mapping = PaddlePlanMap.objects.filter(paddle_price_id_annual=price_id).select_related("plan").first()
    if mapping:
        return mapping.plan, "annual"
    return None, None


CHECKOUT_TTL = timedelta(minutes=30)


def reserve_checkout(user):
    """Serialize checkout and webhook admission even before a subscription exists."""
    def reserve():
        get_user_model().objects.select_for_update().get(pk=user.pk)
        if Subscription.objects.filter(user=user, status__in=("active", "trialing", "past_due", "paused")).exists():
            return None, "subscription_active"
        leases = CheckoutLease.objects.filter(user=user)
        at = now()
        leases.filter(expires_at__lte=at).delete()
        if leases.exists():
            return None, "checkout_pending"
        lease = CheckoutLease.objects.create(user=user, expires_at=at + CHECKOUT_TTL)
        return lease.id, None

    return run_in_atomic_with_retry(reserve)


def apply_subscription_event(event_type, data, *, event_id, occurred_at):
    """Order verified Paddle events independently of their delivery times."""
    return run_in_atomic_with_retry(lambda: _apply(event_type, data, event_id, occurred_at))


def _apply(event_type, data, event_id, occurred_at):
    User = get_user_model()
    custom = data.get("custom_data") or {}
    try:
        user_id = UUID(str(custom.get("user_id")))
    except (AttributeError, ValueError):
        logger.warning("Paddle event %s without custom_data.user_id; skipping", event_type)
        return False
    user = User.objects.select_for_update().filter(pk=user_id).first()
    if not user:
        logger.warning("Paddle event %s for unknown user %s; skipping", event_type, user_id)
        return False

    sub_id = data.get("id")
    status = data.get("status")
    if not isinstance(sub_id, str) or not sub_id or len(sub_id) > 64 or status not in dict(Subscription.STATUS_CHOICES):
        return False
    receipt, created = SubscriptionEvent.objects.get_or_create(
        event_id=event_id, defaults={"user": user, "subscription_id": sub_id, "occurred_at": occurred_at},
    )
    if not created:
        return False
    current = Subscription.objects.filter(user=user).first()
    history = SubscriptionEvent.objects.filter(user=user, applied=True)
    latest = history.order_by("-occurred_at").first()
    if current:
        same = current.paddle_subscription_id == sub_id
        # Records predating the ledger have only their last local update as a watermark.
        watermark = latest.occurred_at if latest else current.updated_at
        if occurred_at < watermark or (occurred_at == watermark and not (same and status == "canceled")):
            return False
        if same and current.status == "canceled":
            return False
        if not same:
            if current.status != "canceled" or status not in ("active", "trialing"):
                logger.warning("Ignoring conflicting Paddle subscription event %s", event_id)
                return False
            if history.filter(subscription_id=sub_id).exists():
                return False
    items = data.get("items") or []
    price_id = (items[0].get("price") or {}).get("id") if items else None
    plan, cycle = plan_for_price_id(price_id) if price_id else (None, None)
    if plan is None:
        logger.warning("Paddle event %s with unknown price id %r; skipping", event_type, price_id)
        return False

    period = data.get("current_billing_period") or {}
    ends_at_raw = period.get("ends_at")
    try:
        ends_at = parse_datetime(ends_at_raw) if ends_at_raw else None
    except (ValueError, TypeError):
        return False
    if status in ("active", "trialing") and (ends_at is None or is_naive(ends_at)):
        logger.warning("Ignoring unbounded subscription event %s", event_id)
        return False
    scheduled = data.get("scheduled_change") or {}

    Subscription.objects.update_or_create(
        user=user,
        defaults={
            "plan": plan,
            "billing_cycle": cycle,
            "paddle_subscription_id": data.get("id", ""),
            "paddle_customer_id": data.get("customer_id", ""),
            "status": status,
            "current_period_end": ends_at,
            "cancel_at_period_end": scheduled.get("action") == "cancel",
        },
    )

    if status in ("active", "trialing"):
        expires_at = ends_at + RENEWAL_GRACE
        UserPlan.objects.update_or_create(user=user, defaults={"plan": plan, "expires_at": expires_at})
    else:
        # canceled / paused / past_due: entitlement lapses now. (With
        # cancel-at-period-end Paddle keeps status=active until the period is
        # over, so users retain access they have paid for.)
        free = Plan.objects.get(slug=Plan.FREE)
        UserPlan.objects.update_or_create(user=user, defaults={"plan": free, "expires_at": None})

    receipt.applied = True
    receipt.save(update_fields=["applied"])
    if status in ("active", "trialing"):
        CheckoutLease.objects.filter(user=user).delete()
    logger.info("Applied %s for user %s: plan=%s status=%s", event_type, user.pk, plan.slug, status)
    return True
