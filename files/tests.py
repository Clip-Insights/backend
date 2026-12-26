"""Tests for plan-based storage enforcement on file uploads."""
import uuid
from io import BytesIO
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from files.models import File, Folder
from files.utils import storage_info
from plans.models import MB, Plan

User = get_user_model()


def make_user(email="user@test.com"):
    return User.objects.create_user(email=email, name="Test User", password="pass12345")


class FileUploadLimitTests(APITestCase):
    def setUp(self):
        self.user = make_user()
        self.client.force_authenticate(user=self.user)
        self.url = reverse("files")
        self.free = Plan.objects.get(slug=Plan.FREE)

    def _post_pdf(self, size_bytes: int):
        upload = BytesIO(b"x" * size_bytes)
        upload.name = "doc.pdf"
        upload.content_type = "application/pdf"
        return self.client.post(self.url, {"file": upload}, format="multipart")

    def test_unauthenticated_returns_401(self):
        self.client.force_authenticate(user=None)
        response = self._post_pdf(10)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_file_over_plan_size_limit_returns_429(self):
        response = self._post_pdf(self.free.max_file_size_bytes + 1)
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response.json()["reason"], "max_file_size")

    def test_file_exceeding_remaining_storage_returns_429(self):
        used = self.free.storage_limit_bytes - 1 * MB
        File.objects.create(user_id=self.user.id, path="p.com/x", name="big.pdf", size=used)
        response = self._post_pdf(2 * MB)
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response.json()["reason"], "storage_limit")

    @patch("files.views.get_storage")
    def test_upload_within_limits_succeeds(self, mock_storage):
        mock_storage.return_value = MagicMock(upload=MagicMock(return_value="https://bucket.com/key.pdf"))
        response = self._post_pdf(1 * MB)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(File.objects.filter(user_id=self.user.id).count(), 1)


class StorageInfoTests(APITestCase):
    def test_allowed_space_comes_from_plan(self):
        user = make_user()
        File.objects.create(user_id=user.id, path="p.com/x", name="a.pdf", size=5 * MB)

        info = storage_info(user)

        free = Plan.objects.get(slug=Plan.FREE)
        self.assertEqual(info["allowed_space"], free.storage_limit_bytes)
        self.assertEqual(info["used_space"], 5 * MB)
        self.assertEqual(info["remaining_space"], free.storage_limit_bytes - 5 * MB)


