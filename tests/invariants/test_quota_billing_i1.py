"""I1 quota and billing invariants: passing verification of current, documented behavior.

Each test pins an explicit instant (no wall clock) and uses synthetic users and
synthetic Paddle-shaped events delivered through the real webhook view with the
offline payment provider. Nothing here contacts a paid service.

Gaps where the current behavior contradicts a candidate invariant from the
implementation plan live in `repro_quota_billing_i1.py`, which pytest does not
collect by default. See docs/I1_QUOTA_BILLING_INVARIANTS.md for the mapping
from each invariant to the test that covers it and the decisions still open.
"""
import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connections
from django.test import TestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from billing.models import PaddlePlanMap, Subscription
from billing.services import RENEWAL_GRACE
from plans.models import Plan, UsageEvent, UserPlan
from plans.services import (
    USAGE_WINDOW,
    LimitExceeded,
    enforce_daily_limit,
    get_plan_for,
    limit_resets_at,
    remaining,
    usage_in_window,
    usage_summary,
)
from videos.services.summarize import VideoSummary

User = get_user_model()

# A fixed reference instant. Every test states its clock relative to T0.
T0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
US = timedelta(microseconds=1)

CHAT_PAYLOAD = {
    "youtube_url": "https://example.test/watch?v=i1-chat",
    "query": "What is the key point?",
    "transcription": "Short synthetic transcript.",
    "chat_history": [],
}
SUMMARY_PAYLOAD = {"youtube_url": "https://example.test/watch?v=i1-summary", "transcription": "Synthetic."}


# --------------------------------------------------------------------------- #
# Helpers (plain functions so the repro module can import them without
# re-collecting any test class)
# --------------------------------------------------------------------------- #
@contextmanager
def frozen_clock(at: datetime):
    """Pin every `now()` the quota, plan, sync and model-timestamp code reads."""
    clock = lambda: at  # noqa: E731
    with (
        patch("django.utils.timezone.now", clock),
        patch("plans.services.now", clock),
        patch("sync.services.now", clock),
    ):
        yield


def make_user(email: str):
    user = User.objects.create_user(email=email, name="I1 User", password="i1-pass-12345")
    return User.objects.get(pk=user.pk)


def reload(user):
    return User.objects.get(pk=user.pk)


def seed_event(user, kind: str, at: datetime) -> UsageEvent:
    event = UsageEvent.objects.create(user=user, kind=kind)
    UsageEvent.objects.filter(pk=event.pk).update(created_at=at)
    return UsageEvent.objects.get(pk=event.pk)


def plan_with(slug: str, **limits) -> Plan:
    """An in-memory copy of a seeded plan with overridden limits (nothing saved)."""
    plan = Plan.objects.get(slug=slug)
    for field, value in limits.items():
        setattr(plan, field, value)
    return plan


class ScriptedLLM:
    """Offline LLM double: scripted chat tokens and failures, scripted summary result."""

    def __init__(self, tokens=(), chat_error: Exception | None = None, summary_error: Exception | None = None):
        self.tokens = list(tokens)
        self.chat_error = chat_error
        self.summary_error = summary_error
        self.chat_calls = 0
        self.summary_calls = 0

    def chat_stream(self, messages, *, system=None, **kwargs):
        self.chat_calls += 1
        yield from self.tokens
        if self.chat_error is not None:
            raise self.chat_error

    def structured(self, prompt, response_model, **kwargs):
        self.summary_calls += 1
        if self.summary_error is not None:
            raise self.summary_error
        return VideoSummary(summary="Synthetic summary.", keypoints=["One", "Two"])


def sync_paddle():
    call_command("setup_billing", stdout=StringIO())  # noop provider: deterministic fake ids


def subscription_event(
    user,
    price_id: str,
    *,
    event_type: str = "subscription.created",
    sub_id: str = "sub_i1_a",
    status_: str = "active",
    ends_at: datetime | None = None,
    occurred_at: datetime = T0,
    event_id: str = "evt_i1_1",
    scheduled_change: dict | None = None,
) -> dict:
    """A synthetic, Paddle-Billing-shaped envelope.

    Carries the envelope's `event_id`, `notification_id` and `occurred_at` and
    the entity's `updated_at` so a future ordering fix can rely on them. The
    current handler only reads `event_type` and `data`.
    """
    data = {
        "id": sub_id,
        "status": status_,
        "customer_id": "ctm_i1",
        "custom_data": {"user_id": str(user.id)},
        "items": [{"price": {"id": price_id}}],
        "current_billing_period": (
            {"starts_at": (ends_at - timedelta(days=30)).isoformat(), "ends_at": ends_at.isoformat()}
            if ends_at and status_ not in {"paused", "canceled"}
            else None
        ),
        "scheduled_change": scheduled_change,
        "updated_at": occurred_at.isoformat(),
    }
    return {
        "event_id": event_id,
        "notification_id": f"ntf_{event_id}",
        "event_type": event_type,
        "occurred_at": occurred_at.isoformat(),
        "data": data,
    }


