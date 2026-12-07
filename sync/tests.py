"""Tests for paid-plan sync: gating, LWW, tombstones, caps, quota, uploads, pull.

Object storage is the in-memory provider (conftest forces STORAGE_PROVIDER=
memory); tests simulate the client's direct PUT with `storage.put()`.
"""
import uuid
from datetime import timedelta
from io import StringIO

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from django.utils.timezone import now
from rest_framework import status
from rest_framework.test import APITestCase

from files.models import File
from files.utils import storage_info
from integrations.registry import get_private_storage
from plans import services as plan_services
from plans.models import MB, Plan, UserPlan
from sync.models import Insight, Note, ObjectDeletion, Screenshot, SyncState
from sync.serializers import to_millis
from sync.services import FEED_SETTLE, PENDING_UPLOAD_GRACE, TOMBSTONE_RETENTION, encode_cursor

User = get_user_model()
VIDEO = "https://www.youtube.com/watch?v=abc123"
OTHER_VIDEO = "https://www.youtube.com/watch?v=xyz789"


def make_user(email="user@test.com", plan=Plan.PRO):
    user = User.objects.create_user(email=email, name="Test User", password="pass12345")
    UserPlan.objects.filter(user=user).update(plan=Plan.objects.get(slug=plan))
    return User.objects.get(pk=user.pk)  # fresh instance: no cached user_plan


def ms(delta_seconds=0):
    return to_millis(now() + timedelta(seconds=delta_seconds))


def note_item(client_id=None, text="hello", updated=None, deleted=False, content_id=VIDEO, **extra):
    updated = ms(-60) if updated is None else updated
    return {
        "type": "note",
        "client_id": str(client_id or uuid.uuid4()),
        "platform": "youtube",
        "content_id": content_id,
        "text": text,
        "video_timestamp": 12.5,
        "created_at": updated,
        "updated_at": updated,
        "deleted": deleted,
        **extra,
    }


class SyncTestCase(APITestCase):
    plan = Plan.PRO

    def setUp(self):
        cache.clear()  # throttle counters
        self.storage = get_private_storage()
        self.storage.clear()
        self.user = make_user(plan=self.plan)
        self.client.force_authenticate(user=self.user)

    def push(self, *items):
        return self.client.post(reverse("sync-push"), {"items": list(items)}, format="json")

    def push_one(self, item):
        response = self.push(item)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        return response.json()["results"][0]

    def changes(self, since=None, limit=None):
        params = {}
        if since is not None:
            params["since"] = since
        if limit is not None:
            params["limit"] = limit
        return self.client.get(reverse("sync-changes"), params)

    def upload_request(self, client_id=None, size=1000, content_id=VIDEO, **extra):
        body = {
            "client_id": str(client_id or uuid.uuid4()),
            "platform": "youtube",
            "content_id": content_id,
            "video_timestamp": 3.0,
            "width": 640,
            "height": 360,
            "created_at": ms(-60),
            "size_bytes": size,
            "content_type": "image/jpeg",
            **extra,
        }
        return self.client.post(reverse("sync-screenshot-upload-url"), body, format="json")

    def commit(self, client_id):
        return self.client.post(reverse("sync-screenshot-commit"), {"client_id": str(client_id)}, format="json")

    def upload_screenshot(self, size=1000, content_id=VIDEO):
        client_id = uuid.uuid4()
        response = self.upload_request(client_id, size=size, content_id=content_id)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.storage.put(Screenshot.objects.get(client_id=client_id).storage_key, b"x" * size, "image/jpeg")
        response = self.commit(client_id)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        return client_id


