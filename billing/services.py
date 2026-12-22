"""Webhook → entitlement synchronisation.

Paddle is the source of truth for payment state. Verified `subscription.*`
events are recorded in `billing.SubscriptionEvent` and projected into two rows:

- `plans.UserPlan`   — the entitlement the limit system reads (plan + expiry)
- `billing.Subscription` — the Paddle-side mirror (ids, status, period end)

`UserPlan.expires_at` gets a small grace window past the billing period so a
late renewal webhook doesn't bounce a paying user to the free plan.
"""
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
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


ENTITLED = ("active", "trialing")
BASELINE_PREFIX = "baseline:"


@dataclass(frozen=True)
class SubscriptionState:
    """What one Paddle subscription looks like after every event recorded for it."""

    event: SubscriptionEvent  # the event that decides status, period and cancellation
    plan: Plan
    billing_cycle: str
    started_at: datetime

    @property
    def entitled(self) -> bool:
        return self.event.status in ENTITLED and self.event.current_period_end is not None


def _subscription_state(events):
    """Reduce one subscription's events, in any order, to its state.

    Cancellation is final in Paddle, so it wins at any time. Otherwise the
    latest event wins, and event_id settles equal timestamps so that the result
    is always the same. A paid status with an unknown price is left out until
    the price is mapped: it can neither grant a plan nor hide an older state.
    """
    priced = [event for event in events if event.plan_id]
    if not priced:
        return None

    def order(event):
        return event.status == "canceled", event.occurred_at, event.event_id

    decisive = max((e for e in events if e.plan_id or e.status not in ENTITLED), key=order)
    source = decisive if decisive.plan_id else max(priced, key=order)
    return SubscriptionState(
        event=decisive, plan=source.plan, billing_cycle=source.billing_cycle,
        started_at=min(event.occurred_at for event in events),
    )


def current_subscription(events):
    """The one subscription that counts for a user, from all their events.

    The first subscription that is not canceled stays current; a later one
    takes over only when it is canceled. Uses nothing but the set of events, so
    every delivery order gives the same answer.
    """
    events = list(events)
    baseline = next((event for event in events if event.event_id.startswith(BASELINE_PREFIX)), None)
    by_subscription = defaultdict(list)
    for event in events:
        # History before the baseline was never recorded, so an older event of another
        # subscription may already have been superseded. It cannot grant access.
        if baseline and event.subscription_id != baseline.subscription_id and event.occurred_at < baseline.occurred_at:
            continue
        by_subscription[event.subscription_id].append(event)
    states = [state for group in by_subscription.values() if (state := _subscription_state(group))]
    running = [state for state in states if state.event.status != "canceled"]
    if running:
        return min(running, key=lambda state: (state.started_at, state.event.subscription_id))
    return max(states, key=lambda state: (state.event.occurred_at, state.event.event_id), default=None)


def apply_subscription_event(event_type, data, *, event_id, occurred_at):
    """Record a verified Paddle event, then project the user's events into the entitlement.

    Returns False when the event cannot be used (unknown user or malformed).
    """
    return run_in_atomic_with_retry(lambda: _apply(event_type, data, event_id, occurred_at))


def _apply(event_type, data, event_id, occurred_at):
    User = get_user_model()
    custom = data.get("custom_data") or {}
    try:
        user_id = UUID(str(custom.get("user_id")))
    except (AttributeError, ValueError):
        logger.warning("Paddle event %s without custom_data.user_id; skipping", event_type)
        return False
    # The user row serializes every event and checkout for this account.
    user = User.objects.select_for_update().filter(pk=user_id).first()
    if not user:
        logger.warning("Paddle event %s for unknown user %s; skipping", event_type, user_id)
        return False
    facts = _event_facts(data)
    if facts is None:
        logger.warning("Paddle event %s is malformed or has no billing period; skipping", event_id)
        return False

    _record_baseline(user)
    recorded = SubscriptionEvent.objects.filter(user=user).select_related("plan")
    before = current_subscription(recorded)
    SubscriptionEvent.objects.get_or_create(
        event_id=event_id, defaults={"user": user, "occurred_at": occurred_at, **facts},
    )
    _resolve_prices(user)
    after = current_subscription(recorded.all())

    # A replay, a late older event or a conflicting subscription changes nothing,
    # so it must not touch the entitlement or a newer checkout either.
    if after is None or (before and before.event.pk == after.event.pk):
        if after and after.event.subscription_id != facts["subscription_id"]:
            logger.warning("Paddle event %s is for a subscription that is not current", event_id)
        return True
    _project(user, after)
    logger.info("Applied %s for user %s: plan=%s status=%s", event_type, user.pk, after.plan.slug, after.event.status)
    return True


