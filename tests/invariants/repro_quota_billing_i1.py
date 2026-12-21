"""I1 gap reproductions. NOT part of passing verification.

The file name does not match pytest's `python_files` patterns, so `pytest`,
`./scripts/test-backend` and `./scripts/verify` never collect it. Run it on purpose:

    ./scripts/test-backend tests/invariants/repro_quota_billing_i1.py

Every test asserts a *candidate* invariant taken from the implementation plan
(section 7, I1) and fails against the current code. Several depend on a policy
decision that has not been made; each docstring names it. Do not move a test
into passing verification until the policy is decided and the narrow fix has
been reviewed. See docs/I1_QUOTA_BILLING_INVARIANTS.md.
"""
import threading
from datetime import timedelta
from unittest.mock import patch

from django.db import connections
from django.test import TestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase

from billing.models import PaddlePlanMap, Subscription
from billing.services import RENEWAL_GRACE
from plans.models import Plan, UsageEvent, UserPlan
from plans.services import USAGE_WINDOW, LimitExceeded, enforce_daily_limit, get_plan_for

from .test_quota_billing_i1 import (
    CHAT_PAYLOAD,
    SUMMARY_PAYLOAD,
    T0,
    ScriptedLLM,
    deliver,
    frozen_clock,
    make_user,
    plan_with,
    reload,
    seed_event,
    subscription_event,
    sync_paddle,
)


# --------------------------------------------------------------------------- #
# GAP-1 · Advertised reset instant vs enforcement cutoff
# --------------------------------------------------------------------------- #
class ResetInstantReproTests(APITestCase):
    def test_allowance_is_available_at_the_advertised_resets_at(self):
        """Decision needed: is the window `[now-24h, now]` (current) or `(now-24h, now]`?

        `resets_at` is documented as "the moment the rolling window returns an
        allowance", but at exactly that instant enforcement still counts the
        event (`created_at >= now - 24h`). Either make the filter exclusive
        (`created_at__gt`) or advertise `event + 24h + 1µs`.
        """
        user = make_user("i1-repro-reset@example.test")
        seed_event(user, UsageEvent.KIND_SUMMARY, T0)
        plan = plan_with(Plan.FREE, daily_summaries=1)
        with frozen_clock(T0 + USAGE_WINDOW):
            try:
                enforce_daily_limit(user, plan, UsageEvent.KIND_SUMMARY)
            except LimitExceeded as exc:
                self.fail(f"Blocked at the advertised reset instant {exc.detail['resets_at']}")


# --------------------------------------------------------------------------- #
# GAP-2 · Last credit can be spent twice (soft cap)
# --------------------------------------------------------------------------- #
class LastChatCreditInterleavingReproTests(APITestCase):
    def test_two_chats_admitted_on_the_last_credit_charge_at_most_once(self):
        """Decision needed: is the daily limit a hard cap?

        ChatView checks the count before streaming and records just before `[DONE]`,
        with nothing reserved in between. Two requests admitted while one
        credit remains both stream and both record. No thread is needed: the
        check runs when the view returns, the charge when the stream is consumed.
        If it is a hard cap, the second request needs a defined result (429
        before streaming is the natural one) and a reservation released on failure.
        """
        user = make_user("i1-repro-chat-race@example.test")
        limit = Plan.objects.get(slug=Plan.FREE).daily_chat_messages
        for _ in range(limit - 1):
            seed_event(user, UsageEvent.KIND_CHAT, T0 - timedelta(hours=1))
        first, second = APIClient(), APIClient()
        first.force_authenticate(user=reload(user))
        second.force_authenticate(user=reload(user))

        with frozen_clock(T0), patch("videos.services.chat.get_llm", return_value=ScriptedLLM(tokens=["ok"])):
            a = first.post(reverse("chat"), CHAT_PAYLOAD, format="json")
            b = second.post(reverse("chat"), CHAT_PAYLOAD, format="json")
            bodies = [b"".join(r.streaming_content) if r.streaming else r.content for r in (a, b)]

        charged = UsageEvent.objects.filter(user=user, kind=UsageEvent.KIND_CHAT).count()
        statuses = sorted([a.status_code, b.status_code])
        self.assertLessEqual(charged, limit, f"statuses={statuses} bodies={bodies}")
        self.assertEqual(statuses, [200, 429])