# --------------------------------------------------------------------------- #
# Plan gating
# --------------------------------------------------------------------------- #
class GatingTests(SyncTestCase):
    def test_unauthenticated_is_rejected(self):
        self.client.force_authenticate(user=None)
        self.assertEqual(self.push(note_item()).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self.changes().status_code, status.HTTP_401_UNAUTHORIZED)

    def test_paid_plans_are_enabled(self):
        for slug in (Plan.PRO, Plan.PREMIUM):
            user = make_user(f"{slug}@test.com", plan=slug)
            self.client.force_authenticate(user=user)
            body = self.client.get(reverse("sync-status")).json()
            self.assertEqual(body["mode"], "enabled")
            self.assertEqual(body["plan"], slug)

    def test_free_user_without_data_is_refused_everywhere(self):
        self.client.force_authenticate(user=make_user("free@test.com", plan=Plan.FREE))
        self.assertEqual(self.client.get(reverse("sync-status")).json()["mode"], "unavailable")
        for response in (
            self.push(note_item()),
            self.changes(),
            self.upload_request(),
            self.client.get(reverse("sync-content"), {"content_id": VIDEO}),
        ):
            self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
            body = response.json()
            self.assertEqual(body["reason"], "sync_not_available")
            self.assertEqual(body["cta"], "upgrade")
            self.assertIn("message", body)
        self.assertFalse(Note.objects.exists())

    def test_downgraded_user_keeps_read_only_access(self):
        client_id = uuid.uuid4()
        self.push_one(note_item(client_id, text="kept"))
        UserPlan.objects.filter(user=self.user).update(plan=Plan.objects.get(slug=Plan.FREE))
        self.client.force_authenticate(user=User.objects.get(pk=self.user.pk))

        self.assertEqual(self.client.get(reverse("sync-status")).json()["mode"], "read_only")
        items = self.changes().json()["items"]
        self.assertEqual([item["text"] for item in items], ["kept"])

        edit = self.push_one(note_item(client_id, text="edited", updated=ms(-1)))
        self.assertEqual((edit["status"], edit["reason"]), ("rejected", "sync_read_only"))
        self.assertEqual(self.upload_request().json()["reason"], "sync_read_only")

        # Deleting retained data is still allowed.
        delete = self.push_one(note_item(client_id, updated=ms(-1), deleted=True))
        self.assertEqual(delete["status"], "applied")
        self.assertEqual(self.client.get(reverse("sync-status")).json()["mode"], "unavailable")


# --------------------------------------------------------------------------- #
# Notes: LWW, idempotency, tombstones, caps
# --------------------------------------------------------------------------- #
class NotePushTests(SyncTestCase):
    def test_create_round_trips_fields(self):
        item = note_item(text="first")
        result = self.push_one(item)
        self.assertEqual(result["status"], "applied")
        for field in ("client_id", "content_id", "text", "video_timestamp", "created_at", "updated_at"):
            self.assertEqual(result["item"][field], item[field])
        self.assertFalse(result["item"]["deleted"])

    def test_retry_is_unchanged_and_creates_no_duplicate(self):
        item = note_item()
        self.push_one(item)
        self.assertEqual(self.push_one(item)["status"], "unchanged")
        self.assertEqual(Note.objects.count(), 1)

    def test_last_write_wins(self):
        client_id = uuid.uuid4()
        self.push_one(note_item(client_id, text="v2", updated=ms(-10)))

        stale = self.push_one(note_item(client_id, text="v1", updated=ms(-20)))
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(stale["item"]["text"], "v2")  # client adopts the server copy

        newer = self.push_one(note_item(client_id, text="v3", updated=ms(-5)))
        self.assertEqual(newer["status"], "applied")
        self.assertEqual(Note.objects.get(client_id=client_id).text, "v3")

    def test_delete_leaves_tombstone_and_beats_older_writes(self):
        client_id = uuid.uuid4()
        self.push_one(note_item(client_id, text="secret", updated=ms(-30)))
        deleted = self.push_one(note_item(client_id, updated=ms(-20), deleted=True))
        self.assertEqual(deleted["status"], "applied")
        self.assertTrue(deleted["item"]["deleted"])
        self.assertEqual(Note.objects.get(client_id=client_id).text, "")

        late_edit = self.push_one(note_item(client_id, text="old edit", updated=ms(-25)))
        self.assertEqual(late_edit["status"], "stale")
        self.assertTrue(late_edit["item"]["deleted"])

    def test_newer_write_revives_deleted_note(self):
        client_id = uuid.uuid4()
        self.push_one(note_item(client_id, updated=ms(-30)))
        self.push_one(note_item(client_id, updated=ms(-20), deleted=True))
        revived = self.push_one(note_item(client_id, text="back", updated=ms(-10)))
        self.assertEqual(revived["status"], "applied")
        self.assertFalse(revived["item"]["deleted"])

    def test_delete_of_unknown_note_records_tombstone(self):
        client_id = uuid.uuid4()
        self.assertEqual(self.push_one(note_item(client_id, updated=ms(-10), deleted=True))["status"], "applied")
        self.assertEqual(self.push_one(note_item(client_id, updated=ms(-20)))["status"], "stale")

    def test_note_length_cap_from_plan(self):
        plan = Plan.objects.get(slug=Plan.PRO)
        result = self.push_one(note_item(text="x" * (plan.max_note_chars + 1)))
        self.assertEqual((result["status"], result["reason"]), ("rejected", "note_too_long"))

    def test_notes_per_video_cap_from_plan(self):
        Plan.objects.filter(slug=Plan.PRO).update(max_notes_per_video=2)
        self.client.force_authenticate(user=User.objects.get(pk=self.user.pk))
        self.push_one(note_item())
        deleted_id = uuid.uuid4()
        self.push_one(note_item(deleted_id))
        third = self.push_one(note_item())
        self.assertEqual((third["status"], third["reason"]), ("rejected", "notes_per_video_limit"))
        # Other content has its own allowance, and tombstones free a slot.
        self.assertEqual(self.push_one(note_item(content_id=OTHER_VIDEO))["status"], "applied")
        self.push_one(note_item(deleted_id, updated=ms(-1), deleted=True))
        self.assertEqual(self.push_one(note_item())["status"], "applied")

    def test_future_updated_at_is_rejected(self):
        result = self.push_one(note_item(updated=ms(3600)))
        self.assertEqual((result["status"], result["reason"]), ("rejected", "invalid"))
        self.assertIn("updated_at", result["errors"])

    def test_bad_items_do_not_block_the_batch(self):
        response = self.push({"type": "video"}, note_item(), note_item(client_id="not-a-uuid"))
        statuses = [(r["status"], r.get("reason")) for r in response.json()["results"]]
        self.assertEqual(statuses, [("rejected", "invalid"), ("applied", None), ("rejected", "invalid")])

    def test_batch_size_is_limited(self):
        response = self.push(*[note_item() for _ in range(101)])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_note_cannot_move_to_other_content(self):
        client_id = uuid.uuid4()
        self.push_one(note_item(client_id, updated=ms(-10)))
        moved = self.push_one(note_item(client_id, updated=ms(-5), content_id=OTHER_VIDEO))
        self.assertEqual((moved["status"], moved["reason"]), ("rejected", "content_mismatch"))

    def test_client_ids_are_scoped_per_user(self):
        client_id = uuid.uuid4()
        self.push_one(note_item(client_id, text="mine"))
        self.client.force_authenticate(user=make_user("other@test.com"))
        self.assertEqual(self.push_one(note_item(client_id, text="theirs"))["status"], "applied")
        self.assertEqual(self.changes().json()["items"][0]["text"], "theirs")
        self.assertEqual(Note.objects.filter(client_id=client_id).count(), 2)


