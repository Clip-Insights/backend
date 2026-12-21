"""Invariants for failed object-deletion retries and partial folder deletions.

Verifies that transient storage deletion failures leave failed rows/queues
retryable, record attempts/errors, succeed cleanly once storage recovers, and
NEVER delete unrelated objects in either public document storage or private
screenshot storage.
"""
import uuid
from io import BytesIO, StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.db import DatabaseError
from django.test import override_settings
from django.urls import reverse
from django.utils.timezone import now
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from files.models import File, Folder
from integrations.registry import get_private_storage, get_storage
from plans.models import Plan, UserPlan
from sync.deletions import (
    REASON_ACCOUNT_DELETED,
    REASON_SCREENSHOT_DELETED,
    drain_object_deletions,
    queue_object_deletions,
)
from sync.models import ObjectDeletion, Screenshot
from sync.services import cleanup

User = get_user_model()
PASSWORD = "retry-test-password"


def make_user(email: str, name: str, plan: str = Plan.PRO):
    user = User.objects.create_user(email=email, name=name, password=PASSWORD)
    user.is_active = True
    user.is_verified = True
    user.save(update_fields=["is_active", "is_verified"])
    UserPlan.objects.filter(user=user).update(plan=Plan.objects.get(slug=plan))
    return User.objects.get(pk=user.pk)


class ObjectDeletionRetryTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.documents = get_storage()
        self.private = get_private_storage()
        self.documents.clear()
        self.private.clear()

        self.user_a = make_user("alice-del@example.test", "Alice")
        self.user_b = make_user("bob-del@example.test", "Bob")

        # Unrelated live objects for User A and User B in BOTH buckets.
        self.live_doc_a_key = f"userspace/{self.user_a.id}/live-a.pdf"
        self.live_doc_a_bytes = b"%PDF-live-alice"
        self.documents.put(self.live_doc_a_key, self.live_doc_a_bytes, "application/pdf")

        self.live_priv_a_key = f"sync/{self.user_a.id}/screenshots/{uuid.uuid4()}"
        self.live_priv_a_bytes = b"jpeg-live-alice"
        self.private.put(self.live_priv_a_key, self.live_priv_a_bytes, "image/jpeg")

        self.live_doc_b_key = f"userspace/{self.user_b.id}/live-b.pdf"
        self.live_doc_b_bytes = b"%PDF-live-bob"
        self.documents.put(self.live_doc_b_key, self.live_doc_b_bytes, "application/pdf")

        self.live_priv_b_key = f"sync/{self.user_b.id}/screenshots/{uuid.uuid4()}"
        self.live_priv_b_bytes = b"jpeg-live-bob"
        self.private.put(self.live_priv_b_key, self.live_priv_b_bytes, "image/jpeg")

    def _assert_unrelated_objects_intact(self):
        self.assertTrue(self.documents.exists(self.live_doc_a_key))
        self.assertEqual(self.documents.objects[self.live_doc_a_key][0], self.live_doc_a_bytes)
        self.assertTrue(self.private.exists(self.live_priv_a_key))
        self.assertEqual(self.private.objects[self.live_priv_a_key][0], self.live_priv_a_bytes)
        self.assertTrue(self.documents.exists(self.live_doc_b_key))
        self.assertEqual(self.documents.objects[self.live_doc_b_key][0], self.live_doc_b_bytes)
        self.assertTrue(self.private.exists(self.live_priv_b_key))
        self.assertEqual(self.private.objects[self.live_priv_b_key][0], self.live_priv_b_bytes)

    def test_transient_deletion_failure_stays_queued_and_retries_without_touching_unrelated_objects(self):
        fail_doc_key = f"userspace/{self.user_a.id}/queued-fail.pdf"
        ok_doc_key = f"userspace/{self.user_a.id}/queued-ok.pdf"
        fail_priv_key = f"sync/{self.user_a.id}/screenshots/{uuid.uuid4()}"
        ok_priv_key = f"sync/{self.user_a.id}/screenshots/{uuid.uuid4()}"

        self.documents.put(fail_doc_key, b"%PDF-fail", "application/pdf")
        self.documents.put(ok_doc_key, b"%PDF-ok", "application/pdf")
        self.private.put(fail_priv_key, b"jpeg-fail", "image/jpeg")
        self.private.put(ok_priv_key, b"jpeg-ok", "image/jpeg")

        real_doc_delete = self.documents.delete
        real_priv_delete = self.private.delete

        def flaky_doc_delete(key):
            if key == fail_doc_key:
                raise RuntimeError("documents bucket timeout")
            return real_doc_delete(key)

        def flaky_priv_delete(key):
            if key == fail_priv_key:
                raise RuntimeError("private bucket timeout")
            return real_priv_delete(key)

        with (
            patch.object(self.documents, "delete", side_effect=flaky_doc_delete),
            patch.object(self.private, "delete", side_effect=flaky_priv_delete),
            self.captureOnCommitCallbacks(execute=True),
        ):
            queue_object_deletions(
                ObjectDeletion.STORAGE_DOCUMENTS, [fail_doc_key, ok_doc_key], REASON_ACCOUNT_DELETED
            )
            queue_object_deletions(
                ObjectDeletion.STORAGE_PRIVATE,
                [fail_priv_key, ok_priv_key],
                REASON_SCREENSHOT_DELETED,
            )

        # Succeeded keys were deleted and dequeued; failing keys stayed queued with attempts=1.
        self.assertFalse(self.documents.exists(ok_doc_key))
        self.assertFalse(self.private.exists(ok_priv_key))
        self.assertTrue(self.documents.exists(fail_doc_key))
        self.assertTrue(self.private.exists(fail_priv_key))

        doc_row = ObjectDeletion.objects.get(key=fail_doc_key)
        priv_row = ObjectDeletion.objects.get(key=fail_priv_key)
        self.assertEqual((doc_row.storage, doc_row.attempts), (ObjectDeletion.STORAGE_DOCUMENTS, 1))
        self.assertIn("documents bucket timeout", doc_row.last_error)
        self.assertEqual((priv_row.storage, priv_row.attempts), (ObjectDeletion.STORAGE_PRIVATE, 1))
        self.assertIn("private bucket timeout", priv_row.last_error)
        self.assertEqual(ObjectDeletion.objects.count(), 2)
        self._assert_unrelated_objects_intact()

        # Second transient failure increments attempts cleanly without losing queue rows.
        with (
            patch.object(self.documents, "delete", side_effect=flaky_doc_delete),
            patch.object(self.private, "delete", side_effect=flaky_priv_delete),
        ):
            second_drain = drain_object_deletions()
        self.assertEqual(second_drain, {"deleted": 0, "failed": 2})
        doc_row.refresh_from_db()
        priv_row.refresh_from_db()
        self.assertEqual((doc_row.attempts, priv_row.attempts), (2, 2))
        self._assert_unrelated_objects_intact()

        # Storage recovers -> cleanup() drains both queued rows cleanly.
        counts = cleanup()
        self.assertEqual(counts["objects_deleted"], 2)
        self.assertEqual(counts["object_errors"], 0)
        self.assertFalse(ObjectDeletion.objects.exists())
        self.assertFalse(self.documents.exists(fail_doc_key))
        self.assertFalse(self.private.exists(fail_priv_key))
        self._assert_unrelated_objects_intact()

    @override_settings(API_THROTTLE_RATES={"account_delete": "1000/hour"})
    def test_account_deletion_transient_failure_retry_never_deletes_other_users_objects(self):
        # Seed User A and User B with DB rows matching their storage objects.
        pdf_a_key = f"userspace/{self.user_a.id}/delete-me.pdf"
        self.documents.put(pdf_a_key, b"%PDF-delete-a", "application/pdf")
        File.objects.create(
            user_id=self.user_a.id,
            path=f"memory://bucket.com/{pdf_a_key}",
            name="delete-me.pdf",
            size=13.0,
        )
        shot_a_key = f"sync/{self.user_a.id}/screenshots/{uuid.uuid4()}"
        self.private.put(shot_a_key, b"jpeg-delete-a", "image/jpeg")
        Screenshot.objects.create(
            user=self.user_a,
            client_id=uuid.uuid4(),
            content_id="v",
            created_at=now(),
            client_updated_at=now(),
            status=Screenshot.STATUS_COMMITTED,
            storage_key=shot_a_key,
            size_bytes=13,
        )

        File.objects.create(
            user_id=self.user_b.id,
            path=f"memory://bucket.com/{self.live_doc_b_key}",
            name="live-b.pdf",
            size=float(len(self.live_doc_b_bytes)),
        )
        Screenshot.objects.create(
            user=self.user_b,
            client_id=uuid.uuid4(),
            content_id="v",
            created_at=now(),
            client_updated_at=now(),
            status=Screenshot.STATUS_COMMITTED,
            storage_key=self.live_priv_b_key,
            size_bytes=len(self.live_priv_b_bytes),
        )

        client_a = APIClient()
        client_a.force_authenticate(user=self.user_a)

        with (
            patch.object(self.documents, "delete", side_effect=RuntimeError("docs down")),
            patch.object(self.private, "delete", side_effect=RuntimeError("priv down")),
            self.captureOnCommitCallbacks(execute=True),
        ):
            resp = client_a.post(reverse("delete-account"), {"password": PASSWORD}, format="json")

        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(ObjectDeletion.objects.count(), 2)
        self.assertTrue(self.documents.exists(pdf_a_key))
        self.assertTrue(self.private.exists(shot_a_key))
        self.assertTrue(self.documents.exists(self.live_doc_b_key))
        self.assertTrue(self.private.exists(self.live_priv_b_key))

        # Storage recovers -> cleanup_sync drains User A's keys and preserves User B's keys & rows.
        call_command("cleanup_sync", stdout=StringIO())
        self.assertFalse(ObjectDeletion.objects.exists())
        self.assertFalse(self.documents.exists(pdf_a_key))
        self.assertFalse(self.private.exists(shot_a_key))
        self.assertTrue(self.documents.exists(self.live_doc_b_key))
        self.assertEqual(self.documents.objects[self.live_doc_b_key][0], self.live_doc_b_bytes)
        self.assertTrue(self.private.exists(self.live_priv_b_key))
        self.assertEqual(self.private.objects[self.live_priv_b_key][0], self.live_priv_b_bytes)
        self.assertEqual(File.objects.filter(user_id=self.user_b.id).count(), 1)
        self.assertEqual(Screenshot.objects.filter(user=self.user_b).count(), 1)


