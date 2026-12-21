"""Deterministic concurrency tests for combined PDF + screenshot storage quota.

Uses APITransactionTestCase with serialized_rollback=True and real threads
synchronized via threading.Barrier / threading.Event (no time.sleep) against
the isolated CockroachDB test container.
"""
import threading
import uuid
from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connections
from django.urls import reverse
from django.utils.timezone import now
from rest_framework.test import APIClient, APITransactionTestCase

from files.models import File
from files.utils import storage_info
from integrations.registry import get_private_storage, get_storage
from plans.models import Plan, UserPlan
from sync.models import Screenshot
from sync.serializers import to_millis
from sync.services import pending_reserved_bytes

User = get_user_model()
VIDEO_URL = "https://www.youtube.com/watch?v=racevideo1"


def make_pro_user(email: str):
    user = User.objects.create_user(email=email, name="Race User", password="pass12345")
    user.is_active = True
    user.is_verified = True
    user.save(update_fields=["is_active", "is_verified"])
    UserPlan.objects.filter(user=user).update(plan=Plan.objects.get(slug=Plan.PRO))
    return User.objects.get(pk=user.pk)


def post_pdf(client: APIClient, size_bytes: int, name: str = "race.pdf"):
    upload = BytesIO(b"%PDF-1.4\n" + b"x" * (size_bytes - 9))
    upload.name = name
    upload.content_type = "application/pdf"
    return client.post(reverse("files"), {"file": upload}, format="multipart")


def upload_url_body(client_id: uuid.UUID, size_bytes: int) -> dict:
    ts = to_millis(now() - timedelta(seconds=30))
    return {
        "client_id": str(client_id),
        "platform": "youtube",
        "content_id": VIDEO_URL,
        "video_timestamp": 4.0,
        "width": 640,
        "height": 360,
        "created_at": ts,
        "size_bytes": size_bytes,
        "content_type": "image/jpeg",
    }


