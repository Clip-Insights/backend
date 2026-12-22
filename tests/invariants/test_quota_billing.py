"""Quota and billing invariant tests (backlog item I1).

Pins rolling-window boundary semantics, lowered-limit surplus expiry,
last-credit concurrency, failed-AI-request billing recovery, duplicate and
out-of-order Paddle webhook handling, and cross-surface entitlement agreement
across activation, renewal grace, scheduled cancellation, expiry, and downgrade.

Daily AI limits are a soft cap (maintainer decision, 21 December 2026): requests
admitted while a credit remains may all finish and are all charged, and the next
request is refused.
"""
import hashlib
import hmac
import json
import os
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection, connections
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase

from billing.models import PaddlePlanMap, Subscription
from billing.services import RENEWAL_GRACE, apply_subscription_event
from integrations.payment.paddle import PaddlePayment
from plans import services as plan_services
from plans.models import Plan, UsageEvent, UserPlan
from plans.services import (
    USAGE_WINDOW,
    LimitExceeded,
    enforce_daily_limit,
    get_plan_for,
    remaining,
    usage_in_window,
    usage_summary,
)
from sync.models import SyncState
from sync.serializers import to_millis
from sync.services import MODE_ENABLED, MODE_READ_ONLY, MODE_UNAVAILABLE, sync_mode
from videos.services.summarize import VideoSummary

User = get_user_model()

WEBHOOK_SECRET = "whsec_i1_test_secret"
BASE_TIME = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
SYNTHETIC_SUMMARY_PAYLOAD = {
    "youtube_url": "https://example.test/watch?v=i1-summary",
    "transcription": "Synthetic transcript text for I1 invariant testing.",
}
SYNTHETIC_CHAT_PAYLOAD = {
    "youtube_url": "https://example.test/watch?v=i1-chat",
    "query": "Summarize the key takeaway.",
    "transcription": "Short transcript.",
    "chat_history": [],
}


def make_user(email: str | None = None, plan_slug: str | None = None):
    email = email or f"i1-{uuid.uuid4().hex[:8]}@example.test"
    user = User.objects.create_user(email=email, name="I1 User", password="StrongPass1!")
    if plan_slug is not None and plan_slug != Plan.FREE:
        UserPlan.objects.filter(user=user).update(plan=Plan.objects.get(slug=plan_slug))
    return User.objects.get(pk=user.pk)


def reload_user(user):
    """Fresh instance without OneToOne reverse cache, matching a real HTTP request."""
    return User.objects.get(pk=user.pk)


def seed_usage_event(user, kind: str, created_at: datetime) -> UsageEvent:
    event = UsageEvent.objects.create(user=user, kind=kind)
    UsageEvent.objects.filter(pk=event.pk).update(created_at=created_at)
    event.refresh_from_db()
    return event


@contextmanager
def frozen_clock(at: datetime):
    """Patch `now` across plans, sync and billing without external dependencies."""
    with (
        patch("plans.services.now", return_value=at),
        patch("sync.services.now", return_value=at),
        patch("sync.models.now", return_value=at),
        patch("sync.serializers.now", return_value=at),
        patch("billing.services.now", return_value=at),
    ):
        yield


def build_paddle_event_data(
    user,
    price_id: str,
    *,
    ends_at: datetime,
    sub_status: str = "active",
    sub_id: str = "sub_i1_123",
    customer_id: str = "ctm_i1_123",
    scheduled_change: dict | None = None,
) -> dict:
    data: dict = {
        "id": sub_id,
        "status": sub_status,
        "customer_id": customer_id,
        "custom_data": {"user_id": str(user.id)},
        "items": [{"price": {"id": price_id}}],
        "current_billing_period": {"ends_at": ends_at.isoformat()},
    }
    if scheduled_change is not None:
        data["scheduled_change"] = scheduled_change
    return data


def sign_paddle_payload(payload: dict, *, secret: str = WEBHOOK_SECRET, ts: str = "1781524800") -> tuple[bytes, str]:
    raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), f"{ts}:".encode("utf-8") + raw_body, hashlib.sha256).hexdigest()
    return raw_body, f"ts={ts};h1={digest}"


def make_paddle_provider(secret: str = WEBHOOK_SECRET) -> PaddlePayment:
    with patch.dict(os.environ, {"PADDLE_WEBHOOK_SECRET": secret, "PADDLE_ENV": "sandbox"}):
        return PaddlePayment()


