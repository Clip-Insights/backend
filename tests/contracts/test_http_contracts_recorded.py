"""Real responses for the K1 samples of the account, billing, library-tool and token-limit routes.

Each `@records` test builds the state one recorded sample describes, sends that
sample's own request through the real view on the canonical route and every legacy
alias, and compares the whole body. `RecordedSampleCoverageTests` fails when a
recorded sample has no such test, so a sample cannot claim something the server
was never seen to do.

Google and email delivery have no offline implementation that can fail on demand,
so they are replaced at the provider boundary (`integrations.registry`).
"""
import copy
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch

from django.conf import settings
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.core.cache import cache
from django.db import transaction
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIClient
from rest_framework.throttling import SimpleRateThrottle
from rest_framework_simplejwt import serializers as simplejwt_serializers
from rest_framework_simplejwt.settings import APISettings, DEFAULTS, IMPORT_STRINGS

from account.views import get_tokens_for_user
from billing.models import CheckoutLease, PaddlePlanMap, Subscription
from files.models import File, Folder
from integrations.oauth.base import OAuthTransportError
from integrations.payment.noop import NoopPayment
from plans.models import Plan, UserPlan
from test_http_contracts import (
    EMAIL,
    FIXED_NOW,
    JWT_PLACEHOLDER,
    NAME,
    PASSWORD,
    USER_ID,
    ContractCase,
    User,
    iso,
    load_fixture,
    make_user,
)

FILES = ("account.json", "billing.json", "library_tools.json", "token_limit.json")
OPS = {operation["id"]: operation for name in FILES for operation in load_fixture(name)["operations"]}
OTHER_ID = "00000000-0000-4000-8000-0000000000b2"
NEW_PASSWORD = "synthetic-password-2"
RECORDED: set[str] = set()


def server_samples(operation: dict) -> dict[str, dict]:
    """Every sample that claims to be a real response, by label."""
    samples = {"success": operation["success"], "null": operation["null"]}
    for group in ("error", "variants"):
        samples.update({f"{group}.{name}": sample for name, sample in operation.get(group, {}).items()})
    return samples


def records(operation_id: str, *labels: str):
    """Turn `build(self, sample, route)` into a test that its response equals each named sample."""

    def decorate(build):
        operation = OPS[operation_id]
        samples = {label: server_samples(operation)[label] for label in labels}
        RECORDED.update(f"{operation_id}.{label}" for label in labels)

        def test(self):
            routes = operation["routes"]
            for label, sample in samples.items():
                for route in (sample.get("route", routes["canonical"]), *routes["legacy_aliases"]):
                    with self.subTest(sample=label, route=route), transaction.atomic():
                        cache.clear()
                        self.check(build(self, sample, route), sample)
                        transaction.set_rollback(True)

        test.__name__, test.__doc__ = build.__name__, build.__doc__
        return test

    return decorate


class RecordedSampleCoverageTests(SimpleTestCase):
    def test_every_recorded_sample_is_compared_with_a_real_response(self):
        recorded = {f"{id_}.{label}" for id_, operation in OPS.items() for label in server_samples(operation)}
        self.assertEqual(sorted(recorded - RECORDED), [], "add a @records test for these samples")


class RecordedCase(ContractCase):
    def check(self, response, sample):
        self.assertEqual(response.status_code, sample["status"], response.content)
        body = json.loads(response.content) if response.content else None
        self.assertEqual(self.normalized(body, sample["body"]), sample["body"])
        for name, value in sample.get("response_headers", {}).items():
            self.assertEqual(response[name], value)

    def normalized(self, body, expected):
        """Replace generated values by the recorded placeholder, after checking they are genuine."""
        if not isinstance(body, dict) or not isinstance(expected, dict):
            return body
        body = copy.copy(body)
        for key, value in body.items():
            if expected.get(key) == JWT_PLACEHOLDER:
                self.assertEqual(value.count("."), 2, "tokens are JWTs")
                body[key] = JWT_PLACEHOLDER
            elif key == "checkout_id" and "price_id" in body:
                self.assertTrue(CheckoutLease.objects.filter(pk=value, user_id=body["user_id"]).exists())
                body[key] = expected[key]
            else:
                body[key] = self.normalized(value, expected.get(key))
        return body

    def signed_in(self, **kwargs):
        return self.authed(make_user(**kwargs))

    def send(self, client, sample, route, method="post"):
        return getattr(client, method)(route, sample.get("request"), format="json")

    def query(self, client, sample, route):
        return client.get(route, sample.get("request", {}).get("query", {}))