class CombinedQuotaConcurrencyTests(APITransactionTestCase):
    def _post_teardown(self):
        # CockroachDB cannot defer FK checks during Django's serialized_rollback,
        # so preserve the migration-seeded Plan rows across TransactionTestCase flush.
        saved_plans = list(Plan.objects.values())
        super()._post_teardown()
        if saved_plans:
            Plan.objects.bulk_create([Plan(**row) for row in saved_plans])

    def setUp(self):
        cache.clear()
        self.documents = get_storage()
        self.private = get_private_storage()
        self.documents.clear()
        self.private.clear()
        self.plan = Plan.objects.get(slug=Plan.PRO)
        self.user = make_pro_user(f"race-{uuid.uuid4().hex[:8]}@example.test")
        # Leave exactly 1500 bytes remaining: enough for ONE 1000-byte upload, NOT two.
        self.seed_size = self.plan.storage_limit_bytes - 1500
        self.seed_key = f"userspace/{self.user.id}/seed.pdf"
        self.documents.put(self.seed_key, b"s" * 10, "application/pdf")
        File.objects.create(
            user_id=self.user.id,
            path=f"memory://bucket.com/{self.seed_key}",
            name="seed.pdf",
            size=float(self.seed_size),
        )

    def _run_threads(self, targets):
        errors = []
        results = {}

        def wrapper(name, fn):
            try:
                results[name] = fn()
            except BaseException as exc:  # pragma: no cover - surfaced in assertion below
                errors.append((name, exc))
            finally:
                connections.close_all()

        threads = [
            threading.Thread(target=wrapper, args=(name, fn), name=f"race-{name}")
            for name, fn in targets.items()
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
            self.assertFalse(t.is_alive(), f"Thread {t.name} hung (possible lock held across I/O)")
        self.assertEqual(errors, [], f"Worker thread raised: {errors!r}")
        return results

    def test_pdf_upload_rechecks_quota_after_screenshot_commits_mid_upload(self):
        """Deterministic overlap: screenshot completes upload-url + commit while PDF is mid-S3-upload.

        Also proves the PDF upload path does NOT hold the UserPlan DB lock during
        the S3 upload itself (holding the lock across upload would deadlock the
        Event handshake).
        """
        pdf_in_upload = threading.Event()
        screenshot_done = threading.Event()
        real_upload = self.documents.upload

        def coordinated_upload(key, body, content_type):
            url = real_upload(key, body, content_type)
            pdf_in_upload.set()
            if not screenshot_done.wait(timeout=10):
                raise RuntimeError("Timed out waiting for concurrent screenshot commit")
            return url

        shot_id = uuid.uuid4()

        def pdf_worker():
            client = APIClient()
            client.force_authenticate(user=User.objects.get(pk=self.user.pk))
            return post_pdf(client, 1000, name="concurrent.pdf")

        def screenshot_worker():
            if not pdf_in_upload.wait(timeout=10):
                raise RuntimeError("Timed out waiting for PDF to enter S3 upload")
            try:
                client = APIClient()
                client.force_authenticate(user=User.objects.get(pk=self.user.pk))
                up = client.post(
                    reverse("sync-screenshot-upload-url"),
                    upload_url_body(shot_id, 1000),
                    format="json",
                )
                self.assertEqual(up.status_code, 200, up.content)
                key = Screenshot.objects.get(user=self.user, client_id=shot_id).storage_key
                self.private.put(key, b"j" * 1000, "image/jpeg")
                commit = client.post(
                    reverse("sync-screenshot-commit"), {"client_id": str(shot_id)}, format="json"
                )
                return commit
            finally:
                screenshot_done.set()

        with patch.object(self.documents, "upload", side_effect=coordinated_upload):
            results = self._run_threads({"pdf": pdf_worker, "screenshot": screenshot_worker})

        self.assertEqual(results["screenshot"].status_code, 200, results["screenshot"].content)
        self.assertEqual(results["pdf"].status_code, 429, results["pdf"].content)
        self.assertEqual(results["pdf"].json()["reason"], "storage_limit")

        fresh_user = User.objects.get(pk=self.user.pk)
        info = storage_info(fresh_user)
        self.assertEqual(info["used_space"], self.seed_size + 1000)
        self.assertLessEqual(info["used_space"], self.plan.storage_limit_bytes)
        self.assertEqual(File.objects.filter(user_id=self.user.id).count(), 1)
        # Rejected PDF object must be removed from document storage (no orphan).
        self.assertEqual(set(self.documents.objects.keys()), {self.seed_key})

    def test_barrier_synchronized_pdf_and_screenshot_commit_race(self):
        """Both threads hit their DB quota-check + commit step simultaneously via threading.Barrier."""
        # Prepare a pending screenshot whose bytes are already PUT to private storage.
        shot_id = uuid.uuid4()
        setup_client = APIClient()
        setup_client.force_authenticate(user=User.objects.get(pk=self.user.pk))
        up = setup_client.post(
            reverse("sync-screenshot-upload-url"),
            upload_url_body(shot_id, 1000),
            format="json",
        )
        self.assertEqual(up.status_code, 200, up.content)
        shot_key = Screenshot.objects.get(user=self.user, client_id=shot_id).storage_key
        self.private.put(shot_key, b"j" * 1000, "image/jpeg")

        barrier = threading.Barrier(2, timeout=10)
        real_upload = self.documents.upload
        real_object_size = self.private.object_size

        def barrier_upload(key, body, content_type):
            url = real_upload(key, body, content_type)
            barrier.wait()
            return url

        def barrier_object_size(key):
            size = real_object_size(key)
            barrier.wait()
            return size

        def pdf_worker():
            client = APIClient()
            client.force_authenticate(user=User.objects.get(pk=self.user.pk))
            return post_pdf(client, 1000, name="barrier.pdf")

        def commit_worker():
            client = APIClient()
            client.force_authenticate(user=User.objects.get(pk=self.user.pk))
            return client.post(
                reverse("sync-screenshot-commit"), {"client_id": str(shot_id)}, format="json"
            )

        with (
            patch.object(self.documents, "upload", side_effect=barrier_upload),
            patch.object(self.private, "object_size", side_effect=barrier_object_size),
        ):
            results = self._run_threads({"pdf": pdf_worker, "commit": commit_worker})

        statuses = sorted([results["pdf"].status_code, results["commit"].status_code])
        self.assertEqual(statuses, [200, 429], (results["pdf"].content, results["commit"].content))

        loser = results["pdf"] if results["pdf"].status_code == 429 else results["commit"]
        self.assertEqual(loser.json()["reason"], "storage_limit")

        fresh_user = User.objects.get(pk=self.user.pk)
        info = storage_info(fresh_user)
        self.assertEqual(info["used_space"], self.seed_size + 1000)
        self.assertLessEqual(info["used_space"], self.plan.storage_limit_bytes)

        if results["pdf"].status_code == 200:
            self.assertEqual(File.objects.filter(user_id=self.user.id).count(), 2)
            self.assertFalse(self.private.exists(shot_key))
        else:
            self.assertEqual(File.objects.filter(user_id=self.user.id).count(), 1)
            self.assertEqual(set(self.documents.objects.keys()), {self.seed_key})
            self.assertTrue(self.private.exists(shot_key))

    def test_barrier_synchronized_pdf_and_full_screenshot_upload_flow(self):
        """Full end-to-end race: POST /files/ vs upload-url/ + PUT + commit/ starting at the same barrier."""
        barrier = threading.Barrier(2, timeout=10)
        shot_id = uuid.uuid4()

        def pdf_worker():
            client = APIClient()
            client.force_authenticate(user=User.objects.get(pk=self.user.pk))
            barrier.wait()
            return ("pdf", post_pdf(client, 1000, name="e2e.pdf"))

        def screenshot_worker():
            client = APIClient()
            client.force_authenticate(user=User.objects.get(pk=self.user.pk))
            barrier.wait()
            up = client.post(
                reverse("sync-screenshot-upload-url"),
                upload_url_body(shot_id, 1000),
                format="json",
            )
            if up.status_code != 200:
                return ("upload_url", up)
            key = Screenshot.objects.get(user=self.user, client_id=shot_id).storage_key
            self.private.put(key, b"j" * 1000, "image/jpeg")
            commit = client.post(
                reverse("sync-screenshot-commit"), {"client_id": str(shot_id)}, format="json"
            )
            return ("commit", commit)

        results = self._run_threads({"pdf": pdf_worker, "screenshot": screenshot_worker})
        _, pdf_resp = results["pdf"]
        _, shot_resp = results["screenshot"]

        self.assertEqual(
            sorted([pdf_resp.status_code, shot_resp.status_code]),
            [200, 429],
            (pdf_resp.content, shot_resp.content),
        )
        loser = pdf_resp if pdf_resp.status_code == 429 else shot_resp
        self.assertEqual(loser.json()["reason"], "storage_limit")

        fresh_user = User.objects.get(pk=self.user.pk)
        info = storage_info(fresh_user)
        self.assertEqual(info["used_space"], self.seed_size + 1000)
        self.assertLessEqual(info["used_space"], self.plan.storage_limit_bytes)

        if pdf_resp.status_code == 200:
            self.assertEqual(len(self.documents.objects), 2)
            self.assertEqual(len(self.private.objects), 0)
        else:
            self.assertEqual(set(self.documents.objects.keys()), {self.seed_key})
            self.assertEqual(len(self.private.objects), 1)

    def test_concurrent_screenshot_upload_url_reservations_never_oversubscribe(self):
        """Two concurrent upload-url requests for distinct screenshots cannot both reserve the last 1500 bytes."""
        barrier = threading.Barrier(2, timeout=10)
        id1, id2 = uuid.uuid4(), uuid.uuid4()

        def worker(cid):
            client = APIClient()
            client.force_authenticate(user=User.objects.get(pk=self.user.pk))
            barrier.wait()
            return client.post(
                reverse("sync-screenshot-upload-url"),
                upload_url_body(cid, 1000),
                format="json",
            )

        results = self._run_threads({"s1": lambda: worker(id1), "s2": lambda: worker(id2)})
        statuses = sorted([results["s1"].status_code, results["s2"].status_code])
        self.assertEqual(statuses, [200, 429], (results["s1"].content, results["s2"].content))

        loser = results["s1"] if results["s1"].status_code == 429 else results["s2"]
        self.assertEqual(loser.json()["reason"], "storage_limit")

        fresh_user = User.objects.get(pk=self.user.pk)
        self.assertEqual(pending_reserved_bytes(fresh_user), 1000)
        self.assertLessEqual(
            pending_reserved_bytes(fresh_user), storage_info(fresh_user)["remaining_space"]
        )

    def test_concurrent_pdf_uploads_never_exceed_storage_limit(self):
        """Two concurrent PDF uploads synchronized right after S3 upload cannot both commit past the limit."""
        barrier = threading.Barrier(2, timeout=10)
        real_upload = self.documents.upload

        def barrier_upload(key, body, content_type):
            url = real_upload(key, body, content_type)
            barrier.wait()
            return url

        def worker(name):
            client = APIClient()
            client.force_authenticate(user=User.objects.get(pk=self.user.pk))
            return post_pdf(client, 1000, name=name)

        with patch.object(self.documents, "upload", side_effect=barrier_upload):
            results = self._run_threads(
                {"p1": lambda: worker("one.pdf"), "p2": lambda: worker("two.pdf")}
            )

        statuses = sorted([results["p1"].status_code, results["p2"].status_code])
        self.assertEqual(statuses, [200, 429], (results["p1"].content, results["p2"].content))
        loser = results["p1"] if results["p1"].status_code == 429 else results["p2"]
        self.assertEqual(loser.json()["reason"], "storage_limit")

        fresh_user = User.objects.get(pk=self.user.pk)
        info = storage_info(fresh_user)
        self.assertEqual(info["used_space"], self.seed_size + 1000)
        self.assertLessEqual(info["used_space"], self.plan.storage_limit_bytes)
        self.assertEqual(File.objects.filter(user_id=self.user.id).count(), 2)
        self.assertEqual(len(self.documents.objects), 2)  # seed + 1 winner; loser cleaned up