def _event_facts(data):
    """Validated columns for SubscriptionEvent, or None when the event is unusable."""
    sub_id, status = data.get("id"), data.get("status")
    if not isinstance(sub_id, str) or not sub_id or len(sub_id) > 64 or status not in dict(Subscription.STATUS_CHOICES):
        return None
    try:
        ends_at_raw = (data.get("current_billing_period") or {}).get("ends_at")
        ends_at = parse_datetime(ends_at_raw) if ends_at_raw else None
        items = data.get("items") or []
        price_id = ((items[0].get("price") or {}).get("id") if items else None) or ""
        scheduled = (data.get("scheduled_change") or {}).get("action")
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    if ends_at is not None and is_naive(ends_at):
        return None
    if status in ENTITLED and ends_at is None:
        return None  # would grant access without an end
    return {
        "subscription_id": sub_id,
        "status": status,
        "price_id": str(price_id)[:64],
        "customer_id": str(data.get("customer_id") or "")[:64],
        "current_period_end": ends_at,
        "cancel_at_period_end": scheduled == "cancel",
    }


def _record_baseline(user):
    """Give a subscription row written before events were recorded a starting event.

    Its last local update is the only known time, so older events cannot change it.
    """
    row = Subscription.objects.filter(user=user).first()
    if row and not SubscriptionEvent.objects.filter(user=user, subscription_id=row.paddle_subscription_id).exists():
        SubscriptionEvent.objects.create(
            event_id=f"{BASELINE_PREFIX}{row.pk}", user=user, subscription_id=row.paddle_subscription_id,
            occurred_at=row.updated_at, status=row.status, plan=row.plan, billing_cycle=row.billing_cycle,
            customer_id=row.paddle_customer_id, current_period_end=row.current_period_end,
            cancel_at_period_end=row.cancel_at_period_end,
        )


def _resolve_prices(user):
    for event in SubscriptionEvent.objects.filter(user=user, plan=None).exclude(price_id=""):
        plan, cycle = plan_for_price_id(event.price_id)
        if plan is None:
            logger.warning("Paddle event %s has unknown price id %r", event.pk, event.price_id)
            continue
        event.plan, event.billing_cycle = plan, cycle
        event.save(update_fields=["plan", "billing_cycle"])


def _project(user, state):
    event = state.event
    Subscription.objects.update_or_create(
        user=user,
        defaults={
            "plan": state.plan,
            "billing_cycle": state.billing_cycle,
            "paddle_subscription_id": event.subscription_id,
            "paddle_customer_id": event.customer_id,
            "status": event.status,
            "current_period_end": event.current_period_end,
            "cancel_at_period_end": event.cancel_at_period_end,
        },
    )
    if state.entitled:
        UserPlan.objects.update_or_create(
            user=user, defaults={"plan": state.plan, "expires_at": event.current_period_end + RENEWAL_GRACE},
        )
        CheckoutLease.objects.filter(user=user).delete()
    else:
        # canceled / paused / past_due: entitlement lapses now. (With
        # cancel-at-period-end Paddle keeps status=active until the period is
        # over, so users retain access they have paid for.)
        free = Plan.objects.get(slug=Plan.FREE)
        UserPlan.objects.update_or_create(user=user, defaults={"plan": free, "expires_at": None})
