from django.contrib import admin

from .models import Insight, Note, ObjectDeletion, Screenshot, SyncState

COMMON_FILTERS = ("platform", "deleted_at")
COMMON_READONLY = ("id", "server_updated_at")


@admin.register(Note)
class NoteAdmin(admin.ModelAdmin):
    list_display = ("client_id", "user", "content_id", "video_timestamp", "client_updated_at", "deleted_at")
    list_filter = COMMON_FILTERS
    search_fields = ("content_id", "user__email")
    readonly_fields = COMMON_READONLY


@admin.register(Screenshot)
class ScreenshotAdmin(admin.ModelAdmin):
    list_display = ("client_id", "user", "content_id", "status", "size_bytes", "client_updated_at", "deleted_at")
    list_filter = ("status", *COMMON_FILTERS)
    search_fields = ("content_id", "user__email", "storage_key")
    readonly_fields = COMMON_READONLY


@admin.register(Insight)
class InsightAdmin(admin.ModelAdmin):
    list_display = ("kind", "user", "content_id", "client_updated_at", "deleted_at")
    list_filter = ("kind", *COMMON_FILTERS)
    search_fields = ("content_id", "user__email")
    readonly_fields = COMMON_READONLY


@admin.register(SyncState)
class SyncStateAdmin(admin.ModelAdmin):
    list_display = ("user", "read_only_since", "updated_at")
    search_fields = ("user__email",)
    readonly_fields = ("updated_at",)


@admin.register(ObjectDeletion)
class ObjectDeletionAdmin(admin.ModelAdmin):
    """Storage deletes still pending; rows with attempts > 0 have failed before."""

    list_display = ("storage", "key", "reason", "attempts", "created_at", "updated_at")
    list_filter = ("storage", "reason")
    search_fields = ("key",)
    readonly_fields = ("id", "created_at", "updated_at")
