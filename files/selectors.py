from __future__ import annotations

import uuid

from django.db.models import Count, QuerySet, Sum

from .models import File, Folder

FolderStatsMap = dict[tuple[uuid.UUID, uuid.UUID], tuple[int, int | float]]


def file_list(*, user_id: str, limit: int | None = None) -> QuerySet[File]:
    files = File.objects.filter(user_id=user_id).order_by("-created_date")
    if limit is not None:
        return files[:limit]
    return files


def file_get_for_user(*, user_id: str, file_id: uuid.UUID) -> File | None:
    return File.objects.filter(id=file_id, user_id=user_id).first()


def file_search(
    *,
    user_id: str,
    query: str = "",
    order: str = "",
    keyword: str = "",
) -> QuerySet:
    search_query = query.strip()
    sort_order = order.lower()
    normalized_keyword = keyword.lower()

    files = File.objects.filter(user_id=user_id)
    if search_query:
        files = files.filter(name__icontains=search_query)
    if sort_order == "asc":
        files = files.order_by("name")
    elif sort_order == "desc":
        files = files.order_by("-name")
    if normalized_keyword == "latest":
        files = files.order_by("-created_date")[:3]
    return files.values("id", "path", "name", "created_date")


def folder_list(*, user_id: str) -> QuerySet[Folder]:
    return Folder.objects.filter(user_id=user_id)


def folder_get_for_user(*, user_id: str, folder_id: uuid.UUID) -> Folder | None:
    return Folder.objects.filter(id=folder_id, user_id=user_id).first()


def folder_file_rows(*, user_id: str, folder_id: uuid.UUID) -> QuerySet:
    return File.objects.filter(user_id=user_id, folder_id=folder_id).values(
        "id", "path", "name", "created_date", "folder_id"
    )


def folder_stats_for(*, folders: list[Folder]) -> FolderStatsMap:
    rows = (
        File.objects.filter(
            folder_id__in=[folder.id for folder in folders],
            user_id__in={folder.user_id for folder in folders},
        )
        .values("folder_id", "user_id")
        .annotate(items=Count("id"), size=Sum("size"))
    )
    return {(row["folder_id"], row["user_id"]): (row["items"], row["size"]) for row in rows}