def deliver(client: APIClient, envelope: dict):
    response = client.post(reverse("billing-webhook"), json.dumps(envelope), content_type="application/json")
    assert response.status_code == 200, (envelope["event_id"], response.status_code)
    return response


# --------------------------------------------------------------------------- #
# Rolling window: explicit cutoff and the meaning of each reset field
# --------------------------------------------------------------------------- #
class RollingWindowCutoffTests(APITestCase):
    """Window is `created_at >= now - 24h`: an event still counts at exactly +24h."""

    def setUp(self):
        self.user = make_user("i1-window@example.test")
        self.event = seed_event(self.user, UsageEvent.KIND_SUMMARY, T0)

    def test_event_counts_until_exactly_24h_and_drops_one_microsecond_later(self):
        for at, expected in (
            (T0 + USAGE_WINDOW - US, 1),
            (T0 + USAGE_WINDOW, 1),  # inclusive boundary (current policy)
            (T0 + USAGE_WINDOW + US, 0),
        ):
            with self.subTest(offset=at - T0), frozen_clock(at):
                self.assertEqual(usage_in_window(self.user, UsageEvent.KIND_SUMMARY), expected)
                summary = usage_summary(self.user, Plan.objects.get(slug=Plan.FREE))
                self.assertEqual(summary[UsageEvent.KIND_SUMMARY]["used"], expected)

    def test_both_reset_fields_name_event_plus_window_when_not_over_limit(self):
        plan = plan_with(Plan.FREE, daily_summaries=1)
        with frozen_clock(T0 + timedelta(hours=1)):
            summary = usage_summary(self.user, plan)[UsageEvent.KIND_SUMMARY]
            with self.assertRaises(LimitExceeded) as ctx:
                enforce_daily_limit(self.user, plan, UsageEvent.KIND_SUMMARY)
        expected = (T0 + USAGE_WINDOW).isoformat()
        self.assertEqual(summary["resets_at"], expected)
        self.assertEqual(ctx.exception.detail["resets_at"], expected)

    def test_allowance_returns_one_microsecond_after_the_advertised_reset(self):
        """Pins the current inclusive cutoff: blocked at `resets_at`, allowed just after.

        The repro module asserts the candidate alternative (allowed at `resets_at`).
        """
        plan = plan_with(Plan.FREE, daily_summaries=1)
        with frozen_clock(T0 + USAGE_WINDOW), self.assertRaises(LimitExceeded):
            enforce_daily_limit(self.user, plan, UsageEvent.KIND_SUMMARY)
        with frozen_clock(T0 + USAGE_WINDOW + US):
            enforce_daily_limit(self.user, plan, UsageEvent.KIND_SUMMARY)