class InsightPushTests(SyncTestCase):
    def insight(self, kind="summary", text="sum", updated=None, deleted=False):
        return {
            "type": kind,
            "content_id": VIDEO,
            "text": text,
            "updated_at": ms(-60) if updated is None else updated,
            "deleted": deleted,
        }

    def test_one_row_per_content_and_kind(self):
        self.push_one(self.insight("summary", "device A", updated=ms(-30)))
        self.push_one(self.insight("keypoints", '["a","b"]', updated=ms(-30)))
        result = self.push_one(self.insight("summary", "device B", updated=ms(-20)))
        self.assertEqual(result["status"], "applied")
        self.assertIsNone(result["client_id"])
        self.assertEqual(Insight.objects.count(), 2)
        self.assertEqual(Insight.objects.get(kind="summary").text, "device B")

    def test_cleared_summary_can_be_regenerated(self):
        self.push_one(self.insight(updated=ms(-30)))
        self.assertTrue(self.push_one(self.insight(updated=ms(-20), deleted=True))["item"]["deleted"])
        regenerated = self.push_one(self.insight(text="new", updated=ms(-10)))
        self.assertEqual((regenerated["status"], regenerated["item"]["deleted"]), ("applied", False))


# --------------------------------------------------------------------------- #
# Screenshots: presigned upload, commit, quota, caps, delete
# --------------------------------------------------------------------------- #
class ScreenshotUploadTests(SyncTestCase):
    def test_full_upload_flow(self):
        client_id = uuid.uuid4()
        response = self.upload_request(client_id, size=2048)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        body = response.json()
        self.assertEqual(body["status"], "upload_required")
        self.assertEqual(body["upload"]["method"], "PUT")
        self.assertEqual(body["upload"]["headers"], {"Content-Type": "image/jpeg"})
        key = Screenshot.objects.get(client_id=client_id).storage_key
        self.assertEqual(key, f"sync/{self.user.id}/screenshots/{client_id}")
        self.assertIn(key, body["upload"]["url"])

        # Pending uploads are invisible to other devices and not yet "used".
        self.assertEqual(self.changes().json()["items"], [])
        self.assertEqual(storage_info(self.user)["screenshot_space"], 0)

        self.storage.put(key, b"x" * 2000, "image/jpeg")  # client PUT, smaller than declared is fine
        committed = self.commit(client_id).json()
        self.assertEqual(committed["status"], "committed")
        self.assertEqual(committed["screenshot"]["size_bytes"], 2000)
        self.assertIn(key, committed["screenshot"]["image_url"])

        items = self.changes().json()["items"]
        self.assertEqual([(i["type"], i["client_id"]) for i in items], [("screenshot", str(client_id))])
        self.assertIsNotNone(items[0]["image_url"])
        self.assertEqual(storage_info(self.user)["screenshot_space"], 2000)
        files_view = self.client.get(reverse("storage-info")).json()
        self.assertEqual(files_view["used_space"], 2000)

        # Retries are idempotent.
        self.assertEqual(self.commit(client_id).json()["status"], "already_committed")
        again = self.upload_request(client_id, size=2048).json()
        self.assertEqual((again["status"], again["upload"]), ("already_committed", None))

    def test_commit_before_upload_is_conflict(self):
        client_id = uuid.uuid4()
        self.upload_request(client_id)
        response = self.commit(client_id)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.json()["reason"], "upload_missing")

    def test_commit_of_unknown_screenshot_is_404(self):
        self.assertEqual(self.commit(uuid.uuid4()).json()["reason"], "not_found")

    def test_oversized_upload_is_discarded(self):
        client_id = uuid.uuid4()
        self.upload_request(client_id, size=100)
        key = Screenshot.objects.get(client_id=client_id).storage_key
        self.storage.put(key, b"x" * 101)
        response = self.commit(client_id)
        self.assertEqual(response.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
        self.assertEqual(response.json()["reason"], "upload_size_mismatch")
        self.assertFalse(self.storage.exists(key))
        screenshot = Screenshot.objects.get(client_id=client_id)
        self.assertEqual(screenshot.status, Screenshot.STATUS_PENDING)
        self.assertLess(screenshot.upload_expires_at, now())  # reservation released

    def test_quota_counts_files_and_is_enforced_before_issuing_url(self):
        plan = Plan.objects.get(slug=Plan.PRO)
        File.objects.create(user_id=self.user.id, path="p.com/x", name="big.pdf", size=plan.storage_limit_bytes - 1500)
        response = self.upload_request(size=2000)
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response.json()["reason"], "storage_limit")
        self.assertFalse(Screenshot.objects.exists())

    def test_pending_uploads_reserve_quota(self):
        plan = Plan.objects.get(slug=Plan.PRO)
        File.objects.create(user_id=self.user.id, path="p.com/x", name="big.pdf", size=plan.storage_limit_bytes - 1500)
        self.assertEqual(self.upload_request(size=1000).status_code, status.HTTP_200_OK)
        self.assertEqual(self.upload_request(size=1000).json()["reason"], "storage_limit")

    def test_commit_rechecks_quota(self):
        client_id = uuid.uuid4()
        self.upload_request(client_id, size=1000)
        plan = Plan.objects.get(slug=Plan.PRO)
        File.objects.create(user_id=self.user.id, path="p.com/x", name="big.pdf", size=plan.storage_limit_bytes - 500)
        self.storage.put(Screenshot.objects.get(client_id=client_id).storage_key, b"x" * 1000)
        response = self.commit(client_id)
        self.assertEqual(response.json()["reason"], "storage_limit")
        self.assertEqual(storage_info(self.user)["screenshot_space"], 0)

    def test_per_screenshot_size_limit(self):
        response = self.upload_request(size=6 * MB)
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response.json()["reason"], "max_file_size")

    def test_screenshots_per_video_cap_counts_pending(self):
        Plan.objects.filter(slug=Plan.PRO).update(max_screenshots_per_video=2)
        self.client.force_authenticate(user=User.objects.get(pk=self.user.pk))
        self.upload_screenshot()
        self.upload_request()  # pending, still holds a slot
        response = self.upload_request()
        self.assertEqual(response.json()["reason"], "screenshots_per_video_limit")
        self.assertEqual(self.upload_request(content_id=OTHER_VIDEO).status_code, status.HTTP_200_OK)

    def test_delete_tombstones_frees_quota_and_removes_object(self):
        client_id = self.upload_screenshot(size=1000)
        key = Screenshot.objects.get(client_id=client_id).storage_key
        delete = {"type": "screenshot", "client_id": str(client_id), "content_id": VIDEO,
                  "updated_at": ms(-100), "deleted": True}  # older clock still wins: screenshots are immutable
        with self.captureOnCommitCallbacks(execute=True):
            result = self.push_one(delete)
        self.assertEqual(result["status"], "applied")
        self.assertIsNone(result["item"]["image_url"])
        self.assertFalse(self.storage.exists(key))
        self.assertEqual(Screenshot.objects.get(client_id=client_id).storage_key, "")
        self.assertEqual(storage_info(self.user)["screenshot_space"], 0)

        tombstones = [i for i in self.changes().json()["items"] if i["client_id"] == str(client_id)]
        self.assertTrue(tombstones[0]["deleted"])
        self.assertEqual(self.push_one(delete)["status"], "unchanged")

        response = self.upload_request(client_id)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.json()["reason"], "screenshot_deleted")

    def test_screenshots_cannot_be_created_through_push(self):
        result = self.push_one({"type": "screenshot", "client_id": str(uuid.uuid4()), "content_id": VIDEO,
                                "updated_at": ms(-1), "deleted": False})
        self.assertEqual((result["status"], result["reason"]), ("rejected", "invalid"))

    def test_image_url_refresh(self):
        client_id = self.upload_screenshot()
        url = reverse("sync-screenshot-image-url", args=[client_id])
        body = self.client.get(url).json()
        self.assertIn(str(client_id), body["image_url"])
        self.assertGreater(body["expires_in"], 0)
        self.assertEqual(self.client.get(reverse("sync-screenshot-image-url", args=[uuid.uuid4()])).status_code, 404)


