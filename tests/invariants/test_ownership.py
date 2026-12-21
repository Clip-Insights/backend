"""Two-user ownership separation invariants across files, sync, account, billing and plans.

Seeds two distinct accounts (User A and User B) and verifies that no read,
list, search, rename, move, delete, storage-info, sync, billing, plan, or
account operation by User B can read or mutate User A's database rows, object
storage bytes, or session tokens. Every rejected cross-account attempt asserts
zero unintended DB or storage state changes.
"""
import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.urls import reverse
from django.utils.timezone import now
from io import StringIO
from rest_framework import status
from rest_framework.test import APIClient, APITestCase
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken

from billing.models import Subscription
from files.models import File, Folder
from integrations.registry import get_private_storage, get_storage
from plans.models import MB, Plan, UsageEvent, UserPlan
from sync.models import Insight, Note, ObjectDeletion, Screenshot, SyncState
from sync.serializers import to_millis

User = get_user_model()
VIDEO_URL = "https://www.youtube.com/watch?v=sharedvideo1"
FILES_PREFIXES = ("/api/files", "/api/userspace")


def make_user(email: str, name: str, plan: str = Plan.PRO, password: str = "pass12345"):
    user = User.objects.create_user(email=email, name=name, password=password)
    user.is_active = True
    user.is_verified = True
    user.save(update_fields=["is_active", "is_verified"])
    UserPlan.objects.filter(user=user).update(plan=Plan.objects.get(slug=plan))
    return User.objects.get(pk=user.pk)


def authed_client(user) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def ms(delta_seconds: int = 0) -> int:
    return to_millis(now() + timedelta(seconds=delta_seconds))


