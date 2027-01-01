import json
from uuid import uuid4
from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils.timezone import now
from rest_framework.test import APIClient

from billing.models import PaddlePlanMap, Subscription
from billing.services import apply_subscription_event, plan_for_price_id
from plans.models import Plan, UserPlan
from plans.services import get_plan_for

User = get_user_model()


def sync_paddle():
    call_command("setup_billing", stdout=StringIO())


def make_user(email="user@test.com"):
    return User.objects.create_user(email=email, name="Test User", password="StrongPass1!")


def apply_test_event(event_type, data):
    return apply_subscription_event(event_type, data, event_id=str(uuid4()), occurred_at=now())


def effective_plan(user):
    """get_plan_for on a freshly loaded user.

    The signup signal caches the free UserPlan on the in-memory user instance
    (OneToOne reverse cache); webhooks update the row, not that cache. Real
    requests always load a fresh user, so tests must too.
    """
    return get_plan_for(User.objects.get(pk=user.pk))


class SetupBillingCommandTests(TestCase):
    def test_creates_paddle_map_for_paid_plans_only(self):
        sync_paddle()
        slugs = set(PaddlePlanMap.objects.values_list("plan__slug", flat=True))
        self.assertEqual(slugs, {"pro", "premium"})

    def test_idempotent_and_annual_is_ten_months(self):
        sync_paddle()
        first = PaddlePlanMap.objects.get(plan__slug="pro")
        monthly_id, product_id = first.paddle_price_id_monthly, first.paddle_product_id
        sync_paddle()
        again = PaddlePlanMap.objects.get(plan__slug="pro")
        self.assertEqual(again.paddle_price_id_monthly, monthly_id)
        self.assertEqual(again.paddle_product_id, product_id)
        self.assertEqual(float(again.annual_price_usd), float(again.plan.monthly_price_usd) * 10)

    def test_price_id_round_trip(self):
        sync_paddle()
        mapping = PaddlePlanMap.objects.get(plan__slug="premium")
        plan, cycle = plan_for_price_id(mapping.paddle_price_id_annual)
        self.assertEqual((plan.slug, cycle), ("premium", "annual"))
        self.assertEqual(plan_for_price_id("pri_unknown"), (None, None))

    def _use_prices_of_another_account(self):
        sync_paddle()
        PaddlePlanMap.objects.filter(plan__slug="pro").update(
            paddle_product_id="pro_sandbox", paddle_price_id_monthly="pri_sandbox_m",
            paddle_price_id_annual="pri_sandbox_y",
        )

    def test_prices_of_another_paddle_account_stop_the_sync(self):
        self._use_prices_of_another_account()
        with self.assertRaisesMessage(CommandError, "--new-account"):
            sync_paddle()
        self.assertEqual(PaddlePlanMap.objects.get(plan__slug="pro").paddle_price_id_monthly, "pri_sandbox_m")

    def test_new_account_replaces_only_prices_that_account_does_not_have(self):
        self._use_prices_of_another_account()
        premium = PaddlePlanMap.objects.values().get(plan__slug="premium")
        call_command("setup_billing", "--new-account", stdout=StringIO())
        pro = PaddlePlanMap.objects.get(plan__slug="pro")
        self.assertEqual(pro.paddle_product_id, "pro_noop_clip_insights_pro")
        self.assertEqual(plan_for_price_id(pro.paddle_price_id_monthly), (pro.plan, "monthly"))
        self.assertEqual(plan_for_price_id(pro.paddle_price_id_annual), (pro.plan, "annual"))
        self.assertEqual(PaddlePlanMap.objects.values().get(plan__slug="premium"), premium)

    def test_changed_plan_price_is_not_advertised_while_paddle_charges_the_old_one(self):
        sync_paddle()
        Plan.objects.filter(slug="pro").update(monthly_price_usd=7)
        with self.assertRaisesMessage(CommandError, "$5.00"):
            sync_paddle()
        self.assertEqual(PaddlePlanMap.objects.get(plan__slug="pro").annual_price_usd, 50)


