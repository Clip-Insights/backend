"""API behavior of files and folders."""
import uuid
from datetime import timedelta
from io import BytesIO
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils.timezone import now
from rest_framework import status
from rest_framework.test import APITestCase

from files.models import File, Folder

User = get_user_model()
NIL_UUID = uuid.UUID(int=0)


def make_user(email: str = "char@test.com"):
    return User.objects.create_user(email=email, name="Char User", password="pass12345")


class FileAndFolderNamingCharacterizationTests(APITestCase):
    def setUp(self):
        self.user = make_user("naming@test.com")
        self.other = make_user("naming-other@test.com")
        self.client.force_authenticate(user=self.user)

    def _upload_pdf(self, name: str):
        upload = BytesIO(b"%PDF-1.4\nabc")
        upload.name = name
        upload.content_type = "application/pdf"
        return self.client.post(reverse("files"), {"file": upload}, format="multipart")

    @patch("files.views.get_storage")
    def test_upload_deduplicates_before_extension_per_user(self, mock_storage):
        mock_storage.return_value = MagicMock(
            upload=MagicMock(side_effect=lambda key, *_: f"https://bucket.com/{key}")
        )
        File.objects.create(user_id=self.other.id, path="p.com/other", name="report.pdf", size=10)

        first = self._upload_pdf("report.pdf")
        second = self._upload_pdf("report.pdf")
        third = self._upload_pdf("report.pdf")

        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(third.status_code, status.HTTP_200_OK)
        self.assertEqual(first.json()["file"]["name"], "report.pdf")
        self.assertEqual(second.json()["file"]["name"], "report (1).pdf")
        self.assertEqual(third.json()["file"]["name"], "report (2).pdf")

    def test_file_rename_appends_suffix_after_full_name_and_excludes_self(self):
        existing = File.objects.create(user_id=self.user.id, path="p.com/1", name="report.pdf", size=10)
        target = File.objects.create(user_id=self.user.id, path="p.com/2", name="draft.pdf", size=10)
        File.objects.create(user_id=self.other.id, path="p.com/3", name="other-only.pdf", size=10)

        other_name_resp = self.client.patch(
            reverse("files"), {"file_id": str(target.id), "new_name": "other-only.pdf"}, format="json"
        )
        self.assertEqual(other_name_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(other_name_resp.json()["new_name"], "other-only.pdf")

        # Renaming onto own user's existing file appends suffix after extension (unlike upload).
        collide_resp = self.client.patch(
            reverse("files"), {"file_id": str(target.id), "new_name": "report.pdf"}, format="json"
        )
        self.assertEqual(collide_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(collide_resp.json()["new_name"], "report.pdf (1)")

        another = File.objects.create(user_id=self.user.id, path="p.com/4", name="notes.pdf")
        repeated = self.client.patch(
            reverse("files"), {"file_id": str(another.id), "new_name": "report.pdf"}, format="json"
        )
        self.assertEqual(repeated.json()["new_name"], "report.pdf (2)")

        same_name_resp = self.client.patch(
            reverse("files"), {"file_id": str(existing.id), "new_name": "report.pdf"}, format="json"
        )
        self.assertEqual(same_name_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(same_name_resp.json()["new_name"], "report.pdf")

    def test_folder_create_deduplicates_per_user_and_keeps_drf_validation(self):
        Folder.objects.create(user_id=self.other.id, name="v1.0")

        first = self.client.post(reverse("folders"), {"name": "v1.0"}, format="json")
        second = self.client.post(reverse("folders"), {"name": "v1.0"}, format="json")
        third = self.client.post(reverse("folders"), {"name": "v1.0"}, format="json")

        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.assertEqual(second.status_code, status.HTTP_201_CREATED)
        self.assertEqual(third.status_code, status.HTTP_201_CREATED)
        self.assertEqual(first.json()["name"], "v1.0")
        self.assertEqual(second.json()["name"], "v1.0 (1)")
        self.assertEqual(third.json()["name"], "v1.0 (2)")

        blank = self.client.post(reverse("folders"), {"name": "   "}, format="json")
        self.assertEqual(blank.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("name", blank.json())

        long_name = "a" * 255
        Folder.objects.create(user_id=self.user.id, name=long_name)
        overflow = self.client.post(reverse("folders"), {"name": long_name}, format="json")
        self.assertEqual(overflow.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("name", overflow.json())

    def test_folder_rename_deduplicates_excluding_self_and_validates_precedence(self):
        existing = Folder.objects.create(user_id=self.user.id, name="Lectures")
        target = Folder.objects.create(user_id=self.user.id, name="Drafts")
        Folder.objects.create(user_id=self.other.id, name="OtherOnly")

        missing = self.client.patch(reverse("folders"), {"folder_id": str(target.id)}, format="json")
        self.assertEqual(missing.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(missing.json(), {"error": "folder_id and new_name are required"})

        invalid = self.client.patch(
            reverse("folders"), {"folder_id": "not-a-uuid", "new_name": "X"}, format="json"
        )
        self.assertEqual(invalid.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(invalid.json(), {"error": "Invalid folder ID"})

        other_ok = self.client.patch(
            reverse("folders"), {"folder_id": str(target.id), "new_name": "OtherOnly"}, format="json"
        )
        self.assertEqual(other_ok.status_code, status.HTTP_200_OK)
        self.assertEqual(other_ok.json()["new_folder_name"], "OtherOnly")

        collide = self.client.patch(
            reverse("folders"), {"folder_id": str(target.id), "new_name": "Lectures"}, format="json"
        )
        self.assertEqual(collide.status_code, status.HTTP_200_OK)
        self.assertEqual(
            collide.json(),
            {
                "success": True,
                "message": "Folder renamed successfully to Lectures (1)",
                "new_folder_name": "Lectures (1)",
            },
        )

        same = self.client.patch(
            reverse("folders"), {"folder_id": str(existing.id), "new_name": "Lectures"}, format="json"
        )
        self.assertEqual(same.status_code, status.HTTP_200_OK)
        self.assertEqual(same.json()["new_folder_name"], "Lectures")


class FilePatchAndMoveCharacterizationTests(APITestCase):
    def setUp(self):
        self.user = make_user("move@test.com")
        self.other = make_user("move-other@test.com")
        self.client.force_authenticate(user=self.user)
        self.folder = Folder.objects.create(user_id=self.user.id, name="Course")
        self.other_folder = Folder.objects.create(user_id=self.other.id, name="Secret")
        self.file = File.objects.create(
            user_id=self.user.id,
            folder_id=self.folder.id,
            path="p.com/doc.pdf",
            name="doc.pdf",
            size=42,
        )

    def test_patch_allows_nil_uuid_move_to_root_and_combined_update(self):
        to_root = self.client.patch(
            reverse("files"),
            {"file_id": str(self.file.id), "folder_id": str(NIL_UUID)},
            format="json",
        )
        self.assertEqual(to_root.status_code, status.HTTP_200_OK)
        self.assertEqual(
            to_root.json(),
            {
                "message": "File updated successfully",
                "new_name": "doc.pdf",
                "folder_id": str(NIL_UUID),
            },
        )
        self.file.refresh_from_db()
        self.assertEqual(self.file.folder_id, NIL_UUID)

        combined = self.client.patch(
            reverse("files"),
            {"file_id": str(self.file.id), "folder_id": str(self.folder.id), "new_name": "renamed.pdf"},
            format="json",
        )
        self.assertEqual(combined.status_code, status.HTTP_200_OK)
        self.assertEqual(
            combined.json(),
            {
                "message": "File updated successfully",
                "new_name": "renamed.pdf",
                "folder_id": str(self.folder.id),
            },
        )

        noop = self.client.patch(reverse("files"), {"file_id": str(self.file.id)}, format="json")
        self.assertEqual(noop.status_code, status.HTTP_200_OK)
        self.assertEqual(noop.json()["new_name"], "renamed.pdf")
        self.assertEqual(noop.json()["folder_id"], str(self.folder.id))

    def test_patch_validation_precedence(self):
        # Missing file is reported as 404 before invalid folder_id is checked.
        missing_file = self.client.patch(
            reverse("files"),
            {"file_id": str(uuid.uuid4()), "folder_id": "not-a-uuid"},
            format="json",
        )
        self.assertEqual(missing_file.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(missing_file.json(), {"error": "File not found"})

        bad_folder = self.client.patch(
            reverse("files"),
            {"file_id": str(self.file.id), "folder_id": ""},
            format="json",
        )
        self.assertEqual(bad_folder.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(bad_folder.json(), {"error": "Invalid folder ID"})

        other_folder = self.client.patch(
            reverse("files"),
            {"file_id": str(self.file.id), "folder_id": str(self.other_folder.id)},
            format="json",
        )
        self.assertEqual(other_folder.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(other_folder.json(), {"error": "Folder not found or unauthorized"})

        self.file.refresh_from_db()
        self.assertEqual(self.file.folder_id, self.folder.id)

    def test_dedicated_move_rejects_nil_uuid_and_preserves_validation_precedence(self):
        missing = self.client.post(reverse("move-file"), {"file_id": str(self.file.id)}, format="json")
        self.assertEqual(missing.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(missing.json(), {"error": "file_id and new_folder_id are required"})

        bad_file = self.client.post(
            reverse("move-file"),
            {"file_id": "not-a-uuid", "new_folder_id": "also-bad"},
            format="json",
        )
        self.assertEqual(bad_file.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(bad_file.json(), {"error": "Invalid file ID"})

        # Missing file is checked before new_folder_id is parsed as UUID.
        missing_file = self.client.post(
            reverse("move-file"),
            {"file_id": str(uuid.uuid4()), "new_folder_id": "not-a-uuid"},
            format="json",
        )
        self.assertEqual(missing_file.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(missing_file.json(), {"error": "File not found or unauthorized"})

        bad_folder = self.client.post(
            reverse("move-file"),
            {"file_id": str(self.file.id), "new_folder_id": "not-a-uuid"},
            format="json",
        )
        self.assertEqual(bad_folder.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(bad_folder.json(), {"error": "Invalid folder ID"})

        nil_folder = self.client.post(
            reverse("move-file"),
            {"file_id": str(self.file.id), "new_folder_id": str(NIL_UUID)},
            format="json",
        )
        self.assertEqual(nil_folder.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(nil_folder.json(), {"error": "Folder not found or unauthorized"})

        destination = Folder.objects.create(user_id=self.user.id, name="Archive")
        moved = self.client.post(
            reverse("move-file"),
            {"file_id": str(self.file.id), "new_folder_id": str(destination.id)},
            format="json",
        )
        self.assertEqual(moved.status_code, status.HTTP_200_OK)
        self.assertEqual(
            moved.json(),
            {"success": True, "message": "File 'doc.pdf' moved to folder 'Archive'"},
        )
        self.file.refresh_from_db()
        self.assertEqual(self.file.folder_id, destination.id)


class SearchAndFolderFilesCharacterizationTests(APITestCase):
    def setUp(self):
        self.user = make_user("search@test.com")
        self.other = make_user("search-other@test.com")
        self.client.force_authenticate(user=self.user)
        base_time = now() - timedelta(hours=5)
        self.folder = Folder.objects.create(user_id=self.user.id, name="Reading")
        self.files = [
            File.objects.create(
                user_id=self.user.id,
                folder_id=self.folder.id,
                path=f"p.com/{name}",
                name=name,
                size=10,
                created_date=base_time + timedelta(minutes=idx),
            )
            for idx, name in enumerate(["zeta-note.pdf", "alpha-note.pdf", "mid-guide.pdf", "beta-note.pdf"])
        ]
        File.objects.create(
            user_id=self.other.id,
            folder_id=self.folder.id,
            path="p.com/other-note.pdf",
            name="alpha-note.pdf",
            size=99,
            created_date=base_time + timedelta(hours=1),
        )

    def test_search_query_ordering_latest_and_empty_result(self):
        asc = self.client.get(reverse("search-files"), {"query": "  NOTE  ", "order": "ASC"})
        self.assertEqual(asc.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [item["name"] for item in asc.json()["files"]],
            ["alpha-note.pdf", "beta-note.pdf", "zeta-note.pdf"],
        )
        self.assertEqual(set(asc.json()["files"][0].keys()), {"id", "path", "name", "created_date"})

        desc = self.client.get(reverse("search-files"), {"query": "note", "order": "desc"})
        self.assertEqual(desc.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [item["name"] for item in desc.json()["files"]],
            ["zeta-note.pdf", "beta-note.pdf", "alpha-note.pdf"],
        )

        # keyword=latest overrides order and caps at 3 newest matching files.
        latest = self.client.get(reverse("search-files"), {"order": "asc", "keyword": "LATEST"})
        self.assertEqual(latest.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [item["name"] for item in latest.json()["files"]],
            ["beta-note.pdf", "mid-guide.pdf", "alpha-note.pdf"],
        )

        filtered_latest = self.client.get(
            reverse("search-files"), {"query": "note", "keyword": "latest"}
        )
        self.assertEqual(filtered_latest.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [item["name"] for item in filtered_latest.json()["files"]],
            ["beta-note.pdf", "alpha-note.pdf", "zeta-note.pdf"],
        )

        none_found = self.client.get(reverse("search-files"), {"query": "does-not-exist"})
        self.assertEqual(none_found.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(none_found.json(), {"message": "No matching files found."})

    def test_folder_files_endpoint_validation_and_user_scoping(self):
        missing = self.client.get(reverse("folder-files"))
        self.assertEqual(missing.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(missing.json(), {"error": "Invalid folder ID"})

        not_found = self.client.get(reverse("folder-files"), {"folder_id": str(uuid.uuid4())})
        self.assertEqual(not_found.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(not_found.json(), {"error": "Folder not found or unauthorized"})

        ok = self.client.get(reverse("folder-files"), {"folder_id": str(self.folder.id)})
        self.assertEqual(ok.status_code, status.HTTP_200_OK)
        body = ok.json()
        self.assertEqual(body["folder_name"], "Reading")
        self.assertEqual(len(body["files"]), 4)
        self.assertEqual(
            set(body["files"][0].keys()),
            {"id", "path", "name", "created_date", "folder_id"},
        )

    def test_empty_folder_list_uses_single_query(self):
        fresh_user = make_user("empty-folders@test.com")
        self.client.force_authenticate(user=fresh_user)
        with self.assertNumQueries(1):
            resp = self.client.get(reverse("folders"))
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.json(), [])
