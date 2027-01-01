"""Regression tests for auth concurrency, stale User saves, concurrent deletion, and logout/refresh races.

Uses `TransactionTestCase` so concurrent threads run real CockroachDB
transactions without Django's outer test-transaction wrapper.
"""
from concurrent.futures import ThreadPoolExecutor
import threading
from unittest.mock import patch
import uuid

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import PBKDF2PasswordHasher
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.db import OperationalError, close_old_connections, connection
from django.db.models.signals import pre_delete
from django.test import TransactionTestCase, override_settings
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django.utils.timezone import now
from rest_framework import status
from rest_framework.test import APIClient
from rest_framework_simplejwt import serializers as simplejwt_serializers
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.settings import APISettings, DEFAULTS, IMPORT_STRINGS
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken, UntypedToken

from account.concurrency_testing import PausePoint, race_for_user_lock
from account.deletion import delete_account
from account.tokens import get_tokens_for_user
from files.models import File, Folder
from integrations.registry import get_private_storage, get_storage
from plans.models import Plan, ThrottleAttempt
from sync.models import Note, ObjectDeletion, Screenshot

User = get_user_model()

PBKDF2_ONLY = ["django.contrib.auth.hashers.PBKDF2PasswordHasher"]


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


def _extract_refresh(endpoint: str, body: object) -> str | None:
    if not isinstance(body, dict):
        return None
    if endpoint == "/api/account/login/":
        token_obj = body.get("token")
        return token_obj.get("refresh") if isinstance(token_obj, dict) else None
    refresh = body.get("refresh")
    return refresh if isinstance(refresh, str) else None


