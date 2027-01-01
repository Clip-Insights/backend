"""Paddle events reach one final state in every delivery order (I1).

Paddle delivers at least once and in any order. Each scenario lists events with
fixed occurrence times, delivers every permutation through the webhook view, and
then replays every event. The final subscription mirror and entitlement must
equal the expected state each time.
"""
from datetime import timedelta
from itertools import permutations
from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIClient

from billing.models import CheckoutLease, PaddlePlanMap, Subscription, SubscriptionEvent
from billing.services import RENEWAL_GRACE, apply_subscription_event
from plans.models import Plan, UserPlan
from plans.services import get_plan_for

from .test_quota_billing_i1 import T0, deliver, frozen_clock, make_user, reload, subscription_event, sync_paddle

HOUR = timedelta(hours=1)
END = T0 + timedelta(days=30)


class PaddleEventOrderTests(TestCase):
    def setUp(self):
        sync_paddle()
        self.prices = {
            slug: PaddlePlanMap.objects.get(plan__slug=slug).paddle_price_id_monthly
            for slug in (Plan.PRO, Plan.PREMIUM)
        }
        self.client = APIClient()
        self.users = 0

    def event(self, user, name, sub_id, status_, hours, *, ends_at=END, plan=Plan.PRO, price=None):
        return subscription_event(
            user, price or self.prices[plan], sub_id=f"{sub_id}_{user.pk.hex[:8]}", status_=status_, ends_at=ends_at,
            occurred_at=T0 + hours * HOUR, event_id=f"evt_{name}_{user.pk.hex[:8]}",
        )

    def state(self, user):
        mirror = Subscription.objects.filter(user=user).select_related("plan").first()
        entitlement = UserPlan.objects.select_related("plan").get(user=user)
        return {
            "subscription": mirror and (mirror.paddle_subscription_id.split("_")[0], mirror.status, mirror.plan.slug,
                                        mirror.current_period_end),
            "entitlement": (entitlement.plan.slug, entitlement.expires_at),
        }

    def assert_every_order(self, specs, expected):
        for order in permutations(range(len(specs))):
            self.users += 1
            user = make_user(f"order-{self.users}@example.test")
            events = [self.event(user, *args, **kwargs) for args, kwargs in specs]
            with self.subTest(order=[specs[i][0][0] for i in order]), frozen_clock(T0 + 12 * HOUR):
                for index in order:
                    deliver(self.client, events[index])
                self.assertEqual(self.state(user), expected)
                for envelope in events:
                    deliver(self.client, envelope)
                    self.assertEqual(self.state(user), expected, "a replay changed the final state")
                self.assertEqual(get_plan_for(reload(user)).slug, expected["entitlement"][0])

    def test_both_subscriptions_canceled_ends_free(self):
        """A canceled, B canceled, B's activation delivered in any position."""
        self.assert_every_order(
            [
                (("a-on", "A", "active", 0), {}),
                (("a-off", "A", "canceled", 1), {}),
                (("b-on", "B", "active", 2), {}),
                (("b-off", "B", "canceled", 3), {}),
            ],
            {"subscription": ("B", "canceled", Plan.PRO, None), "entitlement": (Plan.FREE, None)},
        )

    def test_both_canceled_without_the_first_activation_ends_free(self):
        self.assert_every_order(
            [
                (("a-off", "A", "canceled", 0), {}),
                (("b-on", "B", "active", 1), {}),
                (("b-off", "B", "canceled", 2), {}),
            ],
            {"subscription": ("B", "canceled", Plan.PRO, None), "entitlement": (Plan.FREE, None)},
        )

    def test_replacement_activated_before_the_old_cancellation_arrives_is_granted(self):
        """B is activated while A still looks current. A's cancellation must release B's access."""
        self.assert_every_order(
            [
                (("a-on", "A", "active", 0), {}),
                (("b-on", "B", "active", 2), {"plan": Plan.PREMIUM}),
                (("a-off", "A", "canceled", 1), {}),
            ],
            {
                "subscription": ("B", "active", Plan.PREMIUM, END),
                "entitlement": (Plan.PREMIUM, END + RENEWAL_GRACE),
            },
        )

    def test_old_cancellation_that_occurs_after_the_replacement_still_grants_it(self):
        self.assert_every_order(
            [
                (("a-on", "A", "active", 0), {}),
                (("b-on", "B", "active", 1), {}),
                (("a-off", "A", "canceled", 2), {}),
            ],
            {"subscription": ("B", "active", Plan.PRO, END), "entitlement": (Plan.PRO, END + RENEWAL_GRACE)},
        )

    def test_first_of_two_active_subscriptions_stays_current(self):
        self.assert_every_order(
            [
                (("a-on", "A", "active", 0), {}),
                (("b-on", "B", "active", 1), {"plan": Plan.PREMIUM}),
            ],
            {"subscription": ("A", "active", Plan.PRO, END), "entitlement": (Plan.PRO, END + RENEWAL_GRACE)},
        )

    def test_renewal_after_past_due_keeps_the_latest_period(self):
        renewed = END + timedelta(days=30)
        self.assert_every_order(
            [
                (("on", "A", "active", 0), {}),
                (("due", "A", "past_due", 1), {}),
                (("renewed", "A", "active", 2), {"ends_at": renewed}),
            ],
            {"subscription": ("A", "active", Plan.PRO, renewed), "entitlement": (Plan.PRO, renewed + RENEWAL_GRACE)},
        )

    def test_failed_renewal_keeps_access_until_paddle_gives_up(self):
        renewed = END + timedelta(days=30)
        failed = [
            (("on", "A", "active", 0), {}),
            (("due", "A", "past_due", 1), {"ends_at": renewed}),
        ]
        self.assert_every_order(
            failed,
            {"subscription": ("A", "past_due", Plan.PRO, renewed), "entitlement": (Plan.PRO, renewed + RENEWAL_GRACE)},
        )
        for final in ("canceled", "paused"):
            self.assert_every_order(
                [*failed, (("end", "A", final, 2), {})],
                {"subscription": ("A", final, Plan.PRO, None), "entitlement": (Plan.FREE, None)},
            )

    def test_equal_timestamps_have_one_result(self):
        self.assert_every_order(
            [
                (("1-on", "A", "active", 0), {}),
                (("2-due", "A", "past_due", 0), {}),
            ],
            {"subscription": ("A", "past_due", Plan.PRO, END), "entitlement": (Plan.PRO, END + RENEWAL_GRACE)},
        )
        self.assert_every_order(
            [
                (("1-off", "A", "canceled", 0), {}),
                (("2-on", "A", "active", 0), {}),
            ],
            {"subscription": ("A", "canceled", Plan.PRO, None), "entitlement": (Plan.FREE, None)},
        )

    def test_cancellation_with_an_unknown_price_still_revokes_access(self):
        self.assert_every_order(
            [
                (("on", "A", "active", 0), {}),
                (("off", "A", "canceled", 1), {"price": "pri_retired"}),
            ],
            {"subscription": ("A", "canceled", Plan.PRO, None), "entitlement": (Plan.FREE, None)},
        )

    def test_event_recorded_before_its_price_was_mapped_applies_on_replay(self):
        user = make_user("late-price@example.test")
        envelope = self.event(user, "on", "A", "active", 0, price="pri_not_synced_yet")
        deliver(self.client, envelope)
        self.assertFalse(Subscription.objects.filter(user=user).exists())
        PaddlePlanMap.objects.filter(plan__slug=Plan.PRO).update(paddle_price_id_monthly="pri_not_synced_yet")
        deliver(self.client, envelope)
        self.assertEqual(self.state(user)["entitlement"], (Plan.PRO, END + RENEWAL_GRACE))

    def test_retired_price_keeps_the_plan_recorded_when_the_event_arrived(self):
        user = make_user("retired-price@example.test")
        deliver(self.client, self.event(user, "on", "A", "active", 0))
        PaddlePlanMap.objects.filter(plan__slug=Plan.PRO).update(paddle_price_id_monthly="pri_replacement")
        deliver(self.client, self.event(user, "older", "A", "past_due", -1))
        self.assertEqual(self.state(user)["entitlement"], (Plan.PRO, END + RENEWAL_GRACE))

    def test_replay_does_not_undo_a_requested_cancellation_or_a_new_checkout(self):
        user = make_user("replay-side-effects@example.test")
        first = self.event(user, "on", "A", "active", 0)
        deliver(self.client, first)
        Subscription.objects.filter(user=user).update(cancel_at_period_end=True)
        CheckoutLease.objects.create(user=user, expires_at=END)
        deliver(self.client, first)
        deliver(self.client, self.event(user, "older", "A", "past_due", -1))
        self.assertTrue(Subscription.objects.get(user=user).cancel_at_period_end)
        self.assertTrue(CheckoutLease.objects.filter(user=user).exists())


