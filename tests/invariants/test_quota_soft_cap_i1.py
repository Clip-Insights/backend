"""I1 quota policy: the daily AI limits are a soft cap with an inclusive cutoff.

Approved policy (formerly GAP-1 and GAP-2 in `repro_quota_billing_i1.py`):

- **Cutoff.** The rolling window counts `created_at >= now - 24h`. At the
  advertised `resets_at` the event still counts, so the request is refused, and
  the allowance returns 1 µs later.
- **Soft cap.** The limit is checked at admission and charged on success, with
  nothing reserved in between. Every request admitted while a credit remains
  may finish and is charged, so overlapping requests can push usage past the
  limit. The overshoot is bounded by how many requests were admitted at once.
- **After the overshoot.** Once the charges land, the next request is refused
  with 429 before any provider call, and nothing more is charged.

See docs/I1_QUOTA_BILLING_INVARIANTS.md.
"""
import threading
from datetime import timedelta
from unittest.mock import patch

from django.db import connections
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase

from plans.models import Plan, UsageEvent
from plans.services import USAGE_WINDOW

from .test_quota_billing_i1 import (
    CHAT_PAYLOAD,
    SUMMARY_PAYLOAD,
    T0,
    US,
    ScriptedLLM,
    frozen_clock,
    make_user,
    reload,
    seed_event,
)

SUMMARY_OK = ({"success": True, "summary": "s", "keypoints": []}, 200)


def charged(user, kind: str) -> int:
    return UsageEvent.objects.filter(user=user, kind=kind).count()


def next_credit_after_overshoot(user, kind: str, limit: int) -> str:
    """The 429 `resets_at` for `used > limit`: skip the surplus, then + window."""
    times = list(
        UsageEvent.objects.filter(user=user, kind=kind).order_by("created_at").values_list("created_at", flat=True)
    )
    return (times[len(times) - limit] + USAGE_WINDOW).isoformat()


