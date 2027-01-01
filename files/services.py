from __future__ import annotations

import os
import uuid

from django.db.models import QuerySet

from .models import File, Folder

UserId = uuid.UUID | str


def _deduplicate_name(
    *,
    queryset: QuerySet[File] | QuerySet[Folder],
    name: str,
    exclude_id: uuid.UUID | None = None,
    preserve_extension: bool = False,
) -> str:
    if exclude_id is not None:
        queryset = queryset.exclude(id=exclude_id)
    base_name, extension = os.path.splitext(name) if preserve_extension else (name, "")
    candidate = name
    count = 0
    while queryset.filter(name=candidate).exists():
        count += 1
        candidate = f"{base_name} ({count}){extension}"
    return candidate


def unique_file_name(
    *,
    user_id: UserId,
    name: str,
    exclude_id: uuid.UUID | None = None,
    preserve_extension: bool = False,
) -> str:
    return _deduplicate_name(
        queryset=File.objects.filter(user_id=user_id),
        name=name,
        exclude_id=exclude_id,
        preserve_extension=preserve_extension,
    )


def unique_folder_name(
    *,
    user_id: UserId,
    name: str,
    exclude_id: uuid.UUID | None = None,
) -> str:
    return _deduplicate_name(
        queryset=Folder.objects.filter(user_id=user_id),
        name=name,
        exclude_id=exclude_id,
    )


def file_update(
    *,
    file: File,
    new_name: str | None = None,
    folder_id: uuid.UUID | None = None,
) -> File:
    """The caller must verify that any destination folder belongs to the file owner."""
    if folder_id is not None:
        file.folder_id = folder_id
    if new_name:
        file.name = unique_file_name(
            user_id=file.user_id,
            name=new_name,
            exclude_id=file.id,
        )
    file.save()
    return file


def folder_rename(*, folder: Folder, new_name: str) -> Folder:
    folder.name = unique_folder_name(
        user_id=folder.user_id,
        name=new_name,
        exclude_id=folder.id,
    )
    folder.save()
    return folder
