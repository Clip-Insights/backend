import json
import logging

from django.utils.dateparse import parse_datetime
from django.utils.timezone import is_naive, now
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from billing.models import CheckoutLease, PaddlePlanMap, Subscription
from billing.serializers import (
    BillingCatalogResponseSerializer,
    CheckoutConfigResponseSerializer,
    CheckoutConflictSerializer,
    CheckoutInputSerializer,
    PortalSessionResponseSerializer,
    SubscriptionResponseSerializer,
    WebhookAcceptedSerializer,
)
from billing.services import apply_subscription_event, reserve_checkout
from core.api_schema import (
    DetailErrorSerializer,
    ErrorMessageSerializer,
    MsgSerializer,
    PlainBadRequestSerializer,
)
from integrations.registry import get_payment
from plans.models import Plan

logger = logging.getLogger(__name__)


class BillingCatalogView(APIView):
    """Purchase metadata for the pricing page: which plans are buyable, their
    annual price, and the Paddle price ids. Plan limits come from /api/plans/."""

    permission_classes = [AllowAny]

    @extend_schema(auth=[], responses={200: BillingCatalogResponseSerializer})
    def get(self, request):
        catalog = [
            {
                "plan_slug": m.plan.slug,
                "monthly_price_usd": float(m.plan.monthly_price_usd),
                "annual_price_usd": float(m.annual_price_usd),
                "paddle_price_id_monthly": m.paddle_price_id_monthly,
                "paddle_price_id_annual": m.paddle_price_id_annual,
            }
            for m in PaddlePlanMap.objects.filter(plan__is_active=True).select_related("plan")
        ]
        return Response({"catalog": catalog})


class SubscriptionView(APIView):
    """The signed-in user's Paddle subscription state (plan/usage: /api/plans/me/)."""

    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: SubscriptionResponseSerializer, 401: DetailErrorSerializer})
    def get(self, request):
        subscription = Subscription.objects.filter(user=request.user).select_related("plan").first()
        return Response({
            "checkout_pending": CheckoutLease.objects.filter(user=request.user, expires_at__gt=now()).exists(),
            "subscription": {
                "plan_slug": subscription.plan.slug,
                "status": subscription.status,
                "billing_cycle": subscription.billing_cycle,
                "current_period_end": subscription.current_period_end,
                "cancel_at_period_end": subscription.cancel_at_period_end,
            } if subscription else None,
        })