class LastSummaryCreditThreadRaceReproTests(APITransactionTestCase):
    """Two independent DB connections; ordering via Events, no sleeps."""

    def _post_teardown(self):
        # Same workaround as test_quota_concurrency: keep the migration-seeded plans.
        saved_plans = list(Plan.objects.values())
        super()._post_teardown()
        if saved_plans:
            Plan.objects.bulk_create([Plan(**row) for row in saved_plans])

    def test_second_summary_while_first_generates_cannot_spend_the_last_credit(self):
        """Decision needed: hard cap or soft cap (see GAP-2 above).

        Request A is admitted and blocks inside generation. Request B starts
        only then and either reaches generation too (current: both charged) or
        is refused before generation (hard cap). Avoid holding a DB
        transaction open across the provider call in any fix.
        """
        user = make_user("i1-repro-summary-race@example.test")
        limit = Plan.objects.get(slug=Plan.FREE).daily_summaries
        for _ in range(limit - 1):
            seed_event(user, UsageEvent.KIND_SUMMARY, T0 - timedelta(hours=1))

        a_generating = threading.Event()
        release_a = threading.Event()
        lock = threading.Lock()
        callers = []

        def fake_generate(youtube_url, transcript, slice_time):
            with lock:
                callers.append(threading.current_thread().name)
                first = len(callers) == 1
            if first:
                a_generating.set()
                if not release_a.wait(timeout=15):
                    raise RuntimeError("B never finished")
            else:
                release_a.set()
            return {"success": True, "summary": "s", "keypoints": []}, 200

        results, errors = {}, []

        def run(name, before=None, after=None):
            try:
                if before is not None and not before.wait(timeout=15):
                    raise RuntimeError(f"{name}: timed out waiting to start")
                client = APIClient()
                client.force_authenticate(user=reload(user))
                results[name] = client.post(reverse("summary"), SUMMARY_PAYLOAD, format="json")
            except BaseException as exc:  # surfaced below
                errors.append((name, exc))
            finally:
                if after is not None:
                    after.set()
                connections.close_all()

        with frozen_clock(T0), patch("videos.views.generate_summary", side_effect=fake_generate):
            threads = [
                threading.Thread(target=run, args=("a",), name="a"),
                threading.Thread(target=run, args=("b", a_generating, release_a), name="b"),
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
                self.assertFalse(t.is_alive(), f"{t.name} hung")

        self.assertEqual(errors, [])
        charged = UsageEvent.objects.filter(user=user, kind=UsageEvent.KIND_SUMMARY).count()
        self.assertLessEqual(
            charged, limit,
            f"a={results['a'].status_code} b={results['b'].status_code} generated_by={callers}")
        self.assertEqual(results["b"].status_code, status.HTTP_429_TOO_MANY_REQUESTS)


# --------------------------------------------------------------------------- #
# GAP-3 · Payment event ordering and identity
# --------------------------------------------------------------------------- #
class PaymentOrderingReproTests(TestCase):
    """The handler receives only `event_type` and `data`; envelope `event_id` and
    `occurred_at` are dropped, and `data.updated_at` is ignored."""

    def setUp(self):
        sync_paddle()
        self.user = make_user("i1-repro-billing@example.test")
        self.pro_price = PaddlePlanMap.objects.get(plan__slug=Plan.PRO).paddle_price_id_monthly
        self.client = APIClient()
        self.ends_at = T0 + timedelta(days=30)

    def test_delayed_older_activation_cannot_restore_access_after_cancellation(self):
        """Decision needed: ordering rule (e.g. by `data.updated_at` / `occurred_at`
        per subscription id) or reconciliation via the Paddle API."""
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
        """Same ordering decision. The replayed event is a duplicate (same event_id)
        delivered after a renewal; today it rolls `expires_at` back a period."""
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
        """Decision needed: may a user hold more than one Paddle subscription?

        Checkout is not gated on an existing subscription, and `Subscription`
        is one row per user keyed by user, not by Paddle subscription id. A
        cancellation for the old subscription revokes the new one.
        """
        with frozen_clock(T0 + timedelta(hours=3)):
            deliver(self.client, subscription_event(self.user, self.pro_price, sub_id="sub_old",
                                                    ends_at=self.ends_at, event_id="evt_old"))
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