@override_settings(ENVIRONMENT="production")
class AccountRecordedTests(RecordedCase):
    def can_sign_in(self, password):
        return User.objects.get(pk=USER_ID).check_password(password)

    def link(self, route, user):
        return route.replace("<token>", PasswordResetTokenGenerator().make_token(user))

    @records("signup", "success", "variants.email_not_sent")
    def test_signup_creates_an_unverified_account(self, sample, route):
        fails = "could not send" in sample["body"]["msg"]
        sender = Mock(send=Mock(side_effect=OSError("smtp down") if fails else None))
        with patch("account.utils.get_email", return_value=sender):
            response = self.send(APIClient(), sample, route)
        user = User.objects.get(email=EMAIL)
        self.assertEqual((user.is_active, user.is_verified), (False, False))
        sender.send.assert_called_once()
        return response

    @records("signup", "variants.verified_outside_production")
    def test_signup_outside_production_signs_in(self, sample, route):
        with override_settings(ENVIRONMENT=sample["environment"]):
            return self.send(APIClient(), sample, route)

    @records("signup", "error.email_taken", "error.missing_password", "error.weak_password", "null")
    def test_signup_refusals(self, sample, route):
        make_user()
        response = self.send(APIClient(), sample, route)
        self.assertEqual(User.objects.count(), 1)
        return response

    @records("profile_update", "success", "variants.email_is_ignored", "error.blank_name", "null")
    def test_profile_update(self, sample, route):
        return self.send(self.signed_in(), sample, route, "patch")

    @records("profile_update", "error.unauthenticated")
    def test_profile_update_needs_a_session(self, sample, route):
        return self.send(APIClient(), sample, route, "patch")

    @records("password_change", "success")
    def test_password_change(self, sample, route):
        response = self.send(self.signed_in(), sample, route)
        self.assertTrue(self.can_sign_in(NEW_PASSWORD))
        return response

    @records(
        "password_change",
        "error.missing_password",
        "error.missing_current_password",
        "error.wrong_current_password",
        "error.weak_password",
        "null",
    )
    def test_refused_password_change_keeps_the_password(self, sample, route):
        response = self.send(self.signed_in(), sample, route)
        self.assertTrue(self.can_sign_in(PASSWORD))
        return response

    @records("password_change", "error.google_reauth_required")
    def test_google_only_password_change_needs_recent_google_sign_in(self, sample, route):
        response = self.send(self.google_only_client(), sample, route)
        self.assertFalse(User.objects.get(pk=USER_ID).has_usable_password())
        return response

    @records("password_change", "error.rate_limited")
    def test_password_change_is_rate_limited(self, sample, route):
        client = self.signed_in()
        with (
            override_settings(API_THROTTLE_RATES={"password_change": sample["throttle_rate"]}),
            patch.object(SimpleRateThrottle, "timer", staticmethod(lambda: 1000.0)),
            patch("plans.throttling.now", return_value=FIXED_NOW),
        ):
            self.assertEqual(self.send(client, sample, route).status_code, 400)
            return self.send(client, sample, route)

    @records("password_change", "error.unauthenticated")
    def test_password_change_needs_a_session(self, sample, route):
        return self.send(APIClient(), sample, route)

    @records("password_reset_request", "success", "error.unknown_email", "error.invalid_email_format", "null")
    def test_password_reset_request(self, sample, route):
        make_user()
        sender = Mock()
        with patch("account.utils.get_email", return_value=sender):
            response = self.send(APIClient(), sample, route)
        self.assertEqual(sender.send.call_count, int(sample["status"] == 200))
        return response

    @records("password_reset_request", "error.email_not_sent")
    def test_password_reset_email_failure(self, sample, route):
        make_user()
        with patch("account.utils.get_email", return_value=Mock(send=Mock(side_effect=OSError("smtp down")))):
            return self.send(APIClient(), sample, route)

    @records("password_reset_confirm", "success")
    def test_password_reset_link_works_once(self, sample, route):
        link = self.link(route, make_user())
        response = self.send(APIClient(), sample, link)
        self.assertTrue(self.can_sign_in(NEW_PASSWORD))
        self.check(self.send(APIClient(), sample, link), OPS["password_reset_confirm"]["error"]["expired_or_used_token"])
        return response

    @records(
        "password_reset_confirm",
        "error.expired_or_used_token",
        "error.truncated_uid",
        "error.uid_not_a_uuid",
        "error.unknown_user",
        "error.missing_password",
        "error.weak_password",
        "null",
    )
    def test_refused_password_reset_keeps_the_password(self, sample, route):
        response = self.send(APIClient(), sample, self.link(route, make_user()))
        self.assertTrue(self.can_sign_in(PASSWORD))
        return response

    @records("token_obtain", "success", "error.invalid_credentials", "error.missing_password", "null")
    def test_token_obtain(self, sample, route):
        make_user()
        return self.send(APIClient(), sample, route)

    @records("token_refresh", "success")
    def test_token_refresh_returns_a_working_access_token(self, sample, route):
        original_refresh = get_tokens_for_user(make_user())["refresh"]
        response = APIClient().post(route, {"refresh": original_refresh}, format="json")
        body = response.json()
        self.assertNotIn("refresh", body)
        client = APIClient(HTTP_AUTHORIZATION=f"Bearer {body['access']}")
        self.assertEqual(client.get("/api/account/profile/").json()["id"], USER_ID)
        # Reusing the same refresh token succeeds by default so older clients keep working.
        second = APIClient().post(route, {"refresh": original_refresh}, format="json")
        self.assertEqual(second.status_code, 200)
        return response

    @records("token_refresh", "variants.rotated")
    def test_token_refresh_returns_rotated_refresh_token_when_enabled(self, sample, route):
        original_refresh = get_tokens_for_user(make_user())["refresh"]
        rotated_api_settings = APISettings(
            user_settings={
                **settings.SIMPLE_JWT,
                "ROTATE_REFRESH_TOKENS": True,
                "BLACKLIST_AFTER_ROTATION": False,
            },
            defaults=DEFAULTS,
            import_strings=IMPORT_STRINGS,
        )
        with patch.object(simplejwt_serializers, "api_settings", rotated_api_settings):
            response = APIClient().post(route, {"refresh": original_refresh}, format="json")
        body = response.json()
        self.assertNotEqual(body["refresh"], original_refresh)
        client = APIClient(HTTP_AUTHORIZATION=f"Bearer {body['access']}")
        self.assertEqual(client.get("/api/account/profile/").json()["id"], USER_ID)
        return response

    @records("token_refresh", "error.rotated_token")
    def test_a_rotated_refresh_token_cannot_be_reused(self, sample, route):
        body = {"refresh": get_tokens_for_user(make_user())["refresh"]}
        strict_api_settings = APISettings(
            user_settings={
                **settings.SIMPLE_JWT,
                "ROTATE_REFRESH_TOKENS": True,
                "BLACKLIST_AFTER_ROTATION": True,
            },
            defaults=DEFAULTS,
            import_strings=IMPORT_STRINGS,
        )
        with patch.object(simplejwt_serializers, "api_settings", strict_api_settings):
            self.assertEqual(APIClient().post(route, body, format="json").status_code, 200)
            return APIClient().post(route, body, format="json")

    @records("token_refresh", "error.logged_out_token")
    def test_a_logged_out_token_cannot_be_refreshed(self, sample, route):
        user = make_user()
        body = {"refresh": get_tokens_for_user(user)["refresh"]}
        self.assertEqual(self.authed(user).post("/api/account/logout/", body, format="json").status_code, 200)
        return APIClient().post(route, body, format="json")

    @records("token_refresh", "error.invalid_token", "error.missing_refresh", "null")
    def test_token_refresh_refusals(self, sample, route):
        return self.send(APIClient(), sample, route)

    @records("logout", "success")
    def test_logout(self, sample, route):
        user = make_user()
        return self.authed(user).post(route, {"refresh": get_tokens_for_user(user)["refresh"]}, format="json")

    @records("logout", "error.token_of_another_user")
    def test_logout_refuses_another_users_token(self, sample, route):
        other = make_user(email="other@example.test", user_id=OTHER_ID)
        body = {"refresh": get_tokens_for_user(other)["refresh"]}
        response = self.signed_in().post(route, body, format="json")
        self.assertEqual(APIClient().post("/api/account/refresh-token/", body, format="json").status_code, 200)
        return response

    @records("logout", "error.invalid_token", "error.body_not_an_object", "null")
    def test_logout_refuses_a_bad_token(self, sample, route):
        return self.send(self.signed_in(), sample, route)

    @records("logout", "error.unauthenticated")
    def test_logout_needs_a_session(self, sample, route):
        return self.send(APIClient(), sample, route)

    def google(self, target, sample, route, client, **verify):
        with patch(target, return_value=Mock(verify=Mock(**verify))):
            return self.send(client, sample, route)

    @records("google_login", "success")
    def test_google_login_creates_the_account(self, sample, route):
        response = self.google("account.views.get_oauth", sample, route, APIClient(),
                               return_value={"email": EMAIL, "name": NAME})
        self.assertFalse(User.objects.get(email=EMAIL).has_usable_password())
        return response

    @records("google_login", "error.rejected_token", "error.body_not_an_object", "null")
    def test_google_login_refuses_a_bad_token(self, sample, route):
        return self.google("account.views.get_oauth", sample, route, APIClient(), side_effect=ValueError("wrong audience"))

    @records("google_login", "error.google_unreachable")
    def test_google_login_when_google_is_down(self, sample, route):
        return self.google("account.views.get_oauth", sample, route, APIClient(), side_effect=OAuthTransportError("down"))

    @records("email_verify", "success")
    def test_email_verification_activates_the_account(self, sample, route):
        response = APIClient().get(self.link(route, make_user(active=False)))
        user = User.objects.get(pk=USER_ID)
        self.assertEqual((user.is_active, user.is_verified), (True, True))
        return response

    @records("email_verify", "null")
    def test_email_already_verified(self, sample, route):
        return APIClient().get(self.link(route, make_user()))

    @records(
        "email_verify",
        "error.expired_or_used_token",
        "error.undecodable_uid",
        "error.truncated_uid",
        "error.uid_not_a_uuid",
        "error.unknown_user",
    )
    def test_email_verification_refusals(self, sample, route):
        make_user(active=False)
        response = APIClient().get(route)
        self.assertFalse(User.objects.get(pk=USER_ID).is_verified)
        return response

    @records("verification_resend", "success", "null", "variants.missing_email")
    def test_resend_verification(self, sample, route):
        make_user(active=False)
        sender = Mock()
        with patch("account.utils.get_email", return_value=sender):
            response = self.send(APIClient(), sample, route)
        self.assertEqual(sender.send.call_count, int(bool(sample["request"].get("email"))))
        return response

    @records("verification_resend", "error.email_not_sent")
    def test_resend_verification_email_failure(self, sample, route):
        make_user(active=False)
        with patch("account.utils.get_email", return_value=Mock(send=Mock(side_effect=OSError("smtp down")))):
            return self.send(APIClient(), sample, route)

    @records("verification_resend", "error.null_email")
    def test_resend_verification_refuses_a_null_email(self, sample, route):
        return self.send(APIClient(), sample, route)

    def test_resend_verification_does_not_reveal_which_accounts_exist(self):
        make_user()
        for email in (EMAIL, "nobody@example.test"):
            response = APIClient().post("/api/account/resend-verification/", {"email": email}, format="json")
            self.check(response, OPS["verification_resend"]["success"])

    @records("account_delete", "success")
    def test_account_deletion(self, sample, route):
        response = self.send(self.signed_in(), sample, route)
        self.assertFalse(User.objects.filter(pk=USER_ID).exists())
        return response

    @records("account_delete", "error.wrong_password", "error.body_not_an_object", "null")
    def test_refused_deletion_keeps_the_account(self, sample, route):
        response = self.send(self.signed_in(), sample, route)
        self.assertTrue(User.objects.filter(pk=USER_ID).exists())
        return response

    @records("account_delete", "error.active_subscription")
    def test_deletion_waits_for_the_subscription(self, sample, route):
        user = make_user()
        Subscription.objects.create(user=user, plan=Plan.objects.get(slug="pro"), status="active")
        return self.send(self.authed(user), sample, route)

    def google_only_client(self):
        user = make_user()
        user.set_unusable_password()
        user.save()
        return self.authed(user)

    @records("account_delete", "error.google_sign_in_too_old")
    def test_deletion_needs_a_recent_google_sign_in(self, sample, route):
        issued_at = int((datetime.now(UTC) - timedelta(minutes=11)).timestamp())
        return self.google("account.deletion.get_oauth", sample, route, self.google_only_client(),
                           return_value={"email": EMAIL, "issued_at": issued_at})

    @records("account_delete", "error.google_unreachable")
    def test_deletion_when_google_is_down(self, sample, route):
        return self.google("account.deletion.get_oauth", sample, route, self.google_only_client(),
                           side_effect=OAuthTransportError("down"))

    @records("account_delete", "error.rate_limited")
    def test_deletion_is_rate_limited(self, sample, route):
        client = self.signed_in()
        with (
            override_settings(API_THROTTLE_RATES={"account_delete": sample["throttle_rate"]}),
            patch.object(SimpleRateThrottle, "timer", staticmethod(lambda: 1000.0)),
            patch("plans.throttling.now", return_value=FIXED_NOW),
        ):
            self.assertEqual(self.send(client, sample, route).status_code, 403)
            return self.send(client, sample, route)

    @records("account_delete", "error.unauthenticated")
    def test_deletion_needs_a_session(self, sample, route):
        return self.send(APIClient(), sample, route)


