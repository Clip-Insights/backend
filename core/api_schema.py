"""Response envelopes shared across apps, for the OpenAPI document only.

Views keep building their bodies by hand; these serializers describe those bodies
so drf-spectacular can document them. They are never used to render a response,
so documenting a body cannot change it. tests/contracts/test_openapi.py checks
the recorded K1 bodies (contracts/http/v1/) against the generated schema, which
keeps these descriptions honest.
"""
from rest_framework import serializers


class DetailErrorSerializer(serializers.Serializer):
    """DRF's default error body, e.g. a 401 on a route without UserRenderer."""

    detail = serializers.CharField()


class WrappedDetailSerializer(serializers.Serializer):
    detail = serializers.CharField()


class WrappedDetailErrorSerializer(serializers.Serializer):
    """A DRF error re-wrapped by account.renderers.UserRenderer: {"errors": {"detail": "..."}}."""

    errors = WrappedDetailSerializer()


class FieldErrorsSerializer(serializers.Serializer):
    """Validation and login errors on account routes.

    {"errors": {"<field>" | "non_field_errors": ["message", ...]}}. Clients show
    `errors.non_field_errors[0]` when present, else the first field message.
    """

    errors = serializers.DictField(child=serializers.ListField(child=serializers.CharField()))
