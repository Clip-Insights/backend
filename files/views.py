import logging
import os
import uuid

from django.db.models import Q
from django.utils.timezone import now
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.api_schema import (
    DetailErrorSerializer,
    ErrorMessageSerializer,
    ErrorOrDetailSerializer,
    LimitExceededSerializer,
    MessageSerializer,
)
from integrations.registry import get_storage
from plans.services import LimitExceeded, get_plan_for, lock_user_storage
from utils.db import run_in_atomic_with_retry
from utils.requests import body_fields
from .models import File, Folder
from .serializers import (
    FileDeleteResponseSerializer,
    FileListResponseSerializer,
    FileSearchResponseSerializer,
    FileSerializer,
    FileUpdateResponseSerializer,
    FileUploadResponseSerializer,
    FolderCreateBadRequestSerializer,
    FolderDeleteMultiStatusResponseSerializer,
    FolderDeleteResponseSerializer,
    FolderFilesResponseSerializer,
    FolderResponseSerializer,
    FolderSerializer,
    FolderUpdateResponseSerializer,
    MoveFileInputSerializer,
    MoveFileResponseSerializer,
    StorageInfoResponseSerializer,
)
from .utils import storage_info
from .utils import storage_key_from_path as _storage_key_from_path

logger = logging.getLogger(__name__)
NIL_UUID = uuid.UUID(int=0)
MAX_COUNT = 2**31 - 1
UPLOAD_FAILED_MESSAGE = "Upload failed. Please try again."
DELETE_FAILED_MESSAGE = "Failed to delete file. Please try again."


def _user_id(request) -> str:
    return str(request.user.id)


def _parse_uuid(value) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


def _parse_count(value: str) -> int | None:
    try:
        count = int(value)
    except ValueError:
        return None
    return count if 0 <= count <= MAX_COUNT else None


def _cleanup_rejected_pdf(s3_key: str) -> None:
    """Remove an uploaded PDF whose DB commit was rejected or failed."""
    try:
        get_storage().delete(s3_key)
    except Exception as exc:
        logger.exception("Could not delete rejected PDF %s; queuing for cleanup_sync", s3_key)
        from sync.deletions import REASON_UPLOAD_REJECTED
        from sync.models import ObjectDeletion

        ObjectDeletion.objects.create(
            storage=ObjectDeletion.STORAGE_DOCUMENTS,
            key=s3_key,
            reason=REASON_UPLOAD_REJECTED,
            attempts=1,
            last_error=str(exc)[:1000],
        )


