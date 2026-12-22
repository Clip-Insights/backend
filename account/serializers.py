import logging
import os
from .utils import Util
from .models import User
from drf_spectacular.utils import PolymorphicProxySerializer
from rest_framework import serializers
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from django.utils.encoding import smart_str, force_bytes, DjangoUnicodeDecodeError

from core.api_schema import DetailErrorSerializer

logger = logging.getLogger(__name__)


def name_from_email(email):
    """Display name for an account created without one: the part before the "@"."""
    return email.split("@", 1)[0][:200]


class UserRegistrationSerializer(serializers.ModelSerializer):
    # Optional so sign-up needs only email and password. The model column stays
    # required: create() fills a blank name from the email, the same fallback the
    # Google sign-up path uses, so greetings and emails never show an empty name.
    name = serializers.CharField(max_length=200, required=False, allow_blank=True)

    class Meta:
        model = User
        fields = ["email", "name", "password"]
        extra_kwargs = {"password": {"write_only": True}}

    def create(self, validate_data):
        name = (validate_data.pop("name", "") or "").strip()
        return User.objects.create_user(
            name=name or name_from_email(validate_data["email"]),
            **validate_data,
        )


class UserLoginSerializer(serializers.ModelSerializer):
    email = serializers.EmailField(max_length=255)

    class Meta:
        model = User
        fields = ["email", "password"]


class UserProfileSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ["id", "email", "name"]


class UserProfileUpdateSerializer(serializers.ModelSerializer):
    """Only the display name can be changed here; the email is the sign-in identity."""

    name = serializers.CharField(max_length=200, allow_blank=False, trim_whitespace=True)

    class Meta:
        model = User
        fields = ["name"]


class UserChangePasswordSerializer(serializers.Serializer):
    password = serializers.CharField(
        max_length=255, style={"input_type": "password"}, write_only=True
    )

    class Meta:
        fields = ["password"]

    def validate(self, attrs):
        password = attrs.get("password")
        user = self.context.get("user")

        user.set_password(password)
        user.save()
        return attrs


class SendPasswordResetEmailSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=255)

    class Meta:
        fields = ["email"]

    def validate(self, attrs):
        email = attrs.get("email")

        if User.objects.filter(email=email).exists():
            user = User.objects.get(email=email)
            uid = urlsafe_base64_encode(force_bytes(str(user.id)))
            token = PasswordResetTokenGenerator().make_token(user)
            domain = os.getenv('EMAIL_URL_DOMAIN', 'http://localhost:3000/')
            link = domain + "reset-password/" + uid + "/" + token

            data = {
                "subject": "Password Reset Request",
                "link": link,
                "username": user.name,
                "to_email": user.email,
            }
            try:
                Util.send_email(data)
            except Exception as exc:
                # Don't leak SMTP internals to the client, but log the real
                # server response (e.g. the SMTPAuthenticationError code) so
                # the cause is visible in Cloud Run logs.
                logger.error(
                    "Failed to send password reset email to %s: %s", email, exc
                )
                raise serializers.ValidationError(
                    "Unable to send the password reset email right now. "
                    "Please try again later."
                )
            return attrs
        else:
            raise serializers.ValidationError("You are not a Registered User")


class UserPasswordResetSerializer(serializers.Serializer):
    password = serializers.CharField(
        max_length=255, style={"input_type": "password"}, write_only=True
    )

    class Meta:
        fields = ["password"]

    def validate(self, attrs):
        try:
            password = attrs.get("password")
            uid = self.context.get("uid")
            token = self.context.get("token")

            id = smart_str(urlsafe_base64_decode(uid))
            user = User.objects.get(id=id)

            if not PasswordResetTokenGenerator().check_token(user, token):
                raise serializers.ValidationError("Token is not Valid or Expired")
            user.set_password(password)
            user.save()
            return attrs

        except DjangoUnicodeDecodeError as identifier:
            PasswordResetTokenGenerator().check_token(user, token)
            raise serializers.ValidationError("Token is not Valid or Expired")



# Response envelopes for the OpenAPI document; the login view builds its body by hand.


class TokenPairSerializer(serializers.Serializer):
    refresh = serializers.CharField()
    access = serializers.CharField()


class LoginResponseSerializer(serializers.Serializer):
    token = TokenPairSerializer()
    msg = serializers.CharField()


class SignupResponseSerializer(serializers.Serializer):
    msg = serializers.CharField()
    token = TokenPairSerializer(
        required=False, help_text="Only outside production, where accounts are verified automatically."
    )


class EmailVerificationResponseSerializer(serializers.Serializer):
    msg = serializers.CharField()
    token = TokenPairSerializer(
        required=False, help_text="Omitted when the email was already verified; the user signs in as usual."
    )


class RefreshedTokenSerializer(serializers.Serializer):
    access = serializers.CharField()


class TokenRefusedSerializer(serializers.Serializer):
    """simplejwt's body for a token it rejects."""

    detail = serializers.CharField()
    code = serializers.CharField()


class AccountDeletedSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=["deleted"])
    msg = serializers.CharField()


class AccountDeletionRefusedSerializer(serializers.Serializer):
    """Body of account.deletion.AccountDeletionRefused."""

    code = serializers.ChoiceField(choices=["account_deletion_refused"])
    reason = serializers.CharField()
    message = serializers.CharField()


AccountDeletionBadRequestSerializer = PolymorphicProxySerializer(
    component_name="AccountDeletionBadRequest",
    serializers=[AccountDeletionRefusedSerializer, DetailErrorSerializer],
    resource_type_field_name=None,
)


# Request bodies that the views read straight from request.data.


class LogoutInputSerializer(serializers.Serializer):
    refresh = serializers.CharField()


class GoogleLoginInputSerializer(serializers.Serializer):
    token = serializers.CharField(help_text="Google ID token")


class ResendVerificationInputSerializer(serializers.Serializer):
    email = serializers.CharField(allow_blank=True)


class DeleteAccountInputSerializer(serializers.Serializer):
    password = serializers.CharField(required=False, help_text="For accounts that have a password.")
    google_id_token = serializers.CharField(
        required=False, help_text="For Google-only accounts: a token from a new Google sign-in."
    )
