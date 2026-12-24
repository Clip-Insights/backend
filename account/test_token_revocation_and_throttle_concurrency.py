"""Concurrency and interleaving tests for token revocation and shared DB throttling.

Uses `TransactionTestCase` so concurrent threads run real CockroachDB
transactions against the isolated test database without Django's outer
test-transaction wrapper.
"""
from concurrent.futures import ThreadPoolExecutor
import threading
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.db import OperationalError, close_old_connections, connection
from django.test import TransactionTestCase, override_settings
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework import status
from rest_framework.test import APIClient
from rest_framework_simplejwt import serializers as simplejwt_serializers
from rest_framework_simplejwt.settings import APISettings, DEFAULTS, IMPORT_STRINGS
from rest_framework_simplejwt.tokens import RefreshToken

from plans.models import Plan, ThrottleAttempt

User = get_user_model()


class _PlanPreservingTransactionTestCase(TransactionTestCase):
    """Preserve migration-seeded Plan rows across TransactionTestCase table flushes."""

    def _post_teardown(self):
        saved_plans = list(Plan.objects.values())
        super()._post_teardown()
        if saved_plans:
            Plan.objects.bulk_create([Plan(**row) for row in saved_plans])


class _FakeSqlStateError(Exception):
    def __init__(self, sqlstate: str):
        super().__init__(f"sqlstate={sqlstate}")
        self.sqlstate = sqlstate


def _jwt_settings(*, rotate: bool, blacklist: bool) -> APISettings:
    return APISettings(
        user_settings={
            **settings.SIMPLE_JWT,
            "ROTATE_REFRESH_TOKENS": rotate,
            "BLACKLIST_AFTER_ROTATION": blacklist,
        },
        defaults=DEFAULTS,
        import_strings=IMPORT_STRINGS,
    )


