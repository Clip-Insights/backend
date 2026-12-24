"""Account state that changes between a request's checks and its write.

Everything goes through the HTTP API, and each interleaving is forced, so every
test has exactly one correct outcome.
"""
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.db import DatabaseError, IntegrityError, OperationalError
from django.test import TransactionTestCase, override_settings
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django.utils.timezone import now
from rest_framework import status
from rest_framework.test import APIClient
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

from account.concurrency_testing import PausePoint, after_first_select, in_own_connection, race_for_user_lock
from billing.models import PaddlePlanMap, Subscription
from billing.services import apply_subscription_event
from plans.models import Plan

User = get_user_model()
OLD_PASSWORD = "InitialPassword123!"
NEW_PASSWORD = "UpdatedPassword456!"
USER_NOT_FOUND = {"errors": {"detail": "User not found", "code": "user_not_found"}}


class _SerializationFailure(Exception):
    sqlstate = "40001"


@contextmanager
def abort_first_delete_attempt(meanwhile):
    """Fail the first deletion transaction with 40001 and commit `meanwhile` before the retry."""
    from account.deletion import revoke_user_refresh_tokens

    attempts = 0

    def flaky_revoke(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OperationalError("restart transaction") from _SerializationFailure()
        return revoke_user_refresh_tokens(*args, **kwargs)

    with (
        patch("account.deletion.revoke_user_refresh_tokens", side_effect=flaky_revoke),
        patch("utils.db.random.uniform", return_value=0.01),
        patch("utils.db.time.sleep", side_effect=lambda _delay: in_own_connection(meanwhile)),
    ):
        yield
    assert attempts, "The deletion never reached token revocation"


class _AccountRaceTestCase(TransactionTestCase):
    def setUp(self):
        self.user = self.make_user("race@example.com")

    def _post_teardown(self):
        # TransactionTestCase flushes the tables, including the Plan rows that migrations seed.
        plans = list(Plan.objects.values())
        super()._post_teardown()
        Plan.objects.bulk_create([Plan(**row) for row in plans])

    def make_user(self, email, password=OLD_PASSWORD, *, active=True):
        user = User.objects.create_user(email=email, name="Before", password=password)
        User.objects.filter(pk=user.pk).update(is_active=active, is_verified=active)
        return User.objects.get(pk=user.pk)

    def sign_in(self, password=OLD_PASSWORD):
        response = APIClient().post(
            "/api/account/login/", {"email": self.user.email, "password": password}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        return response.json()["token"]

    def client_for(self, access):
        client = APIClient(raise_request_exception=False)
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        return client


@override_settings(API_THROTTLE_RATES={"account_delete": "1000/hour", "password_change": "1000/hour"})
class DeletionRevalidationTests(_AccountRaceTestCase):
    def setUp(self):
        super().setUp()
        self.client_ = self.client_for(self.sign_in()["access"])

    def delete(self, **body):
        return self.client_.post("/api/account/delete/", body, format="json")

    def change_password(self, **credentials):
        response = self.client_.post(
            "/api/account/change-password/", {"password": NEW_PASSWORD, **credentials}, format="json"
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        return response

    def change_known_password(self):
        return self.change_password(current_password=OLD_PASSWORD)

    def reset_password(self):
        user = User.objects.get(pk=self.user.pk)
        uid = urlsafe_base64_encode(force_bytes(str(user.pk)))
        token = PasswordResetTokenGenerator().make_token(user)
        response = APIClient().post(
            f"/api/account/reset-password/{uid}/{token}/", {"password": NEW_PASSWORD}, format="json"
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        return response

    def subscribe(self):
        plan = Plan.objects.get(slug=Plan.PRO)
        PaddlePlanMap.objects.update_or_create(plan=plan, defaults={"paddle_price_id_monthly": "pri_race"})
        applied = apply_subscription_event(
            "subscription.activated",
            {
                "id": "sub_race",
                "status": "active",
                "customer_id": "ctm_race",
                "custom_data": {"user_id": str(self.user.pk)},
                "current_billing_period": {"ends_at": (now() + timedelta(days=30)).isoformat()},
                "items": [{"price": {"id": "pri_race"}}],
            },
            event_id="evt_race",
            occurred_at=now(),
        )
        assert applied
        return applied

    def assert_refused(self, response, status_code, reason):
        self.assertEqual(response.status_code, status_code, response.content)
        self.assertEqual(response.json()["reason"], reason)
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

    def assert_kept_with_new_password(self, response):
        self.assert_refused(response, status.HTTP_403_FORBIDDEN, "reauthentication_failed")
        self.assertTrue(User.objects.get(pk=self.user.pk).check_password(NEW_PASSWORD))

    def test_password_changed_after_the_request_loaded_the_user_refuses_deletion(self):
        with after_first_select("account_user", self.change_known_password):
            response = self.delete(password=OLD_PASSWORD)
        self.assert_kept_with_new_password(response)

    def test_password_reset_after_the_request_loaded_the_user_refuses_deletion(self):
        with after_first_select("account_user", self.reset_password):
            response = self.delete(password=OLD_PASSWORD)
        self.assert_kept_with_new_password(response)

    def test_deletion_waiting_for_a_password_change_is_refused(self):
        paused_in_lock = PausePoint()
        set_password = User.set_password

        def paused_set_password(user, raw_password):
            paused_in_lock()
            set_password(user, raw_password)

        with patch.object(User, "set_password", paused_set_password):
            _, response = race_for_user_lock(
                self.change_known_password,
                lambda: self.delete(password=OLD_PASSWORD),
                paused_in_lock=paused_in_lock,
            )
        self.assert_kept_with_new_password(response)

    def test_password_changed_between_transaction_retries_refuses_deletion(self):
        with abort_first_delete_attempt(self.change_known_password):
            response = self.delete(password=OLD_PASSWORD)
        self.assert_kept_with_new_password(response)

    def test_same_password_with_a_new_hash_still_deletes(self):
        def rehash():
            user = User.objects.get(pk=self.user.pk)
            user.set_password(OLD_PASSWORD)
            user.save(update_fields=["password"])

        with after_first_select("account_user", rehash):
            response = self.delete(password=OLD_PASSWORD)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())

    def test_google_proof_does_not_delete_an_account_that_just_got_a_password(self):
        User.objects.filter(pk=self.user.pk).update(password="!unusable")
        proof = {"email": self.user.email, "name": "x", "issued_at": int(now().timestamp())}
        with patch("account.deletion.get_oauth") as oauth:
            oauth.return_value.verify.return_value = proof
            with after_first_select("account_user", lambda: self.change_password(google_id_token="fresh")):
                response = self.delete(google_id_token="fresh")
        self.assert_refused(response, status.HTTP_400_BAD_REQUEST, "credentials_required")

    def test_subscription_activated_after_the_billing_check_refuses_deletion(self):
        with after_first_select("billing_subscription", self.subscribe):
            response = self.delete(password=OLD_PASSWORD)
        self.assert_refused(response, status.HTTP_409_CONFLICT, "active_subscription")
        self.assertEqual(Subscription.objects.get(user=self.user).status, "active")

    def test_deletion_waiting_for_a_subscription_webhook_is_refused(self):
        paused_in_lock = PausePoint()
        from billing.services import _record_baseline

        def paused_record_baseline(user):
            paused_in_lock()
            _record_baseline(user)

        with patch("billing.services._record_baseline", paused_record_baseline):
            _, response = race_for_user_lock(
                self.subscribe, lambda: self.delete(password=OLD_PASSWORD), paused_in_lock=paused_in_lock
            )
        self.assert_refused(response, status.HTTP_409_CONFLICT, "active_subscription")
        self.assertEqual(Subscription.objects.get(user=self.user).status, "active")

    def test_subscription_activated_between_transaction_retries_refuses_deletion(self):
        with abort_first_delete_attempt(self.subscribe):
            response = self.delete(password=OLD_PASSWORD)
        self.assert_refused(response, status.HTTP_409_CONFLICT, "active_subscription")

    def test_refused_deletion_leaves_the_session_usable(self):
        refresh = self.sign_in()["refresh"]
        with after_first_select("billing_subscription", self.subscribe):
            self.delete(password=OLD_PASSWORD)
        self.assertFalse(BlacklistedToken.objects.exists())
        response = APIClient().post("/api/account/refresh-token/", {"refresh": refresh}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)


class DeletedDuringRequestTests(_AccountRaceTestCase):
    def delete_user(self):
        User.objects.get(pk=self.user.pk).delete()

    def google_login(self, email):
        with patch("account.views.get_oauth") as oauth:
            oauth.return_value.verify.return_value = {"email": email, "name": "From Google"}
            return APIClient(raise_request_exception=False).post(
                "/api/account/google-login/", {"token": "valid"}, format="json"
            )

    def test_profile_rename_of_a_just_deleted_account_is_user_not_found(self):
        client = self.client_for(self.sign_in()["access"])
        with after_first_select("account_user", self.delete_user):
            response = client.patch("/api/account/profile/", {"name": "After"}, format="json")
        self.assertEqual((response.status_code, response.json()), (status.HTTP_401_UNAUTHORIZED, USER_NOT_FOUND))
        self.assertFalse(User.objects.exists())

    def test_unrelated_database_errors_during_a_rename_are_not_hidden(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.sign_in()['access']}")
        with patch.object(User, "save", side_effect=DatabaseError("disk full")):
            with self.assertRaisesMessage(DatabaseError, "disk full"):
                client.patch("/api/account/profile/", {"name": "After"}, format="json")

    def test_google_login_to_a_just_deleted_account_is_user_not_found(self):
        for active in (True, False):
            with self.subTest(active=active):
                self.user = self.make_user(f"google-{active}@example.com", active=active)
                OutstandingToken.objects.all().delete()
                with after_first_select("account_user", self.delete_user):
                    response = self.google_login(self.user.email)
                self.assertEqual(
                    (response.status_code, response.json()), (status.HTTP_401_UNAUTHORIZED, USER_NOT_FOUND)
                )
                self.assertFalse(User.objects.filter(email=self.user.email).exists())
                self.assertFalse(OutstandingToken.objects.exists())

    def test_google_login_after_deletion_still_creates_a_new_account(self):
        old_id = self.user.pk
        self.delete_user()
        response = self.google_login(self.user.email)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertNotEqual(User.objects.get(email=self.user.email).pk, old_id)

    def test_unrelated_database_errors_during_google_login_are_not_hidden(self):
        with (
            patch.object(OutstandingToken.objects, "create", side_effect=IntegrityError("unrelated")),
            patch("account.views.get_oauth") as oauth,
        ):
            oauth.return_value.verify.return_value = {"email": "new@example.com", "name": "New"}
            with self.assertRaisesMessage(IntegrityError, "unrelated"):
                APIClient().post("/api/account/google-login/", {"token": "valid"}, format="json")
        self.assertFalse(User.objects.filter(email="new@example.com").exists())