# --------------------------------------------------------------------------- #
# Scenario 1: Rolling window
# --------------------------------------------------------------------------- #
class RollingWindowInvariantTests(APITestCase):
    """Scenario 1: exact 24h rolling-window boundaries and lowered-limit surplus expiry."""

    def setUp(self):
        self.user = make_user("window@example.test")
        self.free = Plan.objects.get(slug=Plan.FREE)

    def test_rolling_window_24h_boundary_is_inclusive_at_exact_cutoff(self):
        """Scenario 1 (Rolling window): pins the inclusive lower-bound policy `created_at >= now() - USAGE_WINDOW`.

        Events created 1 us before the 24-hour cutoff are outside the window;
        events at exactly `now() - 24h` and 1 us after the cutoff both count
        in `usage_in_window`, `enforce_daily_limit`, `usage_summary`, and
        `/api/plans/me/`. Advancing the clock by 1 us expires the boundary event.
        """
        Plan.objects.filter(pk=self.free.pk).update(daily_summaries=2)
        plan_services._plan_cache.clear()
        plan = Plan.objects.get(pk=self.free.pk)

        cutoff = BASE_TIME - USAGE_WINDOW
        before_cutoff = cutoff - timedelta(microseconds=1)
        at_cutoff = cutoff
        after_cutoff = cutoff + timedelta(microseconds=1)

        seed_usage_event(self.user, UsageEvent.KIND_SUMMARY, before_cutoff)
        seed_usage_event(self.user, UsageEvent.KIND_SUMMARY, at_cutoff)
        seed_usage_event(self.user, UsageEvent.KIND_SUMMARY, after_cutoff)

        with frozen_clock(BASE_TIME):
            self.assertEqual(usage_in_window(self.user, UsageEvent.KIND_SUMMARY), 2)
            self.assertEqual(remaining(self.user, plan, UsageEvent.KIND_SUMMARY), 0)

            with self.assertRaises(LimitExceeded) as ctx:
                enforce_daily_limit(self.user, plan, UsageEvent.KIND_SUMMARY)
            self.assertEqual(ctx.exception.detail["reason"], "daily_summary_limit")
            self.assertEqual(ctx.exception.detail["resets_at"], (at_cutoff + USAGE_WINDOW).isoformat())

            summary = usage_summary(self.user, plan)[UsageEvent.KIND_SUMMARY]
            self.assertEqual(summary["used"], 2)
            self.assertEqual(summary["limit"], 2)
            self.assertEqual(summary["remaining"], 0)
            self.assertEqual(summary["resets_at"], (at_cutoff + USAGE_WINDOW).isoformat())

            self.client.force_authenticate(user=reload_user(self.user))
            me_resp = self.client.get(reverse("my-plan"))
            self.assertEqual(me_resp.status_code, status.HTTP_200_OK)
            self.assertEqual(me_resp.json()["usage"]["summary"], summary)

        # 1 us later, the exact-boundary event drops out; only `after_cutoff` remains counted.
        tick = BASE_TIME + timedelta(microseconds=1)
        with frozen_clock(tick):
            self.assertEqual(usage_in_window(self.user, UsageEvent.KIND_SUMMARY), 1)
            self.assertEqual(remaining(self.user, plan, UsageEvent.KIND_SUMMARY), 1)
            enforce_daily_limit(self.user, plan, UsageEvent.KIND_SUMMARY)

            summary_after = usage_summary(self.user, plan)[UsageEvent.KIND_SUMMARY]
            self.assertEqual(summary_after["used"], 1)
            self.assertEqual(summary_after["remaining"], 1)
            self.assertEqual(summary_after["resets_at"], (after_cutoff + USAGE_WINDOW).isoformat())

    def test_lowered_limit_with_surplus_usage_distinguishes_summary_and_429_resets_at(self):
        """Scenario 1 (Lowered limit with surplus usage): verifies remaining clamping and divergent reset timestamps.

        When an admin lowers `daily_summaries` below current usage (`used > limit`):
        - `remaining` is clamped to 0.
        - `LimitExceeded.resets_at` equals the expiry of the `(used - limit + 1)`-th
          oldest event (skipping surplus events), i.e. when the next credit frees up.
        - `usage_summary`'s `resets_at` equals the expiry of the oldest event,
          i.e. when the `used` counter next decreases — which is earlier than the
          429's `resets_at`.
        """
        e1 = BASE_TIME - timedelta(hours=4)  # 1st oldest -> next counter decrease
        e2 = BASE_TIME - timedelta(hours=3)  # 2nd oldest
        e3 = BASE_TIME - timedelta(hours=2)  # 3rd oldest = (4 - 2 + 1)-th -> next free credit
        e4 = BASE_TIME - timedelta(hours=1)  # 4th oldest
        for ts in (e1, e2, e3, e4):
            seed_usage_event(self.user, UsageEvent.KIND_SUMMARY, ts)

        # Admin lowers plan limit from default down to 2 while 4 events are active in window.
        Plan.objects.filter(pk=self.free.pk).update(daily_summaries=2)
        plan_services._plan_cache.clear()
        lowered_plan = Plan.objects.get(pk=self.free.pk)

        with frozen_clock(BASE_TIME):
            self.assertEqual(usage_in_window(self.user, UsageEvent.KIND_SUMMARY), 4)
            self.assertEqual(remaining(self.user, lowered_plan, UsageEvent.KIND_SUMMARY), 0)

            with self.assertRaises(LimitExceeded) as ctx:
                enforce_daily_limit(self.user, lowered_plan, UsageEvent.KIND_SUMMARY)
            limit_429_resets_at = ctx.exception.detail["resets_at"]
            self.assertEqual(limit_429_resets_at, (e3 + USAGE_WINDOW).isoformat())

            summary = usage_summary(self.user, lowered_plan)[UsageEvent.KIND_SUMMARY]
            self.assertEqual(summary["used"], 4)
            self.assertEqual(summary["limit"], 2)
            self.assertEqual(summary["remaining"], 0)
            self.assertEqual(summary["resets_at"], (e1 + USAGE_WINDOW).isoformat())

            # Documented divergence: counter decreases before a credit becomes available.
            self.assertNotEqual(summary["resets_at"], limit_429_resets_at)
            self.assertLess(
                datetime.fromisoformat(summary["resets_at"]),
                datetime.fromisoformat(limit_429_resets_at),
            )

            self.client.force_authenticate(user=reload_user(self.user))
            me_summary = self.client.get(reverse("my-plan")).json()["usage"]["summary"]
            self.assertEqual(me_summary, summary)

        # 1 us after e1 expires: `used` decreased to 3, but still over limit (remaining=0).
        with frozen_clock(e1 + USAGE_WINDOW + timedelta(microseconds=1)):
            self.assertEqual(usage_in_window(self.user, UsageEvent.KIND_SUMMARY), 3)
            self.assertEqual(remaining(self.user, lowered_plan, UsageEvent.KIND_SUMMARY), 0)
            with self.assertRaises(LimitExceeded) as ctx:
                enforce_daily_limit(self.user, lowered_plan, UsageEvent.KIND_SUMMARY)
            self.assertEqual(ctx.exception.detail["resets_at"], (e3 + USAGE_WINDOW).isoformat())

        # 1 us after e3 expires: `used` drops to 1 (< 2), unlocking the first free credit.
        with frozen_clock(e3 + USAGE_WINDOW + timedelta(microseconds=1)):
            self.assertEqual(usage_in_window(self.user, UsageEvent.KIND_SUMMARY), 1)
            self.assertEqual(remaining(self.user, lowered_plan, UsageEvent.KIND_SUMMARY), 1)
            enforce_daily_limit(self.user, lowered_plan, UsageEvent.KIND_SUMMARY)