class FolderListTests(APITestCase):
    def setUp(self):
        self.user = make_user()
        self.client.force_authenticate(user=self.user)
        self.url = reverse("folders")

    def test_items_and_size_per_folder_without_mixing_users(self):
        other = make_user("other@test.com")
        full = Folder.objects.create(name="full", user_id=self.user.id)
        Folder.objects.create(name="empty", user_id=self.user.id)
        File.objects.create(user_id=self.user.id, folder_id=full.id, path="p/1", name="a", size=100)
        File.objects.create(user_id=self.user.id, folder_id=full.id, path="p/2", name="b", size=50)
        File.objects.create(user_id=other.id, folder_id=uuid.uuid4(), path="p/3", name="c", size=999)

        response = self.client.get(self.url)

        by_name = {f["name"]: f for f in response.json()}
        self.assertEqual(by_name["full"]["items"], 2)
        self.assertEqual(by_name["full"]["size"], 150)
        self.assertEqual(by_name["empty"]["items"], 0)
        self.assertEqual(by_name["empty"]["size"], 0)
        self.assertIsInstance(by_name["empty"]["size"], int)
        self.assertEqual(len(by_name), 2)

    def test_query_count_does_not_grow_with_folders(self):
        def make_folder(i):
            folder = Folder.objects.create(name=f"f{i}", user_id=self.user.id)
            File.objects.create(user_id=self.user.id, folder_id=folder.id, path=f"p/{i}", name="a", size=1)

        make_folder(0)
        with self.assertNumQueries(2):
            self.client.get(self.url)
        for i in range(1, 6):
            make_folder(i)
        with self.assertNumQueries(2):
            response = self.client.get(self.url)

        self.assertEqual(len(response.json()), 6)

    def test_create_response_still_has_items_and_size(self):
        response = self.client.post(self.url, {"name": "new"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["items"], 0)
        self.assertEqual(response.json()["size"], 0)


class UnexpectedInputTests(APITestCase):
    def setUp(self):
        self.user = make_user()
        self.client.force_authenticate(user=self.user)

    def test_number_of_files_limits_the_newest_files(self):
        for i in range(3):
            File.objects.create(user_id=self.user.id, path=f"p/{i}", name=f"{i}.pdf", size=1)

        for value, expected in (("2", ["2.pdf", "1.pdf"]), ("0", []), ("", ["2.pdf", "1.pdf", "0.pdf"])):
            with self.subTest(number_of_files=value):
                response = self.client.get(reverse("files"), {"number_of_files": value})
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual([f["name"] for f in response.json()["files"]], expected)

    def test_a_count_the_database_cannot_use_is_refused(self):
        for value in ("abc", "1.5", "-1", str(10**30), "9" * 5000):
            with self.subTest(number_of_files=value[:20]):
                response = self.client.get(reverse("files"), {"number_of_files": value})
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_json_body_that_is_not_an_object_is_refused(self):
        for method, route in (
            ("patch", "/api/files/files/"),
            ("delete", "/api/files/files/"),
            ("post", "/api/files/folders/"),
            ("patch", "/api/files/folders/"),
            ("delete", "/api/files/folders/"),
            ("post", "/api/files/move-file/"),
        ):
            with self.subTest(method=method, route=route):
                response = getattr(self.client, method)(route, [1], format="json")
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class StorageErrorSanitizationTests(APITestCase):
    def setUp(self):
        self.user = make_user("sanitize@test.com")
        self.client.force_authenticate(user=self.user)

    def test_file_delete_hides_raw_storage_exception_and_logs_it(self):
        file_obj = File.objects.create(
            user_id=self.user.id,
            path="https://bucket.example.com/userspace/u/a.pdf",
            name="notes.pdf",
            size=100,
        )
        secret_detail = "s3 internal endpoint 10.0.0.42 bucket-secret"
        failing_storage = MagicMock(delete=MagicMock(side_effect=RuntimeError(secret_detail)))

        with (
            patch("files.views.get_storage", return_value=failing_storage),
            self.assertLogs("files.views", level="ERROR") as logs,
        ):
            response = self.client.delete(
                reverse("files"), {"file_id": str(file_obj.id)}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertNotIn(secret_detail, response.content.decode("utf-8"))
        self.assertEqual(response.json()["error"], "Failed to delete file. Please try again.")
        self.assertTrue(any(secret_detail in entry for entry in logs.output))
        self.assertTrue(File.objects.filter(id=file_obj.id).exists())

    def test_folder_delete_hides_raw_storage_exception_and_logs_it(self):
        folder = Folder.objects.create(name="lectures", user_id=self.user.id)
        File.objects.create(
            user_id=self.user.id,
            folder_id=folder.id,
            path="https://bucket.example.com/userspace/u/a.pdf",
            name="notes.pdf",
            size=100,
        )
        secret_detail = "s3 internal credential expired detail"
        failing_storage = MagicMock(
            exists=MagicMock(return_value=True),
            delete=MagicMock(side_effect=RuntimeError(secret_detail)),
        )

        with (
            patch("files.views.get_storage", return_value=failing_storage),
            self.assertLogs("files.views", level="ERROR") as logs,
        ):
            response = self.client.delete(
                reverse("folders"), {"folder_id": str(folder.id)}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_207_MULTI_STATUS)
        self.assertNotIn(secret_detail, response.content.decode("utf-8"))
        self.assertEqual(response.json()["s3_errors"], ["Failed to delete notes.pdf."])
        self.assertTrue(any(secret_detail in entry for entry in logs.output))