class WebhookEventTests(TestCase):
    def setUp(self):
        sync_paddle()
        self.user = make_user()
        self.pro_map = PaddlePlanMap.objects.get(plan__slug="pro")

    def _event_data(self, **overrides):
        data = {
            "id": "sub_123",
            "status": "active",
            "customer_id": "ctm_123",
            "custom_data": {"user_id": str(self.user.id)},
            "items": [{"price": {"id": self.pro_map.paddle_price_id_monthly}}],
            "current_billing_period": {"ends_at": (now() + timedelta(days=30)).isoformat()},
        }
        data.update(overrides)
        return data

    def test_subscription_created_grants_entitlement(self):
        self.assertTrue(apply_test_event("subscription.created", self._event_data()))
        self.assertEqual(effective_plan(self.user).slug, "pro")
        sub = Subscription.objects.get(user=self.user)
        self.assertEqual((sub.plan.slug, sub.status, sub.billing_cycle), ("pro", "active", "monthly"))
        user_plan = UserPlan.objects.get(user=self.user)
        self.assertIsNotNone(user_plan.expires_at)

    def test_annual_price_maps_to_annual_cycle(self):
        data = self._event_data(items=[{"price": {"id": self.pro_map.paddle_price_id_annual}}])
        apply_test_event("subscription.created", data)
        self.assertEqual(Subscription.objects.get(user=self.user).billing_cycle, "annual")

    def test_canceled_event_reverts_to_free(self):
        apply_test_event("subscription.created", self._event_data())
        apply_test_event("subscription.canceled", self._event_data(status="canceled"))
        self.assertEqual(effective_plan(self.user).slug, "free")
        self.assertEqual(Subscription.objects.get(user=self.user).status, "canceled")

    def test_expired_entitlement_falls_back_to_free(self):
        past = (now() - timedelta(days=1)).isoformat()
        apply_test_event(
            "subscription.updated", self._event_data(current_billing_period={"ends_at": past}))
        self.assertEqual(effective_plan(self.user).slug, "pro")
        UserPlan.objects.filter(user=self.user).update(expires_at=now() - timedelta(hours=1))
        self.assertEqual(effective_plan(self.user).slug, "free")

    def test_unknown_user_is_skipped_and_unknown_price_grants_nothing(self):
        self.assertFalse(apply_test_event(
            "subscription.created", self._event_data(custom_data={"user_id": None})))
        self.assertTrue(apply_test_event(
            "subscription.created", self._event_data(items=[{"price": {"id": "pri_unknown"}}])))
        self.assertFalse(Subscription.objects.exists())
        self.assertEqual(effective_plan(self.user).slug, "free")