class LoweredLimitSurplusTests(APITestCase):
    """Limit lowered below current usage: the counter's next decrease and the next credit differ."""

    def setUp(self):
        self.user = make_user("i1-surplus@example.test")
        self.e1 = seed_event(self.user, UsageEvent.KIND_SUMMARY, T0 - timedelta(hours=3))
        self.e2 = seed_event(self.user, UsageEvent.KIND_SUMMARY, T0 - timedelta(hours=2))
        self.e3 = seed_event(self.user, UsageEvent.KIND_SUMMARY, T0 - timedelta(hours=1))
        self.plan = plan_with(Plan.FREE, daily_summaries=2)
        self.next_decrease = self.e1.created_at + USAGE_WINDOW  # oldest event leaves
        self.next_credit = self.e2.created_at + USAGE_WINDOW  # surplus (e1) must leave first

    def _state(self):
        summary = usage_summary(self.user, self.plan)[UsageEvent.KIND_SUMMARY]
        try:
            enforce_daily_limit(self.user, self.plan, UsageEvent.KIND_SUMMARY)
            blocked_until = None
        except LimitExceeded as exc:
            blocked_until = exc.detail["resets_at"]
        return summary, blocked_until

    def test_fields_differ_and_each_means_what_it_documents(self):
        self.assertNotEqual(self.next_decrease, self.next_credit)

        with frozen_clock(T0):
            summary, blocked_until = self._state()
            self.assertEqual(remaining(self.user, self.plan, UsageEvent.KIND_SUMMARY), 0)
            skip_one = limit_resets_at(self.user, UsageEvent.KIND_SUMMARY, skip=1)
        self.assertEqual(summary, {
            "used": 3, "limit": 2, "remaining": 0, "resets_at": self.next_decrease.isoformat(),
        })
        self.assertEqual(blocked_until, self.next_credit.isoformat())
        self.assertEqual(skip_one, self.next_credit)

        # Just after the counter's advertised decrease: `used` dropped, still no credit.
        with frozen_clock(self.next_decrease + US):
            summary, blocked_until = self._state()
        self.assertEqual((summary["used"], summary["remaining"]), (2, 0))
        self.assertEqual(summary["resets_at"], self.next_credit.isoformat())
        self.assertEqual(blocked_until, self.next_credit.isoformat())

        # Just after the 429's advertised reset: a credit is available.
        with frozen_clock(self.next_credit + US):
            summary, blocked_until = self._state()
        self.assertEqual((summary["used"], summary["remaining"]), (1, 1))
        self.assertIsNone(blocked_until)

    def test_api_exposes_the_same_two_instants(self):
        Plan.objects.filter(slug=Plan.FREE).update(daily_summaries=2)
        client = APIClient()
        client.force_authenticate(user=reload(self.user))
        with frozen_clock(T0):
            me = client.get(reverse("my-plan"))
            blocked = client.post(reverse("summary"), SUMMARY_PAYLOAD, format="json")
        self.assertEqual(me.status_code, status.HTTP_200_OK)
        self.assertEqual(me.json()["usage"]["summary"], {
            "used": 3, "limit": 2, "remaining": 0, "resets_at": self.next_decrease.isoformat(),
        })
        self.assertEqual(blocked.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(blocked.json()["reason"], "daily_summary_limit")
        self.assertEqual(blocked.json()["resets_at"], self.next_credit.isoformat())


# --------------------------------------------------------------------------- #
# Failed AI requests are never charged; a later success is charged exactly once
# --------------------------------------------------------------------------- #
class FailedAIRequestChargingTests(APITestCase):
    def setUp(self):
        self.enterContext(frozen_clock(T0))
        self.user = make_user("i1-failures@example.test")
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def _count(self, kind):
        return UsageEvent.objects.filter(user=self.user, kind=kind).count()

    def _chat(self, llm):
        with patch("videos.services.chat.get_llm", return_value=llm):
            response = self.client.post(reverse("chat"), CHAT_PAYLOAD, format="json")
            body = b"".join(response.streaming_content)
        return response, body

    def test_chat_failures_before_and_after_a_token_then_success_charge_once(self):
        attempts = [
            (ScriptedLLM(chat_error=RuntimeError("before first token")), False),
            (ScriptedLLM(tokens=["partial"], chat_error=RuntimeError("after a token")), False),
            (ScriptedLLM(tokens=["ok"]), True),
        ]
        for llm, succeeds in attempts:
            response, body = self._chat(llm)
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(b"data: [DONE]\n\n" in body, succeeds)
            self.assertEqual(llm.chat_calls, 1)
            self.assertEqual(self._count(UsageEvent.KIND_CHAT), int(succeeds))

    def test_failed_chat_does_not_consume_the_last_credit(self):
        limit = Plan.objects.get(slug=Plan.FREE).daily_chat_messages
        for _ in range(limit - 1):
            seed_event(self.user, UsageEvent.KIND_CHAT, T0 - timedelta(hours=1))
        with frozen_clock(T0):
            self._chat(ScriptedLLM(tokens=["x"], chat_error=RuntimeError("drop")))
            response, body = self._chat(ScriptedLLM(tokens=["ok"]))
            self.assertTrue(body.endswith(b"data: [DONE]\n\n"))
            refused = self.client.post(reverse("chat"), CHAT_PAYLOAD, format="json")
        self.assertEqual(self._count(UsageEvent.KIND_CHAT), limit)
        self.assertEqual(refused.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_client_disconnect_mid_stream_is_not_charged_current_behavior(self):
        """Current behavior, pending a policy decision (provider cost is still incurred)."""
        llm = ScriptedLLM(tokens=["first", "second"])
        with patch("videos.services.chat.get_llm", return_value=llm):
            response = self.client.post(reverse("chat"), CHAT_PAYLOAD, format="json")
            stream = iter(response.streaming_content)
            self.assertEqual(next(stream), b'data: "first"\n\n')
            # What the WSGI server does when the client goes away. Its
            # request_finished signal would close the test transaction's
            # connection, so keep that one connection open.
            with patch.object(connections["default"], "close_if_unusable_or_obsolete"):
                response.close()
        self.assertEqual(self._count(UsageEvent.KIND_CHAT), 0)

    def test_summary_provider_failure_then_success_charges_once(self):
        failing = ScriptedLLM(summary_error=RuntimeError("provider 503"))
        with patch("videos.services.summarize.get_llm", return_value=failing):
            failed = self.client.post(reverse("summary"), SUMMARY_PAYLOAD, format="json")
        self.assertEqual(failed.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertEqual(self._count(UsageEvent.KIND_SUMMARY), 0)

        ok = ScriptedLLM()
        with patch("videos.services.summarize.get_llm", return_value=ok):
            succeeded = self.client.post(reverse("summary"), SUMMARY_PAYLOAD, format="json")
        self.assertEqual(succeeded.status_code, status.HTTP_200_OK)
        self.assertEqual((failing.summary_calls, ok.summary_calls), (1, 1))
        self.assertEqual(self._count(UsageEvent.KIND_SUMMARY), 1)

    def test_summary_usage_write_failure_returns_error_and_records_nothing(self):
        with (
            patch("videos.services.summarize.get_llm", return_value=ScriptedLLM()),
            patch("videos.views.record_usage", side_effect=RuntimeError("ledger down")),
        ):
            response = self.client.post(reverse("summary"), SUMMARY_PAYLOAD, format="json")
        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertEqual(self._count(UsageEvent.KIND_SUMMARY), 0)

    def test_failed_summary_does_not_consume_the_last_credit(self):
        limit = Plan.objects.get(slug=Plan.FREE).daily_summaries
        for _ in range(limit - 1):
            seed_event(self.user, UsageEvent.KIND_SUMMARY, T0 - timedelta(hours=1))
        with frozen_clock(T0):
            with patch("videos.services.summarize.get_llm",
                       return_value=ScriptedLLM(summary_error=RuntimeError("timeout"))):
                self.client.post(reverse("summary"), SUMMARY_PAYLOAD, format="json")
            with patch("videos.services.summarize.get_llm", return_value=ScriptedLLM()):
                ok = self.client.post(reverse("summary"), SUMMARY_PAYLOAD, format="json")
            refused = self.client.post(reverse("summary"), SUMMARY_PAYLOAD, format="json")
        self.assertEqual(ok.status_code, status.HTTP_200_OK)
        self.assertEqual(refused.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(self._count(UsageEvent.KIND_SUMMARY), limit)


# --------------------------------------------------------------------------- #
# Payment events
# --------------------------------------------------------------------------- #
class _BillingCase(TestCase):
    def setUp(self):
        sync_paddle()
        self.user = make_user("i1-billing@example.test")
        self.pro_price = PaddlePlanMap.objects.get(plan__slug=Plan.PRO).paddle_price_id_monthly
        self.client = APIClient()
        self.ends_at = T0 + timedelta(days=30)

    def _snapshot(self):
        """Every row a subscription event may touch, for no-duplicate-side-effect checks."""
        return {
            "subscriptions": list(Subscription.objects.filter(user=self.user).values(
                "id", "plan__slug", "paddle_subscription_id", "status", "billing_cycle",
                "current_period_end", "cancel_at_period_end")),
            "user_plans": list(UserPlan.objects.filter(user=self.user).values("id", "plan__slug", "expires_at")),
            "usage_events": UsageEvent.objects.filter(user=self.user).count(),
        }


class DuplicatePaymentDeliveryTests(_BillingCase):
    def test_replayed_activation_keeps_one_subscription_and_original_expiry(self):
        envelope = subscription_event(self.user, self.pro_price, ends_at=self.ends_at)
        with frozen_clock(T0):
            first = deliver(self.client, envelope)
            after_first = self._snapshot()
            second = deliver(self.client, envelope)
            after_second = self._snapshot()
            effective = get_plan_for(reload(self.user))

        self.assertEqual((first.status_code, second.status_code), (200, 200))
        self.assertEqual(after_first, after_second)
        self.assertEqual(len(after_second["subscriptions"]), 1)
        self.assertEqual(len(after_second["user_plans"]), 1)
        self.assertEqual(after_second["user_plans"][0]["expires_at"], self.ends_at + RENEWAL_GRACE)
        self.assertEqual(effective.slug, Plan.PRO)

    def test_replayed_cancellation_is_idempotent(self):
        with frozen_clock(T0):
            deliver(self.client, subscription_event(self.user, self.pro_price, ends_at=self.ends_at))
            cancel = subscription_event(
                self.user, self.pro_price, event_type="subscription.canceled", status_="canceled",
                ends_at=self.ends_at, occurred_at=T0 + timedelta(hours=1), event_id="evt_i1_2")
            deliver(self.client, cancel)
            once = self._snapshot()
            deliver(self.client, cancel)
            self.assertEqual(self._snapshot(), once)
            self.assertEqual(get_plan_for(reload(self.user)).slug, Plan.FREE)


class ActivationAndExpiryTests(_BillingCase):
    """Effective plan, displayed allowance, sync mode and checkout agree at each instant."""

    def _observe(self, at: datetime) -> dict:
        user = reload(self.user)
        client = APIClient()
        client.force_authenticate(user=user)
        with frozen_clock(at):
            effective = get_plan_for(user).slug
            me = client.get(reverse("my-plan")).json()
            sync = client.get(reverse("sync-status")).json()
            checkout = client.post(reverse("billing-checkout"), {"plan_code": "pro"}, format="json")
        return {
            "effective": effective,
            "displayed_plan": me["plan"]["slug"],
            "displayed_summary_limit": me["usage"]["summary"]["limit"],
            "displayed_cloud_sync": me["plan"]["cloud_sync"],
            "sync_mode": sync["mode"],
            "sync_plan": sync["plan"],
            "checkout_status": checkout.status_code,
        }

    def _expect(self, slug: str, sync_mode: str) -> dict:
        plan = Plan.objects.get(slug=slug)
        return {
            "effective": slug,
            "displayed_plan": slug,
            "displayed_summary_limit": plan.daily_summaries,
            "displayed_cloud_sync": plan.cloud_sync,
            "sync_mode": sync_mode,
            "sync_plan": slug,
            "checkout_status": 200,  # current behavior: checkout is not gated on entitlement
        }

    def test_period_end_grace_boundary(self):
        with frozen_clock(T0):
            deliver(self.client, subscription_event(self.user, self.pro_price, ends_at=self.ends_at))
        expires_at = self.ends_at + RENEWAL_GRACE
        self.assertEqual(UserPlan.objects.get(user=self.user).expires_at, expires_at)

        paid, free = self._expect(Plan.PRO, "enabled"), self._expect(Plan.FREE, "unavailable")
        for at, expected in (
            (self.ends_at - US, paid),
            (self.ends_at, paid),  # still inside the grace window
            (expires_at - US, paid),
            (expires_at, free),  # `expires_at > now` is required: exclusive at the instant
            (expires_at + US, free),
        ):
            with self.subTest(at=at.isoformat()):
                self.assertEqual(self._observe(at), expected)

    def test_scheduled_cancellation_keeps_access_until_canceled_event(self):
        with frozen_clock(T0):
            deliver(self.client, subscription_event(self.user, self.pro_price, ends_at=self.ends_at))
            deliver(self.client, subscription_event(
                self.user, self.pro_price, event_type="subscription.updated", ends_at=self.ends_at,
                occurred_at=T0 + timedelta(days=1), event_id="evt_i1_2",
                scheduled_change={"action": "cancel", "effective_at": self.ends_at.isoformat()}))
        sub = Subscription.objects.get(user=self.user)
        self.assertTrue(sub.cancel_at_period_end)
        self.assertEqual(sub.status, "active")
        self.assertEqual(self._observe(self.ends_at - US), self._expect(Plan.PRO, "enabled"))

        # Paddle sends subscription.canceled when the period ends: access stops then,
        # not at the end of the renewal grace window.
        with frozen_clock(self.ends_at):
            deliver(self.client, subscription_event(
                self.user, self.pro_price, event_type="subscription.canceled", status_="canceled",
                ends_at=self.ends_at, occurred_at=self.ends_at, event_id="evt_i1_3"))
        self.assertEqual(self._observe(self.ends_at + US), self._expect(Plan.FREE, "unavailable"))

    def test_non_active_statuses_downgrade_immediately_and_trialing_grants(self):
        cases = [("trialing", Plan.PRO, "enabled"), ("past_due", Plan.FREE, "unavailable"),
                 ("paused", Plan.FREE, "unavailable"), ("canceled", Plan.FREE, "unavailable")]
        for index, (status_, slug, mode) in enumerate(cases):
            with self.subTest(status=status_):
                with frozen_clock(T0):
                    deliver(self.client, subscription_event(
                        self.user, self.pro_price, event_type="subscription.updated", status_=status_,
                        ends_at=self.ends_at, event_id=f"evt_i1_s{index}"))
                self.assertEqual(self._observe(T0 + US), self._expect(slug, mode))