class FileAPIView(APIView):
    parser_classes = (MultiPartParser, FormParser, JSONParser)
    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[OpenApiParameter("number_of_files", int, description="Return only the newest files.")],
        responses={200: FileListResponseSerializer, 400: ErrorMessageSerializer, 401: DetailErrorSerializer},
    )
    def get(self, request):
        user_id = _user_id(request)
        number_of_files = request.query_params.get("number_of_files")
        files = File.objects.filter(user_id=user_id).order_by("-created_date")
        if number_of_files:
            count = _parse_count(number_of_files)
            if count is None:
                return Response({"error": "Invalid number_of_files"}, status=status.HTTP_400_BAD_REQUEST)
            files = files[:count]
        return Response({"files": FileSerializer(files, many=True).data}, status=status.HTTP_200_OK)

    @extend_schema(
        responses={
            200: FileUploadResponseSerializer,
            400: ErrorMessageSerializer,
            401: DetailErrorSerializer,
            429: LimitExceededSerializer,
            500: ErrorMessageSerializer,
        }
    )
    def post(self, request):
        user_id = _user_id(request)
        if "file" not in request.FILES:
            return Response({"error": "No file provided"}, status=status.HTTP_400_BAD_REQUEST)

        file = request.FILES["file"]
        if file.content_type != "application/pdf":
            return Response({"error": "Only PDF files are allowed"}, status=status.HTTP_400_BAD_REQUEST)

        plan = get_plan_for(request.user)
        if file.size > plan.max_file_size_bytes:
            raise LimitExceeded(
                reason="max_file_size",
                message=f"This file exceeds your plan's {plan.max_file_size_mb} MB per-file limit.",
            )
        if file.size > storage_info(request.user)["remaining_space"]:
            raise LimitExceeded(
                reason="storage_limit",
                message=f"You have used your {plan.storage_limit_mb} MB of storage. "
                "Delete some files or upgrade your plan.",
            )

        s3_key = f"userspace/{user_id}/{uuid.uuid4()}.pdf"
        try:
            s3_url = get_storage().upload(s3_key, file.read(), "application/pdf")
        except Exception:
            logger.exception("PDF upload to storage failed for %s", s3_key)
            return Response({"error": UPLOAD_FAILED_MESSAGE}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        def _commit_file():
            lock_user_storage(request.user)
            if file.size > storage_info(request.user)["remaining_space"]:
                return None
            filename = file.name
            base_name, extension = os.path.splitext(filename)
            count = 0
            while File.objects.filter(user_id=user_id, name=filename).exists():
                count += 1
                filename = f"{base_name} ({count}){extension}"
            return File.objects.create(
                user_id=user_id,
                folder_id=NIL_UUID,
                path=s3_url,
                name=filename,
                size=file.size,
                created_date=now(),
            )

        try:
            file_obj = run_in_atomic_with_retry(_commit_file)
        except Exception:
            logger.exception("Could not record uploaded PDF %s", s3_key)
            _cleanup_rejected_pdf(s3_key)
            return Response({"error": UPLOAD_FAILED_MESSAGE}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        if file_obj is None:
            _cleanup_rejected_pdf(s3_key)
            raise LimitExceeded(
                reason="storage_limit",
                message=f"You have used your {plan.storage_limit_mb} MB of storage. "
                "Delete some files or upgrade your plan.",
            )

        return Response(
            {"status": "file uploaded", "file": FileSerializer(file_obj).data},
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        responses={
            200: FileUpdateResponseSerializer,
            400: ErrorMessageSerializer,
            401: DetailErrorSerializer,
            404: ErrorMessageSerializer,
        }
    )
    def patch(self, request):
        user_id = _user_id(request)
        fields = body_fields(request)
        file_id = fields.get("file_id")
        new_name = fields.get("new_name")
        folder_id = fields.get("folder_id")

        if not file_id:
            return Response({"error": "File ID is required"}, status=status.HTTP_400_BAD_REQUEST)
        file_id = _parse_uuid(file_id)
        if file_id is None:
            return Response({"error": "Invalid file ID"}, status=status.HTTP_400_BAD_REQUEST)

        file = File.objects.filter(id=file_id, user_id=user_id).first()
        if not file:
            return Response({"error": "File not found"}, status=status.HTTP_404_NOT_FOUND)

        if folder_id is not None:
            parsed_folder_id = _parse_uuid(folder_id)
            if parsed_folder_id is None:
                return Response({"error": "Invalid folder ID"}, status=status.HTTP_400_BAD_REQUEST)
            if parsed_folder_id != NIL_UUID and not Folder.objects.filter(
                id=parsed_folder_id, user_id=user_id
            ).exists():
                return Response(
                    {"error": "Folder not found or unauthorized"},
                    status=status.HTTP_404_NOT_FOUND,
                )
            file.folder_id = parsed_folder_id

        if new_name:
            base_name = new_name
            count = 0
            while File.objects.filter(Q(user_id=user_id) & Q(name=new_name)).exclude(id=file_id).exists():
                count += 1
                new_name = f"{base_name} ({count})"
            file.name = new_name

        file.save()
        return Response(
            {"message": "File updated successfully", "new_name": file.name, "folder_id": file.folder_id},
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        responses={
            200: FileDeleteResponseSerializer,
            400: ErrorMessageSerializer,
            401: DetailErrorSerializer,
            404: ErrorMessageSerializer,
            500: ErrorMessageSerializer,
        }
    )
    def delete(self, request):
        user_id = _user_id(request)
        fields = body_fields(request)
        file_id = fields.get("file_id")
        if not file_id:
            return Response({"error": "File ID is required"}, status=status.HTTP_400_BAD_REQUEST)
        file_id = _parse_uuid(file_id)
        if file_id is None:
            return Response({"error": "Invalid file ID"}, status=status.HTTP_400_BAD_REQUEST)

        file = File.objects.filter(id=file_id, user_id=user_id).first()
        if not file:
            return Response({"error": "File not found"}, status=status.HTTP_404_NOT_FOUND)

        try:
            get_storage().delete(_storage_key_from_path(file.path))
            file.delete()
            return Response({"message": "File deleted successfully"}, status=status.HTTP_200_OK)
        except Exception:
            logger.exception("Failed to delete file %s from storage", file.id)
            return Response({"error": DELETE_FAILED_MESSAGE}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class FolderAPIView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: FolderResponseSerializer(many=True), 401: DetailErrorSerializer})
    def get(self, request):
        user_id = _user_id(request)
        folders = list(Folder.objects.filter(user_id=user_id))
        context = {"folder_stats": FolderSerializer.stats_for(folders)}
        return Response(FolderSerializer(folders, many=True, context=context).data)

    @extend_schema(
        responses={
            201: FolderResponseSerializer,
            400: FolderCreateBadRequestSerializer,
            401: DetailErrorSerializer,
        }
    )
    def post(self, request):
        user_id = _user_id(request)
        data = body_fields(request).copy()
        data["user_id"] = user_id

        base_name = data.get("name")
        if not base_name:
            return Response({"error": "Folder name is required"}, status=status.HTTP_400_BAD_REQUEST)

        new_name = base_name
        count = 0
        while Folder.objects.filter(user_id=user_id, name=new_name).exists():
            count += 1
            new_name = f"{base_name} ({count})"
        data["name"] = new_name

        serializer = FolderSerializer(data=data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        responses={
            200: FolderUpdateResponseSerializer,
            400: ErrorMessageSerializer,
            401: DetailErrorSerializer,
            404: ErrorMessageSerializer,
        }
    )
    def patch(self, request):
        user_id = _user_id(request)
        fields = body_fields(request)
        folder_id = fields.get("folder_id")
        new_name = fields.get("new_name")
        if not folder_id or not new_name:
            return Response({"error": "folder_id and new_name are required"}, status=status.HTTP_400_BAD_REQUEST)
        folder_id = _parse_uuid(folder_id)
        if folder_id is None:
            return Response({"error": "Invalid folder ID"}, status=status.HTTP_400_BAD_REQUEST)

        folder = Folder.objects.filter(user_id=user_id, id=folder_id).first()
        if not folder:
            return Response({"error": "Folder not found or unauthorized"}, status=status.HTTP_404_NOT_FOUND)

        base_name = new_name
        count = 0
        while Folder.objects.filter(Q(user_id=user_id) & Q(name=new_name)).exclude(id=folder_id).exists():
            count += 1
            new_name = f"{base_name} ({count})"

        folder.name = new_name
        folder.save()
        return Response(
            {"success": True, "message": f"Folder renamed successfully to {new_name}", "new_folder_name": new_name},
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        responses={
            200: FolderDeleteResponseSerializer,
            207: FolderDeleteMultiStatusResponseSerializer,
            400: ErrorMessageSerializer,
            401: DetailErrorSerializer,
            404: ErrorMessageSerializer,
        }
    )
    def delete(self, request):
        user_id = _user_id(request)
        fields = body_fields(request)
        folder_id = fields.get("folder_id")
        if not folder_id:
            return Response({"error": "folder_id is required"}, status=status.HTTP_400_BAD_REQUEST)
        folder_id = _parse_uuid(folder_id)
        if folder_id is None:
            return Response({"error": "Invalid folder ID"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            folder = Folder.objects.get(id=folder_id, user_id=user_id)
        except Folder.DoesNotExist:
            return Response({"error": "Folder not found or access denied"}, status=status.HTTP_404_NOT_FOUND)

        storage = get_storage()
        files = File.objects.filter(folder_id=folder_id, user_id=user_id)
        s3_deletion_errors = []
        successfully_deleted_files = []

        for file in files:
            try:
                s3_key = _storage_key_from_path(file.path)
                if storage.exists(s3_key):
                    storage.delete(s3_key)
                    if storage.exists(s3_key):
                        s3_deletion_errors.append(f"Failed to delete {file.name}: still exists after deletion")
                        continue
                successfully_deleted_files.append(file.id)
            except Exception:
                logger.exception(
                    "Failed to delete file %s (%s) from storage during folder delete",
                    file.id,
                    file.name,
                )
                s3_deletion_errors.append(f"Failed to delete {file.name}.")

        if successfully_deleted_files:
            File.objects.filter(id__in=successfully_deleted_files).delete()

        all_files_processed = len(successfully_deleted_files) == files.count()
        if all_files_processed:
            folder.delete()
            if s3_deletion_errors:
                return Response(
                    {"message": "All files were processed, but some had errors", "s3_errors": s3_deletion_errors, "success": True},
                    status=status.HTTP_207_MULTI_STATUS,
                )
            return Response({"message": "Folder and all associated files deleted successfully", "success": True}, status=status.HTTP_200_OK)

        return Response(
            {
                "message": "Partial deletion completed",
                "files_deleted": len(successfully_deleted_files),
                "files_remaining": files.count() - len(successfully_deleted_files),
                "s3_errors": s3_deletion_errors,
                "success": False,
            },
            status=status.HTTP_207_MULTI_STATUS,
        )


class SearchFilesAPIView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[
            OpenApiParameter("query", str, description="Part of the file name, any case."),
            OpenApiParameter("order", str, description="Sort by name.", enum=["asc", "desc"]),
            OpenApiParameter("keyword", str, description="`latest`: only the three newest files.", enum=["latest"]),
        ],
        responses={200: FileSearchResponseSerializer, 401: DetailErrorSerializer, 404: MessageSerializer},
    )
    def get(self, request):
        user_id = _user_id(request)
        search_query = request.query_params.get("query", "").strip()
        sort_order = request.query_params.get("order", "").lower()
        keyword = request.query_params.get("keyword", "").lower()

        files = File.objects.filter(user_id=user_id)
        if search_query:
            files = files.filter(name__icontains=search_query)
        if sort_order == "asc":
            files = files.order_by("name")
        elif sort_order == "desc":
            files = files.order_by("-name")
        if keyword == "latest":
            files = files.order_by("-created_date")[:3]

        files = files.values("id", "path", "name", "created_date")
        if not files.exists():
            return Response({"message": "No matching files found."}, status=status.HTTP_404_NOT_FOUND)
        return Response({"files": list(files)}, status=status.HTTP_200_OK)


class StorageInfoAPIView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: StorageInfoResponseSerializer, 401: DetailErrorSerializer})
    def get(self, request):
        space_info = storage_info(request.user)
        return Response(
            {
                "used_space": space_info["used_space"],
                "remaining_space": space_info["remaining_space"],
                "allowed_space": space_info["allowed_space"],
                "message": "success",
            },
            status=status.HTTP_200_OK,
        )