# --------------------------------------------------------------------------- #
# Incremental pull
# --------------------------------------------------------------------------- #
class PullTests(SyncTestCase):
    def age_all(self, seconds):
        for model in (Note, Screenshot, Insight):
            for row in model.objects.all():
                model.objects.filter(pk=row.pk).update(server_updated_at=row.server_updated_at - timedelta(seconds=seconds))

    def test_pages_cover_every_change_once(self):
        for i in range(5):
            self.push_one(note_item(text=f"n{i}"))
        self.push_one({"type": "summary", "content_id": VIDEO, "text": "s", "updated_at": ms(-1)})
        self.upload_screenshot()
        self.age_all(60)

        seen, cursor = [], None
        while True:
            body = self.changes(since=cursor, limit=2).json()
            seen.extend(item["type"] + ":" + (item["client_id"] or item["content_id"]) for item in body["items"])
            cursor = body["next_cursor"]
            if not body["has_more"]:
                break
        self.assertEqual(len(seen), 7)
        self.assertEqual(len(set(seen)), 7)
        self.assertEqual(self.changes(since=cursor).json()["items"], [])

    def test_only_changes_after_cursor_are_returned(self):
        client_id = uuid.uuid4()
        self.push_one(note_item(client_id, text="a", updated=ms(-30)))
        self.push_one(note_item(text="untouched"))
        self.age_all(60)
        cursor = self.changes().json()["next_cursor"]

        self.push_one(note_item(client_id, updated=ms(-10), deleted=True))
        items = self.changes(since=cursor).json()["items"]
        self.assertEqual([(i["client_id"], i["deleted"]) for i in items], [(str(client_id), True)])

    def test_recent_changes_are_repeated_until_settled(self):
        self.push_one(note_item(text="fresh"))
        cursor = self.changes().json()["next_cursor"]
        # Written inside FEED_SETTLE, so the next pull returns it again (idempotent to apply).
        self.assertEqual(len(self.changes(since=cursor).json()["items"]), 1)
        self.age_all(FEED_SETTLE.total_seconds() + 1)
        cursor = self.changes().json()["next_cursor"]
        self.assertEqual(self.changes(since=cursor).json()["items"], [])

    def test_invalid_and_expired_cursors(self):
        response = self.changes(since="not-a-cursor")
        self.assertEqual((response.status_code, response.json()["reason"]), (400, "invalid_cursor"))
        old = encode_cursor(now() - TOMBSTONE_RETENTION - timedelta(days=1), uuid.uuid4())
        response = self.changes(since=old)
        self.assertEqual((response.status_code, response.json()["reason"]), (410, "cursor_expired"))

    def test_other_users_items_are_never_returned(self):
        self.push_one(note_item(text="mine"))
        self.client.force_authenticate(user=make_user("other@test.com"))
        self.push_one(note_item(text="theirs"))
        self.assertEqual([i["text"] for i in self.changes().json()["items"]], ["theirs"])

    def test_content_endpoint_returns_live_items_for_one_video(self):
        deleted_id = uuid.uuid4()
        self.push_one(note_item(text="keep"))
        self.push_one(note_item(deleted_id, updated=ms(-30)))
        self.push_one(note_item(deleted_id, updated=ms(-20), deleted=True))
        self.push_one(note_item(text="elsewhere", content_id=OTHER_VIDEO))
        self.upload_screenshot()
        self.upload_request()  # pending: not returned

        items = self.client.get(reverse("sync-content"), {"content_id": VIDEO}).json()["items"]
        self.assertEqual(sorted(i["type"] for i in items), ["note", "screenshot"])
        self.assertEqual([i["text"] for i in items if i["type"] == "note"], ["keep"])