class CheckoutConfigView(APIView):
    """Everything Paddle.js needs to open the overlay checkout for a plan.

    No server-side transaction is created: the browser opens the checkout with
    a price id, and the webhook brings the resulting subscription back to us
    (with our user id in custom_data).
    """

    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=CheckoutInputSerializer,
        responses={
            200: CheckoutConfigResponseSerializer,
            400: PlainBadRequestSerializer,
            401: DetailErrorSerializer,
            409: CheckoutConflictSerializer,
            503: ErrorMessageSerializer,
        },
    )
    def post(self, request):
        serializer = CheckoutInputSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        plan_slug = serializer.validated_data["plan_code"]
        cycle = serializer.validated_data["billing_cycle"]

        plan = Plan.objects.filter(slug=plan_slug, is_active=True).first()
        if plan is None or plan.monthly_price_usd <= 0:
            return Response({"plan_code": ["This plan cannot be purchased."]}, status=status.HTTP_400_BAD_REQUEST)

        mapping = PaddlePlanMap.objects.filter(plan=plan).first()
        price_id = mapping and (
            mapping.paddle_price_id_monthly if cycle == "monthly" else mapping.paddle_price_id_annual
        )
        if not price_id:
            return Response(
                {"error": "This plan is not synced with Paddle yet. Run `manage.py setup_billing`."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        payment = get_payment()
        checkout_id, conflict = reserve_checkout(request.user)
        if conflict:
            message = ("Manage your existing subscription before starting another."
                       if conflict == "subscription_active" else "A checkout is already in progress.")
            return Response({"code": conflict, "error": message}, status=status.HTTP_409_CONFLICT)
        return Response({
            "checkout_id": str(checkout_id),
            "environment": payment.environment,
            "client_token": payment.client_token,
            "price_id": price_id,
            "email": request.user.email,
            "user_id": str(request.user.id),
        })


class ReleaseCheckoutInput(serializers.Serializer):
    checkout_id = serializers.UUIDField()


class ReleaseCheckoutView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=ReleaseCheckoutInput, responses={204: None, 400: PlainBadRequestSerializer, 401: DetailErrorSerializer})
    def post(self, request):
        body = ReleaseCheckoutInput(data=request.data)
        body.is_valid(raise_exception=True)
        CheckoutLease.objects.filter(user=request.user, pk=body.validated_data["checkout_id"]).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class CancelSubscriptionView(APIView):
    """Schedule cancellation at period end (the webhook records the change)."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=None,
        responses={
            200: MsgSerializer,
            400: ErrorMessageSerializer,
            401: DetailErrorSerializer,
            502: ErrorMessageSerializer,
        },
    )
    def post(self, request):
        subscription = Subscription.objects.filter(user=request.user).first()
        if not subscription or not subscription.paddle_subscription_id or not subscription.is_active:
            return Response({"error": "No active subscription to cancel."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            get_payment().cancel_subscription(subscription.paddle_subscription_id)
        except Exception as e:
            logger.error("Paddle cancel failed for %s: %s", subscription.paddle_subscription_id, e)
            return Response({"error": "Cancellation failed. Try again."}, status=status.HTTP_502_BAD_GATEWAY)
        Subscription.objects.filter(
            pk=subscription.pk, paddle_subscription_id=subscription.paddle_subscription_id,
            status__in=("active", "trialing"),
        ).update(cancel_at_period_end=True)
        return Response({"msg": "Subscription will cancel at the end of the current period."})


class PortalSessionView(APIView):
    """Temporary links to Paddle's billing pages: update the card, see invoices, cancel.

    The only way out of a past-due or paused subscription inside the app.
    """

    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=None,
        responses={
            200: PortalSessionResponseSerializer,
            400: ErrorMessageSerializer,
            401: DetailErrorSerializer,
            502: ErrorMessageSerializer,
        },
    )
    def post(self, request):
        subscription = Subscription.objects.filter(user=request.user).first()
        if not subscription or not subscription.paddle_customer_id or not subscription.paddle_subscription_id:
            return Response({"error": "No subscription to manage."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            links = get_payment().create_portal_session(
                subscription.paddle_customer_id, subscription.paddle_subscription_id)
        except Exception as e:
            logger.error("Paddle portal session failed for %s: %s", subscription.paddle_subscription_id, e)
            return Response({"error": "Billing page unavailable. Try again."}, status=status.HTTP_502_BAD_GATEWAY)
        return Response(links)


class PaddleWebhookView(APIView):
    """Receives Paddle notifications. Signature-verified, so AllowAny is safe."""

    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        auth=[],
        parameters=[OpenApiParameter("Paddle-Signature", str, OpenApiParameter.HEADER, required=True)],
        request=OpenApiTypes.OBJECT,
        responses={200: WebhookAcceptedSerializer, 400: ErrorMessageSerializer},
    )
    def post(self, request):
        payment = get_payment()
        signature = request.headers.get("Paddle-Signature", "")
        if not payment.verify_webhook(request.body, signature):
            logger.warning("Rejected Paddle webhook with bad signature")
            return Response({"error": "invalid signature"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            event = json.loads(request.body)
        except json.JSONDecodeError:
            return Response({"error": "invalid payload"}, status=status.HTTP_400_BAD_REQUEST)

        if not isinstance(event, dict) or not isinstance(event.get("event_type"), str):
            return Response({"error": "invalid payload"}, status=status.HTTP_400_BAD_REQUEST)
        event_type = event["event_type"]
        if event_type.startswith("subscription."):
            event_id = event.get("event_id")
            try:
                occurred_at = parse_datetime(event.get("occurred_at"))
            except (TypeError, ValueError):
                occurred_at = None
            if (not isinstance(event_id, str) or not event_id.strip() or len(event_id) > 64
                    or not isinstance(event.get("data"), dict) or not occurred_at or is_naive(occurred_at)):
                return Response({"error": "invalid event metadata"}, status=status.HTTP_400_BAD_REQUEST)
            apply_subscription_event(event_type, event.get("data") or {}, event_id=event_id, occurred_at=occurred_at)
        else:
            logger.info("Ignoring Paddle event %s", event_type)
        return Response({"ok": True})