# --------------------------------------------------------------------------- #
# Cutoff: blocked at the advertised reset instant, allowed 1 µs later
# --------------------------------------------------------------------------- #
class InclusiveCutoffAtResetInstantTests(APITestCase):
    def test_summary_refused_at_advertised_reset_and_admitted_one_microsecond_later(self):
        user = make_user("i1-cutoff@example.test")
        limit = Plan.objects.get(slug=Plan.FREE).daily_summaries
        for _ in range(limit):
            seed_event(user, UsageEvent.KIND_SUMMARY, T0)
        reset = T0 + USAGE_WINDOW
        client = APIClient()
        client.force_authenticate(user=reload(user))

        with patch("videos.views.generate_summary", return_value=SUMMARY_OK) as generate:
            with frozen_clock(T0 + timedelta(hours=1)):
                advertised = client.post(reverse("summary"), SUMMARY_PAYLOAD, format="json")
            with frozen_clock(reset):
                at_reset = client.post(reverse("summary"), SUMMARY_PAYLOAD, format="json")
                me = client.get(reverse("my-plan"))
            self.assertEqual(generate.call_count, 0)
            with frozen_clock(reset + US):
                after_reset = client.post(reverse("summary"), SUMMARY_PAYLOAD, format="json")

        self.assertEqual(advertised.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(advertised.json()["resets_at"], reset.isoformat())
        # Inclusive cutoff: the event still counts at exactly `resets_at`.
        self.assertEqual(at_reset.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(at_reset.json()["reason"], "daily_summary_limit")
        self.assertEqual(at_reset.json()["resets_at"], reset.isoformat())
        self.assertEqual(me.json()["usage"]["summary"]["used"], limit)
        # One microsecond later every seeded event has left the window.
        self.assertEqual(after_reset.status_code, status.HTTP_200_OK)
        self.assertEqual(generate.call_count, 1)
        self.assertEqual(charged(user, UsageEvent.KIND_SUMMARY), limit + 1)


# --------------------------------------------------------------------------- #
# Soft cap, chat: two streams admitted on the last credit both finish and charge
# --------------------------------------------------------------------------- #
class LastChatCreditSoftCapTests(APITestCase):
    def test_two_chats_admitted_on_last_credit_both_charge_then_next_is_refused(self):
        """No thread is needed: admission runs when the view returns, the charge
        when the stream is consumed, so both are admitted before either charges."""
        user = make_user("i1-softcap-chat@example.test")
        limit = Plan.objects.get(slug=Plan.FREE).daily_chat_messages
        for _ in range(limit - 1):
            seed_event(user, UsageEvent.KIND_CHAT, T0 - timedelta(hours=1))
        first, second, third = APIClient(), APIClient(), APIClient()
        for client in (first, second, third):
            client.force_authenticate(user=reload(user))
        llm = ScriptedLLM(tokens=["ok"])

        with frozen_clock(T0), patch("videos.services.chat.get_llm", return_value=llm):
            a = first.post(reverse("chat"), CHAT_PAYLOAD, format="json")
            b = second.post(reverse("chat"), CHAT_PAYLOAD, format="json")
            # Both admitted on the single remaining credit; nothing charged yet.
            self.assertEqual((a.status_code, b.status_code), (200, 200))
            self.assertTrue(a.streaming and b.streaming)
            self.assertEqual(charged(user, UsageEvent.KIND_CHAT), limit - 1)

            bodies = [b"".join(r.streaming_content) for r in (a, b)]
            refused = third.post(reverse("chat"), CHAT_PAYLOAD, format="json")

        for body in bodies:
            self.assertTrue(body.endswith(b"data: [DONE]\n\n"), body)
        self.assertEqual(llm.chat_calls, 2)
        # Soft cap: overshoot of exactly one (two admitted on one credit).
        self.assertEqual(charged(user, UsageEvent.KIND_CHAT), limit + 1)

        self.assertEqual(refused.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(refused.json()["reason"], "daily_chat_limit")
        self.assertEqual(
            refused.json()["resets_at"], next_credit_after_overshoot(user, UsageEvent.KIND_CHAT, limit))
        self.assertEqual(llm.chat_calls, 2)  # refused before the provider
        self.assertEqual(charged(user, UsageEvent.KIND_CHAT), limit + 1)


# --------------------------------------------------------------------------- #
# Soft cap, summary: real overlap on two DB connections
# --------------------------------------------------------------------------- #
class LastSummaryCreditSoftCapThreadTests(APITransactionTestCase):
    """Two independent DB connections; ordering via Events, no sleeps."""

    def _post_teardown(self):
        # Same workaround as test_quota_concurrency: keep the migration-seeded plans.
        saved_plans = list(Plan.objects.values())
        super()._post_teardown()
        if saved_plans:
            Plan.objects.bulk_create([Plan(**row) for row in saved_plans])

    def test_second_summary_admitted_while_first_generates_both_charge_then_next_is_refused(self):
        """A is admitted and blocks inside generation. B starts only then, is
        admitted on the same last credit and reaches generation while A is still
        in flight; B's generation is what releases A. Both are charged."""
        user = make_user("i1-softcap-summary@example.test")
        limit = Plan.objects.get(slug=Plan.FREE).daily_summaries
        for _ in range(limit - 1):
            seed_event(user, UsageEvent.KIND_SUMMARY, T0 - timedelta(hours=1))

        a_generating = threading.Event()
        b_generating = threading.Event()
        lock = threading.Lock()
        callers = []
        charged_when_b_generated = []

        def fake_generate(youtube_url, transcript, slice_time):
            name = threading.current_thread().name
            with lock:
                callers.append(name)
            if name == "a":
                a_generating.set()
                if not b_generating.wait(timeout=15):
                    raise RuntimeError("b was not admitted while a was generating")
            elif name == "b":
                charged_when_b_generated.append(charged(user, UsageEvent.KIND_SUMMARY))
                b_generating.set()
            return SUMMARY_OK

        results, errors = {}, []

        def run(name, before=None):
            try:
                if before is not None and not before.wait(timeout=15):
                    raise RuntimeError(f"{name}: timed out waiting to start")
                client = APIClient()
                client.force_authenticate(user=reload(user))
                results[name] = client.post(reverse("summary"), SUMMARY_PAYLOAD, format="json")
            except BaseException as exc:  # surfaced below
                errors.append((name, exc))
            finally:
                if name == "b":
                    b_generating.set()  # never leave a blocked if b fails early
                connections.close_all()

        with frozen_clock(T0), patch("videos.views.generate_summary", side_effect=fake_generate):
            threads = [
                threading.Thread(target=run, args=("a",), name="a"),
                threading.Thread(target=run, args=("b", a_generating), name="b"),
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
                self.assertFalse(t.is_alive(), f"{t.name} hung")

            self.assertEqual(errors, [])
            self.assertEqual(
                (results["a"].status_code, results["b"].status_code), (200, 200),
                f"a={results['a'].content!r} b={results['b'].content!r}")
            # B generated while A was in flight and before either was charged.
            self.assertEqual(callers, ["a", "b"])
            self.assertEqual(charged_when_b_generated, [limit - 1])
            self.assertEqual(charged(user, UsageEvent.KIND_SUMMARY), limit + 1)

            client = APIClient()
            client.force_authenticate(user=reload(user))
            refused = client.post(reverse("summary"), SUMMARY_PAYLOAD, format="json")

        self.assertEqual(refused.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(refused.json()["reason"], "daily_summary_limit")
        self.assertEqual(
            refused.json()["resets_at"], next_credit_after_overshoot(user, UsageEvent.KIND_SUMMARY, limit))
        self.assertEqual(callers, ["a", "b"])  # refused before generation
        self.assertEqual(charged(user, UsageEvent.KIND_SUMMARY), limit + 1)