@override_settings(PASSWORD_HASHERS=PBKDF2_ONLY)
class LoginAndObtainTokenPasswordRaceTests(_PlanPreservingTransactionTestCase):
    """Finding 1: login/ and obtain-token/ must not issue usable refresh tokens after change/reset."""

    def setUp(self):
        self.old_password = "InitialPassword123!"
        self.new_password = "UpdatedPassword456!"
        self.user = User.objects.create_user(
            email="login-race@example.com",
            name="Login Race",
            password=self.old_password,
        )
        self.user.is_active = True
        self.user.is_verified = True
        self.user.save(update_fields=["is_active", "is_verified"])

    def _run_deterministic_race(self, *, endpoint: str, action: str):
        old_hash = self.user.password
        session = RefreshToken.for_user(self.user)
        auth_header = {"HTTP_AUTHORIZATION": f"Bearer {session.access_token}"}
        uid = urlsafe_base64_encode(force_bytes(str(self.user.id)))
        reset_token = PasswordResetTokenGenerator().make_token(self.user)

        old_verified = threading.Event()
        change_finished = threading.Event()
        original_verify = PBKDF2PasswordHasher.verify
        paused_once = False
        pause_lock = threading.Lock()

        def paused_verify(hasher_self, password, encoded):
            nonlocal paused_once
            matched = original_verify(hasher_self, password, encoded)
            should_pause = False
            if matched and password == self.old_password and encoded == old_hash:
                with pause_lock:
                    if not paused_once:
                        paused_once = True
                        should_pause = True
            if should_pause:
                old_verified.set()
                change_finished.wait(timeout=5.0)
            return matched

        results: dict[str, object] = {}

        def do_auth():
            close_old_connections()
            try:
                resp = APIClient().post(
                    endpoint,
                    {"email": self.user.email, "password": self.old_password},
                    format="json",
                )
                results["auth_status"] = resp.status_code
                results["auth_body"] = resp.json()
            finally:
                connection.close()

        def do_password_mutation():
            close_old_connections()
            try:
                assert old_verified.wait(timeout=10.0), "auth thread did not reach password verification"
                if action == "change_password":
                    resp = APIClient().post(
                        "/api/account/change-password/",
                        {"current_password": self.old_password, "password": self.new_password},
                        format="json",
                        **auth_header,
                    )
                else:
                    resp = APIClient().post(
                        f"/api/account/reset-password/{uid}/{reset_token}/",
                        {"password": self.new_password},
                        format="json",
                    )
                results["change_status"] = resp.status_code
                results["change_body"] = resp.json()
            finally:
                change_finished.set()
                connection.close()

        with patch.object(PBKDF2PasswordHasher, "verify", paused_verify):
            t_auth = threading.Thread(target=do_auth)
            t_change = threading.Thread(target=do_password_mutation)
            t_auth.start()
            t_change.start()
            t_auth.join(timeout=20)
            t_change.join(timeout=20)

        self.assertFalse(t_auth.is_alive(), "auth thread hung")
        self.assertFalse(t_change.is_alive(), "password change/reset thread hung")
        self.assertEqual(results.get("change_status"), status.HTTP_200_OK, results)

        # The change committed before the auth request reached the row lock, so it must be refused.
        self.assertEqual(results.get("auth_status"), status.HTTP_401_UNAUTHORIZED, results)
        self.assertIsNone(_extract_refresh(endpoint, results.get("auth_body")))

    def test_login_races_change_password_real_pbkdf2(self):
        self._run_deterministic_race(endpoint="/api/account/login/", action="change_password")

    def test_login_races_reset_password_real_pbkdf2(self):
        self._run_deterministic_race(endpoint="/api/account/login/", action="reset_password")

    def test_obtain_token_races_change_password_real_pbkdf2(self):
        self._run_deterministic_race(endpoint="/api/account/obtain-token/", action="change_password")

    def test_obtain_token_races_reset_password_real_pbkdf2(self):
        self._run_deterministic_race(endpoint="/api/account/obtain-token/", action="reset_password")

    def test_login_and_obtain_token_winning_lock_first_are_revoked_by_concurrent_change(self):
        """Reverse order: auth thread mints first inside lock while change-password waits on row lock."""
        for endpoint in ("/api/account/login/", "/api/account/obtain-token/"):
            with self.subTest(endpoint=endpoint):
                self.user.set_password(self.old_password)
                self.user.save(update_fields=["password"])
                session = RefreshToken.for_user(self.user)
                auth_header = {"HTTP_AUTHORIZATION": f"Bearer {session.access_token}"}

                paused_in_lock = PausePoint()
                original_create = OutstandingToken.objects.create

                def paused_create(*args, **kwargs):
                    row = original_create(*args, **kwargs)
                    paused_in_lock()
                    return row

                def do_auth():
                    return APIClient().post(
                        endpoint,
                        {"email": self.user.email, "password": self.old_password},
                        format="json",
                    )

                def do_change():
                    return APIClient().post(
                        "/api/account/change-password/",
                        {"current_password": self.old_password, "password": self.new_password},
                        format="json",
                        **auth_header,
                    )

                with patch.object(OutstandingToken.objects, "create", side_effect=paused_create):
                    auth, change = race_for_user_lock(do_auth, do_change, paused_in_lock=paused_in_lock)

                self.assertEqual(auth.status_code, status.HTTP_200_OK, auth.content)
                self.assertEqual(change.status_code, status.HTTP_200_OK, change.content)
                issued_refresh = _extract_refresh(endpoint, auth.json())
                self.assertIsNotNone(issued_refresh)
                replay = APIClient().post(
                    "/api/account/refresh-token/", {"refresh": issued_refresh}, format="json"
                )
                self.assertEqual(
                    replay.status_code,
                    status.HTTP_401_UNAUTHORIZED,
                    f"{endpoint} token survived concurrent password change",
                )

    def test_login_and_obtain_token_recheck_locked_row_on_40001_retry(self):
        """A CockroachDB 40001 retry must re-validate against the updated locked row, not stale state."""
        for endpoint in ("/api/account/login/", "/api/account/obtain-token/"):
            with self.subTest(endpoint=endpoint):
                self.user.set_password(self.old_password)
                self.user.save(update_fields=["password"])
                OutstandingToken.objects.filter(user=self.user).delete()

                original_create = OutstandingToken.objects.create
                failed_once = False
                mutator_threads: list[threading.Thread] = []

                def fail_first_attempt_and_change_password(*args, **kwargs):
                    nonlocal failed_once
                    if not failed_once:
                        failed_once = True

                        def mutate():
                            close_old_connections()
                            try:
                                fresh = User.objects.get(pk=self.user.pk)
                                fresh.set_password(self.new_password)
                                fresh.save(update_fields=["password", "updated_at"])
                            finally:
                                connection.close()

                        t = threading.Thread(target=mutate)
                        mutator_threads.append(t)
                        t.start()
                        err = OperationalError("restart transaction: TransactionRetryWithProtoRefreshError")
                        err.__cause__ = _FakeSqlStateError("40001")
                        raise err
                    return original_create(*args, **kwargs)

                def wait_for_mutator(_delay: float) -> None:
                    for t in mutator_threads:
                        t.join(timeout=10)

                with (
                    patch.object(
                        OutstandingToken.objects,
                        "create",
                        side_effect=fail_first_attempt_and_change_password,
                    ),
                    patch("utils.db.random.uniform", return_value=0.01),
                    patch("utils.db.time.sleep", side_effect=wait_for_mutator),
                ):
                    resp = APIClient().post(
                        endpoint,
                        {"email": self.user.email, "password": self.old_password},
                        format="json",
                    )

                for t in mutator_threads:
                    t.join(timeout=10)

                self.assertTrue(failed_once, f"{endpoint} did not enter token creation")
                self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED, resp.content)
                self.assertEqual(OutstandingToken.objects.filter(user=self.user).count(), 0)

    def test_login_and_obtain_token_unhooked_real_pbkdf2_rounds_never_leak_usable_refresh(self):
        """Unhooked real-PBKDF2 concurrent rounds across both endpoints and both password paths."""
        cases = (
            ("/api/account/login/", "change_password"),
            ("/api/account/login/", "reset_password"),
            ("/api/account/obtain-token/", "change_password"),
            ("/api/account/obtain-token/", "reset_password"),
        )
        for endpoint, action in cases:
            for round_idx in range(2):
                with self.subTest(endpoint=endpoint, action=action, round=round_idx):
                    self.user.set_password(self.old_password)
                    self.user.save(update_fields=["password", "updated_at"])
                    session = RefreshToken.for_user(self.user)
                    auth_header = {"HTTP_AUTHORIZATION": f"Bearer {session.access_token}"}
                    uid = urlsafe_base64_encode(force_bytes(str(self.user.id)))
                    reset_token = PasswordResetTokenGenerator().make_token(self.user)

                    barrier = threading.Barrier(2)
                    results: dict[str, object] = {}

                    def do_auth():
                        close_old_connections()
                        try:
                            barrier.wait(timeout=10)
                            resp = APIClient().post(
                                endpoint,
                                {"email": self.user.email, "password": self.old_password},
                                format="json",
                            )
                            results["auth_status"] = resp.status_code
                            results["auth_body"] = resp.json()
                        finally:
                            connection.close()

                    def do_mutation():
                        close_old_connections()
                        try:
                            barrier.wait(timeout=10)
                            if action == "change_password":
                                resp = APIClient().post(
                                    "/api/account/change-password/",
                                    {"current_password": self.old_password, "password": self.new_password},
                                    format="json",
                                    **auth_header,
                                )
                            else:
                                resp = APIClient().post(
                                    f"/api/account/reset-password/{uid}/{reset_token}/",
                                    {"password": self.new_password},
                                    format="json",
                                )
                            results["change_status"] = resp.status_code
                        finally:
                            connection.close()

                    t_auth = threading.Thread(target=do_auth)
                    t_change = threading.Thread(target=do_mutation)
                    t_auth.start()
                    t_change.start()
                    t_auth.join(timeout=20)
                    t_change.join(timeout=20)

                    self.assertEqual(results.get("change_status"), status.HTTP_200_OK, results)
                    # Unsynchronized on purpose: either request may win, but neither may fail otherwise.
                    self.assertIn(
                        results.get("auth_status"), (status.HTTP_200_OK, status.HTTP_401_UNAUTHORIZED), results
                    )
                    issued_refresh = _extract_refresh(endpoint, results.get("auth_body"))
                    if results.get("auth_status") == status.HTTP_200_OK:
                        self.assertIsNotNone(issued_refresh)
                        replay = APIClient().post(
                            "/api/account/refresh-token/",
                            {"refresh": issued_refresh},
                            format="json",
                        )
                        self.assertEqual(
                            replay.status_code,
                            status.HTTP_401_UNAUTHORIZED,
                            f"Unhooked {endpoint} issued usable refresh token after {action}",
                        )

    @override_settings(ENVIRONMENT="production")
    def test_login_and_obtain_token_recheck_inactive_state_on_40001_retry(self):
        """A 40001 retry must re-check `is_active` on the locked row rather than reusing pre-retry state."""
        for endpoint, expected_status in (
            ("/api/account/login/", status.HTTP_403_FORBIDDEN),
            ("/api/account/obtain-token/", status.HTTP_401_UNAUTHORIZED),
        ):
            with self.subTest(endpoint=endpoint):
                self.user.is_active = True
                self.user.is_verified = True
                self.user.set_password(self.old_password)
                self.user.save(update_fields=["is_active", "is_verified", "password", "updated_at"])
                OutstandingToken.objects.filter(user=self.user).delete()

                original_create = OutstandingToken.objects.create
                failed_once = False
                mutators: list[threading.Thread] = []

                def deactivate_and_abort(*args, **kwargs):
                    nonlocal failed_once
                    if not failed_once:
                        failed_once = True

                        def deactivate():
                            close_old_connections()
                            try:
                                User.objects.filter(pk=self.user.pk).update(is_active=False)
                            finally:
                                connection.close()

                        t = threading.Thread(target=deactivate)
                        mutators.append(t)
                        t.start()
                        err = OperationalError("restart transaction")
                        err.__cause__ = _FakeSqlStateError("40001")
                        raise err
                    return original_create(*args, **kwargs)

                def wait_mutators(_delay: float) -> None:
                    for t in mutators:
                        t.join(timeout=10)

                with (
                    patch.object(OutstandingToken.objects, "create", side_effect=deactivate_and_abort),
                    patch("utils.db.random.uniform", return_value=0.01),
                    patch("utils.db.time.sleep", side_effect=wait_mutators),
                ):
                    resp = APIClient().post(
                        endpoint,
                        {"email": self.user.email, "password": self.old_password},
                        format="json",
                    )

                for t in mutators:
                    t.join(timeout=10)

                self.assertTrue(failed_once)
                self.assertEqual(resp.status_code, expected_status, resp.content)
                self.assertEqual(OutstandingToken.objects.filter(user=self.user).count(), 0)


