from django.urls import path

from .views import (
    ChangesView,
    ContentItemsView,
    PushView,
    ScreenshotCommitView,
    ScreenshotImageURLView,
    ScreenshotUploadURLView,
    SyncStatusView,
)

urlpatterns = [
    path("status/", SyncStatusView.as_view(), name="sync-status"),
    path("changes/", ChangesView.as_view(), name="sync-changes"),
    path("content/", ContentItemsView.as_view(), name="sync-content"),
    path("push/", PushView.as_view(), name="sync-push"),
    path("screenshots/upload-url/", ScreenshotUploadURLView.as_view(), name="sync-screenshot-upload-url"),
    path("screenshots/commit/", ScreenshotCommitView.as_view(), name="sync-screenshot-commit"),
    path(
        "screenshots/<uuid:client_id>/image-url/",
        ScreenshotImageURLView.as_view(),
        name="sync-screenshot-image-url",
    ),
]