# --------------------------------------------------------------------------- #
# Cleanup command and account deletion
# --------------------------------------------------------------------------- #
class CleanupTests(SyncTestCase):
    def test_cleanup_removes_abandoned_uploads_and_old_tombstones(self):
        abandoned = uuid.uuid4()
        self.upload_request(abandoned)
        abandoned_key = Screenshot.objects.get(client_id=abandoned).storage_key
        self.storage.put(abandoned_key, b"x")  # uploaded but never committed
        Screenshot.objects.filter(client_id=abandoned).update(
            upload_expires_at=now() - PENDING_UPLOAD_GRACE - timedelta(minutes=1)
        )
        in_flight = uuid.uuid4()
        self.upload_request(in_flight)

        old_note = uuid.uuid4()
        self.push_one(note_item(old_note, updated=ms(-10), deleted=True))
        Note.objects.filter(client_id=old_note).update(deleted_at=now() - TOMBSTONE_RETENTION - timedelta(days=1))

        out = StringIO()
        call_command("cleanup_sync", "--dry-run", stdout=out)
        self.assertIn("1 expired uploads", out.getvalue())
        self.assertIn("1 tombstones", out.getvalue())
        self.assertTrue(Screenshot.objects.filter(client_id=abandoned).exists())

        with self.captureOnCommitCallbacks(execute=True):
            call_command("cleanup_sync", stdout=StringIO())
        self.assertFalse(Screenshot.objects.filter(client_id=abandoned).exists())
        self.assertFalse(self.storage.exists(abandoned_key))
        self.assertTrue(Screenshot.objects.filter(client_id=in_flight).exists())
        self.assertFalse(Note.objects.filter(client_id=old_note).exists())
        self.assertFalse(ObjectDeletion.objects.exists())

    def test_failed_object_deletes_stay_queued_and_are_retried(self):
        client_id = self.upload_screenshot()
        key = Screenshot.objects.get(client_id=client_id).storage_key
        delete = {"type": "screenshot", "client_id": str(client_id), "content_id": VIDEO,
                  "updated_at": ms(-1), "deleted": True}
        with patch.object(type(self.storage), "delete", side_effect=RuntimeError("bucket down")):
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.push_one(delete)["status"], "applied")
        queued = ObjectDeletion.objects.get(key=key)
        self.assertEqual((queued.storage, queued.attempts), (ObjectDeletion.STORAGE_PRIVATE, 1))
        self.assertIn("bucket down", queued.last_error)
        self.assertTrue(self.storage.exists(key))

        call_command("cleanup_sync", stdout=StringIO())
        self.assertFalse(self.storage.exists(key))
        self.assertFalse(ObjectDeletion.objects.exists())

    def test_account_deletion_removes_rows_and_objects(self):
        client_id = self.upload_screenshot()
        key = Screenshot.objects.get(client_id=client_id).storage_key
        self.push_one(note_item())
        with self.captureOnCommitCallbacks(execute=True):
            User.objects.get(pk=self.user.pk).delete()
        self.assertFalse(self.storage.exists(key))
        self.assertFalse(Note.objects.exists() or Screenshot.objects.exists())