class StaleUserSaveTests(_PlanPreservingTransactionTestCase):
    """Finding 2: profile rename and email verification must never overwrite a changed password."""

    def setUp(self):
        self.old_password = "InitialPassword123!"
        self.new_password = "UpdatedPassword456!"
        self.user = User.objects.create_user(
            email="stale-save@example.com",
            name="Original Name",
            password=self.old_password,
        )
        self.user.is_active = True
        self.user.is_verified = True
        self.user.save(update_fields=["is_active", "is_verified"])

    def test_concurrent_profile_rename_never_reverts_changed_password(self):
        session = RefreshToken.for_user(self.user)
        auth_header = {"HTTP_AUTHORIZATION": f"Bearer {session.access_token}"}

        profile_loaded = threading.Event()
        password_changed = threading.Event()
        original_get_user = JWTAuthentication.get_user
        paused_once = False
        lock = threading.Lock()

        def paused_get_user(auth_self, validated_token):
            nonlocal paused_once
            user = original_get_user(auth_self, validated_token)
            should_pause = False
            with lock:
                if not paused_once:
                    paused_once = True
                    should_pause = True
            if should_pause:
                profile_loaded.set()
                password_changed.wait(timeout=5.0)
            return user

        results: dict[str, object] = {}

        def do_rename():
            close_old_connections()
            try:
                resp = APIClient().patch(
                    "/api/account/profile/",
                    {"name": "Renamed User"},
                    format="json",
                    **auth_header,
                )
                results["rename_status"] = resp.status_code
                results["rename_body"] = resp.json()
            finally:
                connection.close()

        def do_change_password():
            close_old_connections()
            try:
                assert profile_loaded.wait(timeout=5.0)
                resp = APIClient().post(
                    "/api/account/change-password/",
                    {"current_password": self.old_password, "password": self.new_password},
                    format="json",
                    **auth_header,
                )
                results["change_status"] = resp.status_code
            finally:
                password_changed.set()
                connection.close()

        with patch.object(JWTAuthentication, "get_user", paused_get_user):
            t_rename = threading.Thread(target=do_rename)
            t_change = threading.Thread(target=do_change_password)
            t_rename.start()
            t_change.start()
            t_rename.join(timeout=15)
            t_change.join(timeout=15)

        self.assertEqual(results.get("change_status"), status.HTTP_200_OK, results)
        self.assertEqual(results.get("rename_status"), status.HTTP_200_OK, results)

        self.user.refresh_from_db()
        self.assertEqual(self.user.name, "Renamed User")
        self.assertTrue(
            self.user.check_password(self.new_password),
            "Profile rename reverted the user's newly changed password!",
        )
        self.assertFalse(self.user.check_password(self.old_password))

    def test_concurrent_email_verification_never_reverts_changed_password(self):
        unverified = User.objects.create_user(
            email="verify-race@example.com",
            name="Verify Race",
            password=self.old_password,
        )
        uid = urlsafe_base64_encode(force_bytes(str(unverified.id)))
        verify_token = PasswordResetTokenGenerator().make_token(unverified)

        checked_token = threading.Event()
        password_updated = threading.Event()
        original_check_token = PasswordResetTokenGenerator.check_token
        paused_once = False
        lock = threading.Lock()

        def paused_check_token(gen_self, user, token):
            nonlocal paused_once
            valid = original_check_token(gen_self, user, token)
            should_pause = False
            if valid:
                with lock:
                    if not paused_once:
                        paused_once = True
                        should_pause = True
            if should_pause:
                checked_token.set()
                password_updated.wait(timeout=5.0)
            return valid

        results: dict[str, object] = {}

        def do_verify():
            close_old_connections()
            try:
                resp = APIClient().get(f"/api/account/verify-email/{uid}/{verify_token}/")
                results["verify_status"] = resp.status_code
                results["verify_body"] = resp.json()
            finally:
                connection.close()

        def do_reset_password():
            close_old_connections()
            try:
                assert checked_token.wait(timeout=5.0)
                resp = APIClient().post(
                    f"/api/account/reset-password/{uid}/{verify_token}/",
                    {"password": self.new_password},
                    format="json",
                )
                results["reset_status"] = resp.status_code
            finally:
                password_updated.set()
                connection.close()

        with patch.object(PasswordResetTokenGenerator, "check_token", paused_check_token):
            t_verify = threading.Thread(target=do_verify)
            t_reset = threading.Thread(target=do_reset_password)
            t_verify.start()
            t_reset.start()
            t_verify.join(timeout=15)
            t_reset.join(timeout=15)

        self.assertEqual(results.get("reset_status"), status.HTTP_200_OK, results)
        self.assertEqual(results.get("verify_status"), status.HTTP_400_BAD_REQUEST, results)
        self.assertEqual(results.get("verify_body"), {"error": "Token is not valid or expired"})
        self.assertFalse(OutstandingToken.objects.filter(user=unverified).exists())
        unverified.refresh_from_db()
        self.assertFalse(unverified.is_verified)
        self.assertTrue(
            unverified.check_password(self.new_password),
            "Email verification reverted the user's newly reset password!",
        )
        self.assertFalse(unverified.check_password(self.old_password))

    def test_email_verification_success_only_updates_verification_fields(self):
        """Even on the 200 success path, email verification must not overwrite unrelated User columns."""
        unverified = User.objects.create_user(
            email="verify-partial@example.com",
            name="Before Rename",
            password=self.old_password,
        )
        uid = urlsafe_base64_encode(force_bytes(str(unverified.id)))
        verify_token = PasswordResetTokenGenerator().make_token(unverified)

        checked_token = threading.Event()
        renamed = threading.Event()
        original_check_token = PasswordResetTokenGenerator.check_token
        paused_once = False
        lock = threading.Lock()

        def paused_check_token(gen_self, user, token):
            nonlocal paused_once
            valid = original_check_token(gen_self, user, token)
            should_pause = False
            if valid:
                with lock:
                    if not paused_once:
                        paused_once = True
                        should_pause = True
            if should_pause:
                checked_token.set()
                renamed.wait(timeout=5.0)
            return valid

        results: dict[str, object] = {}

        def do_verify():
            close_old_connections()
            try:
                resp = APIClient().get(f"/api/account/verify-email/{uid}/{verify_token}/")
                results["verify_status"] = resp.status_code
            finally:
                connection.close()

        def do_concurrent_name_write():
            close_old_connections()
            try:
                assert checked_token.wait(timeout=5.0)
                User.objects.filter(pk=unverified.pk).update(name="Concurrent Name")
            finally:
                renamed.set()
                connection.close()

        with patch.object(PasswordResetTokenGenerator, "check_token", paused_check_token):
            t_verify = threading.Thread(target=do_verify)
            t_name = threading.Thread(target=do_concurrent_name_write)
            t_verify.start()
            t_name.start()
            t_verify.join(timeout=15)
            t_name.join(timeout=15)

        self.assertEqual(results.get("verify_status"), status.HTTP_200_OK, results)
        unverified.refresh_from_db()
        self.assertTrue(unverified.is_verified)
        self.assertTrue(unverified.is_active)
        self.assertEqual(unverified.name, "Concurrent Name")