# --------------------------------------------------------------------------- #
# Scenario 2: Last-credit race
# --------------------------------------------------------------------------- #
class LastCreditRaceTests(APITransactionTestCase):
    """Scenario 2: concurrent requests competing for a user's last remaining daily credit."""

    def _post_teardown(self):
        # CockroachDB cannot defer FK checks during Django's serialized_rollback,
        # so preserve the migration-seeded Plan rows across TransactionTestCase flush.
        saved_plans = list(Plan.objects.values())
        super()._post_teardown()
        if saved_plans:
            Plan.objects.bulk_create([Plan(**row) for row in saved_plans])

    def setUp(self):
        cache.clear()
        self.plan = Plan.objects.get(slug=Plan.FREE)
        self.user = make_user()
        self.limit = self.plan.daily_summaries
        # Leave exactly ONE remaining summary credit.
        for _ in range(self.limit - 1):
            UsageEvent.objects.create(user=self.user, kind=UsageEvent.KIND_SUMMARY)

    def test_overlapping_requests_for_last_summary_credit_follow_the_soft_cap(self):
        """Scenario 2 (Last-credit race): two concurrent SummaryView requests for 1 remaining credit.

        Soft cap: both were admitted while a credit remained, so both succeed and
        each is charged once, one over the limit. The next request is refused with
        429 before it reaches the provider and is not charged.
        Uses a threading.Barrier inside the stubbed LLM provider so both threads
        pass `enforce_daily_limit` before either calls `record_usage` (no sleeps).
        """
        barrier = threading.Barrier(2, timeout=10)
        entered_lock = threading.Lock()
        entered_threads: set[int] = set()

        class BarrierSummaryLLM:
            def structured(self, prompt, response_model, **kwargs):
                with entered_lock:
                    entered_threads.add(threading.get_ident())
                try:
                    barrier.wait()
                except threading.BrokenBarrierError:
                    # The peer was refused before reaching the provider and aborted
                    # the barrier; finish now so the status assertion reports it.
                    pass
                return VideoSummary(summary="Concurrent summary.", keypoints=["Point 1"])

        results: dict[str, object] = {}
        errors: list[tuple[str, BaseException]] = []

        def worker(name: str):
            tid = threading.get_ident()
            try:
                client = APIClient()
                client.force_authenticate(user=User.objects.get(pk=self.user.pk))
                results[name] = client.post(
                    reverse("summary"),
                    SYNTHETIC_SUMMARY_PAYLOAD,
                    format="json",
                )
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append((name, exc))
            finally:
                with entered_lock:
                    did_enter = tid in entered_threads
                if not did_enter:
                    barrier.abort()
                connection.close()
                connections.close_all()

        with patch("videos.services.summarize.get_llm", return_value=BarrierSummaryLLM()):
            threads = [
                threading.Thread(target=worker, args=("t1",), name="i1-race-1"),
                threading.Thread(target=worker, args=("t2",), name="i1-race-2"),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=15)
                self.assertFalse(thread.is_alive(), f"Thread {thread.name} hung")

        self.assertEqual(errors, [], f"Worker thread raised: {errors!r}")

        def recorded() -> int:
            return UsageEvent.objects.filter(user=self.user, kind=UsageEvent.KIND_SUMMARY).count()

        self.assertEqual([results["t1"].status_code, results["t2"].status_code], [200, 200])
        self.assertEqual(recorded(), self.limit + 1)

        client = APIClient()
        client.force_authenticate(user=User.objects.get(pk=self.user.pk))
        with patch("videos.services.summarize.get_llm") as get_llm:
            refused = client.post(reverse("summary"), SYNTHETIC_SUMMARY_PAYLOAD, format="json")
        self.assertEqual(refused.status_code, 429)
        self.assertEqual(refused.json()["code"], "limit_exceeded")
        self.assertEqual(refused.json()["reason"], "daily_summary_limit")
        get_llm.assert_not_called()
        self.assertEqual(recorded(), self.limit + 1)


