from django.contrib import admin

from .models import Insight, Note, Screenshot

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