class FilesOwnershipSeparationTests(APITestCase):
    """Cross-account ownership checks on both canonical (/api/files) and legacy (/api/userspace) routes."""

    def setUp(self):
        self.documents = get_storage()
        self.private = get_private_storage()
        self.documents.clear()
        self.private.clear()

        self.user_a = make_user("alice@example.test", "Alice", plan=Plan.PRO)
        self.user_b = make_user("bob@example.test", "Bob", plan=Plan.PRO)
        self.client_a = authed_client(self.user_a)
        self.client_b = authed_client(self.user_b)

        self.folder_a = Folder.objects.create(name="Alice Secret Research", user_id=self.user_a.id)
        self.folder_b = Folder.objects.create(name="Bob Public Notes", user_id=self.user_b.id)

        self.key_a = f"userspace/{self.user_a.id}/{uuid.uuid4()}.pdf"
        self.bytes_a = b"%PDF-1.4\nAlice confidential document"
        self.path_a = self.documents.upload(self.key_a, self.bytes_a, "application/pdf")
        self.file_a = File.objects.create(
            user_id=self.user_a.id,
            folder_id=self.folder_a.id,
            name="alice-secret-budget.pdf",
            path=self.path_a,
            size=float(len(self.bytes_a)),
        )

        self.key_b = f"userspace/{self.user_b.id}/{uuid.uuid4()}.pdf"
        self.bytes_b = b"%PDF-1.4\nBob document"
        self.path_b = self.documents.upload(self.key_b, self.bytes_b, "application/pdf")
        self.file_b = File.objects.create(
            user_id=self.user_b.id,
            folder_id=self.folder_b.id,
            name="bob-notes.pdf",
            path=self.path_b,
            size=float(len(self.bytes_b)),
        )

    def _assert_user_a_files_untouched(self):
        self.folder_a.refresh_from_db()
        self.file_a.refresh_from_db()
        self.assertEqual(self.folder_a.name, "Alice Secret Research")
        self.assertEqual(self.file_a.name, "alice-secret-budget.pdf")
        self.assertEqual(self.file_a.folder_id, self.folder_a.id)
        self.assertTrue(self.documents.exists(self.key_a))
        self.assertEqual(self.documents.objects[self.key_a][0], self.bytes_a)
        self.assertEqual(File.objects.filter(user_id=self.user_a.id).count(), 1)
        self.assertEqual(Folder.objects.filter(user_id=self.user_a.id).count(), 1)

    def _assert_user_b_file_untouched(self):
        self.file_b.refresh_from_db()
        self.assertEqual(self.file_b.name, "bob-notes.pdf")
        self.assertEqual(self.file_b.folder_id, self.folder_b.id)
        self.assertTrue(self.documents.exists(self.key_b))
        self.assertEqual(self.documents.objects[self.key_b][0], self.bytes_b)

    def test_list_files_and_folders_never_mix_users(self):
        for prefix in FILES_PREFIXES:
            with self.subTest(prefix=prefix):
                files_resp = self.client_b.get(f"{prefix}/files/")
                self.assertEqual(files_resp.status_code, status.HTTP_200_OK)
                file_ids = [f["id"] for f in files_resp.json()["files"]]
                self.assertEqual(file_ids, [str(self.file_b.id)])
                self.assertNotIn(str(self.file_a.id), file_ids)

                folders_resp = self.client_b.get(f"{prefix}/folders/")
                self.assertEqual(folders_resp.status_code, status.HTTP_200_OK)
                folder_ids = [f["id"] for f in folders_resp.json()]
                self.assertEqual(folder_ids, [str(self.folder_b.id)])
                self.assertNotIn(str(self.folder_a.id), folder_ids)

    def test_patch_file_rejects_renaming_or_moving_other_users_file(self):
        for prefix in FILES_PREFIXES:
            with self.subTest(prefix=prefix):
                resp = self.client_b.patch(
                    f"{prefix}/files/",
                    {
                        "file_id": str(self.file_a.id),
                        "new_name": "hijacked.pdf",
                        "folder_id": str(self.folder_b.id),
                    },
                    format="json",
                )
                self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)
                self._assert_user_a_files_untouched()
                self._assert_user_b_file_untouched()

    def test_patch_file_rejects_moving_own_file_into_other_users_folder(self):
        unknown_folder = str(uuid.uuid4())
        for prefix in FILES_PREFIXES:
            with self.subTest(prefix=prefix):
                resp_other = self.client_b.patch(
                    f"{prefix}/files/",
                    {
                        "file_id": str(self.file_b.id),
                        "new_name": "renamed-while-moving.pdf",
                        "folder_id": str(self.folder_a.id),
                    },
                    format="json",
                )
                self.assertEqual(resp_other.status_code, status.HTTP_404_NOT_FOUND)
                self.assertNotIn(self.folder_a.name, str(resp_other.data))

                # Must match the nonexistent-folder response so folder IDs cannot be probed.
                resp_missing = self.client_b.patch(
                    f"{prefix}/files/",
                    {"file_id": str(self.file_b.id), "folder_id": unknown_folder},
                    format="json",
                )
                self.assertEqual(resp_missing.status_code, status.HTTP_404_NOT_FOUND)
                self.assertEqual(resp_other.json(), resp_missing.json())

                # Neither file_b's folder_id nor its name may have mutated.
                self._assert_user_b_file_untouched()
                self._assert_user_a_files_untouched()

        # Alice's folder stats must remain unaffected even if a legacy DB row referenced her folder_id.
        stray = File.objects.create(
            user_id=self.user_b.id,
            folder_id=self.folder_a.id,
            name="stray.pdf",
            path=f"memory://bucket.com/userspace/{self.user_b.id}/stray.pdf",
            size=9999.0,
        )
        try:
            for prefix in FILES_PREFIXES:
                alice_folders = self.client_a.get(f"{prefix}/folders/").json()
                self.assertEqual(alice_folders[0]["items"], 1)
                self.assertEqual(alice_folders[0]["size"], float(len(self.bytes_a)))
        finally:
            stray.delete()

    def test_move_file_rejects_other_users_file_and_other_users_folder_without_leaking_name(self):
        unknown_folder = str(uuid.uuid4())
        for prefix in FILES_PREFIXES:
            with self.subTest(prefix=prefix):
                # User B tries to move User B's file into User A's folder.
                resp_other_folder = self.client_b.post(
                    f"{prefix}/move-file/",
                    {"file_id": str(self.file_b.id), "new_folder_id": str(self.folder_a.id)},
                    format="json",
                )
                self.assertEqual(resp_other_folder.status_code, status.HTTP_404_NOT_FOUND)
                self.assertNotIn(self.folder_a.name, str(resp_other_folder.data))

                # Same response for nonexistent folder (no existence oracle).
                resp_missing_folder = self.client_b.post(
                    f"{prefix}/move-file/",
                    {"file_id": str(self.file_b.id), "new_folder_id": unknown_folder},
                    format="json",
                )
                self.assertEqual(resp_missing_folder.status_code, status.HTTP_404_NOT_FOUND)
                self.assertEqual(resp_other_folder.json(), resp_missing_folder.json())

                # User B tries to move User A's file into User B's folder.
                resp_other_file = self.client_b.post(
                    f"{prefix}/move-file/",
                    {"file_id": str(self.file_a.id), "new_folder_id": str(self.folder_b.id)},
                    format="json",
                )
                self.assertEqual(resp_other_file.status_code, status.HTTP_404_NOT_FOUND)

                self._assert_user_a_files_untouched()
                self._assert_user_b_file_untouched()

    def test_delete_file_rejects_other_users_file_without_touching_db_or_storage(self):
        for prefix in FILES_PREFIXES:
            with self.subTest(prefix=prefix):
                resp = self.client_b.delete(
                    f"{prefix}/files/", {"file_id": str(self.file_a.id)}, format="json"
                )
                self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)
                self._assert_user_a_files_untouched()

    def test_create_folder_ignores_injected_user_id(self):
        for prefix in FILES_PREFIXES:
            with self.subTest(prefix=prefix):
                resp = self.client_b.post(
                    f"{prefix}/folders/",
                    {"name": f"Spoofed {prefix}", "user_id": str(self.user_a.id)},
                    format="json",
                )
                self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
                created = Folder.objects.get(id=resp.json()["id"])
                self.assertEqual(created.user_id, self.user_b.id)
                self.assertEqual(Folder.objects.filter(user_id=self.user_a.id).count(), 1)

    def test_rename_and_delete_folder_reject_other_users_folder(self):
        for prefix in FILES_PREFIXES:
            with self.subTest(prefix=prefix):
                rename = self.client_b.patch(
                    f"{prefix}/folders/",
                    {"folder_id": str(self.folder_a.id), "new_name": "Pwned"},
                    format="json",
                )
                self.assertEqual(rename.status_code, status.HTTP_404_NOT_FOUND)

                delete = self.client_b.delete(
                    f"{prefix}/folders/", {"folder_id": str(self.folder_a.id)}, format="json"
                )
                self.assertEqual(delete.status_code, status.HTTP_404_NOT_FOUND)

                self._assert_user_a_files_untouched()

    def test_folder_files_and_search_files_never_leak_other_users_data(self):
        for prefix in FILES_PREFIXES:
            with self.subTest(prefix=prefix):
                folder_files = self.client_b.get(
                    f"{prefix}/folder-files/", {"folder_id": str(self.folder_a.id)}
                )
                self.assertEqual(folder_files.status_code, status.HTTP_404_NOT_FOUND)
                self.assertNotIn(self.folder_a.name, str(folder_files.data))
                self.assertNotIn(self.file_a.name, str(folder_files.data))

                search_secret = self.client_b.get(
                    f"{prefix}/search-files/", {"query": "alice-secret"}
                )
                self.assertEqual(search_secret.status_code, status.HTTP_404_NOT_FOUND)

                search_latest = self.client_b.get(
                    f"{prefix}/search-files/", {"keyword": "latest"}
                )
                self.assertEqual(search_latest.status_code, status.HTTP_200_OK)
                returned_ids = [item["id"] for item in search_latest.json()["files"]]
                self.assertEqual(returned_ids, [str(self.file_b.id)])

    def test_storage_info_is_scoped_per_user(self):
        # Give User A a committed screenshot and large file to ensure zero bleed into User B.
        File.objects.create(
            user_id=self.user_a.id,
            path=f"memory://bucket.com/userspace/{self.user_a.id}/big.pdf",
            name="big.pdf",
            size=float(10 * MB),
        )
        Screenshot.objects.create(
            user=self.user_a,
            client_id=uuid.uuid4(),
            content_id=VIDEO_URL,
            created_at=now(),
            client_updated_at=now(),
            status=Screenshot.STATUS_COMMITTED,
            storage_key=f"sync/{self.user_a.id}/screenshots/{uuid.uuid4()}",
            size_bytes=5000,
        )

        for prefix in FILES_PREFIXES:
            with self.subTest(prefix=prefix):
                info_b = self.client_b.get(f"{prefix}/storage-info/").json()
                self.assertEqual(info_b["used_space"], float(len(self.bytes_b)))
                self.assertEqual(
                    info_b["remaining_space"],
                    info_b["allowed_space"] - float(len(self.bytes_b)),
                )


