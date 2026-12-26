from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.conf import settings
from django.core.cache import cache
from django.test import override_settings
from rest_framework.throttling import SimpleRateThrottle
from rest_framework_simplejwt import serializers as simplejwt_serializers
from rest_framework_simplejwt.settings import APISettings, DEFAULTS, IMPORT_STRINGS
from rest_framework.test import APITestCase
from rest_framework import status
from rest_framework_simplejwt.tokens import RefreshToken

User = get_user_model()


class AccountTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="test@example.com",
            name="Test User",
            password="testpassword123"
        )
        self.user.is_active = True
        self.user.is_verified = True
        self.user.save(update_fields=["is_active", "is_verified"])
        self.login_url = "/api/account/login/"
        self.register_url = "/api/account/signup/"
        self.profile_url = "/api/account/profile/"
        self.change_password_url = "/api/account/change-password/"
        self.reset_password_url = "/api/account/reset-password/"
        self.logout_url = "/api/account/logout/"

        self.tokens = RefreshToken.for_user(self.user)
        self.auth_headers = {
            "HTTP_AUTHORIZATION": f"Bearer {self.tokens.access_token}"
        }

    def test_user_registration(self):
        data = {
            "email": "newuser@example.com",
            "name": "New User",
            "password": "newpassword123"
        }
        response = self.client.post(self.register_url, data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIn("token", response.data)

    def test_registration_keeps_a_given_name(self):
        response = self.client.post(self.register_url, {
            "email": "named@example.com", "name": "  Ada Lovelace ", "password": "newpassword123",
        })
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(User.objects.get(email="named@example.com").name, "Ada Lovelace")

    def test_registration_without_a_name_uses_the_email_prefix(self):
        response = self.client.post(self.register_url, {
            "email": "no.name+tag@example.com", "password": "newpassword123",
        })
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(User.objects.get(email="no.name+tag@example.com").name, "no.name+tag")

    def test_registration_with_a_blank_name_uses_the_email_prefix(self):
        for blank in ("", "   "):
            email = f"blank{len(blank)}@example.com"
            response = self.client.post(self.register_url, {
                "email": email, "name": blank, "password": "newpassword123",
            })
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            self.assertEqual(User.objects.get(email=email).name, f"blank{len(blank)}")

    def test_registration_still_rejects_a_taken_email(self):
        response = self.client.post(self.register_url, {
            "email": "test@example.com", "password": "newpassword123",
        })
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("email", response.data)

    @override_settings(ENVIRONMENT="production")
    def test_nameless_registration_sends_a_verification_email_greeting_the_derived_name(self):
        with patch("account.utils.get_email") as get_email:
            response = self.client.post(self.register_url, {
                "email": "verify.me@example.com", "password": "newpassword123",
            })
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        user = User.objects.get(email="verify.me@example.com")
        self.assertFalse(user.is_active)
        sent = get_email.return_value.send.call_args
        self.assertIsNotNone(sent, "verification email was not sent")
        self.assertIn("Dear verify.me,", str(sent))
        self.assertIn("/verify-email/", str(sent))

    @override_settings(ENVIRONMENT="production")
    def test_emailed_links_open_the_web_app_however_the_domain_is_written(self):
        for number, domain in enumerate((
            "app.example.com", "app.example.com/", "https://app.example.com", "https://app.example.com/",
        )):
            with (
                self.subTest(domain=domain),
                patch.dict("os.environ", {"EMAIL_URL_DOMAIN": domain}),
                patch("account.utils.get_email") as get_email,
            ):
                self.client.post(self.register_url, {
                    "email": f"link{number}@example.com", "password": "newpassword123",
                })
                self.client.post(self.reset_password_url, {"email": "test@example.com"})
                signup, reset = (call.kwargs["body"] for call in get_email.return_value.send.call_args_list)
                self.assertRegex(signup, r"(?m)^https://app\.example\.com/verify-email/[^/\s]+/[^/\s]+$")
                self.assertRegex(reset, r"(?m)^https://app\.example\.com/reset-password/[^/\s]+/[^/\s]+$")

    def test_user_login(self):
        data = {"email": "test@example.com", "password": "testpassword123"}
        response = self.client.post(self.login_url, data)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("token", response.data)

    def test_login_auto_verifies_in_non_production(self):
        unverified = User.objects.create_user(
            email="unverified@example.com",
            name="Unverified",
            password="testpassword123",
        )
        self.assertFalse(unverified.is_active)
        self.assertFalse(unverified.is_verified)

        response = self.client.post(
            self.login_url,
            {"email": "unverified@example.com", "password": "testpassword123"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("token", response.data)

        unverified.refresh_from_db()
        self.assertTrue(unverified.is_active)
        self.assertTrue(unverified.is_verified)

    def test_login_rejects_bad_password(self):
        response = self.client.post(
            self.login_url,
            {"email": "test@example.com", "password": "wrong"},
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_user_profile_access(self):
        response = self.client.get(self.profile_url, **self.auth_headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["email"], "test@example.com")

    def test_profile_name_can_be_changed(self):
        response = self.client.patch(
            self.profile_url, {"name": "  Ada Lovelace  "}, format="json", **self.auth_headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["name"], "Ada Lovelace")
        self.user.refresh_from_db()
        self.assertEqual(self.user.name, "Ada Lovelace")

    def test_profile_name_cannot_be_blank(self):
        response = self.client.patch(
            self.profile_url, {"name": "   "}, format="json", **self.auth_headers)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_profile_update_ignores_email(self):
        response = self.client.patch(
            self.profile_url, {"name": "Ada", "email": "other@example.com"}, format="json", **self.auth_headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "test@example.com")

    def test_profile_update_requires_sign_in(self):
        response = self.client.patch(self.profile_url, {"name": "Ada"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_change_password(self):
        existing_refresh = str(self.tokens)
        data = {"current_password": "testpassword123", "password": "newpassword123"}
        response = self.client.post(
            self.change_password_url, data, **self.auth_headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("newpassword123"))

        # Previously issued refresh tokens are blacklisted so other sessions cannot mint new access tokens.
        replayed = self.client.post(
            "/api/account/refresh-token/", {"refresh": existing_refresh}, format="json"
        )
        self.assertEqual(replayed.status_code, status.HTTP_401_UNAUTHORIZED)

        # Fresh login with the new password issues working tokens.
        relogin = self.client.post(
            self.login_url,
            {"email": "test@example.com", "password": "newpassword123"},
            format="json",
        )
        self.assertEqual(relogin.status_code, status.HTTP_200_OK)
        self.assertIn("access", relogin.json()["token"])

    def test_change_password_rejects_missing_or_wrong_current_password(self):
        existing_refresh = str(self.tokens)
        for payload in (
            {"password": "newpassword123"},
            {"current_password": "wrongpassword", "password": "newpassword123"},
        ):
            response = self.client.post(
                self.change_password_url, payload, format="json", **self.auth_headers
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn("current_password", response.json()["errors"])
            self.user.refresh_from_db()
            self.assertTrue(self.user.check_password("testpassword123"))
        # Refused attempts must not revoke the user's active refresh token.
        still_valid = self.client.post(
            "/api/account/refresh-token/", {"refresh": existing_refresh}, format="json"
        )
        self.assertEqual(still_valid.status_code, status.HTTP_200_OK)

    def test_change_password_is_rate_limited_with_structured_429(self):
        cache.clear()
        self.addCleanup(cache.clear)
        with (
            override_settings(API_THROTTLE_RATES={"password_change": "2/hour"}),
            patch.object(SimpleRateThrottle, "timer", staticmethod(lambda: 1000.0)),
        ):
            for _ in range(2):
                resp = self.client.post(
                    self.change_password_url,
                    {"current_password": "wrongpassword", "password": "newpassword123"},
                    format="json",
                    **self.auth_headers,
                )
                self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

            throttled = self.client.post(
                self.change_password_url,
                {"current_password": "testpassword123", "password": "newpassword123"},
                format="json",
                **self.auth_headers,
            )
        self.assertEqual(throttled.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(throttled["Retry-After"], "3600")
        body = throttled.json()
        self.assertEqual(body["code"], "limit_exceeded")
        self.assertEqual(body["reason"], "rate_limited")
        self.assertEqual(body["cta"], "wait")
        self.assertIn("resets_at", body)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("testpassword123"))

    def test_password_reset_confirm_revokes_existing_refresh_tokens(self):
        from django.contrib.auth.tokens import PasswordResetTokenGenerator
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        existing_refresh = str(self.tokens)
        uid = urlsafe_base64_encode(force_bytes(str(self.user.id)))
        token = PasswordResetTokenGenerator().make_token(self.user)
        reset = self.client.post(
            f"{self.reset_password_url}{uid}/{token}/",
            {"password": "ResetPassword99!"},
            format="json",
        )
        self.assertEqual(reset.status_code, status.HTTP_200_OK)
        replayed = self.client.post(
            "/api/account/refresh-token/", {"refresh": existing_refresh}, format="json"
        )
        self.assertEqual(replayed.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_weak_password_is_refused_on_signup_change_and_reset(self):
        signup = self.client.post(
            self.register_url,
            {"email": "weak@example.com", "password": "a"},
            format="json",
        )
        self.assertEqual(signup.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("password", signup.json()["errors"])
        self.assertFalse(User.objects.filter(email="weak@example.com").exists())

        change = self.client.post(
            self.change_password_url,
            {"current_password": "testpassword123", "password": "a"},
            format="json",
            **self.auth_headers,
        )
        self.assertEqual(change.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("password", change.json()["errors"])
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("testpassword123"))

        from django.contrib.auth.tokens import PasswordResetTokenGenerator
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        uid = urlsafe_base64_encode(force_bytes(str(self.user.id)))
        token = PasswordResetTokenGenerator().make_token(self.user)
        reset = self.client.post(
            f"{self.reset_password_url}{uid}/{token}/",
            {"password": "a"},
            format="json",
        )
        self.assertEqual(reset.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("password", reset.json()["errors"])
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("testpassword123"))

    def test_google_only_account_change_password_requires_recent_google_reauth(self):
        from datetime import UTC, datetime, timedelta
        from integrations.oauth.base import OAuthTransportError

        google_user = User.objects.create_user(email="googleonly@example.com", name="Google User")
        google_user.set_unusable_password()
        google_user.is_active = True
        google_user.is_verified = True
        google_user.save()
        headers = {"HTTP_AUTHORIZATION": f"Bearer {RefreshToken.for_user(google_user).access_token}"}

        missing = self.client.post(
            self.change_password_url, {"password": "StrongPassword99!"}, format="json", **headers
        )
        self.assertEqual(missing.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("google_id_token", missing.json()["errors"])

        stale_iat = int((datetime.now(UTC) - timedelta(minutes=11)).timestamp())
        with patch("account.deletion.get_oauth") as mock_oauth:
            mock_oauth.return_value.verify.return_value = {
                "email": "googleonly@example.com",
                "issued_at": stale_iat,
            }
            stale = self.client.post(
                self.change_password_url,
                {"google_id_token": "stale-token", "password": "StrongPassword99!"},
                format="json",
                **headers,
            )
        self.assertEqual(stale.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("google_id_token", stale.json()["errors"])

        with patch("account.deletion.get_oauth") as mock_oauth:
            mock_oauth.return_value.verify.side_effect = OAuthTransportError("down")
            down = self.client.post(
                self.change_password_url,
                {"google_id_token": "token", "password": "StrongPassword99!"},
                format="json",
                **headers,
            )
        self.assertEqual(down.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)

        fresh_iat = int(datetime.now(UTC).timestamp())
        with patch("account.deletion.get_oauth") as mock_oauth:
            mock_oauth.return_value.verify.return_value = {
                "email": "googleonly@example.com",
                "issued_at": fresh_iat,
            }
            ok = self.client.post(
                self.change_password_url,
                {"google_id_token": "fresh-token", "password": "StrongPassword99!"},
                format="json",
                **headers,
            )
        self.assertEqual(ok.status_code, status.HTTP_200_OK)
        google_user.refresh_from_db()
        self.assertTrue(google_user.check_password("StrongPassword99!"))

    def test_refresh_token_default_mode_preserves_old_clients(self):
        """With rotation off (default), refresh omits `refresh` and old clients can reuse it."""
        original_refresh = str(self.tokens)
        first = self.client.post(
            "/api/account/refresh-token/", {"refresh": original_refresh}, format="json"
        )
        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertIn("access", first.json())
        self.assertNotIn("refresh", first.json())

        second = self.client.post(
            "/api/account/refresh-token/", {"refresh": original_refresh}, format="json"
        )
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertIn("access", second.json())
        self.assertNotIn("refresh", second.json())

    def test_refresh_token_staged_rotation_without_blacklist_allows_both_old_and_new_clients(self):
        """Phase 2 rollout: rotation on, blacklist off lets updated clients rotate while old clients still refresh."""
        original_refresh = str(self.tokens)
        staged_api_settings = APISettings(
            user_settings={
                **settings.SIMPLE_JWT,
                "ROTATE_REFRESH_TOKENS": True,
                "BLACKLIST_AFTER_ROTATION": False,
            },
            defaults=DEFAULTS,
            import_strings=IMPORT_STRINGS,
        )
        with patch.object(simplejwt_serializers, "api_settings", staged_api_settings):
            first = self.client.post(
                "/api/account/refresh-token/", {"refresh": original_refresh}, format="json"
            )
            self.assertEqual(first.status_code, status.HTTP_200_OK)
            rotated_refresh = first.json()["refresh"]
            self.assertNotEqual(rotated_refresh, original_refresh)

            # Old client ignoring `refresh` still succeeds on second refresh.
            old_client_retry = self.client.post(
                "/api/account/refresh-token/", {"refresh": original_refresh}, format="json"
            )
            self.assertEqual(old_client_retry.status_code, status.HTTP_200_OK)

            # Updated client using rotated refresh also succeeds.
            new_client_next = self.client.post(
                "/api/account/refresh-token/", {"refresh": rotated_refresh}, format="json"
            )
            self.assertEqual(new_client_next.status_code, status.HTTP_200_OK)

    def test_refresh_token_rotates_and_blacklists_previous_token_when_enabled(self):
        """Phase 3 rollout: rotation on + blacklist on rejects replayed refresh tokens."""
        original_refresh = str(self.tokens)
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
            first = self.client.post(
                "/api/account/refresh-token/", {"refresh": original_refresh}, format="json"
            )
            self.assertEqual(first.status_code, status.HTTP_200_OK)
            new_refresh = first.json()["refresh"]
            self.assertNotEqual(new_refresh, original_refresh)

            replayed = self.client.post(
                "/api/account/refresh-token/", {"refresh": original_refresh}, format="json"
            )
            self.assertEqual(replayed.status_code, status.HTTP_401_UNAUTHORIZED)

            second = self.client.post(
                "/api/account/refresh-token/", {"refresh": new_refresh}, format="json"
            )
            self.assertEqual(second.status_code, status.HTTP_200_OK)
            self.assertIn("access", second.json())
            self.assertIn("refresh", second.json())

    def test_password_reset_rejects_a_non_utf8_user_id(self):
        response = self.client.post(
            f"{self.reset_password_url}_w/invalid/", {"password": "newpassword123"}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("testpassword123"))

    def test_password_reset_request(self):
        data = {"email": "test@example.com"}
        response = self.client.post(self.reset_password_url, data)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_logout(self):
        data = {"refresh": str(self.tokens)}
        response = self.client.post(self.logout_url, data, **self.auth_headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_change_password_revokes_only_unexpired_tokens_in_bulk_ignoring_conflicts(self):
        from datetime import timedelta
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from django.utils.timezone import now
        from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

        # Seed multiple unexpired, some already-blacklisted, and several expired tokens.
        unexpired_jtis = []
        for idx in range(10):
            tok = RefreshToken.for_user(self.user)
            unexpired_jtis.append(tok["jti"])
            if idx < 2:
                BlacklistedToken.objects.create(token=OutstandingToken.objects.get(jti=tok["jti"]))

        expired_jtis = []
        for idx in range(4):
            expired_tok = OutstandingToken.objects.create(
                user=self.user,
                jti=f"expired-jti-{idx}",
                token=f"expired-raw-{idx}",
                created_at=now() - timedelta(days=10),
                expires_at=now() - timedelta(days=1),
            )
            expired_jtis.append(expired_tok.jti)

        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.post(
                self.change_password_url,
                {"current_password": "testpassword123", "password": "NewStrongPassword99!"},
                format="json",
                **self.auth_headers,
            )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        # Every unexpired token is blacklisted (including pre-existing ones without conflict errors).
        blacklisted_jtis = set(
            BlacklistedToken.objects.filter(token__user=self.user).values_list("token__jti", flat=True)
        )
        self.assertTrue(set(unexpired_jtis).issubset(blacklisted_jtis))
        # Expired tokens were skipped rather than needlessly blacklisted.
        self.assertTrue(set(expired_jtis).isdisjoint(blacklisted_jtis))
        # Bulk insert avoids N+1 queries (10+ unexpired tokens should not trigger 10+ inserts).
        blacklist_inserts = [
            q["sql"]
            for q in ctx.captured_queries
            if "INSERT INTO" in q["sql"].upper() and "token_blacklist_blacklistedtoken" in q["sql"].lower()
        ]
        self.assertEqual(len(blacklist_inserts), 1)

    def test_cleanup_expired_tokens_command_purges_in_batches_and_preserves_unexpired(self):
        from datetime import timedelta
        from io import StringIO
        from django.core.management import call_command
        from django.utils.timezone import now
        from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
        from plans.models import ThrottleAttempt

        active_tok = RefreshToken.for_user(self.user)
        active_row = OutstandingToken.objects.get(jti=active_tok["jti"])
        BlacklistedToken.objects.create(token=active_row)

        expired_rows = []
        for idx in range(5):
            row = OutstandingToken.objects.create(
                user=self.user,
                jti=f"cleanup-expired-{idx}",
                token=f"cleanup-raw-{idx}",
                created_at=now() - timedelta(days=14),
                expires_at=now() - timedelta(hours=2 + idx),
            )
            BlacklistedToken.objects.create(token=row)
            expired_rows.append(row)

        expired_attempt = ThrottleAttempt.objects.create(
            scope="password_change",
            cache_key="throttle_password_change_old",
            created_at=now() - timedelta(hours=2),
            expires_at=now() - timedelta(hours=1),
        )
        active_attempt = ThrottleAttempt.objects.create(
            scope="password_change",
            cache_key="throttle_password_change_live",
            created_at=now(),
            expires_at=now() + timedelta(hours=1),
        )

        dry_out = StringIO()
        call_command("cleanup_expired_tokens", "--dry-run", stdout=dry_out)
        self.assertIn("Would purge: 5 expired tokens, 1 expired throttle attempts.", dry_out.getvalue())
        self.assertEqual(OutstandingToken.objects.filter(jti__startswith="cleanup-expired-").count(), 5)
        self.assertTrue(ThrottleAttempt.objects.filter(pk=expired_attempt.pk).exists())

        out = StringIO()
        call_command("cleanup_expired_tokens", "--batch-size", "2", stdout=out)
        self.assertIn("Purged: 5 expired tokens, 1 expired throttle attempts.", out.getvalue())

        self.assertEqual(OutstandingToken.objects.filter(jti__startswith="cleanup-expired-").count(), 0)
        self.assertTrue(OutstandingToken.objects.filter(pk=active_row.pk).exists())
        self.assertTrue(BlacklistedToken.objects.filter(token=active_row).exists())
        self.assertFalse(ThrottleAttempt.objects.filter(pk=expired_attempt.pk).exists())
        self.assertTrue(ThrottleAttempt.objects.filter(pk=active_attempt.pk).exists())

    def test_change_password_throttle_persists_across_instances_and_recovers_after_window(self):
        from django.core.cache import cache
        from rest_framework.throttling import SimpleRateThrottle

        current_time = [2000.0]
        with (
            override_settings(API_THROTTLE_RATES={"password_change": "2/hour"}),
            patch.object(SimpleRateThrottle, "timer", staticmethod(lambda: current_time[0])),
        ):
            for _ in range(2):
                cache.clear()  # Simulate a separate Cloud Run instance with empty local memory cache.
                resp = self.client.post(
                    self.change_password_url,
                    {"current_password": "wrongpassword", "password": "NewStrongPassword99!"},
                    format="json",
                    **self.auth_headers,
                )
                self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

            cache.clear()
            throttled = self.client.post(
                self.change_password_url,
                {"current_password": "testpassword123", "password": "NewStrongPassword99!"},
                format="json",
                **self.auth_headers,
            )
            self.assertEqual(throttled.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
            self.assertEqual(throttled["Retry-After"], "3600")

            # After the 1-hour window passes, requests are allowed again.
            current_time[0] += 3601.0
            cache.clear()
            allowed = self.client.post(
                self.change_password_url,
                {"current_password": "testpassword123", "password": "NewStrongPassword99!"},
                format="json",
                **self.auth_headers,
            )
            self.assertEqual(allowed.status_code, status.HTTP_200_OK)
