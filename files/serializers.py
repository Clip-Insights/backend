from django.db.models import Count, Sum
from drf_spectacular.utils import PolymorphicProxySerializer
from rest_framework import serializers

from core.api_schema import ErrorMessageSerializer, PlainFieldErrorsSerializer

from .models import File, Folder

class FileSerializer(serializers.ModelSerializer):
    class Meta:
        model = File
        fields = [
            'id', 
            'name', 
            'path', 
            'created_date', 
            'size',
            'folder_id', 
        ]
        read_only_fields = ['id', 'created_date']  # These fields are auto-generated and should not be modified by the user

    def validate_size(self, value):
        """
        Validate that the file size is non-negative.
        """
        if value < 0:
            raise serializers.ValidationError("File size cannot be negative.")
        return value

    def validate_name(self, value):
        """
        Validate that the file name is not empty.
        """
        if not value.strip():
            raise serializers.ValidationError("File name cannot be empty.")
        return value
    

class FolderSerializer(serializers.ModelSerializer):
    items = serializers.SerializerMethodField()
    size = serializers.SerializerMethodField()
    user_id = serializers.UUIDField(write_only=True)  # Add user_id as a write-only field

    class Meta:
        model = Folder
        fields = ['id', 'name', 'items', 'size', 'user_id', 'created_date']  # Include user_id in fields

    @staticmethod
    def stats_for(folders):
        """{(folder_id, user_id): (items, size)} for many folders in one query (list endpoint)."""
        rows = (
            File.objects.filter(
                folder_id__in=[f.id for f in folders],
                user_id__in={f.user_id for f in folders},
            )
            .values("folder_id", "user_id")
            .annotate(items=Count("id"), size=Sum("size"))
        )
        return {(r["folder_id"], r["user_id"]): (r["items"], r["size"]) for r in rows}

    def _stats(self, obj):
        stats = self.context.get("folder_stats")
        return None if stats is None else stats.get((obj.id, obj.user_id), (0, 0))

    def get_items(self, obj):
        """
        Calculate the total number of files in the folder.
        """
        stats = self._stats(obj)
        if stats is not None:
            return stats[0]
        return File.objects.filter(folder_id=obj.id, user_id=obj.user_id).count()

    def get_size(self, obj):
        """
        Calculate the combined size of all files in the folder.
        """
        stats = self._stats(obj)
        if stats is not None:
            return stats[1]
        files = File.objects.filter(folder_id=obj.id, user_id=obj.user_id)
        return sum(file.size for file in files)


# Response envelopes for the OpenAPI document only (never used to render bodies).


class FileResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    path = serializers.CharField()
    created_date = serializers.DateTimeField()
    size = serializers.FloatField(min_value=0)
    folder_id = serializers.UUIDField()


class UploadedFileResponseSerializer(serializers.Serializer):
    """POST /api/files/files/ serializes the unrefreshed File(folder_id=0), rendering '0'
    instead of the nil UUID until read back via GET."""

    id = serializers.UUIDField()
    name = serializers.CharField()
    path = serializers.CharField()
    created_date = serializers.DateTimeField()
    size = serializers.FloatField(min_value=0)
    folder_id = serializers.CharField()


class FileListResponseSerializer(serializers.Serializer):
    files = FileResponseSerializer(many=True)


class FileUploadResponseSerializer(serializers.Serializer):
    status = serializers.CharField()
    file = UploadedFileResponseSerializer()


class FileUpdateResponseSerializer(serializers.Serializer):
    message = serializers.CharField()
    new_name = serializers.CharField()
    folder_id = serializers.UUIDField()


class FileDeleteResponseSerializer(serializers.Serializer):
    message = serializers.CharField()


class FolderResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    items = serializers.IntegerField(min_value=0)
    size = serializers.FloatField(min_value=0)
    created_date = serializers.DateTimeField()


FolderCreateBadRequestSerializer = PolymorphicProxySerializer(
    component_name="FolderCreateBadRequest",
    serializers=[ErrorMessageSerializer, PlainFieldErrorsSerializer],
    resource_type_field_name=None,
)


class FolderUpdateResponseSerializer(serializers.Serializer):
    success = serializers.BooleanField()
    message = serializers.CharField()
    new_folder_name = serializers.CharField()


class FolderDeleteResponseSerializer(serializers.Serializer):
    message = serializers.CharField()
    success = serializers.BooleanField()


class FolderDeleteMultiStatusResponseSerializer(serializers.Serializer):
    """207 body when deleting a folder encounters S3 errors.

    `files_deleted` and `files_remaining` are present on partial deletion (`success: false`)
    and omitted when all files were processed with errors (`success: true`).
    """

    message = serializers.CharField()
    s3_errors = serializers.ListField(child=serializers.CharField())
    success = serializers.BooleanField()
    files_deleted = serializers.IntegerField(min_value=0, required=False)
    files_remaining = serializers.IntegerField(required=False)


class FolderFileSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    path = serializers.CharField()
    name = serializers.CharField()
    created_date = serializers.DateTimeField()
    folder_id = serializers.UUIDField()


class FolderFilesResponseSerializer(serializers.Serializer):
    folder_name = serializers.CharField()
    files = FolderFileSerializer(many=True)


class FoundFileSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    path = serializers.CharField()
    name = serializers.CharField()
    created_date = serializers.DateTimeField()


class FileSearchResponseSerializer(serializers.Serializer):
    files = FoundFileSerializer(many=True)


class StorageInfoResponseSerializer(serializers.Serializer):
    """Sizes in bytes."""

    used_space = serializers.FloatField(min_value=0)
    remaining_space = serializers.FloatField(min_value=0)
    allowed_space = serializers.FloatField(min_value=0)
    message = serializers.CharField()


class MoveFileInputSerializer(serializers.Serializer):
    file_id = serializers.UUIDField()
    new_folder_id = serializers.UUIDField()


class MoveFileResponseSerializer(serializers.Serializer):
    success = serializers.BooleanField()
    message = serializers.CharField()