class BillingRecordedTests(RecordedCase):
    def setUp(self):
        super().setUp()
        for target in ("billing.views.now", "billing.services.now"):
            clock = patch(target, return_value=FIXED_NOW)
            clock.start()
            self.addCleanup(clock.stop)

    def map_pro(self):
        PaddlePlanMap.objects.create(
            plan=Plan.objects.get(slug="pro"), annual_price_usd=50,
            paddle_price_id_monthly="pri_contract_pro_monthly", paddle_price_id_annual="pri_contract_pro_annual",
        )

    def subscribe(self, user, **values):
        defaults = {"status": "active", "current_period_end": iso("2026-02-15T12:00:00Z"),
                    "paddle_subscription_id": "sub_contract_1"}
        return Subscription.objects.create(user=user, plan=Plan.objects.get(slug="pro"), **{**defaults, **values})

    def lease(self, user, minutes=30, **values):
        return CheckoutLease.objects.create(user=user, expires_at=FIXED_NOW + timedelta(minutes=minutes), **values)

    @records("billing_subscription", "success", "variants.cancel_scheduled", "variants.paused_without_period_end")
    def test_subscription_state(self, sample, route):
        user = make_user()
        state = sample["body"]["subscription"]
        end = state["current_period_end"]
        self.subscribe(user, status=state["status"], cancel_at_period_end=state["cancel_at_period_end"],
                       current_period_end=end and iso(end))
        return self.authed(user).get(route)

    @records("billing_subscription", "null")
    def test_no_subscription_and_an_expired_checkout(self, sample, route):
        user = make_user()
        self.lease(user, minutes=-1)
        return self.authed(user).get(route)

    @records("billing_subscription", "variants.checkout_pending")
    def test_subscription_with_an_open_checkout(self, sample, route):
        user = make_user()
        self.lease(user)
        return self.authed(user).get(route)

    @records("billing_subscription", "error.unauthenticated")
    def test_subscription_needs_a_session(self, sample, route):
        return APIClient().get(route)

    @records("billing_checkout", "success", "variants.annual", "error.plan_not_for_sale", "error.invalid_cycle", "null")
    def test_checkout(self, sample, route):
        self.map_pro()
        response = self.send(self.signed_in(), sample, route)
        self.assertEqual(CheckoutLease.objects.count(), int(sample["status"] == 200))
        return response

    @records("billing_checkout", "error.subscription_active")
    def test_checkout_with_a_subscription(self, sample, route):
        self.map_pro()
        user = make_user()
        self.subscribe(user, status="past_due")
        return self.send(self.authed(user), sample, route)

    @records("billing_checkout", "error.checkout_pending")
    def test_second_checkout(self, sample, route):
        self.map_pro()
        user = make_user()
        self.lease(user)
        return self.send(self.authed(user), sample, route)

    @records("billing_checkout", "error.plan_not_synced")
    def test_checkout_without_a_price(self, sample, route):
        return self.send(self.signed_in(), sample, route)

    @records("billing_checkout", "error.unauthenticated")
    def test_checkout_needs_a_session(self, sample, route):
        return self.send(APIClient(), sample, route)

    @records("billing_checkout_release", "success")
    def test_release_checkout(self, sample, route):
        user = make_user()
        self.lease(user, id=sample["request"]["checkout_id"])
        response = self.send(self.authed(user), sample, route)
        self.assertFalse(CheckoutLease.objects.exists())
        return response

    @records("billing_checkout_release", "variants.unknown_checkout", "error.not_a_uuid", "null")
    def test_release_leaves_other_checkouts_alone(self, sample, route):
        user = make_user()
        self.lease(user)
        response = self.send(self.authed(user), sample, route)
        self.assertTrue(CheckoutLease.objects.exists())
        return response

    @records("billing_checkout_release", "error.unauthenticated")
    def test_release_needs_a_session(self, sample, route):
        return self.send(APIClient(), sample, route)

    @records("billing_cancel", "success")
    def test_cancel(self, sample, route):
        user = make_user()
        self.subscribe(user)
        response = self.authed(user).post(route)
        self.assertTrue(Subscription.objects.get(user=user).cancel_at_period_end)
        return response

    @records("billing_cancel", "variants.already_canceled")
    def test_cancel_a_canceled_subscription(self, sample, route):
        user = make_user()
        self.subscribe(user, status="canceled")
        return self.authed(user).post(route)

    @records("billing_cancel", "null")
    def test_cancel_without_a_subscription(self, sample, route):
        return self.signed_in().post(route)

    @records("billing_cancel", "error.payment_provider_failed")
    def test_cancel_when_paddle_fails(self, sample, route):
        user = make_user()
        self.subscribe(user)
        with patch.object(NoopPayment, "cancel_subscription", side_effect=OSError("paddle down")):
            response = self.authed(user).post(route)
        self.assertFalse(Subscription.objects.get(user=user).cancel_at_period_end)
        return response

    @records("billing_cancel", "error.unauthenticated")
    def test_cancel_needs_a_session(self, sample, route):
        return APIClient().post(route)

    @records("billing_portal", "success", "variants.past_due")
    def test_portal_opens_for_the_callers_subscription(self, sample, route):
        user = make_user()
        self.subscribe(user, paddle_customer_id="ctm_contract_1",
                       status="past_due" if "past due" in sample["semantics"][0] else "active")
        return self.authed(user).post(route)

    @records("billing_portal", "null")
    def test_portal_without_a_subscription(self, sample, route):
        return self.signed_in().post(route)

    @records("billing_portal", "error.payment_provider_failed")
    def test_portal_when_paddle_fails(self, sample, route):
        user = make_user()
        self.subscribe(user, paddle_customer_id="ctm_contract_1")
        with patch.object(NoopPayment, "create_portal_session", side_effect=OSError("paddle down")):
            return self.authed(user).post(route)

    @records("billing_portal", "error.unauthenticated")
    def test_portal_needs_a_session(self, sample, route):
        return APIClient().post(route)

    def webhook(self, sample, route):
        self.map_pro()
        make_user()
        response = self.send(APIClient(HTTP_PADDLE_SIGNATURE="synthetic"), sample, route)
        return response, UserPlan.objects.get(user_id=USER_ID).plan.slug

    @records("billing_webhook", "success")
    def test_webhook_grants_the_plan(self, sample, route):
        response, plan = self.webhook(sample, route)
        self.assertEqual(plan, "pro")
        return response

    @records("billing_webhook", "variants.other_event", "variants.unknown_user", "error.not_an_event",
             "error.timestamp_without_offset", "null")
    def test_webhook_events_that_grant_nothing(self, sample, route):
        response, plan = self.webhook(sample, route)
        self.assertEqual(plan, "free")
        return response

    @records("billing_webhook", "error.bad_signature")
    def test_webhook_with_a_bad_signature_grants_nothing(self, sample, route):
        with patch.object(NoopPayment, "verify_webhook", return_value=False):
            response, plan = self.webhook(sample, route)
        self.assertEqual(plan, "free")
        return response