class RefreshRevocationInterleavingTests(_PlanPreservingTransactionTestCase):
    """Finding 2: simultaneous refresh rotation and password change/reset must not leave a rotated token usable."""

    def setUp(self):
        self.user = User.objects.create_user(
            email="race@example.com",
            name="Race User",
            password="InitialPassword123!",
        )
        self.user.is_active = True
        self.user.is_verified = True
        self.user.save(update_fields=["is_active", "is_verified"])

    def _run_interleaving(self, *, action: str, blacklist_after_rotation: bool):
        initial_tokens = RefreshToken.for_user(self.user)
        initial_refresh = str(initial_tokens)
        access_header = {"HTTP_AUTHORIZATION": f"Bearer {initial_tokens.access_token}"}

        uid = urlsafe_base64_encode(force_bytes(str(self.user.id)))
        reset_token = PasswordResetTokenGenerator().make_token(self.user)

        reached_outstand = threading.Event()
        release_outstand = threading.Event()
        original_outstand = RefreshToken.outstand
        hooked_once = False

        def paused_outstand(tok_self):
            nonlocal hooked_once
            if not hooked_once:
                hooked_once = True
                reached_outstand.set()
                # Wait briefly so the credential-change thread definitely starts and
                # races with outstand() if coordination is absent, while still releasing
                # promptly if the credential-change thread is properly blocked on a DB lock.
                release_outstand.wait(timeout=0.5)
            return original_outstand(tok_self)

        api_cfg = _jwt_settings(rotate=True, blacklist=blacklist_after_rotation)
        results: dict[str, object] = {}

        def do_refresh():
            close_old_connections()
            try:
                client = APIClient()
                resp = client.post(
                    "/api/account/refresh-token/",
                    {"refresh": initial_refresh},
                    format="json",
                )
                results["refresh_status"] = resp.status_code
                results["refresh_body"] = resp.json()
            finally:
                connection.close()

        def do_credential_change():
            close_old_connections()
            try:
                assert reached_outstand.wait(timeout=5.0), "refresh did not reach outstand()"
                client = APIClient()
                if action == "change_password":
                    resp = client.post(
                        "/api/account/change-password/",
                        {
                            "current_password": "InitialPassword123!",
                            "password": "UpdatedPassword456!",
                        },
                        format="json",
                        **access_header,
                    )
                else:
                    resp = client.post(
                        f"/api/account/reset-password/{uid}/{reset_token}/",
                        {"password": "UpdatedPassword456!"},
                        format="json",
                    )
                results["change_status"] = resp.status_code
                results["change_body"] = resp.json()
            finally:
                release_outstand.set()
                connection.close()

        with (
            patch.object(simplejwt_serializers, "api_settings", api_cfg),
            patch.object(RefreshToken, "outstand", paused_outstand),
        ):
            t_refresh = threading.Thread(target=do_refresh)
            t_change = threading.Thread(target=do_credential_change)
            t_refresh.start()
            t_change.start()
            t_refresh.join(timeout=15)
            t_change.join(timeout=15)

        self.assertFalse(t_refresh.is_alive(), "refresh thread hung")
        self.assertFalse(t_change.is_alive(), "credential change thread hung")
        self.assertEqual(results.get("change_status"), status.HTTP_200_OK, results)

        client = APIClient()
        with patch.object(simplejwt_serializers, "api_settings", api_cfg):
            # Initial refresh token must be rejected after credential change.
            replay_initial = client.post(
                "/api/account/refresh-token/",
                {"refresh": initial_refresh},
                format="json",
            )
            self.assertEqual(replay_initial.status_code, status.HTTP_401_UNAUTHORIZED)

            # If the racing refresh returned a rotated refresh token, that rotated token
            # MUST also be blacklisted and rejected on use.
            refresh_body = results.get("refresh_body")
            if results.get("refresh_status") == status.HTTP_200_OK and isinstance(refresh_body, dict):
                rotated = refresh_body.get("refresh")
                self.assertTrue(rotated, "expected rotated refresh token in 200 response")
                use_rotated = client.post(
                    "/api/account/refresh-token/",
                    {"refresh": rotated},
                    format="json",
                )
                self.assertEqual(
                    use_rotated.status_code,
                    status.HTTP_401_UNAUTHORIZED,
                    f"Rotated token survived {action} (blacklist={blacklist_after_rotation})",
                )

    def test_change_password_interleaved_with_rotation_blacklist_off(self):
        self._run_interleaving(action="change_password", blacklist_after_rotation=False)

    def test_change_password_interleaved_with_rotation_blacklist_on(self):
        self._run_interleaving(action="change_password", blacklist_after_rotation=True)

    def test_reset_password_interleaved_with_rotation_blacklist_off(self):
        self._run_interleaving(action="reset_password", blacklist_after_rotation=False)

    def test_reset_password_interleaved_with_rotation_blacklist_on(self):
        self._run_interleaving(action="reset_password", blacklist_after_rotation=True)

    def test_refresh_passing_precheck_before_credential_change_commits_is_rejected_and_does_not_mint(self):
        """Reverse interleaving: password change holds the user lock while refresh passes pre-check."""
        from account import tokens as account_tokens
        from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

        initial_tokens = RefreshToken.for_user(self.user)
        initial_refresh = str(initial_tokens)
        access_header = {"HTTP_AUTHORIZATION": f"Bearer {initial_tokens.access_token}"}

        in_revoke = threading.Event()
        release_revoke = threading.Event()
        original_revoke = account_tokens.revoke_user_refresh_tokens

        def paused_revoke(user, *, lock_user=True):
            result = original_revoke(user, lock_user=lock_user)
            in_revoke.set()
            release_revoke.wait(timeout=5.0)
            return result

        api_cfg = _jwt_settings(rotate=True, blacklist=False)
        results: dict[str, object] = {}

        def do_change():
            close_old_connections()
            try:
                client = APIClient()
                resp = client.post(
                    "/api/account/change-password/",
                    {
                        "current_password": "InitialPassword123!",
                        "password": "UpdatedPassword456!",
                    },
                    format="json",
                    **access_header,
                )
                results["change_status"] = resp.status_code
            finally:
                in_revoke.set()
                connection.close()

        def do_refresh():
            close_old_connections()
            try:
                assert in_revoke.wait(timeout=5.0)
                # Refresh starts while change-password transaction holds the User lock
                # (before change-password commits its blacklist rows), so refresh's
                # fast pre-check sees the token as unblacklisted and then blocks on
                # SELECT ... FOR UPDATE until change-password commits.
                timer = threading.Timer(0.15, release_revoke.set)
                timer.start()
                try:
                    client = APIClient()
                    resp = client.post(
                        "/api/account/refresh-token/",
                        {"refresh": initial_refresh},
                        format="json",
                    )
                    results["refresh_status"] = resp.status_code
                finally:
                    timer.cancel()
                    release_revoke.set()
            finally:
                connection.close()

        with (
            patch.object(simplejwt_serializers, "api_settings", api_cfg),
            patch("account.serializers.revoke_user_refresh_tokens", paused_revoke),
        ):
            t_change = threading.Thread(target=do_change)
            t_refresh = threading.Thread(target=do_refresh)
            t_change.start()
            t_refresh.start()
            t_change.join(timeout=15)
            t_refresh.join(timeout=15)

        self.assertEqual(results.get("change_status"), status.HTTP_200_OK)
        self.assertEqual(results.get("refresh_status"), status.HTTP_401_UNAUTHORIZED)
        # Only the original token exists in OutstandingToken (no leaked rotated token).
        self.assertEqual(OutstandingToken.objects.filter(user=self.user).count(), 1)