# --------------------------------------------------------------------------- #
# Scenario 3: Failed AI request
# --------------------------------------------------------------------------- #
class _StubSummaryLLM:
    def __init__(self, *, error: Exception | None = None):
        self._error = error

    def structured(self, prompt, response_model, **kwargs):
        if self._error is not None:
            raise self._error
        return VideoSummary(summary="Recovered summary.", keypoints=["Point A"])


class _StubChatLLM:
    def __init__(self, tokens=(), *, error: Exception | None = None):
        self._tokens = list(tokens)
        self._error = error
        self.calls = 0

    def chat_stream(self, messages, *, system=None, **kwargs):
        self.calls += 1
        for token in self._tokens:
            yield token
        if self._error is not None:
            raise self._error


class FailedAIRequestInvariantTests(APITestCase):
    """Scenario 3: failed AI provider / accounting requests never consume quota; later success charges once.

    Note: exact SSE wire bytes and `usage_delta == 0` for `error_before_token`,
    `error_after_token`, and `accounting_error_after_tokens` across both
    `/api/videos/chat/` and `/api/textutils/chat/` are already pinned in
    `videos/test_chat_contract.py` against `contracts/chat/v1/`. The tests here
    complement those contract checks by verifying end-to-end summary provider
    exceptions and that failed attempts preserve the user's last credit for a
    subsequent successful retry that records exactly one UsageEvent.
    """

    def setUp(self):
        self.user = make_user("ai-fail@example.test")
        self.free = Plan.objects.get(slug=Plan.FREE)
        self.client.force_authenticate(user=self.user)

    def test_summary_provider_exception_is_not_charged_and_later_success_records_one_event(self):
        """Scenario 3 (Summary failure & recovery): provider error charges 0; later success charges 1."""
        limit = self.free.daily_summaries
        for _ in range(limit - 1):
            UsageEvent.objects.create(user=self.user, kind=UsageEvent.KIND_SUMMARY)
        baseline = UsageEvent.objects.filter(user=self.user, kind=UsageEvent.KIND_SUMMARY).count()
        self.assertEqual(baseline, limit - 1)

        # 1. Provider raises before returning; generate_summary catches it and returns (error_dict, 500).
        with patch("videos.services.summarize.get_llm", return_value=_StubSummaryLLM(error=RuntimeError("upstream 503"))):
            failed = self.client.post(reverse("summary"), SYNTHETIC_SUMMARY_PAYLOAD, format="json")
        self.assertEqual(failed.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertFalse(failed.json()["success"])
        self.assertEqual(
            UsageEvent.objects.filter(user=self.user, kind=UsageEvent.KIND_SUMMARY).count(),
            baseline,
        )

        # 2. Unexpected exception escaping generate_summary also records no usage.
        with patch("videos.views.generate_summary", side_effect=RuntimeError("unexpected crash")):
            crashed = self.client.post(reverse("summary"), SYNTHETIC_SUMMARY_PAYLOAD, format="json")
        self.assertEqual(crashed.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertEqual(
            UsageEvent.objects.filter(user=self.user, kind=UsageEvent.KIND_SUMMARY).count(),
            baseline,
        )

        # 3. Later successful attempt uses the preserved last credit and records exactly one event.
        with patch("videos.services.summarize.get_llm", return_value=_StubSummaryLLM()):
            succeeded = self.client.post(reverse("summary"), SYNTHETIC_SUMMARY_PAYLOAD, format="json")
        self.assertEqual(succeeded.status_code, status.HTTP_200_OK)
        self.assertTrue(succeeded.json()["success"])
        self.assertEqual(
            UsageEvent.objects.filter(user=self.user, kind=UsageEvent.KIND_SUMMARY).count(),
            baseline + 1,
        )

        # 4. Credit is now exhausted.
        with patch("videos.services.summarize.get_llm", return_value=_StubSummaryLLM()):
            blocked = self.client.post(reverse("summary"), SYNTHETIC_SUMMARY_PAYLOAD, format="json")
        self.assertEqual(blocked.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(blocked.json()["reason"], "daily_summary_limit")

    def test_chat_failures_preserve_last_credit_and_later_success_records_one_event(self):
        """Scenario 3 (Chat failure & recovery): pre-token, mid-stream, and accounting failures charge 0; retry charges 1.

        Wire-format details for each failure mode are pinned in
        `videos/test_chat_contract.py` (`contracts/chat/v1/`).
        """
        limit = self.free.daily_chat_messages
        for _ in range(limit - 1):
            UsageEvent.objects.create(user=self.user, kind=UsageEvent.KIND_CHAT)
        baseline = UsageEvent.objects.filter(user=self.user, kind=UsageEvent.KIND_CHAT).count()
        self.assertEqual(baseline, limit - 1)

        def post_chat(llm):
            with patch("videos.services.chat.get_llm", return_value=llm):
                resp = self.client.post(reverse("chat"), SYNTHETIC_CHAT_PAYLOAD, format="json")
                body = b"".join(resp.streaming_content) if resp.streaming else resp.content
            return resp, body

        # 1. Failure before first token: 0 charge.
        resp, body = post_chat(_StubChatLLM(tokens=[], error=RuntimeError("provider down")))
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIn(b"data: Error: Something went wrong\n\n", body)
        self.assertNotIn(b"data: [DONE]\n\n", body)
        self.assertEqual(UsageEvent.objects.filter(user=self.user, kind=UsageEvent.KIND_CHAT).count(), baseline)

        # 2. Failure after one or more tokens: 0 charge (pinned by contracts/chat/v1/error_after_token).
        resp, body = post_chat(_StubChatLLM(tokens=["Partial "], error=RuntimeError("mid-stream drop")))
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIn(b'data: "Partial "\n\n', body)
        self.assertIn(b"data: Error: Something went wrong\n\n", body)
        self.assertNotIn(b"data: [DONE]\n\n", body)
        self.assertEqual(UsageEvent.objects.filter(user=self.user, kind=UsageEvent.KIND_CHAT).count(), baseline)

        # 3. Usage accounting failure after tokens: 0 charge (pinned by contracts/chat/v1/accounting_error_after_tokens).
        with patch("videos.views.record_usage", side_effect=RuntimeError("db write failed")):
            resp, body = post_chat(_StubChatLLM(tokens=["Complete answer"]))
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIn(b"data: Error: Could not record usage\n\n", body)
        self.assertNotIn(b"data: [DONE]\n\n", body)
        self.assertEqual(UsageEvent.objects.filter(user=self.user, kind=UsageEvent.KIND_CHAT).count(), baseline)

        # 4. Subsequent successful attempt uses the preserved last credit and records exactly one event.
        resp, body = post_chat(_StubChatLLM(tokens=["Hello ", "world"]))
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(body.endswith(b"data: [DONE]\n\n"))
        self.assertEqual(UsageEvent.objects.filter(user=self.user, kind=UsageEvent.KIND_CHAT).count(), baseline + 1)

        # 5. Next request is now rate-limited without invoking the provider.
        blocked_llm = _StubChatLLM(tokens=["Should not run"])
        resp, _ = post_chat(blocked_llm)
        self.assertEqual(resp.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(resp.json()["reason"], "daily_chat_limit")
        self.assertEqual(blocked_llm.calls, 0)


# --------------------------------------------------------------------------- #
# Scenarios 4 & 5: Duplicate and delayed Paddle webhook delivery
# --------------------------------------------------------------------------- #
class BillingWebhookInvariantTests(APITestCase):
    """Scenarios 4 & 5: idempotent duplicate delivery and stale out-of-order event rejection."""

    def setUp(self):
        call_command("setup_billing", stdout=StringIO())
        self.user = make_user("billing-inv@example.test")
        self.pro_map = PaddlePlanMap.objects.get(plan__slug=Plan.PRO)

    def test_duplicate_apply_subscription_event_is_idempotent(self):
        """Scenario 4 (Duplicate payment delivery - service): replaying the same event causes no duplicates."""
        ends_at = BASE_TIME + timedelta(days=30)
        event_data = build_paddle_event_data(self.user, self.pro_map.paddle_price_id_monthly, ends_at=ends_at)

        apply_subscription_event(
            "subscription.created", event_data, event_id="evt_i1_dup", occurred_at=BASE_TIME
        )
        first_sub = Subscription.objects.get(user=self.user)
        first_user_plan = UserPlan.objects.get(user=self.user)

        apply_subscription_event(
            "subscription.created", event_data, event_id="evt_i1_dup", occurred_at=BASE_TIME
        )

        self.assertEqual(Subscription.objects.filter(user=self.user).count(), 1)
        self.assertEqual(Subscription.objects.count(), 1)
        self.assertEqual(UserPlan.objects.filter(user=self.user).count(), 1)

        second_sub = Subscription.objects.get(user=self.user)
        second_user_plan = UserPlan.objects.get(user=self.user)
        self.assertEqual(second_sub.id, first_sub.id)
        self.assertEqual(second_sub.created_at, first_sub.created_at)
        self.assertEqual(second_sub.plan.slug, Plan.PRO)
        self.assertEqual(second_sub.status, "active")
        self.assertEqual(second_sub.current_period_end, ends_at)

        self.assertEqual(second_user_plan.pk, first_user_plan.pk)
        self.assertEqual(second_user_plan.plan.slug, Plan.PRO)
        self.assertEqual(second_user_plan.expires_at, ends_at + RENEWAL_GRACE)
        self.assertEqual(second_user_plan.expires_at, first_user_plan.expires_at)

        with frozen_clock(BASE_TIME):
            self.assertEqual(get_plan_for(reload_user(self.user)).slug, Plan.PRO)
        self.assertEqual(UsageEvent.objects.filter(user=self.user).count(), 0)
        self.assertFalse(SyncState.objects.filter(user=self.user).exists())

    def test_duplicate_signed_webhook_delivery_is_idempotent(self):
        """Scenario 4 (Duplicate payment delivery - signed webhook): replaying a valid HMAC webhook is idempotent."""
        ends_at = BASE_TIME + timedelta(days=30)
        payload = {
            "event_id": "evt_01_dup_activate",
            "event_type": "subscription.activated",
            "occurred_at": BASE_TIME.isoformat(),
            "data": build_paddle_event_data(self.user, self.pro_map.paddle_price_id_monthly, ends_at=ends_at),
        }
        raw_body, sig_header = sign_paddle_payload(payload)
        provider = make_paddle_provider()

        with patch("billing.views.get_payment", return_value=provider):
            resp1 = self.client.post(
                reverse("billing-webhook"),
                raw_body,
                content_type="application/json",
                HTTP_PADDLE_SIGNATURE=sig_header,
            )
            first_sub = Subscription.objects.get(user=self.user)
            first_user_plan = UserPlan.objects.get(user=self.user)

            resp2 = self.client.post(
                reverse("billing-webhook"),
                raw_body,
                content_type="application/json",
                HTTP_PADDLE_SIGNATURE=sig_header,
            )

        self.assertEqual(resp1.status_code, status.HTTP_200_OK)
        self.assertEqual(resp2.status_code, status.HTTP_200_OK)
        self.assertEqual(Subscription.objects.filter(user=self.user).count(), 1)
        self.assertEqual(UserPlan.objects.filter(user=self.user).count(), 1)

        second_sub = Subscription.objects.get(user=self.user)
        second_user_plan = UserPlan.objects.get(user=self.user)
        self.assertEqual(second_sub.id, first_sub.id)
        self.assertEqual(second_sub.current_period_end, ends_at)
        self.assertEqual(second_user_plan.pk, first_user_plan.pk)
        self.assertEqual(second_user_plan.plan.slug, Plan.PRO)
        self.assertEqual(second_user_plan.expires_at, ends_at + RENEWAL_GRACE)

    def test_delayed_older_activation_cannot_restore_canceled_subscription(self):
        """Scenario 5 (Delayed payment event): an older activation arriving after cancellation must not restore access.

        Delivers signed Paddle webhooks carrying `event_id` and `occurred_at`:
        1) `subscription.activated` at T0 (period ending T0 + 30d),
        2) `subscription.canceled` at T0 + 5d,
        3) a delayed older `subscription.activated` with earlier `occurred_at`
           (T0 - 1h) and an earlier billing period (ending T0 + 20d, still in
           the future at T0 + 5d).
        Safe invariant: the stale event cannot restore `pro` entitlement or flip
        Subscription back to `active`.
        """
        provider = make_paddle_provider()
        cancel_time = BASE_TIME + timedelta(days=5)

        def deliver(event_id: str, event_type: str, occurred_at: datetime, data: dict):
            payload = {
                "event_id": event_id,
                "event_type": event_type,
                "occurred_at": occurred_at.isoformat(),
                "data": data,
            }
            raw_body, sig_header = sign_paddle_payload(payload, ts=str(int(occurred_at.timestamp())))
            resp = self.client.post(
                reverse("billing-webhook"),
                raw_body,
                content_type="application/json",
                HTTP_PADDLE_SIGNATURE=sig_header,
            )
            self.assertEqual(resp.status_code, status.HTTP_200_OK)

        with frozen_clock(cancel_time), patch("billing.views.get_payment", return_value=provider):
            deliver(
                "evt_01_activate",
                "subscription.activated",
                BASE_TIME,
                build_paddle_event_data(
                    self.user,
                    self.pro_map.paddle_price_id_monthly,
                    ends_at=BASE_TIME + timedelta(days=30),
                    sub_status="active",
                ),
            )
            self.assertEqual(get_plan_for(reload_user(self.user)).slug, Plan.PRO)

            deliver(
                "evt_02_cancel",
                "subscription.canceled",
                cancel_time,
                build_paddle_event_data(
                    self.user,
                    self.pro_map.paddle_price_id_monthly,
                    ends_at=BASE_TIME + timedelta(days=30),
                    sub_status="canceled",
                ),
            )
            self.assertEqual(get_plan_for(reload_user(self.user)).slug, Plan.FREE)
            self.assertEqual(Subscription.objects.get(user=self.user).status, "canceled")

            # Delayed older activation arrives out of order after cancellation.
            deliver(
                "evt_00_stale_activate",
                "subscription.activated",
                BASE_TIME - timedelta(hours=1),
                build_paddle_event_data(
                    self.user,
                    self.pro_map.paddle_price_id_monthly,
                    ends_at=BASE_TIME + timedelta(days=20),
                    sub_status="active",
                ),
            )

            self.assertEqual(get_plan_for(reload_user(self.user)).slug, Plan.FREE)
            self.assertEqual(UserPlan.objects.get(user=self.user).plan.slug, Plan.FREE)
            self.assertEqual(Subscription.objects.get(user=self.user).status, "canceled")


# --------------------------------------------------------------------------- #
# Scenario 6: Activation and expiry agreement across surfaces
# --------------------------------------------------------------------------- #
class ActivationAndExpiryAgreementTests(APITestCase):
    """Scenario 6: `get_plan_for`, `/api/plans/me/`, and sync mode agree at every lifecycle point."""

    def setUp(self):
        cache.clear()
        call_command("setup_billing", stdout=StringIO())
        self.user = make_user("lifecycle@example.test")
        self.pro_map = PaddlePlanMap.objects.get(plan__slug=Plan.PRO)

    def _assert_surfaces_agree(self, expected_slug: str, expected_sync_mode: str):
        expected_plan = Plan.objects.get(slug=expected_slug)

        # 1. Service-level effective plan
        fresh = reload_user(self.user)
        effective = get_plan_for(fresh)
        self.assertEqual(effective.slug, expected_slug)

        # 2. /api/plans/me/ plan and allowances
        self.client.force_authenticate(user=reload_user(self.user))
        me_resp = self.client.get(reverse("my-plan"))
        self.assertEqual(me_resp.status_code, status.HTTP_200_OK)
        me_body = me_resp.json()
        self.assertEqual(me_body["plan"]["slug"], expected_slug)
        self.assertEqual(me_body["plan"]["daily_summaries"], expected_plan.daily_summaries)
        self.assertEqual(me_body["plan"]["daily_chat_messages"], expected_plan.daily_chat_messages)
        self.assertEqual(me_body["plan"]["storage_limit_mb"], expected_plan.storage_limit_mb)
        self.assertEqual(me_body["plan"]["cloud_sync"], expected_plan.cloud_sync)
        self.assertEqual(me_body["usage"]["summary"]["limit"], expected_plan.daily_summaries)
        self.assertEqual(me_body["usage"]["chat"]["limit"], expected_plan.daily_chat_messages)

        # 3. sync.services.sync_mode and /api/sync/status/
        self.assertEqual(sync_mode(reload_user(self.user)), expected_sync_mode)
        self.client.force_authenticate(user=reload_user(self.user))
        sync_resp = self.client.get(reverse("sync-status"))
        self.assertEqual(sync_resp.status_code, status.HTTP_200_OK)
        sync_body = sync_resp.json()
        self.assertEqual(sync_body["mode"], expected_sync_mode)
        self.assertEqual(sync_body["plan"], expected_slug)
        self.assertEqual(sync_body["limits"]["max_notes_per_video"], expected_plan.max_notes_per_video)
        return sync_body

    def test_activation_grace_scheduled_cancel_expiry_and_downgrade_agree_with_retained_data(self):
        """Scenario 6 (Activation & expiry with retained sync data): all three surfaces agree across every state.

        Walks through initial free state -> Pro activation -> retained synced note ->
        scheduled cancellation (`cancel_at_period_end=True`) -> inside `RENEWAL_GRACE` ->
        last microsecond of `RENEWAL_GRACE` -> exact expiry boundary (read_only) ->
        past expiry -> re-activation -> explicit `subscription.canceled` downgrade.
        """
        period_end = BASE_TIME + timedelta(days=30)
        grace_end = period_end + RENEWAL_GRACE

        # 0. Initial free state (no retained data).
        with frozen_clock(BASE_TIME):
            self._assert_surfaces_agree(Plan.FREE, MODE_UNAVAILABLE)

        # 1. Activation via subscription.created.
        with frozen_clock(BASE_TIME):
            self.assertTrue(
                apply_subscription_event(
                    "subscription.created",
                    build_paddle_event_data(
                        self.user,
                        self.pro_map.paddle_price_id_monthly,
                        ends_at=period_end,
                        sub_status="active",
                    ),
                    event_id="evt_i1_lifecycle_1",
                    occurred_at=BASE_TIME,
                )
            )
            self._assert_surfaces_agree(Plan.PRO, MODE_ENABLED)

        # Push one synced note so later lapses enter `read_only` instead of `unavailable`.
        note_time = BASE_TIME + timedelta(days=1)
        with frozen_clock(note_time):
            self.client.force_authenticate(user=reload_user(self.user))
            ts_ms = to_millis(note_time - timedelta(seconds=30))
            push_resp = self.client.post(
                reverse("sync-push"),
                {
                    "items": [
                        {
                            "type": "note",
                            "client_id": str(uuid.uuid4()),
                            "platform": "youtube",
                            "content_id": "https://www.youtube.com/watch?v=i1lifecycle",
                            "text": "Retained paid note",
                            "video_timestamp": 10.0,
                            "created_at": ts_ms,
                            "updated_at": ts_ms,
                            "deleted": False,
                        }
                    ]
                },
                format="json",
            )
            self.assertEqual(push_resp.status_code, status.HTTP_200_OK)
            self.assertEqual(push_resp.json()["results"][0]["status"], "applied")

        # 2. Scheduled cancellation at period end: status remains active, paid access retained.
        with frozen_clock(BASE_TIME + timedelta(days=15)):
            self.assertTrue(
                apply_subscription_event(
                    "subscription.updated",
                    build_paddle_event_data(
                        self.user,
                        self.pro_map.paddle_price_id_monthly,
                        ends_at=period_end,
                        sub_status="active",
                        scheduled_change={"action": "cancel"},
                    ),
                    event_id="evt_i1_lifecycle_2",
                    occurred_at=BASE_TIME + timedelta(days=15),
                )
            )
            self.assertTrue(Subscription.objects.get(user=self.user).cancel_at_period_end)
            self._assert_surfaces_agree(Plan.PRO, MODE_ENABLED)

        # 3. At period_end and up to 1 us before grace expiry: still Pro & enabled.
        for moment in (period_end, period_end + timedelta(days=1), grace_end - timedelta(microseconds=1)):
            with frozen_clock(moment):
                self._assert_surfaces_agree(Plan.PRO, MODE_ENABLED)

        # 4. At exact expires_at boundary (no webhook arrived): falls back to Free & read_only.
        with frozen_clock(grace_end):
            sync_body = self._assert_surfaces_agree(Plan.FREE, MODE_READ_ONLY)
            self.assertEqual(sync_body["read_only_since"], grace_end.isoformat())

        # 5. Past expires_at: remains Free & read_only.
        with frozen_clock(grace_end + timedelta(microseconds=1)):
            sync_body = self._assert_surfaces_agree(Plan.FREE, MODE_READ_ONLY)
            self.assertEqual(sync_body["read_only_since"], grace_end.isoformat())

        # 6. Re-activation clears read_only clock and restores Pro & enabled across all surfaces.
        reactivate_at = grace_end + timedelta(days=1)
        with frozen_clock(reactivate_at):
            self.assertTrue(
                apply_subscription_event(
                    "subscription.activated",
                    build_paddle_event_data(
                        self.user,
                        self.pro_map.paddle_price_id_monthly,
                        ends_at=reactivate_at + timedelta(days=30),
                        sub_status="active",
                    ),
                    event_id="evt_i1_lifecycle_3",
                    occurred_at=reactivate_at,
                )
            )
            sync_body = self._assert_surfaces_agree(Plan.PRO, MODE_ENABLED)
            self.assertIsNone(sync_body["read_only_since"])

        # 7. Explicit cancellation / downgrade webhook immediately drops to Free & read_only.
        downgrade_at = reactivate_at + timedelta(days=2)
        with frozen_clock(downgrade_at):
            self.assertTrue(
                apply_subscription_event(
                    "subscription.canceled",
                    build_paddle_event_data(
                        self.user,
                        self.pro_map.paddle_price_id_monthly,
                        ends_at=reactivate_at + timedelta(days=30),
                        sub_status="canceled",
                    ),
                    event_id="evt_i1_lifecycle_4",
                    occurred_at=downgrade_at,
                )
            )
            sync_body = self._assert_surfaces_agree(Plan.FREE, MODE_READ_ONLY)
            self.assertEqual(sync_body["read_only_since"], downgrade_at.isoformat())

    def test_activation_expiry_and_downgrade_agree_without_retained_data(self):
        """Scenario 6 (Activation & expiry without retained sync data): transitions unavailable -> enabled -> unavailable."""
        period_end = BASE_TIME + timedelta(days=30)
        grace_end = period_end + RENEWAL_GRACE

        with frozen_clock(BASE_TIME):
            self._assert_surfaces_agree(Plan.FREE, MODE_UNAVAILABLE)
            apply_subscription_event(
                "subscription.created",
                build_paddle_event_data(
                    self.user,
                    self.pro_map.paddle_price_id_monthly,
                    ends_at=period_end,
                    sub_status="active",
                ),
                event_id="evt_i1_lifecycle_5",
                occurred_at=BASE_TIME,
            )
            self._assert_surfaces_agree(Plan.PRO, MODE_ENABLED)

        with frozen_clock(grace_end - timedelta(microseconds=1)):
            self._assert_surfaces_agree(Plan.PRO, MODE_ENABLED)

        with frozen_clock(grace_end):
            self._assert_surfaces_agree(Plan.FREE, MODE_UNAVAILABLE)

        reactivate_at = grace_end + timedelta(days=1)
        with frozen_clock(reactivate_at):
            apply_subscription_event(
                "subscription.activated",
                build_paddle_event_data(
                    self.user,
                    self.pro_map.paddle_price_id_monthly,
                    ends_at=reactivate_at + timedelta(days=30),
                    sub_status="active",
                ),
                event_id="evt_i1_lifecycle_6",
                occurred_at=reactivate_at,
            )
            self._assert_surfaces_agree(Plan.PRO, MODE_ENABLED)

        with frozen_clock(reactivate_at + timedelta(days=1)):
            apply_subscription_event(
                "subscription.canceled",
                build_paddle_event_data(
                    self.user,
                    self.pro_map.paddle_price_id_monthly,
                    ends_at=reactivate_at + timedelta(days=30),
                    sub_status="canceled",
                ),
                event_id="evt_i1_lifecycle_7",
                occurred_at=reactivate_at + timedelta(days=1),
            )
            self._assert_surfaces_agree(Plan.FREE, MODE_UNAVAILABLE)