# --------------------------------------------------------------------------- #
# Downgrade: read-only for 90 days, then deleted
# --------------------------------------------------------------------------- #
class ReadOnlyRetentionTests(SyncTestCase):
    def set_plan(self, slug, expires_at=None, signal=True):
        plan = Plan.objects.get(slug=slug)
        if signal:  # what billing webhooks and admin edits do
            UserPlan.objects.update_or_create(user=self.user, defaults={"plan": plan, "expires_at": expires_at})
        else:  # no save at all, e.g. a row edited by a bulk update
            UserPlan.objects.filter(user=self.user).update(plan=plan, expires_at=expires_at)
        self.user = User.objects.get(pk=self.user.pk)
        self.client.force_authenticate(user=self.user)

    def clock(self):
        state = SyncState.objects.filter(user=self.user).first()
        return state.read_only_since if state else None

    def test_downgrade_starts_clock_and_stops_counting_screenshots(self):
        self.upload_screenshot(size=1000)
        File.objects.create(user_id=self.user.id, path="p.com/x", name="a.pdf", size=MB)
        self.assertIsNone(self.clock())

        self.set_plan(Plan.FREE)
        self.assertAlmostEqual(self.clock().timestamp(), now().timestamp(), delta=5)
        body = self.client.get(reverse("sync-status")).json()
        self.assertEqual(body["mode"], "read_only")
        self.assertIsNotNone(body["read_only_since"])
        self.assertIsNotNone(body["delete_after"])

        info = storage_info(self.user)
        self.assertEqual((info["screenshot_space"], info["used_space"]), (0, MB))
        # Retained bytes cannot push a Free user over the PDF limit.
        free = Plan.objects.get(slug=Plan.FREE)
        self.assertEqual(info["remaining_space"], free.storage_limit_bytes - MB)

    def test_reupgrade_clears_clock_and_restores_writes(self):
        client_id = uuid.uuid4()
        self.push_one(note_item(client_id, text="kept", updated=ms(-30)))
        self.set_plan(Plan.FREE)
        self.assertIsNotNone(self.clock())

        self.set_plan(Plan.PREMIUM)
        self.assertIsNone(self.clock())
        self.assertEqual(self.push_one(note_item(client_id, text="edited", updated=ms(-1)))["status"], "applied")
        self.assertEqual(self.client.get(reverse("sync-status")).json()["read_only_since"], None)

    def test_expired_entitlement_starts_clock_at_expiry(self):
        self.push_one(note_item())
        expired = now() - timedelta(days=3)
        self.set_plan(Plan.PRO, expires_at=expired, signal=False)
        self.assertIsNone(self.clock())

        call_command("cleanup_sync", stdout=StringIO())
        self.assertEqual(self.clock(), expired)

    def test_request_starts_clock_lazily(self):
        self.push_one(note_item())
        self.set_plan(Plan.FREE, signal=False)
        self.assertEqual(self.client.get(reverse("sync-status")).json()["mode"], "read_only")
        self.assertIsNotNone(self.clock())

    def test_data_is_deleted_after_90_days_read_only(self):
        client_id = self.upload_screenshot()
        key = Screenshot.objects.get(client_id=client_id).storage_key
        self.push_one(note_item())
        self.push_one({"type": "summary", "content_id": VIDEO, "text": "s", "updated_at": ms(-1)})
        self.set_plan(Plan.FREE)
        SyncState.objects.filter(user=self.user).update(read_only_since=now() - timedelta(days=89))

        call_command("cleanup_sync", stdout=StringIO())
        self.assertTrue(Note.objects.filter(user=self.user).exists())  # day 89: kept

        SyncState.objects.filter(user=self.user).update(read_only_since=now() - timedelta(days=91))
        out = StringIO()
        call_command("cleanup_sync", "--dry-run", stdout=out)
        self.assertIn("1 read-only users purged", out.getvalue())
        self.assertTrue(Note.objects.filter(user=self.user).exists())

        with self.captureOnCommitCallbacks(execute=True):
            call_command("cleanup_sync", stdout=StringIO())
        for model in (Note, Screenshot, Insight, SyncState):
            self.assertFalse(model.objects.filter(user=self.user).exists(), model.__name__)
        self.assertFalse(self.storage.exists(key))
        self.assertEqual(self.client.get(reverse("sync-status")).json()["mode"], "unavailable")

    def test_reupgraded_user_is_never_purged(self):
        self.push_one(note_item())
        self.set_plan(Plan.FREE)
        SyncState.objects.filter(user=self.user).update(read_only_since=now() - timedelta(days=200))
        self.set_plan(Plan.PRO, signal=False)  # clock not cleared by a save

        call_command("cleanup_sync", stdout=StringIO())
        self.assertTrue(Note.objects.filter(user=self.user).exists())
        self.assertIsNone(self.clock())

    def test_clock_clears_when_read_only_user_deletes_everything(self):
        client_id = uuid.uuid4()
        self.push_one(note_item(client_id, updated=ms(-10)))
        self.set_plan(Plan.FREE)
        self.push_one(note_item(client_id, updated=ms(-1), deleted=True))
        self.assertEqual(self.client.get(reverse("sync-status")).json()["mode"], "unavailable")
        self.assertIsNone(self.clock())


