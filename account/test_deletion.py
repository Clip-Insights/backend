"""Tests for self-service account deletion (POST /api/account/delete/)."""
import uuid
from datetime import timedelta
from io import StringIO
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from django.utils.timezone import now
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken

from billing.models import Subscription
from files.models import File, Folder
from integrations.oauth.base import OAuthTransportError
from integrations.registry import get_private_storage, get_storage
from plans.models import Plan, UsageEvent, UserPlan
from sync.models import Insight, Note, ObjectDeletion, Screenshot, SyncState

User = get_user_model()
URL = "/api/account/delete/"
PASSWORD = "correct-horse-battery"


def make_user(email="delete-me@test.com", password=PASSWORD):
    user = User.objects.create_user(email=email, name="Delete Me", password=password)
    if password is None:
        user.set_unusable_password()
        user.save()
    return User.objects.get(pk=user.pk)


def google_info(email, age=timedelta(seconds=30)):
    return {"email": email, "name": "x", "issued_at": int((now() - age).timestamp())}


# The real limit (5/hour) is exercised in DeleteAccountThrottleTests.
GENEROUS_RATES = {"account_delete": "1000/hour"}


@override_settings(API_THROTTLE_RATES=GENEROUS_RATES)
class DeleteAccountTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.documents = get_storage()
        self.private = get_private_storage()
        self.documents.clear()
        self.private.clear()
        self.user = make_user()
        self.client.force_authenticate(user=self.user)

    def delete(self, **body):
        return self.client.post(URL, body, format="json")

    def give_user_data(self):
        """PDFs, a folder, synced rows and objects, usage and a refresh token."""
        folder = Folder.objects.create(name="Course", user_id=self.user.id)
        pdf_key = f"userspace/{self.user.id}/{uuid.uuid4()}.pdf"
        self.documents.put(pdf_key, b"%PDF")
        File.objects.create(
            user_id=self.user.id, path=f"https://bucket.s3.region.backblazeb2.com/{pdf_key}",
            name="a.pdf", size=4, folder_id=folder.id,
        )
        screenshot_key = f"sync/{self.user.id}/screenshots/{uuid.uuid4()}"
        self.private.put(screenshot_key, b"jpeg")
        Screenshot.objects.create(
            user=self.user, client_id=uuid.uuid4(), content_id="v", created_at=now(), client_updated_at=now(),
            status=Screenshot.STATUS_COMMITTED, storage_key=screenshot_key, size_bytes=4,
        )
        Note.objects.create(user=self.user, client_id=uuid.uuid4(), content_id="v", created_at=now(),
                            client_updated_at=now(), text="n")
        UsageEvent.objects.create(user=self.user, kind=UsageEvent.KIND_SUMMARY)
        refresh = RefreshToken.for_user(self.user)
        return pdf_key, screenshot_key, refresh

    def assert_user_gone(self, user_id):
        self.assertFalse(User.objects.filter(pk=user_id).exists())
        self.assertFalse(File.objects.filter(user_id=user_id).exists())
        self.assertFalse(Folder.objects.filter(user_id=user_id).exists())
        self.assertFalse(Note.objects.filter(user_id=user_id).exists())
        self.assertFalse(Screenshot.objects.filter(user_id=user_id).exists())
        self.assertFalse(UserPlan.objects.filter(user_id=user_id).exists())
        self.assertFalse(UsageEvent.objects.filter(user_id=user_id).exists())

    # ---- password accounts -------------------------------------------------
    def test_password_account_deletes_everything(self):
        pdf_key, screenshot_key, refresh = self.give_user_data()
        user_id = self.user.id
        other = make_user("other@test.com")
        Folder.objects.create(name="Theirs", user_id=other.id)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.delete(password=PASSWORD)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(response.json()["status"], "deleted")
        self.assert_user_gone(user_id)
        self.assertFalse(self.documents.exists(pdf_key))
        self.assertFalse(self.private.exists(screenshot_key))
        self.assertFalse(ObjectDeletion.objects.exists())
        token = OutstandingToken.objects.get(jti=refresh["jti"])
        self.assertTrue(BlacklistedToken.objects.filter(token=token).exists())
        self.assertTrue(Folder.objects.filter(user_id=other.id).exists())  # other users untouched

    def test_deleting_user_a_leaves_all_of_user_b_rows_storage_and_tokens_untouched(self):
        pdf_a_key, shot_a_key, refresh_a = self.give_user_data()
        Insight.objects.create(
            user=self.user, content_id="v", kind=Insight.KIND_SUMMARY, text="a sum", client_updated_at=now()
        )
        SyncState.objects.create(user=self.user, read_only_since=now())
        user_a_id = self.user.id

        # Seed User B with every kind of DB row, both storage buckets, active subscription, and refresh token.
        user_b = make_user("user-b@test.com")
        folder_b = Folder.objects.create(name="Bob Folder", user_id=user_b.id)
        pdf_b_key = f"userspace/{user_b.id}/{uuid.uuid4()}.pdf"
        pdf_b_bytes = b"%PDF-1.4\nBob file"
        self.documents.put(pdf_b_key, pdf_b_bytes, "application/pdf")
        file_b = File.objects.create(
            user_id=user_b.id,
            path=f"https://bucket.s3.region.backblazeb2.com/{pdf_b_key}",
            name="b.pdf",
            size=float(len(pdf_b_bytes)),
            folder_id=folder_b.id,
        )
        shot_b_key = f"sync/{user_b.id}/screenshots/{uuid.uuid4()}"
        shot_b_bytes = b"jpeg-bob-committed"
        self.private.put(shot_b_key, shot_b_bytes, "image/jpeg")
        shot_b = Screenshot.objects.create(
            user=user_b,
            client_id=uuid.uuid4(),
            content_id="v",
            created_at=now(),
            client_updated_at=now(),
            status=Screenshot.STATUS_COMMITTED,
            storage_key=shot_b_key,
            size_bytes=len(shot_b_bytes),
        )
        pending_b_key = f"sync/{user_b.id}/screenshots/{uuid.uuid4()}"
        pending_b_bytes = b"jpeg-bob-pending"
        self.private.put(pending_b_key, pending_b_bytes, "image/jpeg")
        pending_b = Screenshot.objects.create(
            user=user_b,
            client_id=uuid.uuid4(),
            content_id="v",
            created_at=now(),
            client_updated_at=now(),
            status=Screenshot.STATUS_PENDING,
            storage_key=pending_b_key,
            size_bytes=len(pending_b_bytes),
            upload_expires_at=now() + timedelta(minutes=10),
        )
        note_b = Note.objects.create(
            user=user_b, client_id=uuid.uuid4(), content_id="v", created_at=now(), client_updated_at=now(), text="bob"
        )
        insight_b = Insight.objects.create(
            user=user_b, content_id="v", kind=Insight.KIND_SUMMARY, text="bob sum", client_updated_at=now()
        )
        sync_state_b = SyncState.objects.create(user=user_b, read_only_since=now())
        usage_b = UsageEvent.objects.create(user=user_b, kind=UsageEvent.KIND_CHAT)
        sub_b = Subscription.objects.create(
            user=user_b, plan=Plan.objects.get(slug=Plan.PRO), status="active", paddle_subscription_id="sub_b"
        )
        refresh_b = RefreshToken.for_user(user_b)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.delete(password=PASSWORD)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assert_user_gone(user_a_id)
        self.assertFalse(Insight.objects.filter(user_id=user_a_id).exists())
        self.assertFalse(SyncState.objects.filter(user_id=user_a_id).exists())
        self.assertFalse(self.documents.exists(pdf_a_key))
        self.assertFalse(self.private.exists(shot_a_key))
        self.assertFalse(ObjectDeletion.objects.exists())
        self.assertTrue(
            BlacklistedToken.objects.filter(token=OutstandingToken.objects.get(jti=refresh_a["jti"])).exists()
        )

        # User B's rows, storage bytes, and refresh token must be completely intact.
        self.assertTrue(User.objects.filter(pk=user_b.pk).exists())
        self.assertTrue(Folder.objects.filter(pk=folder_b.pk).exists())
        self.assertTrue(File.objects.filter(pk=file_b.pk).exists())
        self.assertTrue(Screenshot.objects.filter(pk=shot_b.pk).exists())
        self.assertTrue(Screenshot.objects.filter(pk=pending_b.pk).exists())
        self.assertTrue(Note.objects.filter(pk=note_b.pk).exists())
        self.assertTrue(Insight.objects.filter(pk=insight_b.pk).exists())
        self.assertTrue(SyncState.objects.filter(pk=sync_state_b.pk).exists())
        self.assertTrue(UsageEvent.objects.filter(pk=usage_b.pk).exists())
        self.assertTrue(UserPlan.objects.filter(user=user_b).exists())
        self.assertTrue(Subscription.objects.filter(pk=sub_b.pk).exists())
        self.assertEqual(self.documents.objects[pdf_b_key][0], pdf_b_bytes)
        self.assertEqual(self.private.objects[shot_b_key][0], shot_b_bytes)
        self.assertEqual(self.private.objects[pending_b_key][0], pending_b_bytes)
        self.assertFalse(
            BlacklistedToken.objects.filter(token=OutstandingToken.objects.get(jti=refresh_b["jti"])).exists()
        )

    def test_missing_password_is_refused(self):
        response = self.delete()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["reason"], "credentials_required")
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

    def test_wrong_password_is_refused(self):
        response = self.delete(password="wrong")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["reason"], "reauthentication_failed")
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

    def test_google_token_does_not_replace_password(self):
        with patch("account.deletion.get_oauth") as oauth:
            oauth.return_value.verify.return_value = google_info(self.user.email)
            response = self.delete(google_id_token="token")
        self.assertEqual(response.json()["reason"], "credentials_required")

    def test_unauthenticated_is_rejected(self):
        self.client.force_authenticate(user=None)
        self.assertEqual(self.delete(password=PASSWORD).status_code, status.HTTP_401_UNAUTHORIZED)

    # ---- subscriptions -----------------------------------------------------
    def subscribe(self, **fields):
        Subscription.objects.create(user=self.user, plan=Plan.objects.get(slug=Plan.PRO), **fields)

    def test_active_subscription_is_refused_before_asking_for_credentials(self):
        for sub_status in ("active", "trialing", "past_due", "paused"):
            Subscription.objects.filter(user=self.user).delete()
            self.subscribe(status=sub_status)
            response = self.delete(password=PASSWORD)
            self.assertEqual(response.status_code, status.HTTP_409_CONFLICT, sub_status)
            body = response.json()
            self.assertEqual(body["reason"], "active_subscription")
            self.assertIn("Cancel", body["message"])
            self.assertEqual(self.delete().json()["reason"], "active_subscription")
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

    def test_cancelled_or_scheduled_to_cancel_subscription_allows_deletion(self):
        self.subscribe(status="active", cancel_at_period_end=True)
        self.assertEqual(self.delete(password=PASSWORD).status_code, status.HTTP_200_OK)
        self.assertFalse(Subscription.objects.exists())

        user = make_user("canceled@test.com")
        Subscription.objects.create(user=user, plan=Plan.objects.get(slug=Plan.PRO), status="canceled")
        self.client.force_authenticate(user=user)
        self.assertEqual(self.delete(password=PASSWORD).status_code, status.HTTP_200_OK)

    # ---- storage failures --------------------------------------------------
    def test_storage_failure_does_not_block_and_is_retried(self):
        pdf_key, screenshot_key, _ = self.give_user_data()
        user_id = self.user.id
        boom = RuntimeError("bucket unavailable")
        with patch.object(type(self.documents), "delete", side_effect=boom):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.delete(password=PASSWORD)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_user_gone(user_id)
        queued = ObjectDeletion.objects.order_by("storage")
        self.assertEqual([(q.storage, q.attempts) for q in queued], [("documents", 1), ("private", 1)])
        self.assertTrue(self.documents.exists(pdf_key))

        call_command("cleanup_sync", stdout=StringIO())
        self.assertFalse(self.documents.exists(pdf_key))
        self.assertFalse(self.private.exists(screenshot_key))
        self.assertFalse(ObjectDeletion.objects.exists())