class SyncOwnershipSeparationTests(APITestCase):
    """Cross-account ownership invariants across every /api/sync/ endpoint."""

    def setUp(self):
        self.private = get_private_storage()
        self.private.clear()
        self.user_a = make_user("alice-sync@example.test", "Alice", plan=Plan.PRO)
        self.user_b = make_user("bob-sync@example.test", "Bob", plan=Plan.PRO)
        self.client_a = authed_client(self.user_a)
        self.client_b = authed_client(self.user_b)

        self.note_a_id = uuid.uuid4()
        self.committed_shot_a_id = uuid.uuid4()
        self.pending_shot_a_id = uuid.uuid4()

        # Seed User A's note, summary, keypoints.
        t0 = ms(-120)
        push_resp = self.client_a.post(
            reverse("sync-push"),
            {
                "items": [
                    {
                        "type": "note",
                        "client_id": str(self.note_a_id),
                        "platform": "youtube",
                        "content_id": VIDEO_URL,
                        "text": "Alice private note",
                        "video_timestamp": 10.0,
                        "created_at": t0,
                        "updated_at": t0,
                        "deleted": False,
                    },
                    {
                        "type": "summary",
                        "platform": "youtube",
                        "content_id": VIDEO_URL,
                        "text": "Alice private summary",
                        "updated_at": t0,
                        "deleted": False,
                    },
                    {
                        "type": "keypoints",
                        "platform": "youtube",
                        "content_id": VIDEO_URL,
                        "text": '["Alice secret point"]',
                        "updated_at": t0,
                        "deleted": False,
                    },
                ]
            },
            format="json",
        )
        self.assertEqual(push_resp.status_code, status.HTTP_200_OK)

        # Seed User A's committed screenshot.
        self.committed_bytes_a = b"jpeg-alice-committed-bytes"
        up_resp = self.client_a.post(
            reverse("sync-screenshot-upload-url"),
            {
                "client_id": str(self.committed_shot_a_id),
                "platform": "youtube",
                "content_id": VIDEO_URL,
                "video_timestamp": 5.0,
                "width": 640,
                "height": 360,
                "created_at": t0,
                "size_bytes": len(self.committed_bytes_a),
                "content_type": "image/jpeg",
            },
            format="json",
        )
        self.assertEqual(up_resp.status_code, status.HTTP_200_OK)
        self.committed_key_a = Screenshot.objects.get(
            user=self.user_a, client_id=self.committed_shot_a_id
        ).storage_key
        self.private.put(self.committed_key_a, self.committed_bytes_a, "image/jpeg")
        commit_resp = self.client_a.post(
            reverse("sync-screenshot-commit"),
            {"client_id": str(self.committed_shot_a_id)},
            format="json",
        )
        self.assertEqual(commit_resp.status_code, status.HTTP_200_OK)

        # Seed User A's pending screenshot (bytes already PUT in private bucket).
        self.pending_bytes_a = b"jpeg-alice-pending-bytes"
        pend_resp = self.client_a.post(
            reverse("sync-screenshot-upload-url"),
            {
                "client_id": str(self.pending_shot_a_id),
                "platform": "youtube",
                "content_id": VIDEO_URL,
                "video_timestamp": 9.0,
                "width": 640,
                "height": 360,
                "created_at": t0,
                "size_bytes": len(self.pending_bytes_a),
                "content_type": "image/jpeg",
            },
            format="json",
        )
        self.assertEqual(pend_resp.status_code, status.HTTP_200_OK)
        self.pending_key_a = Screenshot.objects.get(
            user=self.user_a, client_id=self.pending_shot_a_id
        ).storage_key
        self.private.put(self.pending_key_a, self.pending_bytes_a, "image/jpeg")

    def _assert_user_a_sync_state_untouched(self):
        note_a = Note.objects.get(user=self.user_a, client_id=self.note_a_id)
        self.assertEqual(note_a.text, "Alice private note")
        self.assertIsNone(note_a.deleted_at)

        summary_a = Insight.objects.get(
            user=self.user_a, content_id=VIDEO_URL, kind=Insight.KIND_SUMMARY
        )
        self.assertEqual(summary_a.text, "Alice private summary")
        self.assertIsNone(summary_a.deleted_at)

        kp_a = Insight.objects.get(
            user=self.user_a, content_id=VIDEO_URL, kind=Insight.KIND_KEYPOINTS
        )
        self.assertEqual(kp_a.text, '["Alice secret point"]')
        self.assertIsNone(kp_a.deleted_at)

        shot_a = Screenshot.objects.get(user=self.user_a, client_id=self.committed_shot_a_id)
        self.assertEqual(shot_a.status, Screenshot.STATUS_COMMITTED)
        self.assertIsNone(shot_a.deleted_at)
        self.assertEqual(shot_a.storage_key, self.committed_key_a)
        self.assertEqual(shot_a.size_bytes, len(self.committed_bytes_a))
        self.assertTrue(self.private.exists(self.committed_key_a))
        self.assertEqual(self.private.objects[self.committed_key_a][0], self.committed_bytes_a)

        pending_a = Screenshot.objects.get(user=self.user_a, client_id=self.pending_shot_a_id)
        self.assertEqual(pending_a.status, Screenshot.STATUS_PENDING)
        self.assertIsNone(pending_a.deleted_at)
        self.assertEqual(pending_a.storage_key, self.pending_key_a)
        self.assertTrue(self.private.exists(self.pending_key_a))
        self.assertEqual(self.private.objects[self.pending_key_a][0], self.pending_bytes_a)

    def test_status_changes_and_content_are_isolated_per_user(self):
        status_b = self.client_b.get(reverse("sync-status")).json()
        self.assertEqual(status_b["storage"]["screenshot_space"], 0)
        self.assertEqual(status_b["storage"]["used_space"], 0)

        # Even passing User A's cursor to changes/ returns zero items for User B.
        cursor_a = self.client_a.get(reverse("sync-changes")).json()["next_cursor"]
        changes_b = self.client_b.get(reverse("sync-changes")).json()
        self.assertEqual(changes_b["items"], [])
        changes_b_with_cursor = self.client_b.get(
            reverse("sync-changes"), {"since": cursor_a}
        ).json()
        self.assertEqual(changes_b_with_cursor["items"], [])

        # Content lookup on the exact same video returns nothing for User B.
        content_b = self.client_b.get(
            reverse("sync-content"), {"platform": "youtube", "content_id": VIDEO_URL}
        ).json()
        self.assertEqual(content_b["items"], [])

    def test_push_updates_and_tombstones_with_other_users_ids_never_mutate_user_a(self):
        newer = ms(-5)
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client_b.post(
                reverse("sync-push"),
                {
                    "items": [
                        {
                            "type": "note",
                            "client_id": str(self.note_a_id),
                            "platform": "youtube",
                            "content_id": VIDEO_URL,
                            "text": "Bob overwrite attempt",
                            "video_timestamp": 1.0,
                            "created_at": newer,
                            "updated_at": newer,
                            "deleted": False,
                        },
                        {
                            "type": "summary",
                            "platform": "youtube",
                            "content_id": VIDEO_URL,
                            "text": "",
                            "updated_at": newer,
                            "deleted": True,
                        },
                        {
                            "type": "keypoints",
                            "platform": "youtube",
                            "content_id": VIDEO_URL,
                            "text": "",
                            "updated_at": newer,
                            "deleted": True,
                        },
                        {
                            "type": "screenshot",
                            "client_id": str(self.committed_shot_a_id),
                            "platform": "youtube",
                            "content_id": VIDEO_URL,
                            "updated_at": newer,
                            "deleted": True,
                        },
                    ]
                },
                format="json",
            )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        # Also attempt to tombstone User A's note client_id directly.
        tombstone_note_resp = self.client_b.post(
            reverse("sync-push"),
            {
                "items": [
                    {
                        "type": "note",
                        "client_id": str(self.note_a_id),
                        "platform": "youtube",
                        "content_id": VIDEO_URL,
                        "updated_at": ms(-1),
                        "deleted": True,
                    }
                ]
            },
            format="json",
        )
        self.assertEqual(tombstone_note_resp.status_code, status.HTTP_200_OK)

        # User A's rows and private storage bytes must be 100% intact, with no queued deletion for Alice's key.
        self._assert_user_a_sync_state_untouched()
        self.assertFalse(ObjectDeletion.objects.filter(key=self.committed_key_a).exists())

    def test_screenshot_upload_url_commit_and_image_url_are_isolated_per_user(self):
        # User B cannot read User A's committed or pending screenshot image URL.
        for shot_id in (self.committed_shot_a_id, self.pending_shot_a_id):
            resp = self.client_b.get(reverse("sync-screenshot-image-url", args=[shot_id]))
            self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)
            self.assertEqual(resp.json()["reason"], "not_found")
            self.assertNotIn(str(self.user_a.id), str(resp.data))

        # User B cannot commit User A's pending or committed screenshot.
        for shot_id in (self.pending_shot_a_id, self.committed_shot_a_id):
            resp = self.client_b.post(
                reverse("sync-screenshot-commit"), {"client_id": str(shot_id)}, format="json"
            )
            self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)
            self.assertEqual(resp.json()["reason"], "not_found")

        # User B requesting an upload URL with User A's client_id gets a key under User B's namespace.
        resp = self.client_b.post(
            reverse("sync-screenshot-upload-url"),
            {
                "client_id": str(self.committed_shot_a_id),
                "platform": "youtube",
                "content_id": VIDEO_URL,
                "video_timestamp": 2.0,
                "width": 320,
                "height": 240,
                "created_at": ms(-10),
                "size_bytes": 128,
                "content_type": "image/jpeg",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIn(f"sync/{self.user_b.id}/screenshots/{self.committed_shot_a_id}", resp.json()["upload"]["url"])
        self.assertNotIn(str(self.user_a.id), resp.json()["upload"]["url"])

        self._assert_user_a_sync_state_untouched()


class AccountBillingPlansOwnershipTests(APITestCase):
    """Cross-account isolation across account, billing and plans endpoints."""

    def setUp(self):
        call_command("setup_billing", stdout=StringIO())
        self.user_a = make_user("alice-acct@example.test", "Alice", plan=Plan.PRO)
        self.user_b = make_user("bob-acct@example.test", "Bob", plan=Plan.FREE)
        self.client_a = authed_client(self.user_a)
        self.client_b = authed_client(self.user_b)

        self.sub_a = Subscription.objects.create(
            user=self.user_a,
            plan=Plan.objects.get(slug=Plan.PRO),
            paddle_subscription_id="sub_alice_123",
            paddle_customer_id="ctm_alice_123",
            status="active",
            billing_cycle="monthly",
            current_period_end=now() + timedelta(days=30),
        )
        UsageEvent.objects.create(user=self.user_a, kind=UsageEvent.KIND_SUMMARY)
        UsageEvent.objects.create(user=self.user_a, kind=UsageEvent.KIND_CHAT)

    def test_profile_password_and_logout_cannot_affect_other_user(self):
        # User B reading profile gets strictly User B's identity.
        get_resp = self.client_b.get(reverse("profile"))
        self.assertEqual(get_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(get_resp.json()["id"], str(self.user_b.id))
        self.assertEqual(get_resp.json()["email"], self.user_b.email)

        # User B patching profile with User A's id/email never touches User A.
        resp = self.client_b.patch(
            reverse("profile"),
            {"id": str(self.user_a.id), "email": self.user_a.email, "name": "Bob Updated"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.user_a.refresh_from_db()
        self.user_b.refresh_from_db()
        self.assertEqual(self.user_a.name, "Alice")
        self.assertEqual(self.user_b.email, "bob-acct@example.test")
        self.assertEqual(self.user_b.name, "Bob Updated")

        # User B changing password only updates User B, never User A.
        pw_resp = self.client_b.post(
            reverse("change-password"), {"password": "bob-new-password-99"}, format="json"
        )
        self.assertEqual(pw_resp.status_code, status.HTTP_200_OK)
        self.user_a.refresh_from_db()
        self.user_b.refresh_from_db()
        self.assertTrue(self.user_a.check_password("pass12345"))
        self.assertTrue(self.user_b.check_password("bob-new-password-99"))

        # User B attempting to blacklist User A's refresh token must be rejected.
        refresh_a = RefreshToken.for_user(self.user_a)
        logout_resp = self.client_b.post(
            reverse("logout"), {"refresh": str(refresh_a)}, format="json"
        )
        self.assertEqual(logout_resp.status_code, status.HTTP_400_BAD_REQUEST)
        token_row = OutstandingToken.objects.get(jti=refresh_a["jti"])
        self.assertFalse(BlacklistedToken.objects.filter(token=token_row).exists())

    def test_billing_subscription_checkout_and_cancel_are_scoped_to_caller(self):
        sub_b = self.client_b.get(reverse("billing-subscription"))
        self.assertEqual(sub_b.status_code, status.HTTP_200_OK)
        self.assertIsNone(sub_b.json()["subscription"])

        checkout_b = self.client_b.post(
            reverse("billing-checkout"),
            {"plan_code": "pro", "billing_cycle": "monthly", "user_id": str(self.user_a.id)},
            format="json",
        )
        self.assertEqual(checkout_b.status_code, status.HTTP_200_OK)
        self.assertEqual(checkout_b.json()["user_id"], str(self.user_b.id))
        self.assertEqual(checkout_b.json()["email"], self.user_b.email)

        payment_mock = MagicMock()
        with patch("billing.views.get_payment", return_value=payment_mock):
            cancel_b = self.client_b.post(
                reverse("billing-cancel"),
                {"paddle_subscription_id": self.sub_a.paddle_subscription_id},
                format="json",
            )
        self.assertEqual(cancel_b.status_code, status.HTTP_400_BAD_REQUEST)
        payment_mock.cancel_subscription.assert_not_called()
        self.sub_a.refresh_from_db()
        self.assertFalse(self.sub_a.cancel_at_period_end)
        self.assertEqual(self.sub_a.status, "active")

    def test_plans_me_does_not_leak_other_users_plan_or_usage(self):
        me_b = self.client_b.get(reverse("my-plan"))
        self.assertEqual(me_b.status_code, status.HTTP_200_OK)
        body_b = me_b.json()
        self.assertEqual(body_b["plan"]["slug"], Plan.FREE)
        self.assertEqual(body_b["usage"]["summary"]["used"], 0)
        self.assertEqual(body_b["usage"]["chat"]["used"], 0)
        self.assertIsNone(body_b["usage"]["summary"]["resets_at"])
        self.assertIsNone(body_b["usage"]["chat"]["resets_at"])
