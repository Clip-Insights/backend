from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.api_schema import DetailErrorSerializer, LimitExceededSerializer, PlainFieldErrorsSerializer
from plans.throttling import StructuredThrottleMixin

from .models import Screenshot, live
from .serializers import (
    PUSH_SERIALIZERS,
    ChangesQuerySerializer,
    CommitSerializer,
    ContentQuerySerializer,
    PushResponseSerializer,
    PushSerializer,
    ScreenshotCommitResponseSerializer,
    ScreenshotImageURLResponseSerializer,
    ScreenshotUploadURLResponseSerializer,
    SyncBadRequestSerializer,
    SyncChangesResponseSerializer,
    SyncContentResponseSerializer,
    SyncErrorSerializer,
    SyncStatusResponseSerializer,
    UploadRequestSerializer,
)
from .services import (
    DOWNLOAD_URL_TTL,
    STATUS_REJECTED,
    ItemRejected,
    SyncError,
    apply_push_item,
    changes_since,
    commit_screenshot,
    content_items,
    image_url,
    payload,
    request_screenshot_upload,
    require_mode,
    status_payload,
)


class SyncStatusView(StructuredThrottleMixin, APIView):
    """Sync mode (enabled / read_only / unavailable), quota and per-video caps."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "sync_read"

    @extend_schema(
        responses={
            200: SyncStatusResponseSerializer,
            401: DetailErrorSerializer,
            429: LimitExceededSerializer,
        }
    )
    def get(self, request):
        return Response(status_payload(request.user), status=status.HTTP_200_OK)


class ChangesView(StructuredThrottleMixin, APIView):
    """Incremental pull: every change (including tombstones) after `since`."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "sync_read"

    @extend_schema(
        responses={
            200: SyncChangesResponseSerializer,
            400: SyncBadRequestSerializer,
            401: DetailErrorSerializer,
            410: SyncErrorSerializer,
            429: LimitExceededSerializer,
        }
    )
    def get(self, request):
        require_mode(request.user, write=False)
        query = ChangesQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        data = changes_since(request.user, query.validated_data.get("since") or None, query.validated_data["limit"])
        return Response(data, status=status.HTTP_200_OK)


class ContentItemsView(StructuredThrottleMixin, APIView):
    """All live items for one piece of content, for re-hydrating an evicted cache."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "sync_read"

    @extend_schema(
        responses={
            200: SyncContentResponseSerializer,
            400: PlainFieldErrorsSerializer,
            401: DetailErrorSerializer,
            429: LimitExceededSerializer,
        }
    )
    def get(self, request):
        require_mode(request.user, write=False)
        query = ContentQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        items = content_items(request.user, query.validated_data["platform"], query.validated_data["content_id"])
        return Response({"items": items}, status=status.HTTP_200_OK)


class PushView(StructuredThrottleMixin, APIView):
    """Batch upsert/delete. Each item succeeds or fails on its own."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "sync_push"

    @extend_schema(
        responses={
            200: PushResponseSerializer,
            400: PlainFieldErrorsSerializer,
            401: DetailErrorSerializer,
            429: LimitExceededSerializer,
        }
    )
    def post(self, request):
        plan, mode = require_mode(request.user, write=False)
        batch = PushSerializer(data=request.data)
        batch.is_valid(raise_exception=True)

        results = []
        for raw in batch.validated_data["items"]:
            item_type = raw.get("type")
            ref = {"type": item_type, "client_id": raw.get("client_id"), "content_id": raw.get("content_id")}
            serializer_class = PUSH_SERIALIZERS.get(item_type)
            if serializer_class is None:
                results.append({**ref, "status": STATUS_REJECTED, "reason": "invalid", "message": "Unknown item type."})
                continue
            serializer = serializer_class(data=raw)
            if not serializer.is_valid():
                results.append(
                    {
                        **ref,
                        "status": STATUS_REJECTED,
                        "reason": "invalid",
                        "message": "The item failed validation.",
                        "errors": serializer.errors,
                    }
                )
                continue
            try:
                outcome, obj = apply_push_item(request.user, plan, mode, item_type, serializer.validated_data)
            except ItemRejected as rejected:
                results.append(
                    {**ref, "status": STATUS_REJECTED, "reason": rejected.reason, "message": rejected.message}
                )
                continue
            results.append({**ref, "status": outcome, "item": payload(obj)})
        return Response({"results": results}, status=status.HTTP_200_OK)


class ScreenshotUploadURLView(StructuredThrottleMixin, APIView):
    """Step 1 of an upload: reserve quota and get a presigned PUT URL."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "sync_upload"

    @extend_schema(
        responses={
            200: ScreenshotUploadURLResponseSerializer,
            400: PlainFieldErrorsSerializer,
            401: DetailErrorSerializer,
            409: SyncErrorSerializer,
            429: LimitExceededSerializer,
        }
    )
    def post(self, request):
        serializer = UploadRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = request_screenshot_upload(request.user, serializer.validated_data)
        return Response(
            {"status": result["status"], "screenshot": payload(result["screenshot"]), "upload": result["upload"]},
            status=status.HTTP_200_OK,
        )


class ScreenshotCommitView(StructuredThrottleMixin, APIView):
    """Step 3 of an upload: verify the object in the bucket and publish the row."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "sync_commit"

    @extend_schema(
        responses={
            200: ScreenshotCommitResponseSerializer,
            400: PlainFieldErrorsSerializer,
            401: DetailErrorSerializer,
            404: SyncErrorSerializer,
            409: SyncErrorSerializer,
            422: SyncErrorSerializer,
            429: LimitExceededSerializer,
        }
    )
    def post(self, request):
        serializer = CommitSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = commit_screenshot(request.user, serializer.validated_data["client_id"])
        return Response(
            {"status": result["status"], "screenshot": payload(result["screenshot"])}, status=status.HTTP_200_OK
        )


class ScreenshotImageURLView(StructuredThrottleMixin, APIView):
    """Fresh presigned GET for a screenshot whose earlier URL expired."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "sync_read"

    @extend_schema(
        responses={
            200: ScreenshotImageURLResponseSerializer,
            401: DetailErrorSerializer,
            404: SyncErrorSerializer,
            429: LimitExceededSerializer,
        }
    )
    def get(self, request, client_id):
        require_mode(request.user, write=False)
        screenshot = live(Screenshot.objects.filter(user=request.user, client_id=client_id)).first()
        if screenshot is None:
            raise SyncError("not_found", "Screenshot not found.", status.HTTP_404_NOT_FOUND)
        return Response(
            {"image_url": image_url(screenshot), "expires_in": int(DOWNLOAD_URL_TTL.total_seconds())},
            status=status.HTTP_200_OK,
        )