@override_settings(API_THROTTLE_RATES=GENEROUS_RATES)
class GoogleOnlyDeleteAccountTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = make_user("google@test.com", password=None)
        self.client.force_authenticate(user=self.user)
        patcher = patch("account.deletion.get_oauth")
        self.oauth = patcher.start().return_value
        self.addCleanup(patcher.stop)

    def delete(self, **body):
        return self.client.post(URL, body, format="json")

    def test_fresh_google_sign_in_deletes(self):
        self.oauth.verify.return_value = google_info("Google@Test.com")
        response = self.delete(google_id_token="fresh")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.oauth.verify.assert_called_once_with("fresh")
        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())

    def test_refusals(self):
        cases = [
            ({}, None, 400, "credentials_required"),
            ({"password": "anything"}, None, 400, "credentials_required"),
            ({"google_id_token": "t"}, google_info("someone-else@test.com"), 403, "reauthentication_failed"),
            ({"google_id_token": "t"}, google_info("google@test.com", age=timedelta(minutes=11)), 403,
             "reauthentication_stale"),
            ({"google_id_token": "t"}, {"email": "google@test.com"}, 403, "reauthentication_stale"),
            ({"google_id_token": "t"}, ValueError("bad audience"), 403, "reauthentication_failed"),
            ({"google_id_token": "t"}, OAuthTransportError("down"), 503, "google_unavailable"),
        ]
        for body, verify, code, reason in cases:
            self.oauth.verify.reset_mock()
            if isinstance(verify, Exception):
                self.oauth.verify.side_effect, self.oauth.verify.return_value = verify, None
            else:
                self.oauth.verify.side_effect, self.oauth.verify.return_value = None, verify
            response = self.delete(**body)
            self.assertEqual((response.status_code, response.json()["reason"]), (code, reason), body)
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())


@override_settings(API_THROTTLE_RATES={"account_delete": "2/hour"})
class DeleteAccountThrottleTests(APITestCase):
    def test_attempts_are_rate_limited(self):
        cache.clear()
        user = make_user()
        self.client.force_authenticate(user=user)
        for _ in range(2):
            self.assertEqual(self.client.post(URL, {"password": "guess"}, format="json").status_code, 403)
        response = self.client.post(URL, {"password": PASSWORD}, format="json")
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response.json()["reason"], "rate_limited")
        self.assertTrue(User.objects.filter(pk=user.pk).exists())