class ConcurrentAccountDeletionTests(_PlanPreservingTransactionTestCase):
    """Finding 3: 20 real concurrent correct deletions must never 500 or duplicate side effects."""

    def setUp(self):
        self.password = "CorrectPassword123!"
        self.user = User.objects.create_user(
            email="delete-race@example.com",
            name="Delete Race",
            password=self.password,
        )
        self.user.is_active = True
        self.user.is_verified = True
        self.user.save(update_fields=["is_active", "is_verified"])
        self.tokens = RefreshToken.for_user(self.user)
        self.auth_headers = {"HTTP_AUTHORIZATION": f"Bearer {self.tokens.access_token}"}

        self.documents = get_storage()
        self.private = get_private_storage()
        self.documents.clear()
        self.private.clear()

        folder = Folder.objects.create(name="Race Folder", user_id=self.user.id)
        self.pdf_key = f"userspace/{self.user.id}/{uuid.uuid4()}.pdf"
        self.documents.put(self.pdf_key, b"%PDF")
        File.objects.create(
            user_id=self.user.id,
            path=f"https://bucket.s3.region.backblazeb2.com/{self.pdf_key}",
            name="race.pdf",
            size=4,
            folder_id=folder.id,
        )
        self.shot_key = f"sync/{self.user.id}/screenshots/{uuid.uuid4()}"
        self.private.put(self.shot_key, b"jpeg")
        Screenshot.objects.create(
            user=self.user,
            client_id=uuid.uuid4(),
            content_id="v",
            created_at=now(),
            client_updated_at=now(),
            status=Screenshot.STATUS_COMMITTED,
            storage_key=self.shot_key,
            size_bytes=4,
        )
        Note.objects.create(
            user=self.user,
            client_id=uuid.uuid4(),
            content_id="v",
            created_at=now(),
            client_updated_at=now(),
            text="race note",
        )

    @override_settings(API_THROTTLE_RATES={"account_delete": "5/hour"})
    def test_twenty_concurrent_correct_deletions_have_single_winner_zero_500s_and_preserve_throttle(self):
        total = 20
        barrier = threading.Barrier(total)
        pre_delete_calls = 0
        count_lock = threading.Lock()

        def count_pre_delete(sender, instance, **kwargs):
            nonlocal pre_delete_calls
            if instance.pk == self.user.pk:
                with count_lock:
                    pre_delete_calls += 1

        pre_delete.connect(count_pre_delete, sender=User)
        try:
            def hit(_idx: int):
                close_old_connections()
                try:
                    client = APIClient()
                    barrier.wait(timeout=10)
                    resp = client.post(
                        "/api/account/delete/",
                        {"password": self.password},
                        format="json",
                        **self.auth_headers,
                    )
                    return resp.status_code, resp.get("Retry-After"), resp.json()
                finally:
                    connection.close()

            with ThreadPoolExecutor(max_workers=total) as pool:
                outcomes = list(pool.map(hit, range(total)))
        finally:
            pre_delete.disconnect(count_pre_delete, sender=User)

        statuses = [code for code, _, _ in outcomes]
        self.assertNotIn(500, statuses, f"Unexpected 500 responses: {outcomes}")
        winners = [body for code, _, body in outcomes if code == status.HTTP_200_OK]
        unauthorized = [body for code, _, body in outcomes if code == status.HTTP_401_UNAUTHORIZED]
        throttled = [(retry, body) for code, retry, body in outcomes if code == status.HTTP_429_TOO_MANY_REQUESTS]

        self.assertEqual(len(winners), 1, f"Expected exactly 1 deletion winner, got statuses: {statuses}")
        self.assertEqual(winners[0]["status"], "deleted")
        self.assertEqual(
            len(winners) + len(unauthorized) + len(throttled),
            total,
            f"Unexpected statuses: {statuses}",
        )
        for body in unauthorized:
            self.assertEqual(body.get("code"), "user_not_found")
        for retry_after, body in throttled:
            self.assertIsNotNone(retry_after)
            self.assertGreaterEqual(int(retry_after), 1)
            self.assertEqual(body["code"], "limit_exceeded")
            self.assertEqual(body["reason"], "rate_limited")

        self.assertLessEqual(ThrottleAttempt.objects.filter(scope="account_delete").count(), 5)
        self.assertEqual(pre_delete_calls, 1, "Account pre_delete side effects ran more than once")
        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())
        self.assertFalse(File.objects.filter(user_id=self.user.pk).exists())
        self.assertFalse(Folder.objects.filter(user_id=self.user.pk).exists())
        self.assertFalse(Note.objects.filter(user_id=self.user.pk).exists())
        self.assertFalse(Screenshot.objects.filter(user_id=self.user.pk).exists())
        self.assertFalse(self.documents.exists(self.pdf_key))
        self.assertFalse(self.private.exists(self.shot_key))
        self.assertFalse(ObjectDeletion.objects.exists())
        tok = OutstandingToken.objects.get(jti=self.tokens["jti"])
        self.assertTrue(BlacklistedToken.objects.filter(token=tok).exists())

    def test_delete_account_second_call_is_noop_and_unrelated_errors_propagate(self):
        self.assertTrue(delete_account(self.user, self.password, self.user.password))
        self.assertFalse(delete_account(self.user, self.password, self.user.password))

        second_user = User.objects.create_user(
            email="delete-error@example.com",
            name="Delete Error",
            password=self.password,
        )
        with patch("account.deletion.revoke_user_refresh_tokens", side_effect=RuntimeError("boom")):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                delete_account(second_user, self.password, second_user.password)
        self.assertTrue(User.objects.filter(pk=second_user.pk).exists())

        def raise_unrelated_does_not_exist(sender, instance, **kwargs):
            if instance.pk == second_user.pk:
                raise User.DoesNotExist("unrelated lookup failure inside pre_delete")

        pre_delete.connect(raise_unrelated_does_not_exist, sender=User)
        try:
            with self.assertRaises(User.DoesNotExist):
                delete_account(second_user, self.password, second_user.password)
        finally:
            pre_delete.disconnect(raise_unrelated_does_not_exist, sender=User)
        self.assertTrue(User.objects.filter(pk=second_user.pk).exists())

    @override_settings(API_THROTTLE_RATES={"account_delete": "5/hour"})
    def test_two_admitted_requests_reaching_delete_account_together_return_one_200_and_one_401(self):
        barrier = threading.Barrier(2)
        original_delete_account = delete_account
        pre_delete_calls = 0
        count_lock = threading.Lock()

        def count_pre_delete(sender, instance, **kwargs):
            nonlocal pre_delete_calls
            if instance.pk == self.user.pk:
                with count_lock:
                    pre_delete_calls += 1

        def synchronized_delete(*args):
            barrier.wait(timeout=10)
            return original_delete_account(*args)

        pre_delete.connect(count_pre_delete, sender=User)
        try:
            def hit(_idx: int):
                close_old_connections()
                try:
                    resp = APIClient().post(
                        "/api/account/delete/",
                        {"password": self.password},
                        format="json",
                        **self.auth_headers,
                    )
                    return resp.status_code, resp.json()
                finally:
                    connection.close()

            with patch("account.views.delete_account", side_effect=synchronized_delete):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    outcomes = list(pool.map(hit, range(2)))
        finally:
            pre_delete.disconnect(count_pre_delete, sender=User)

        statuses = sorted(code for code, _ in outcomes)
        self.assertEqual(statuses, [status.HTTP_200_OK, status.HTTP_401_UNAUTHORIZED], outcomes)
        self.assertEqual(pre_delete_calls, 1)
        loser_body = next(body for code, body in outcomes if code == status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(loser_body.get("code"), "user_not_found")


class LogoutRefreshConcurrencyTests(_PlanPreservingTransactionTestCase):
    """Finding 4: logout with an old refresh token must revoke its rotated successors for that session only."""

    def setUp(self):
        self.user = User.objects.create_user(
            email="logout-race@example.com",
            name="Logout Race",
            password="StrongPassword123!",
        )
        self.user.is_active = True
        self.user.is_verified = True
        self.user.save(update_fields=["is_active", "is_verified"])

    def _run_refresh_then_logout_with_old_token(self, *, blacklist_after_rotation: bool):
        api_cfg = _jwt_settings(rotate=True, blacklist=blacklist_after_rotation)
        session_a = RefreshToken.for_user(self.user)
        session_b = RefreshToken.for_user(self.user)
        refresh_a1 = str(session_a)
        refresh_b1 = str(session_b)
        auth_a = {"HTTP_AUTHORIZATION": f"Bearer {session_a.access_token}"}

        client = APIClient()
        with patch.object(simplejwt_serializers, "api_settings", api_cfg):
            # Rotate Session A twice: A1 -> A2 -> A3
            r2 = client.post("/api/account/refresh-token/", {"refresh": refresh_a1}, format="json")
            self.assertEqual(r2.status_code, status.HTTP_200_OK)
            refresh_a2 = r2.json()["refresh"]

            r3 = client.post("/api/account/refresh-token/", {"refresh": refresh_a2}, format="json")
            self.assertEqual(r3.status_code, status.HTTP_200_OK)
            refresh_a3 = r3.json()["refresh"]

            # Logout Session A using the stale initial token A1
            logout_resp = client.post(
                "/api/account/logout/",
                {"refresh": refresh_a1},
                format="json",
                **auth_a,
            )
            self.assertEqual(
                logout_resp.status_code,
                status.HTTP_200_OK,
                f"logout with rotated old token failed (blacklist={blacklist_after_rotation}): {logout_resp.content}",
            )

            # Every token in Session A (A1, A2, A3) must now be rejected on refresh
            for label, tok in (("A1", refresh_a1), ("A2", refresh_a2), ("A3", refresh_a3)):
                replay = client.post("/api/account/refresh-token/", {"refresh": tok}, format="json")
                self.assertEqual(
                    replay.status_code,
                    status.HTTP_401_UNAUTHORIZED,
                    f"Session A token {label} stayed valid after logout (blacklist={blacklist_after_rotation})",
                )

            # Retrying logout on the already-revoked session returns 400 Invalid token
            second_logout = client.post(
                "/api/account/logout/",
                {"refresh": refresh_a1},
                format="json",
                **auth_a,
            )
            self.assertEqual(second_logout.status_code, status.HTTP_400_BAD_REQUEST)

            # Unrelated Session B must remain completely usable
            still_ok = client.post("/api/account/refresh-token/", {"refresh": refresh_b1}, format="json")
            self.assertEqual(
                still_ok.status_code,
                status.HTTP_200_OK,
                f"Unrelated Session B was revoked by Session A logout: {still_ok.content}",
            )

    def test_logout_with_old_token_after_rotation_blacklist_off(self):
        self._run_refresh_then_logout_with_old_token(blacklist_after_rotation=False)

    def test_logout_with_old_token_after_rotation_blacklist_on(self):
        self._run_refresh_then_logout_with_old_token(blacklist_after_rotation=True)

    def _run_concurrent_logout_and_refresh(self, *, blacklist_after_rotation: bool):
        api_cfg = _jwt_settings(rotate=True, blacklist=blacklist_after_rotation)
        session_a = RefreshToken.for_user(self.user)
        session_b = RefreshToken.for_user(self.user)
        refresh_a1 = str(session_a)
        refresh_b1 = str(session_b)
        auth_a = {"HTTP_AUTHORIZATION": f"Bearer {session_a.access_token}"}

        paused_in_lock = PausePoint()
        original_outstand = RefreshToken.outstand

        def paused_outstand(tok_self):
            paused_in_lock()
            return original_outstand(tok_self)

        def do_refresh():
            return APIClient().post("/api/account/refresh-token/", {"refresh": refresh_a1}, format="json")

        def do_logout():
            return APIClient().post("/api/account/logout/", {"refresh": refresh_a1}, format="json", **auth_a)

        with (
            patch.object(simplejwt_serializers, "api_settings", api_cfg),
            patch.object(RefreshToken, "outstand", paused_outstand),
        ):
            refreshed, logged_out = race_for_user_lock(do_refresh, do_logout, paused_in_lock=paused_in_lock)

        self.assertEqual(refreshed.status_code, status.HTTP_200_OK, refreshed.content)
        self.assertEqual(logged_out.status_code, status.HTTP_200_OK, logged_out.content)

        client = APIClient()
        with patch.object(simplejwt_serializers, "api_settings", api_cfg):
            for label, token in (("original", refresh_a1), ("rotated successor", refreshed.json()["refresh"])):
                replay = client.post("/api/account/refresh-token/", {"refresh": token}, format="json")
                self.assertEqual(
                    replay.status_code,
                    status.HTTP_401_UNAUTHORIZED,
                    f"The {label} survived concurrent logout (blacklist={blacklist_after_rotation})",
                )
            still_ok_b = client.post("/api/account/refresh-token/", {"refresh": refresh_b1}, format="json")
            self.assertEqual(still_ok_b.status_code, status.HTTP_200_OK)

    def test_concurrent_refresh_and_logout_blacklist_off(self):
        self._run_concurrent_logout_and_refresh(blacklist_after_rotation=False)

    def test_concurrent_refresh_and_logout_blacklist_on(self):
        self._run_concurrent_logout_and_refresh(blacklist_after_rotation=True)

    def test_logout_winning_lock_first_blocks_concurrent_refresh_without_leaking_token(self):
        api_cfg = _jwt_settings(rotate=True, blacklist=True)
        session_a = RefreshToken.for_user(self.user)
        session_b = RefreshToken.for_user(self.user)
        refresh_a1 = str(session_a)
        refresh_b1 = str(session_b)
        auth_a = {"HTTP_AUTHORIZATION": f"Bearer {session_a.access_token}"}

        paused_in_lock = PausePoint()
        original_bulk_create = BlacklistedToken.objects.bulk_create

        def paused_bulk_create(*args, **kwargs):
            paused_in_lock()
            return original_bulk_create(*args, **kwargs)

        def do_logout():
            return APIClient().post("/api/account/logout/", {"refresh": refresh_a1}, format="json", **auth_a)

        def do_refresh():
            return APIClient().post("/api/account/refresh-token/", {"refresh": refresh_a1}, format="json")

        with (
            patch.object(simplejwt_serializers, "api_settings", api_cfg),
            patch.object(BlacklistedToken.objects, "bulk_create", side_effect=paused_bulk_create),
        ):
            logged_out, refreshed = race_for_user_lock(do_logout, do_refresh, paused_in_lock=paused_in_lock)

        self.assertEqual(logged_out.status_code, status.HTTP_200_OK, logged_out.content)
        self.assertEqual(refreshed.status_code, status.HTTP_401_UNAUTHORIZED, refreshed.content)
        # Only Session A's initial token and Session B's token exist (no leaked rotated token).
        self.assertEqual(OutstandingToken.objects.filter(user=self.user).count(), 2)
        with patch.object(simplejwt_serializers, "api_settings", api_cfg):
            still_ok_b = APIClient().post("/api/account/refresh-token/", {"refresh": refresh_b1}, format="json")
            self.assertEqual(still_ok_b.status_code, status.HTTP_200_OK)

    def test_logout_40001_retry_revokes_successor_committed_during_retry(self):
        api_cfg = _jwt_settings(rotate=True, blacklist=True)
        session_a = RefreshToken.for_user(self.user)
        refresh_a1 = str(session_a)
        auth_a = {"HTTP_AUTHORIZATION": f"Bearer {session_a.access_token}"}

        rotated_holder: dict[str, str] = {}
        failed_once = False
        refresh_threads: list[threading.Thread] = []
        original_bulk_create = BlacklistedToken.objects.bulk_create
        original_get_or_create = BlacklistedToken.objects.get_or_create

        def trigger_40001_after_concurrent_refresh():
            nonlocal failed_once
            if failed_once:
                return
            failed_once = True

            def do_refresh():
                close_old_connections()
                try:
                    with patch.object(simplejwt_serializers, "api_settings", api_cfg):
                        resp = APIClient().post(
                            "/api/account/refresh-token/",
                            {"refresh": refresh_a1},
                            format="json",
                        )
                        assert resp.status_code == status.HTTP_200_OK, resp.content
                        rotated_holder["refresh"] = resp.json()["refresh"]
                finally:
                    connection.close()

            t = threading.Thread(target=do_refresh)
            refresh_threads.append(t)
            t.start()
            err = OperationalError("restart transaction")
            err.__cause__ = _FakeSqlStateError("40001")
            raise err

        def flaky_bulk_create(*args, **kwargs):
            trigger_40001_after_concurrent_refresh()
            return original_bulk_create(*args, **kwargs)

        def flaky_get_or_create(*args, **kwargs):
            trigger_40001_after_concurrent_refresh()
            return original_get_or_create(*args, **kwargs)

        def wait_for_refresh(_delay: float) -> None:
            for t in refresh_threads:
                t.join(timeout=10)

        with (
            patch.object(simplejwt_serializers, "api_settings", api_cfg),
            patch.object(BlacklistedToken.objects, "bulk_create", side_effect=flaky_bulk_create),
            patch.object(BlacklistedToken.objects, "get_or_create", side_effect=flaky_get_or_create),
            patch("utils.db.random.uniform", return_value=0.01),
            patch("utils.db.time.sleep", side_effect=wait_for_refresh),
        ):
            logout_resp = APIClient().post(
                "/api/account/logout/",
                {"refresh": refresh_a1},
                format="json",
                **auth_a,
            )

        for t in refresh_threads:
            t.join(timeout=10)

        self.assertTrue(failed_once)
        self.assertEqual(logout_resp.status_code, status.HTTP_200_OK, logout_resp.content)
        self.assertIn("refresh", rotated_holder)
        with patch.object(simplejwt_serializers, "api_settings", api_cfg):
            replay = APIClient().post(
                "/api/account/refresh-token/",
                {"refresh": rotated_holder["refresh"]},
                format="json",
            )
            self.assertEqual(replay.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_refresh_40001_retry_sees_concurrent_logout_and_does_not_mint_successor(self):
        api_cfg = _jwt_settings(rotate=True, blacklist=True)
        session_a = RefreshToken.for_user(self.user)
        refresh_a1 = str(session_a)
        auth_a = {"HTTP_AUTHORIZATION": f"Bearer {session_a.access_token}"}

        failed_once = False
        logout_threads: list[threading.Thread] = []
        original_outstand = RefreshToken.outstand

        def fail_refresh_and_logout(tok_self):
            nonlocal failed_once
            if not failed_once:
                failed_once = True

                def do_logout():
                    close_old_connections()
                    try:
                        resp = APIClient().post(
                            "/api/account/logout/",
                            {"refresh": refresh_a1},
                            format="json",
                            **auth_a,
                        )
                        assert resp.status_code == status.HTTP_200_OK, resp.content
                    finally:
                        connection.close()

                t = threading.Thread(target=do_logout)
                logout_threads.append(t)
                t.start()
                err = OperationalError("restart transaction")
                err.__cause__ = _FakeSqlStateError("40001")
                raise err
            return original_outstand(tok_self)

        def wait_logout(_delay: float) -> None:
            for t in logout_threads:
                t.join(timeout=10)

        with (
            patch.object(simplejwt_serializers, "api_settings", api_cfg),
            patch.object(RefreshToken, "outstand", fail_refresh_and_logout),
            patch("utils.db.random.uniform", return_value=0.01),
            patch("utils.db.time.sleep", side_effect=wait_logout),
        ):
            refresh_resp = APIClient().post(
                "/api/account/refresh-token/",
                {"refresh": refresh_a1},
                format="json",
            )

        for t in logout_threads:
            t.join(timeout=10)

        self.assertTrue(failed_once)
        self.assertEqual(refresh_resp.status_code, status.HTTP_401_UNAUTHORIZED, refresh_resp.content)
        self.assertEqual(OutstandingToken.objects.filter(user=self.user).count(), 1)

    def test_api_login_session_keeps_its_sid_through_rotations_until_logout(self):
        def sign_in(endpoint):
            resp = APIClient().post(
                endpoint, {"email": self.user.email, "password": "StrongPassword123!"}, format="json"
            )
            self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.content)
            return resp.json().get("token", resp.json())

        def refresh(token):
            return APIClient().post("/api/account/refresh-token/", {"refresh": token}, format="json")

        def claims(token):
            return UntypedToken(token).payload

        for endpoint in ("/api/account/login/", "/api/account/obtain-token/"):
            for blacklist in (False, True):
                with (
                    self.subTest(endpoint=endpoint, blacklist=blacklist),
                    patch.object(
                        simplejwt_serializers, "api_settings", _jwt_settings(rotate=True, blacklist=blacklist)
                    ),
                ):
                    session, other_session = sign_in(endpoint), sign_in(endpoint)
                    pairs = [session]
                    issued = [(claims(session["refresh"]), claims(session["access"]))]
                    for _ in range(2):
                        rotated = refresh(pairs[-1]["refresh"])
                        self.assertEqual(rotated.status_code, status.HTTP_200_OK, rotated.content)
                        pairs.append(rotated.json())
                        issued.append((claims(pairs[-1]["refresh"]), claims(pairs[-1]["access"])))

                    sid = issued[0][0]["sid"]
                    self.assertTrue(sid)
                    self.assertEqual([refresh_claims["sid"] for refresh_claims, _ in issued], [sid] * 3)
                    self.assertEqual(len({refresh_claims["jti"] for refresh_claims, _ in issued}), 3)
                    for _, access_claims in issued:
                        self.assertNotIn("sid", access_claims)
                    self.assertNotEqual(claims(other_session["refresh"])["sid"], sid)

                    logout = APIClient().post(
                        "/api/account/logout/",
                        {"refresh": session["refresh"]},
                        format="json",
                        HTTP_AUTHORIZATION=f"Bearer {session['access']}",
                    )
                    self.assertEqual(logout.status_code, status.HTTP_200_OK, logout.content)
                    for pair in pairs:
                        self.assertEqual(refresh(pair["refresh"]).status_code, status.HTTP_401_UNAUTHORIZED)
                    self.assertEqual(refresh(other_session["refresh"]).status_code, status.HTTP_200_OK)

    def test_legacy_token_without_sid_and_staged_ancestor_revocation(self):
        """Legacy refresh tokens without a `sid` claim work with rotation off and on."""
        # Plain RefreshToken.for_user mimics a pre-deploy legacy token with no `sid` claim.
        legacy_a = RefreshToken.for_user(self.user)
        self.assertNotIn("sid", legacy_a.payload)
        legacy_b = RefreshToken.for_user(self.user)
        auth_a = {"HTTP_AUTHORIZATION": f"Bearer {legacy_a.access_token}"}

        client = APIClient()
        with patch.object(simplejwt_serializers, "api_settings", _jwt_settings(rotate=False, blacklist=False)):
            unrotated = client.post("/api/account/refresh-token/", {"refresh": str(legacy_a)}, format="json")
        self.assertEqual(unrotated.status_code, status.HTTP_200_OK)
        self.assertNotIn("refresh", unrotated.json())

        # Staged rotation mode (rotate=True, blacklist=False): logging out rotated R2 also revokes ancestor R1.
        staged_cfg = _jwt_settings(rotate=True, blacklist=False)
        with patch.object(simplejwt_serializers, "api_settings", staged_cfg):
            rotated = client.post("/api/account/refresh-token/", {"refresh": str(legacy_a)}, format="json")
            self.assertEqual(rotated.status_code, status.HTTP_200_OK)
            refresh_a2 = rotated.json()["refresh"]

            logout_resp = client.post(
                "/api/account/logout/",
                {"refresh": refresh_a2},
                format="json",
                **auth_a,
            )
            self.assertEqual(logout_resp.status_code, status.HTTP_200_OK)

            for tok in (str(legacy_a), refresh_a2):
                replay = client.post("/api/account/refresh-token/", {"refresh": tok}, format="json")
                self.assertEqual(replay.status_code, status.HTTP_401_UNAUTHORIZED)

            # Unrelated legacy Session B remains valid.
            still_ok_b = client.post("/api/account/refresh-token/", {"refresh": str(legacy_b)}, format="json")
            self.assertEqual(still_ok_b.status_code, status.HTTP_200_OK)

    def test_simultaneous_use_of_a_rotated_token_mints_one_successor(self):
        def refresh(token):
            return APIClient().post("/api/account/refresh-token/", {"refresh": token}, format="json")

        rotated = refresh(get_tokens_for_user(self.user)["refresh"]).json()["refresh"]
        paused_in_lock = PausePoint()
        original_blacklist = RefreshToken.blacklist

        def paused_blacklist(token):
            paused_in_lock()
            return original_blacklist(token)

        with patch.object(RefreshToken, "blacklist", paused_blacklist):
            first, second = race_for_user_lock(
                lambda: refresh(rotated), lambda: refresh(rotated), paused_in_lock=paused_in_lock
            )
        self.assertEqual(first.status_code, status.HTTP_200_OK, first.content)
        self.assertEqual(second.status_code, status.HTTP_401_UNAUTHORIZED, second.content)
        self.assertEqual(OutstandingToken.objects.filter(user=self.user).count(), 3)
        self.assertEqual(refresh(first.json()["refresh"]).status_code, status.HTTP_200_OK)