class CloudSyncFlagTests(SyncTestCase):
    def tearDown(self):
        plan_services._plan_cache.clear()

    def test_gating_follows_the_admin_editable_flag(self):
        Plan.objects.filter(slug=Plan.PRO).update(cloud_sync=False)
        self.client.force_authenticate(user=User.objects.get(pk=self.user.pk))
        self.assertEqual(self.push(note_item()).json()["reason"], "sync_not_available")

        Plan.objects.filter(slug=Plan.FREE).update(cloud_sync=True)
        plan_services._plan_cache.clear()
        self.client.force_authenticate(user=make_user("free@test.com", plan=Plan.FREE))
        self.assertEqual(self.push_one(note_item())["status"], "applied")

    def test_flag_is_seeded_for_paid_plans_and_public(self):
        flags = dict(Plan.objects.values_list("slug", "cloud_sync"))
        self.assertEqual(flags, {"guest": False, "free": False, "pro": True, "premium": True})
        plans = {p["slug"]: p["cloud_sync"] for p in self.client.get(reverse("plan-list")).json()["plans"]}
        self.assertTrue(plans["pro"])
        self.assertFalse(plans["free"])


# --------------------------------------------------------------------------- #
# Rate limiting
# --------------------------------------------------------------------------- #
THROTTLE_RATES = {
    "sync_read": "2/min",
    "sync_push": "100/min",
    "sync_upload": "1/min",
    "sync_commit": "100/min",
    "account_delete": "100/min",
}