class RecordsBeforeTheLedgerTests(TestCase):
    """Subscription rows written before events were recorded keep their state as a baseline."""

    def setUp(self):
        sync_paddle()
        self.user = make_user("legacy@example.test")
        self.price = PaddlePlanMap.objects.get(plan__slug=Plan.PRO).paddle_price_id_monthly
        self.client = APIClient()
        pro = Plan.objects.get(slug=Plan.PRO)
        Subscription.objects.create(
            user=self.user, plan=pro, paddle_subscription_id="sub_legacy", paddle_customer_id="ctm_legacy",
            status="active", current_period_end=END,
        )
        Subscription.objects.filter(user=self.user).update(updated_at=T0)
        UserPlan.objects.filter(user=self.user).update(plan=pro, expires_at=END + RENEWAL_GRACE)

    def deliver(self, sub_id, status_, hours, event_id):
        deliver(self.client, subscription_event(
            self.user, self.price, sub_id=sub_id, status_=status_, ends_at=END,
            occurred_at=T0 + hours * HOUR, event_id=event_id))

    def plan(self):
        return UserPlan.objects.get(user=self.user).plan.slug

    def test_event_older_than_the_row_changes_nothing(self):
        self.deliver("sub_legacy", "past_due", -1, "evt_old")
        self.assertEqual((Subscription.objects.get(user=self.user).status, self.plan()), ("active", Plan.PRO))

    def test_conflicting_subscription_waits_for_the_legacy_cancellation(self):
        self.deliver("sub_new", "active", 1, "evt_new")
        self.assertEqual(Subscription.objects.get(user=self.user).paddle_subscription_id, "sub_legacy")
        self.deliver("sub_legacy", "canceled", 2, "evt_cancel")
        self.assertEqual(Subscription.objects.get(user=self.user).paddle_subscription_id, "sub_new")
        self.assertEqual(self.plan(), Plan.PRO)

    def test_late_event_of_a_subscription_replaced_before_the_ledger_grants_nothing(self):
        self.deliver("sub_earlier", "active", -5, "evt_earlier")
        self.assertEqual(Subscription.objects.get(user=self.user).paddle_subscription_id, "sub_legacy")
        self.deliver("sub_legacy", "canceled", 1, "evt_cancel")
        self.assertEqual((Subscription.objects.get(user=self.user).status, self.plan()), ("canceled", Plan.FREE))

    def test_ledger_records_the_baseline_once(self):
        self.deliver("sub_legacy", "active", 1, "evt_1")
        self.deliver("sub_legacy", "active", 2, "evt_2")
        self.assertEqual(SubscriptionEvent.objects.filter(user=self.user).count(), 3)


class MalformedEventTests(TestCase):
    def test_event_without_a_usable_period_is_not_recorded(self):
        sync_paddle()
        user = make_user("no-period@example.test")
        price = PaddlePlanMap.objects.get(plan__slug=Plan.PRO).paddle_price_id_monthly
        envelope = subscription_event(user, price)
        with patch("billing.services.logger"):
            self.assertFalse(apply_subscription_event(
                envelope["event_type"], envelope["data"], event_id="evt_x", occurred_at=T0))
        self.assertFalse(SubscriptionEvent.objects.exists())
