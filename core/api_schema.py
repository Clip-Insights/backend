"""Response envelopes shared across apps, for the OpenAPI document only.

Views keep building their bodies by hand; these serializers describe those bodies
so drf-spectacular can document them. They are never used to render a response,
so documenting a body cannot change it. tests/contracts/test_openapi.py checks
the recorded K1 bodies (contracts/http/v1/) against the generated schema, which
keeps these descriptions honest.
"""
from drf_spectacular.extensions import OpenApiSerializerExtension
from drf_spectacular.utils import PolymorphicProxySerializer
from rest_framework import serializers


class DetailErrorSerializer(serializers.Serializer):
    """DRF's default error body, e.g. a 401 on a route without UserRenderer."""

    detail = serializers.CharField()


class ErrorMessageSerializer(serializers.Serializer):
    """Plain error envelope used by hand-built views: {"error": "..."}."""

    error = serializers.CharField()


class PlainFieldErrorsSerializer(serializers.Serializer):
    """DRF field validation error map on routes without UserRenderer: {"<field>": ["message", ...]}."""


class _PlainFieldErrorsExtension(OpenApiSerializerExtension):
    target_class = "core.api_schema.PlainFieldErrorsSerializer"

    def map_serializer(self, auto_schema, direction):
        return {
            "type": "object",
            "additionalProperties": {
                "type": "array",
                "items": {"type": "string"},
            },
        }


class LimitExceededSerializer(serializers.Serializer):
    """Structured 429 body from plans.services.LimitExceeded and plans.throttling.RateLimited.

    `resets_at` is omitted (never null) when waiting does not help (zero plan limit,
    storage full, max file size, or cloud sync unavailable).
    """

    code = serializers.ChoiceField(choices=["limit_exceeded"])
    reason = serializers.CharField()
    message = serializers.CharField()
    cta = serializers.ChoiceField(choices=["upgrade", "wait"])
    resets_at = serializers.DateTimeField(
        required=False,
        help_text="UTC ISO-8601 (`+00:00`) moment the next allowance returns or the throttle expires; "
        "omitted when waiting does not help.",
    )


class WrappedDetailSerializer(serializers.Serializer):
    detail = serializers.CharField()


class WrappedDetailErrorSerializer(serializers.Serializer):
    """A DRF error re-wrapped by account.renderers.UserRenderer: {"errors": {"detail": "..."}}."""

    errors = WrappedDetailSerializer()


class NonFieldErrorListSerializer(serializers.Serializer):
    non_field_errors = serializers.ListField(child=serializers.CharField(), min_length=1)


class NonFieldErrorsSerializer(serializers.Serializer):
    """A request-level refusal on account routes: {"errors": {"non_field_errors": ["message", ...]}}."""

    errors = NonFieldErrorListSerializer()


class FieldErrorsSerializer(serializers.Serializer):
    """Validation and login errors on account routes.

    {"errors": {"<field>" | "non_field_errors": ["message", ...]}}. Clients show
    `errors.non_field_errors[0]` when present, else the first field message.
    """

    errors = serializers.DictField(child=serializers.ListField(child=serializers.CharField()))


# Login errors come in more than one shape. UserRenderer wraps any DRF error, so a
# malformed body (400) or a rejected Authorization header (401, checked before the
# view runs) arrives as {"errors": {"detail": ..., ...}}, while the view's own
# refusals carry field or non-field messages.
LoginBadRequestSerializer = PolymorphicProxySerializer(
    component_name="LoginBadRequest",
    serializers=[FieldErrorsSerializer, WrappedDetailErrorSerializer],
    resource_type_field_name=None,
)
LoginUnauthorizedSerializer = PolymorphicProxySerializer(
    component_name="LoginUnauthorized",
    serializers=[NonFieldErrorsSerializer, WrappedDetailErrorSerializer],
    resource_type_field_name=None,
)


class MsgSerializer(serializers.Serializer):
    """Plain confirmation used by account and billing views: {"msg": "..."}."""

    msg = serializers.CharField()


class MessageSerializer(serializers.Serializer):
    """Plain confirmation used by file views: {"message": "..."}."""

    message = serializers.CharField()


# Any view that reads request.data answers an unparseable body with DRF's own error,
# next to the refusals it builds itself.
AccountBadRequestSerializer = PolymorphicProxySerializer(
    component_name="AccountBadRequest",
    serializers=[FieldErrorsSerializer, WrappedDetailErrorSerializer],
    resource_type_field_name=None,
)
PlainBadRequestSerializer = PolymorphicProxySerializer(
    component_name="PlainBadRequest",
    serializers=[PlainFieldErrorsSerializer, DetailErrorSerializer],
    resource_type_field_name=None,
)
ErrorOrDetailSerializer = PolymorphicProxySerializer(
    component_name="ErrorOrDetail",
    serializers=[ErrorMessageSerializer, DetailErrorSerializer],
    resource_type_field_name=None,
)
ErrorOrWrappedDetailSerializer = PolymorphicProxySerializer(
    component_name="ErrorOrWrappedDetail",
    serializers=[ErrorMessageSerializer, WrappedDetailErrorSerializer],
    resource_type_field_name=None,
)