class SharedThrottleConcurrencyTests(_PlanPreservingTransactionTestCase):
    """Finding 3: 20 concurrent requests on shared DB throttles must enforce <=5 admissions with zero 500s."""

    def setUp(self):
        self.user = User.objects.create_user(
            email="throttle-race@example.com",
            name="Throttle User",
            password="CorrectPassword123!",
        )
        self.user.is_active = True
        self.user.is_verified = True
        self.user.save(update_fields=["is_active", "is_verified"])
        self.tokens = RefreshToken.for_user(self.user)
        self.auth_headers = {"HTTP_AUTHORIZATION": f"Bearer {self.tokens.access_token}"}

    @override_settings(API_THROTTLE_RATES={"password_change": "5/hour", "account_delete": "5/hour"})
    def test_twenty_concurrent_password_changes_admit_at_most_five_with_no_500s(self):
        total = 20
        barrier = threading.Barrier(total)

        def hit(_idx: int):
            close_old_connections()
            try:
                client = APIClient()
                barrier.wait(timeout=10)
                resp = client.post(
                    "/api/account/change-password/",
                    {"current_password": "wrong-password", "password": "NewStrongPassword99!"},
                    format="json",
                    **self.auth_headers,
                )
                return resp.status_code, resp.get("Retry-After"), resp.json()
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=total) as pool:
            outcomes = list(pool.map(hit, range(total)))

        statuses = [code for code, _, _ in outcomes]
        self.assertNotIn(500, statuses, f"Unexpected 500 responses: {outcomes}")
        admitted = [code for code in statuses if code == status.HTTP_400_BAD_REQUEST]
        throttled = [(code, retry, body) for code, retry, body in outcomes if code == status.HTTP_429_TOO_MANY_REQUESTS]

        self.assertEqual(len(admitted) + len(throttled), total, f"Unexpected statuses: {statuses}")
        self.assertGreaterEqual(len(admitted), 1)
        self.assertLessEqual(len(admitted), 5)
        self.assertGreaterEqual(len(throttled), 15)
        self.assertLessEqual(ThrottleAttempt.objects.filter(scope="password_change").count(), 5)

        for _, retry_after, body in throttled:
            self.assertIsNotNone(retry_after)
            self.assertGreaterEqual(int(retry_after), 1)
            self.assertEqual(body["code"], "limit_exceeded")
            self.assertEqual(body["reason"], "rate_limited")

    @override_settings(API_THROTTLE_RATES={"password_change": "5/hour", "account_delete": "5/hour"})
    def test_twenty_concurrent_account_deletions_admit_at_most_five_with_no_500s(self):
        total = 20
        barrier = threading.Barrier(total)

        def hit(_idx: int):
            close_old_connections()
            try:
                client = APIClient()
                barrier.wait(timeout=10)
                resp = client.post(
                    "/api/account/delete/",
                    {"password": "wrong-password"},
                    format="json",
                    **self.auth_headers,
                )
                return resp.status_code, resp.get("Retry-After"), resp.json()
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=total) as pool:
            outcomes = list(pool.map(hit, range(total)))

        statuses = [code for code, _, _ in outcomes]
        self.assertNotIn(500, statuses, f"Unexpected 500 responses: {outcomes}")
        admitted = [code for code in statuses if code == status.HTTP_403_FORBIDDEN]
        throttled = [(code, retry, body) for code, retry, body in outcomes if code == status.HTTP_429_TOO_MANY_REQUESTS]

        self.assertEqual(len(admitted) + len(throttled), total, f"Unexpected statuses: {statuses}")
        self.assertGreaterEqual(len(admitted), 1)
        self.assertLessEqual(len(admitted), 5)
        self.assertGreaterEqual(len(throttled), 15)
        self.assertLessEqual(ThrottleAttempt.objects.filter(scope="account_delete").count(), 5)
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

        for _, retry_after, body in throttled:
            self.assertIsNotNone(retry_after)
            self.assertGreaterEqual(int(retry_after), 1)
            self.assertEqual(body["code"], "limit_exceeded")
            self.assertEqual(body["reason"], "rate_limited")

    def test_throttle_fails_closed_with_429_on_serialization_exhaustion_and_does_not_mask_other_db_errors(self):
        client = APIClient()

        conflict_err = OperationalError("restart transaction")
        conflict_err.__cause__ = _FakeSqlStateError("40001")

        with patch("plans.throttling.run_in_atomic_with_retry", side_effect=conflict_err):
            resp_pw = client.post(
                "/api/account/change-password/",
                {"current_password": "CorrectPassword123!", "password": "NewStrongPassword99!"},
                format="json",
                **self.auth_headers,
            )
            resp_del = client.post(
                "/api/account/delete/",
                {"password": "CorrectPassword123!"},
                format="json",
                **self.auth_headers,
            )

        for resp in (resp_pw, resp_del):
            self.assertEqual(resp.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
            self.assertGreaterEqual(int(resp["Retry-After"]), 1)
            body = resp.json()
            self.assertEqual(body["code"], "limit_exceeded")
            self.assertEqual(body["reason"], "rate_limited")
            self.assertEqual(body["cta"], "wait")

        # User password unchanged and account intact (failed closed).
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("CorrectPassword123!"))

        # Unrelated DB errors (non-40001) must NOT be masked as 429.
        other_err = OperationalError("connection refused")
        other_err.__cause__ = _FakeSqlStateError("08006")
        with patch("plans.throttling.run_in_atomic_with_retry", side_effect=other_err):
            with self.assertRaises(OperationalError):
                client.post(
                    "/api/account/change-password/",
                    {"current_password": "CorrectPassword123!", "password": "NewStrongPassword99!"},
                    format="json",
                    **self.auth_headers,
                )