class PartialFolderAndFileDeletionRetryTests(APITestCase):
    def setUp(self):
        self.documents = get_storage()
        self.private = get_private_storage()
        self.documents.clear()
        self.private.clear()

        self.user_a = make_user("alice-folder@example.test", "Alice")
        self.user_b = make_user("bob-folder@example.test", "Bob")
        self.client_a = APIClient()
        self.client_a.force_authenticate(user=self.user_a)

        # Unrelated data belonging to User A (other folder + unfiled + private screenshot) and User B.
        self.other_folder_a = Folder.objects.create(name="Keep Folder", user_id=self.user_a.id)
        self.keep_key_a = f"userspace/{self.user_a.id}/keep.pdf"
        self.keep_bytes_a = b"%PDF-keep-alice"
        self.keep_file_a = File.objects.create(
            user_id=self.user_a.id,
            folder_id=self.other_folder_a.id,
            name="keep.pdf",
            path=self.documents.upload(self.keep_key_a, self.keep_bytes_a, "application/pdf"),
            size=float(len(self.keep_bytes_a)),
        )
        self.unfiled_key_a = f"userspace/{self.user_a.id}/unfiled.pdf"
        self.unfiled_bytes_a = b"%PDF-unfiled-alice"
        self.unfiled_file_a = File.objects.create(
            user_id=self.user_a.id,
            name="unfiled.pdf",
            path=self.documents.upload(self.unfiled_key_a, self.unfiled_bytes_a, "application/pdf"),
            size=float(len(self.unfiled_bytes_a)),
        )
        self.priv_key_a = f"sync/{self.user_a.id}/screenshots/{uuid.uuid4()}"
        self.priv_bytes_a = b"jpeg-alice"
        self.private.put(self.priv_key_a, self.priv_bytes_a, "image/jpeg")

        self.folder_b = Folder.objects.create(name="Bob Folder", user_id=self.user_b.id)
        self.key_b = f"userspace/{self.user_b.id}/bob.pdf"
        self.bytes_b = b"%PDF-bob"
        self.file_b = File.objects.create(
            user_id=self.user_b.id,
            folder_id=self.folder_b.id,
            name="bob.pdf",
            path=self.documents.upload(self.key_b, self.bytes_b, "application/pdf"),
            size=float(len(self.bytes_b)),
        )
        self.priv_key_b = f"sync/{self.user_b.id}/screenshots/{uuid.uuid4()}"
        self.priv_bytes_b = b"jpeg-bob"
        self.private.put(self.priv_key_b, self.priv_bytes_b, "image/jpeg")

    def _assert_unrelated_data_intact(self):
        self.assertTrue(Folder.objects.filter(id=self.other_folder_a.id).exists())
        self.assertTrue(File.objects.filter(id=self.keep_file_a.id).exists())
        self.assertTrue(File.objects.filter(id=self.unfiled_file_a.id).exists())
        self.assertEqual(self.documents.objects[self.keep_key_a][0], self.keep_bytes_a)
        self.assertEqual(self.documents.objects[self.unfiled_key_a][0], self.unfiled_bytes_a)
        self.assertEqual(self.private.objects[self.priv_key_a][0], self.priv_bytes_a)

        self.assertTrue(Folder.objects.filter(id=self.folder_b.id).exists())
        self.assertTrue(File.objects.filter(id=self.file_b.id).exists())
        self.assertEqual(self.documents.objects[self.key_b][0], self.bytes_b)
        self.assertEqual(self.private.objects[self.priv_key_b][0], self.priv_bytes_b)

    def test_partial_folder_delete_preserves_failed_file_and_folder_then_retry_completes(self):
        target_folder = Folder.objects.create(name="Target Folder", user_id=self.user_a.id)
        ok_key = f"userspace/{self.user_a.id}/ok.pdf"
        flaky_key = f"userspace/{self.user_a.id}/flaky.pdf"
        ok_file = File.objects.create(
            user_id=self.user_a.id,
            folder_id=target_folder.id,
            name="ok.pdf",
            path=self.documents.upload(ok_key, b"%PDF-ok", "application/pdf"),
            size=7.0,
        )
        flaky_file = File.objects.create(
            user_id=self.user_a.id,
            folder_id=target_folder.id,
            name="flaky.pdf",
            path=self.documents.upload(flaky_key, b"%PDF-flaky", "application/pdf"),
            size=10.0,
        )

        real_delete = self.documents.delete

        def fail_one_key(key):
            if key == flaky_key:
                raise RuntimeError("transient S3 error")
            return real_delete(key)

        with patch.object(self.documents, "delete", side_effect=fail_one_key):
            resp1 = self.client_a.delete(
                reverse("folders"), {"folder_id": str(target_folder.id)}, format="json"
            )

        self.assertEqual(resp1.status_code, status.HTTP_207_MULTI_STATUS)
        body1 = resp1.json()
        self.assertFalse(body1["success"])
        self.assertEqual(body1["files_deleted"], 1)
        self.assertEqual(body1["files_remaining"], 1)
        self.assertEqual(len(body1["s3_errors"]), 1)

        # ok_file is gone; flaky_file AND target_folder MUST still exist intact!
        self.assertFalse(File.objects.filter(id=ok_file.id).exists())
        self.assertFalse(self.documents.exists(ok_key))
        self.assertTrue(File.objects.filter(id=flaky_file.id).exists())
        self.assertTrue(self.documents.exists(flaky_key))
        self.assertTrue(Folder.objects.filter(id=target_folder.id).exists())
        self._assert_unrelated_data_intact()

        # Once storage recovers, retrying the folder delete removes the remaining file and folder.
        resp2 = self.client_a.delete(
            reverse("folders"), {"folder_id": str(target_folder.id)}, format="json"
        )
        self.assertEqual(resp2.status_code, status.HTTP_200_OK)
        self.assertTrue(resp2.json()["success"])
        self.assertFalse(File.objects.filter(id=flaky_file.id).exists())
        self.assertFalse(self.documents.exists(flaky_key))
        self.assertFalse(Folder.objects.filter(id=target_folder.id).exists())
        self._assert_unrelated_data_intact()

    def test_partial_folder_delete_two_of_three_succeed_reports_one_remaining(self):
        target_folder = Folder.objects.create(name="Three Files", user_id=self.user_a.id)
        keys = [f"userspace/{self.user_a.id}/f{i}.pdf" for i in range(3)]
        files = [
            File.objects.create(
                user_id=self.user_a.id,
                folder_id=target_folder.id,
                name=f"f{i}.pdf",
                path=self.documents.upload(keys[i], b"%PDF-x", "application/pdf"),
                size=6.0,
            )
            for i in range(3)
        ]

        real_delete = self.documents.delete

        def fail_third(key):
            if key == keys[2]:
                raise RuntimeError("transient S3 error")
            return real_delete(key)

        with patch.object(self.documents, "delete", side_effect=fail_third):
            resp = self.client_a.delete(
                reverse("folders"), {"folder_id": str(target_folder.id)}, format="json"
            )

        self.assertEqual(resp.status_code, status.HTTP_207_MULTI_STATUS)
        body = resp.json()
        self.assertFalse(body["success"])
        self.assertEqual(body["files_deleted"], 2)
        self.assertEqual(body["files_remaining"], 1)
        self.assertTrue(Folder.objects.filter(id=target_folder.id).exists())
        self.assertTrue(File.objects.filter(id=files[2].id).exists())
        self._assert_unrelated_data_intact()

    def test_single_file_delete_transient_failure_preserves_row_and_retries(self):
        target_key = f"userspace/{self.user_a.id}/single-flaky.pdf"
        target_file = File.objects.create(
            user_id=self.user_a.id,
            name="single-flaky.pdf",
            path=self.documents.upload(target_key, b"%PDF-single", "application/pdf"),
            size=11.0,
        )

        with patch.object(self.documents, "delete", side_effect=RuntimeError("S3 unavailable")):
            resp1 = self.client_a.delete(
                reverse("files"), {"file_id": str(target_file.id)}, format="json"
            )
        self.assertEqual(resp1.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertTrue(File.objects.filter(id=target_file.id).exists())
        self.assertTrue(self.documents.exists(target_key))
        self._assert_unrelated_data_intact()

        resp2 = self.client_a.delete(
            reverse("files"), {"file_id": str(target_file.id)}, format="json"
        )
        self.assertEqual(resp2.status_code, status.HTTP_200_OK)
        self.assertFalse(File.objects.filter(id=target_file.id).exists())
        self.assertFalse(self.documents.exists(target_key))
        self._assert_unrelated_data_intact()

    def test_rejected_pdf_cleanup_failure_queues_object_deletion_and_retries_safely(self):
        from files.views import _cleanup_rejected_pdf

        orphan_key = f"userspace/{self.user_a.id}/rejected-orphan.pdf"
        self.documents.put(orphan_key, b"%PDF-orphan", "application/pdf")

        with patch.object(self.documents, "delete", side_effect=RuntimeError("S3 delete failed")):
            _cleanup_rejected_pdf(orphan_key)

        queued = ObjectDeletion.objects.get(key=orphan_key)
        self.assertEqual((queued.storage, queued.attempts), (ObjectDeletion.STORAGE_DOCUMENTS, 1))
        self.assertIn("S3 delete failed", queued.last_error)
        self.assertTrue(self.documents.exists(orphan_key))
        self._assert_unrelated_data_intact()

        counts = cleanup()
        self.assertEqual(counts["objects_deleted"], 1)
        self.assertEqual(counts["object_errors"], 0)
        self.assertFalse(self.documents.exists(orphan_key))
        self.assertFalse(ObjectDeletion.objects.exists())
        self._assert_unrelated_data_intact()

    def _post_pdf(self, name: str):
        upload = BytesIO(b"%PDF-1.4\n" + b"x" * 64)
        upload.name = name
        upload.content_type = "application/pdf"
        return self.client_a.post(reverse("files"), {"file": upload}, format="multipart")

    def test_storage_upload_failure_hides_internal_error_from_client(self):
        secret = "bucket clipinsights-private-prod denied for AKIA-internal"
        with patch.object(self.documents, "upload", side_effect=RuntimeError(secret)):
            resp = self._post_pdf("storage-fails.pdf")

        self.assertEqual(resp.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertEqual(resp.json(), {"error": "Upload failed. Please try again."})
        self.assertNotIn(secret, resp.content.decode())
        self.assertFalse(File.objects.filter(name="storage-fails.pdf").exists())
        self._assert_unrelated_data_intact()

    def test_database_commit_failure_hides_internal_error_and_removes_object(self):
        secret = 'relation "files_file" violates constraint files_file_internal_idx'
        before = set(self.documents.objects)
        with patch.object(File.objects, "create", side_effect=DatabaseError(secret)):
            resp = self._post_pdf("db-fails.pdf")

        self.assertEqual(resp.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertEqual(resp.json(), {"error": "Upload failed. Please try again."})
        self.assertNotIn(secret, resp.content.decode())
        self.assertFalse(File.objects.filter(name="db-fails.pdf").exists())
        # The uploaded object was removed again, not left orphaned or queued.
        self.assertEqual(set(self.documents.objects), before)
        self.assertFalse(ObjectDeletion.objects.exists())
        self._assert_unrelated_data_intact()
