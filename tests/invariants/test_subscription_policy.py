"""Ordering, duplicate delivery and one active checkout per account."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

from django.db import connections

from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient, APITransactionTestCase

from billing.models import CheckoutLease, PaddlePlanMap, Subscription, SubscriptionEvent
from billing.services import RENEWAL_GRACE
from plans.models import Plan, UserPlan
from plans.services import get_plan_for

from .test_quota_billing_i1 import (
    T0, deliver, frozen_clock, make_user, reload, subscription_event, sync_paddle,
)


class PaymentOrderingTests(TestCase):
    def setUp(self):
        sync_paddle()
        self.user = make_user("i1-repro-billing@example.test")
        self.pro_price = PaddlePlanMap.objects.get(plan__slug=Plan.PRO).paddle_price_id_monthly
        self.client = APIClient()
        self.ends_at = T0 + timedelta(days=30)

    def test_delayed_older_activation_cannot_restore_access_after_cancellation(self):
        activation = subscription_event(self.user, self.pro_price, ends_at=self.ends_at,
                                        occurred_at=T0, event_id="evt_act")
        cancellation = subscription_event(
            self.user, self.pro_price, event_type="subscription.canceled", status_="canceled",
            ends_at=self.ends_at, occurred_at=T0 + timedelta(hours=2), event_id="evt_cancel")
        older_activation = subscription_event(
            self.user, self.pro_price, event_type="subscription.updated", ends_at=self.ends_at,
            occurred_at=T0 + timedelta(hours=1), event_id="evt_act_late")
        with frozen_clock(T0 + timedelta(hours=3)):
            for envelope in (activation, cancellation, older_activation):
                self.assertEqual(deliver(self.client, envelope).status_code, 200)
            effective = get_plan_for(reload(self.user)).slug
        self.assertEqual(Subscription.objects.get(user=self.user).status, "canceled")
        self.assertEqual(effective, Plan.FREE)

    def test_redelivered_first_period_event_does_not_shorten_a_renewed_expiry(self):
        first = subscription_event(self.user, self.pro_price, ends_at=self.ends_at,
                                   occurred_at=T0, event_id="evt_period1")
        renewed_end = self.ends_at + timedelta(days=30)
        renewal = subscription_event(
            self.user, self.pro_price, event_type="subscription.updated", ends_at=renewed_end,
            occurred_at=self.ends_at, event_id="evt_period2")
        with frozen_clock(self.ends_at):
            deliver(self.client, first)
            deliver(self.client, renewal)
            self.assertEqual(UserPlan.objects.get(user=self.user).expires_at, renewed_end + RENEWAL_GRACE)
            deliver(self.client, first)
        self.assertEqual(UserPlan.objects.get(user=self.user).expires_at, renewed_end + RENEWAL_GRACE)

    def test_cancellation_of_a_superseded_subscription_keeps_the_current_one(self):
        with frozen_clock(T0 + timedelta(hours=3)):
            deliver(self.client, subscription_event(self.user, self.pro_price, sub_id="sub_old",
                                                    ends_at=self.ends_at, event_id="evt_old"))
            deliver(self.client, subscription_event(
                self.user, self.pro_price, sub_id="sub_old", event_type="subscription.canceled",
                status_="canceled", occurred_at=T0 + timedelta(minutes=30), event_id="evt_cancel"))
            deliver(self.client, subscription_event(self.user, self.pro_price, sub_id="sub_new",
                                                    ends_at=self.ends_at, occurred_at=T0 + timedelta(hours=1),
                                                    event_id="evt_new"))
            self.assertEqual(Subscription.objects.get(user=self.user).paddle_subscription_id, "sub_new")
            deliver(self.client, subscription_event(
                self.user, self.pro_price, sub_id="sub_old", event_type="subscription.canceled",
                status_="canceled", ends_at=self.ends_at, occurred_at=T0 + timedelta(hours=2),
                event_id="evt_old_cancel"))
            effective = get_plan_for(reload(self.user)).slug
        self.assertEqual(Subscription.objects.get(user=self.user).paddle_subscription_id, "sub_new")
        self.assertEqual(effective, Plan.PRO)

    def test_duplicate_event_id_cannot_mutate_plan_even_with_new_timestamp(self):
        event = subscription_event(self.user, self.pro_price, ends_at=self.ends_at)
        deliver(self.client, event)
        event["occurred_at"] = self.ends_at.isoformat()
        event["data"]["status"] = "canceled"
        deliver(self.client, event)
        self.assertEqual(SubscriptionEvent.objects.count(), 1)
        self.assertEqual(Subscription.objects.get(user=self.user).status, "active")

    def test_second_active_subscription_does_not_replace_first(self):
        deliver(self.client, subscription_event(self.user, self.pro_price, ends_at=self.ends_at))
        deliver(self.client, subscription_event(
            self.user, self.pro_price, ends_at=self.ends_at, sub_id="sub_other",
            occurred_at=T0 + timedelta(minutes=1), event_id="evt_other"))
        self.assertEqual(Subscription.objects.get(user=self.user).paddle_subscription_id, "sub_i1_a")

    def test_missing_ordering_metadata_is_rejected_before_writing(self):
        for field in ("occurred_at", "event_id"):
            event = subscription_event(self.user, self.pro_price, ends_at=self.ends_at)
            del event[field]
            response = self.client.post(reverse("billing-webhook"), event, format="json")
            self.assertEqual(response.status_code, 400)
        self.assertFalse(SubscriptionEvent.objects.exists())
        self.assertFalse(Subscription.objects.exists())

    def test_missing_period_cannot_grant_permanent_access(self):
        deliver(self.client, subscription_event(self.user, self.pro_price))
        self.assertFalse(Subscription.objects.exists())

    def test_checkout_lease_is_scoped_and_cannot_release_a_later_checkout(self):
        self.client.force_authenticate(user=self.user)
        url = reverse("billing-checkout")
        release = reverse("billing-checkout-release")
        body = {"plan_code": "pro"}
        first = self.client.post(url, body, format="json").json()["checkout_id"]
        other = APIClient()
        other.force_authenticate(user=make_user("another@example.test"))
        def pending(client):
            return client.get(reverse("billing-subscription")).json()["checkout_pending"]

        self.assertTrue(pending(self.client))
        self.assertFalse(pending(other))
        other.post(release, {"checkout_id": first}, format="json")
        self.assertEqual(self.client.post(url, body, format="json").status_code, 409)
        self.client.post(release, {"checkout_id": first}, format="json")
        self.assertFalse(pending(self.client))
        second = self.client.post(url, body, format="json").json()["checkout_id"]
        self.client.post(release, {"checkout_id": first}, format="json")
        self.assertTrue(CheckoutLease.objects.filter(pk=second).exists())
        CheckoutLease.objects.filter(pk=second).update(expires_at=T0 - timedelta(days=3650))
        self.assertFalse(pending(self.client))
        self.assertEqual(self.client.post(url, body, format="json").status_code, 200)
        deliver(APIClient(), subscription_event(self.user, self.pro_price, ends_at=self.ends_at))
        self.assertFalse(CheckoutLease.objects.exists())
        conflict = self.client.post(url, {"plan_code": "premium"}, format="json")
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["code"], "subscription_active")


class ConcurrentBillingTests(APITransactionTestCase):
    def _post_teardown(self):
        # Preserve migration-seeded plans across CockroachDB's test database flush.
        plans = list(Plan.objects.values())
        super()._post_teardown()
        Plan.objects.bulk_create([Plan(**row) for row in plans])

    def setUp(self):
        sync_paddle()
        self.user = make_user("race@example.test")

    def race(self, fn):
        ready = Barrier(2)

        def run():
            try:
                client = APIClient()
                client.force_authenticate(user=reload(self.user))
                ready.wait(timeout=15)
                return fn(client)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(run) for _ in range(2)]
            return sorted(f.result(timeout=30) for f in futures)

    def test_concurrent_checkout_only_opens_one_overlay(self):
        statuses = self.race(lambda client: client.post(
            reverse("billing-checkout"), {"plan_code": "pro"}, format="json").status_code)
        self.assertEqual(statuses, [200, 409])
        self.assertEqual(CheckoutLease.objects.count(), 1)

    def test_concurrent_duplicate_first_event_grants_once(self):
        price = PaddlePlanMap.objects.get(plan__slug=Plan.PRO).paddle_price_id_monthly
        event = subscription_event(self.user, price, ends_at=T0 + timedelta(days=30))
        self.assertEqual(self.race(lambda client: deliver(client, event).status_code), [200, 200])
        self.assertEqual(SubscriptionEvent.objects.filter(applied=True).count(), 1)
        self.assertEqual(Subscription.objects.get(user=self.user).plan.slug, Plan.PRO)