@override_settings(API_THROTTLE_RATES=THROTTLE_RATES)
class ThrottleTests(SyncTestCase):
    def test_read_endpoints_are_rate_limited_per_user(self):
        for _ in range(2):
            self.assertEqual(self.changes().status_code, status.HTTP_200_OK)
        response = self.client.get(reverse("sync-status"))  # same scope as changes
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        body = response.json()
        self.assertEqual((body["code"], body["reason"], body["cta"]), ("limit_exceeded", "rate_limited", "wait"))
        self.assertIn("resets_at", body)
        self.assertGreaterEqual(int(response["Retry-After"]), 1)

        # Other scopes and other users have their own budgets.
        self.assertEqual(self.push(note_item()).status_code, status.HTTP_200_OK)
        self.client.force_authenticate(user=make_user("other@test.com"))
        self.assertEqual(self.changes().status_code, status.HTTP_200_OK)

    def test_upload_url_has_its_own_lower_limit(self):
        self.assertEqual(self.upload_request().status_code, status.HTTP_200_OK)
        self.assertEqual(self.upload_request().json()["reason"], "rate_limited")


class StorageInfoTests(SyncTestCase):
    def test_used_space_is_files_plus_committed_live_screenshots(self):
        File.objects.create(user_id=self.user.id, path="p.com/x", name="a.pdf", size=5 * MB)
        self.upload_screenshot(size=1000)
        self.upload_request(size=500)  # pending: not used space
        deleted = self.upload_screenshot(size=700)
        Screenshot.objects.filter(client_id=deleted).update(deleted_at=now())

        info = storage_info(self.user)
        self.assertEqual(info["file_space"], 5 * MB)
        self.assertEqual(info["screenshot_space"], 1000)
        self.assertEqual(info["used_space"], 5 * MB + 1000)
        self.assertEqual(info["remaining_space"], info["allowed_space"] - info["used_space"])