class BillingEndpointTests(TestCase):
    def setUp(self):
        sync_paddle()
        self.user = make_user()
        self.client = APIClient()

    def test_catalog_is_public_and_lists_paid_plans(self):
        response = self.client.get(reverse("billing-catalog"))
        self.assertEqual(response.status_code, 200)
        catalog = {c["plan_slug"]: c for c in response.json()["catalog"]}
        self.assertEqual(set(catalog), {"pro", "premium"})
        self.assertTrue(catalog["pro"]["paddle_price_id_monthly"])
        self.assertEqual(catalog["pro"]["annual_price_usd"], catalog["pro"]["monthly_price_usd"] * 10)

    def test_subscription_endpoint_requires_auth(self):
        self.assertEqual(self.client.get(reverse("billing-subscription")).status_code, 401)

    def test_subscription_endpoint_none_without_subscription(self):
        self.client.force_authenticate(self.user)
        response = self.client.get(reverse("billing-subscription"))
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["subscription"])

    def test_checkout_returns_paddle_config(self):
        self.client.force_authenticate(self.user)
        response = self.client.post(reverse("billing-checkout"),
                                    {"plan_code": "pro", "billing_cycle": "annual"}, format="json")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["environment"], "sandbox")
        self.assertEqual(body["user_id"], str(self.user.id))
        self.assertEqual(body["email"], self.user.email)
        self.assertEqual(body["price_id"], PaddlePlanMap.objects.get(plan__slug="pro").paddle_price_id_annual)

    def test_checkout_rejects_free_guest_and_unknown_plans(self):
        self.client.force_authenticate(self.user)
        for slug in ("free", "guest", "nope"):
            response = self.client.post(reverse("billing-checkout"), {"plan_code": slug}, format="json")
            self.assertEqual(response.status_code, 400, slug)

    def test_checkout_unsynced_plan_returns_503(self):
        PaddlePlanMap.objects.all().delete()
        self.client.force_authenticate(self.user)
        response = self.client.post(reverse("billing-checkout"), {"plan_code": "pro"}, format="json")
        self.assertEqual(response.status_code, 503)

    def test_webhook_applies_subscription_event(self):
        mapping = PaddlePlanMap.objects.get(plan__slug="pro")
        payload = {
            "event_id": "evt_wh", "occurred_at": now().isoformat(),
            "event_type": "subscription.created",
            "data": {
                "id": "sub_wh", "status": "active", "customer_id": "ctm_wh",
                "custom_data": {"user_id": str(self.user.id)},
                "items": [{"price": {"id": mapping.paddle_price_id_monthly}}],
                "current_billing_period": {"ends_at": (now() + timedelta(days=30)).isoformat()},
            },
        }
        response = self.client.post(reverse("billing-webhook"),
                                    json.dumps(payload), content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(effective_plan(self.user).slug, "pro")

    def test_webhook_ignores_non_subscription_events(self):
        response = self.client.post(reverse("billing-webhook"),
                                    json.dumps({"event_type": "transaction.completed", "data": {}}),
                                    content_type="application/json")
        self.assertEqual(response.status_code, 200)

    def test_cancel_without_subscription_is_400(self):
        self.client.force_authenticate(self.user)
        self.assertEqual(self.client.post(reverse("billing-cancel")).status_code, 400)

    def test_cancel_active_subscription_schedules_cancellation(self):
        mapping = PaddlePlanMap.objects.get(plan__slug="pro")
        apply_test_event("subscription.created", {
            "id": "sub_c", "status": "active", "customer_id": "ctm_c",
            "custom_data": {"user_id": str(self.user.id)},
            "items": [{"price": {"id": mapping.paddle_price_id_monthly}}],
            "current_billing_period": {"ends_at": (now() + timedelta(days=30)).isoformat()},
        })
        self.client.force_authenticate(self.user)
        response = self.client.post(reverse("billing-cancel"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Subscription.objects.get(user=self.user).cancel_at_period_end)


class PaddleSignatureTests(TestCase):
    """Real HMAC verification on the concrete Paddle provider (no API calls)."""

    def test_signature_verification(self):
        import hashlib
        import hmac as hmac_lib
        import os
        from unittest.mock import patch

        with patch.dict(os.environ, {"PADDLE_WEBHOOK_SECRET": "whsec_test", "PADDLE_ENV": "sandbox"}):
            from integrations.payment.paddle import PaddlePayment
            provider = PaddlePayment()
            body = b'{"event_type":"subscription.created"}'
            good = hmac_lib.new(b"whsec_test", b"123:" + body, hashlib.sha256).hexdigest()
            self.assertTrue(provider.verify_webhook(body, f"ts=123;h1={good}"))
            self.assertFalse(provider.verify_webhook(body, f"ts=124;h1={good}"))
            self.assertFalse(provider.verify_webhook(body, "garbage"))
            self.assertFalse(provider.verify_webhook(body, ""))

    def test_signature_header_with_two_signatures_or_odd_characters(self):
        import hashlib
        import hmac as hmac_lib
        import os
        from unittest.mock import patch

        with patch.dict(os.environ, {"PADDLE_WEBHOOK_SECRET": "whsec_test", "PADDLE_ENV": "sandbox"}):
            from integrations.payment.paddle import PaddlePayment
            provider = PaddlePayment()
            good = hmac_lib.new(b"whsec_test", b"123:{}", hashlib.sha256).hexdigest()
            self.assertTrue(provider.verify_webhook(b"{}", f"ts=123;h1={good};h1={'0' * 64}"))
            self.assertTrue(provider.verify_webhook(b"{}", f"ts=123;h1={'0' * 64};h1={good}"))
            self.assertFalse(provider.verify_webhook(b"{}", "ts=123;h1=\xe9"))
            self.assertFalse(provider.verify_webhook(b"{}", "ts=123"))


class PaddleAccountTests(SimpleTestCase):
    """The configured Paddle account and the price lookup (HTTP is stubbed)."""

    def provider(self, **env):
        import os
        from unittest.mock import patch

        from integrations.payment.paddle import PaddlePayment
        with patch.dict(os.environ, {"PADDLE_API_KEY": "", "PADDLE_CLIENT_TOKEN": "", **env}):
            return PaddlePayment()

    def test_credentials_of_the_other_environment_are_refused(self):
        for env, name, value in (
            ("live", "PADDLE_API_KEY", "pdl_sdbx_apikey_x"),
            ("live", "PADDLE_CLIENT_TOKEN", "test_x"),
            ("sandbox", "PADDLE_API_KEY", "pdl_live_apikey_x"),
            ("sandbox", "PADDLE_CLIENT_TOKEN", "live_x"),
        ):
            with self.subTest(env=env, name=name), self.assertRaises(ValueError) as raised:
                self.provider(PADDLE_ENV=env, **{name: value})
            self.assertIn(name, str(raised.exception))
            self.assertNotIn(value, str(raised.exception))

    def test_matching_credentials_are_accepted(self):
        for env, key, token in (("live", "pdl_live_apikey_x", "live_x"), ("sandbox", "pdl_sdbx_apikey_x", "test_x")):
            self.assertEqual(
                self.provider(PADDLE_ENV=env, PADDLE_API_KEY=key, PADDLE_CLIENT_TOKEN=token).environment, env)

    def test_portal_session_maps_paddle_links(self):
        from unittest.mock import Mock, patch

        provider = self.provider(PADDLE_ENV="sandbox", PADDLE_API_KEY="pdl_sdbx_apikey_x")
        body = {"data": {"urls": {
            "general": {"overview": "https://p/overview"},
            "subscriptions": [{"id": "sub_1", "cancel_subscription": "https://p/cancel",
                               "update_subscription_payment_method": "https://p/card"}],
        }}}
        response = Mock(status_code=201, ok=True, content=b"x", json=lambda: body)
        with patch("integrations.payment.paddle.requests.request", return_value=response) as request:
            links = provider.create_portal_session("ctm_1", "sub_1")
        self.assertEqual(links, {"overview_url": "https://p/overview", "update_payment_method_url": "https://p/card"})
        self.assertEqual(request.call_args.args,
                         ("POST", "https://sandbox-api.paddle.com/customers/ctm_1/portal-sessions"))
        self.assertEqual(request.call_args.kwargs["json"], {"subscription_ids": ["sub_1"]})

    def test_price_lookup_tells_a_missing_price_from_a_refused_request(self):
        from unittest.mock import Mock, patch

        provider = self.provider(PADDLE_ENV="sandbox", PADDLE_API_KEY="pdl_sdbx_apikey_x")

        def lookup(status, body):
            response = Mock(status_code=status, ok=status < 400, content=b"x", json=lambda: body)
            with patch("integrations.payment.paddle.requests.request", return_value=response):
                return provider.price_amount_cents("pri_1")

        self.assertEqual(lookup(200, {"data": {"unit_price": {"amount": "500", "currency_code": "USD"}}}), 500)
        self.assertIsNone(lookup(404, {"error": {"code": "not_found"}}))
        with self.assertRaises(RuntimeError):
            lookup(403, {"error": {"code": "forbidden"}})