class LibraryToolsRecordedTests(RecordedCase):
    def library(self):
        """Two folders and two files; only the first file is in a folder. Another user has a matching file."""
        user = make_user()
        folder_files = OPS["folder_files"]
        folder_id = folder_files["success"]["request"]["query"]["folder_id"]
        Folder.objects.create(id=folder_id, name=folder_files["success"]["body"]["folder_name"], user_id=USER_ID)
        Folder.objects.create(id=folder_files["null"]["request"]["query"]["folder_id"],
                              name=folder_files["null"]["body"]["folder_name"], user_id=USER_ID)
        for row, size in zip(OPS["files_search"]["success"]["body"]["files"], (1024, 2048)):
            File.objects.create(id=row["id"], user_id=USER_ID, name=row["name"], path=row["path"], size=size,
                                created_date=iso(row["created_date"]))
        File.objects.filter(pk=folder_files["success"]["body"]["files"][0]["id"]).update(folder_id=folder_id)
        File.objects.create(user_id=OTHER_ID, name="lecture-theirs.pdf", path="https://storage.example.test/x", size=9,
                            folder_id=folder_id)
        return self.authed(user)

    @records("folder_files", "success", "null", "error.not_found", "error.invalid_folder_id", "error.missing_folder_id")
    def test_folder_files(self, sample, route):
        return self.query(self.library(), sample, route)

    @records("files_search", "success", "null", "variants.name_match", "variants.latest")
    def test_search(self, sample, route):
        return self.query(self.library(), sample, route)

    @records("storage_info", "success")
    def test_storage_use(self, sample, route):
        return self.query(self.library(), sample, route)

    @records("storage_info", "null")
    def test_storage_use_of_an_empty_library(self, sample, route):
        return self.query(self.signed_in(), sample, route)

    @records(
        "file_move",
        "success",
        "error.unknown_file",
        "error.invalid_file_id",
        "error.unknown_folder",
        "error.invalid_folder_id",
        "null",
    )
    def test_move(self, sample, route):
        client = self.library()
        file_id = OPS["file_move"]["success"]["request"]["file_id"]
        File.objects.filter(pk=file_id).update(folder_id="00000000-0000-0000-0000-000000000000")
        response = self.send(client, sample, route)
        moved = str(File.objects.get(pk=file_id).folder_id) == OPS["file_move"]["success"]["request"]["new_folder_id"]
        self.assertEqual(moved, sample["status"] == 200)
        return response

    @records("folder_files", "error.unauthenticated")
    def test_folder_files_needs_a_session(self, sample, route):
        return APIClient().get(route)

    @records("files_search", "error.unauthenticated")
    def test_search_needs_a_session(self, sample, route):
        return APIClient().get(route)

    @records("storage_info", "error.unauthenticated")
    def test_storage_use_needs_a_session(self, sample, route):
        return APIClient().get(route)

    @records("file_move", "error.unauthenticated")
    def test_move_needs_a_session(self, sample, route):
        return self.send(APIClient(), sample, route)


class TokenLimitRecordedTests(RecordedCase):
    @records("token_limit", "success", "variants.pro")
    def test_budget_follows_the_plan(self, sample, route):
        return self.authed(make_user(sample["plan"])).get(route)

    @records("token_limit", "null")
    def test_anonymous_callers_get_the_guest_budget(self, sample, route):
        return APIClient().get(route)

    @records("token_limit", "error.rejected_token")
    def test_a_bad_token_is_refused(self, sample, route):
        return APIClient(HTTP_AUTHORIZATION="Bearer not-a-token").get(route)