class MoveFileAPIView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=MoveFileInputSerializer,
        responses={
            200: MoveFileResponseSerializer,
            400: ErrorOrDetailSerializer,
            401: DetailErrorSerializer,
            404: ErrorMessageSerializer,
        },
    )
    def post(self, request):
        user_id = _user_id(request)
        fields = body_fields(request)
        file_id = fields.get("file_id")
        new_folder_id = fields.get("new_folder_id")

        if not file_id or not new_folder_id:
            return Response({"error": "file_id and new_folder_id are required"}, status=status.HTTP_400_BAD_REQUEST)
        file_id = _parse_uuid(file_id)
        if file_id is None:
            return Response({"error": "Invalid file ID"}, status=status.HTTP_400_BAD_REQUEST)

        file = File.objects.filter(user_id=user_id, id=file_id).first()
        if not file:
            return Response({"error": "File not found or unauthorized"}, status=status.HTTP_404_NOT_FOUND)

        parsed_folder_id = _parse_uuid(new_folder_id)
        if parsed_folder_id is None:
            return Response({"error": "Invalid folder ID"}, status=status.HTTP_400_BAD_REQUEST)

        folder = Folder.objects.filter(id=parsed_folder_id, user_id=user_id).first()
        if not folder:
            return Response({"error": "Folder not found or unauthorized"}, status=status.HTTP_404_NOT_FOUND)

        file.folder_id = folder.id
        file.save()
        return Response(
            {"success": True, "message": f"File '{file.name}' moved to folder '{folder.name}'"},
            status=status.HTTP_200_OK,
        )


class FolderFilesAPIView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[OpenApiParameter("folder_id", str, required=True)],
        responses={
            200: FolderFilesResponseSerializer,
            400: ErrorMessageSerializer,
            401: DetailErrorSerializer,
            404: ErrorMessageSerializer,
        },
    )
    def get(self, request):
        user_id = _user_id(request)
        folder_id = _parse_uuid(request.query_params.get("folder_id"))
        if folder_id is None:
            return Response({"error": "Invalid folder ID"}, status=status.HTTP_400_BAD_REQUEST)

        folder = Folder.objects.filter(user_id=user_id, id=folder_id).first()
        if not folder:
            return Response({"error": "Folder not found or unauthorized"}, status=status.HTTP_404_NOT_FOUND)

        files = File.objects.filter(user_id=user_id, folder_id=folder_id).values(
            "id", "path", "name", "created_date", "folder_id"
        )
        return Response({"folder_name": folder.name, "files": list(files)}, status=status.HTTP_200_OK)
