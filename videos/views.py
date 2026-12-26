import logging
from contextlib import aclosing
from functools import partial

from django.http import JsonResponse, StreamingHttpResponse
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.api_schema import DetailErrorSerializer, LimitExceededSerializer, PlainFieldErrorsSerializer
from plans.models import UsageEvent
from plans.services import enforce_daily_limit, get_plan_for, record_usage
from videos.serializers import (
    ChatInputSerializer,
    SummaryInputSerializer,
    SummaryInternalErrorSerializer,
    SummaryResponseSerializer,
    TokenLimitResponseSerializer,
)
from videos.services.chat import build_chat_stream
from videos.services.summarize import SUMMARY_FAILED_MESSAGE, generate_summary

logger = logging.getLogger(__name__)

CHARS_PER_TOKEN = 3


class ChatStreamResponse(StreamingHttpResponse):
    async def __aiter__(self):
        # Django closes this iterator if send() is cancelled between tokens.
        # Propagate that close to the generator suspended at yield.
        async with aclosing(self._iterator) as stream:
            async for frame in stream:
                yield self.make_bytes(frame)


class ChatView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        serializer = ChatInputSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        data = serializer.validated_data
        user = request.user
        plan = get_plan_for(user)
        enforce_daily_limit(user, plan, UsageEvent.KIND_CHAT)

        stream = build_chat_stream(
            data["youtube_url"],
            data["query"][: plan.max_chat_query_chars],
            data.get("transcription", "")[: plan.transcript_token_budget * CHARS_PER_TOKEN],
            data["chat_history"],
            on_complete=partial(record_usage, user, UsageEvent.KIND_CHAT),
            asgi=hasattr(request, "scope"),
        )
        return ChatStreamResponse(stream, content_type="text/event-stream")


class SummaryView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        responses={
            200: SummaryResponseSerializer,
            400: PlainFieldErrorsSerializer,
            401: DetailErrorSerializer,
            429: LimitExceededSerializer,
            500: SummaryInternalErrorSerializer,
        }
    )
    def post(self, request, *args, **kwargs):
        serializer = SummaryInputSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        validated_data = serializer.validated_data

        youtube_url = validated_data.get("youtube_url")
        transcript = validated_data.get("transcription")
        slice_time = validated_data.get("slice_time", -1)

        if not youtube_url:
            return Response({"youtube_url": ["This field is required."]}, status=status.HTTP_400_BAD_REQUEST)
        if not transcript:
            return Response({"transcription": ["This field is required."]}, status=status.HTTP_400_BAD_REQUEST)

        plan = get_plan_for(request.user)
        enforce_daily_limit(request.user, plan, UsageEvent.KIND_SUMMARY)
        transcript = transcript[: plan.transcript_token_budget * CHARS_PER_TOKEN]

        try:
            data, http_status = generate_summary(youtube_url, transcript, slice_time)
            if http_status == 200:
                record_usage(request.user, UsageEvent.KIND_SUMMARY)
            return JsonResponse(data, status=http_status)
        except Exception:
            logger.exception("Unexpected error generating summary")
            return Response({"error": SUMMARY_FAILED_MESSAGE}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class TokenLimitView(APIView):
    """Transcript token budget for the caller's plan (guest plan when anonymous).

    Clients use this to slice transcripts before sending them to AI endpoints.
    """

    permission_classes = [AllowAny]

    @extend_schema(
        responses={200: TokenLimitResponseSerializer, 401: DetailErrorSerializer},
        description="401: a rejected Authorization header.",
    )
    def get(self, request):
        plan = get_plan_for(request.user)
        return JsonResponse(
            {"tokens": plan.transcript_token_budget, "charPerToken": CHARS_PER_TOKEN},
            status=status.HTTP_200_OK,
        )
