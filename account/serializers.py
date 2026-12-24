import logging
import os
from .utils import Util
from .models import User
from drf_spectacular.utils import PolymorphicProxySerializer
from rest_framework import serializers, status
from rest_framework.exceptions import APIException, AuthenticationFailed
from rest_framework_simplejwt import serializers as simplejwt_serializers
from rest_framework_simplejwt.exceptions import AuthenticationFailed as SimpleJWTAuthenticationFailed
from django.contrib.auth.models import update_last_login
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from django.utils.encoding import smart_str, force_bytes, DjangoUnicodeDecodeError

from core.api_schema import DetailErrorSerializer
from utils.db import run_in_atomic_with_retry
from .deletion import verify_recent_google_reauth
from .tokens import (
    SESSION_ID_CLAIM,
    SessionRefreshToken,
    check_password_readonly,
    revalidate_password_for_locked_user,
    revoke_user_refresh_tokens,
    touch_user_for_token_coordination,
)

logger = logging.getLogger(__name__)


class GoogleReauthUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "Could not reach Google. Please try again."


def _validate_new_password(password: str, user=None) -> None:
    try:
        validate_password(password, user=user)
    except DjangoValidationError as exc:
        raise serializers.ValidationError({"password": list(exc.messages)})


def _revoke_user_refresh_tokens(user, *, lock_user: bool = True) -> None:
    """Blacklist all unexpired outstanding refresh tokens for the user after a credential change."""
    revoke_user_refresh_tokens(user, lock_user=lock_user)


def name_from_email(email):
    """Display name for an account created without one: the part before the "@"."""
    return email.split("@", 1)[0][:200]


class UserRegistrationSerializer(serializers.ModelSerializer):
    name = serializers.CharField(max_length=200, required=False, allow_blank=True)

    class Meta:
        model = User
        fields = ["email", "name", "password"]
        extra_kwargs = {"password": {"write_only": True}}

    def validate(self, attrs):
        email = attrs.get("email", "")
        name = (attrs.get("name", "") or "").strip() or (name_from_email(email) if email else "")
        _validate_new_password(attrs["password"], user=User(email=email, name=name))
        return attrs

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

    def update(self, instance, validated_data):
        if "name" in validated_data:
            instance.name = validated_data["name"]
            try:
                instance.save(update_fields=["name", "updated_at"])
            except User.NotUpdated:
                raise SimpleJWTAuthenticationFailed("User not found", code="user_not_found")
        return instance


class UserChangePasswordSerializer(serializers.Serializer):
    current_password = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=False,
        style={"input_type": "password"},
        write_only=True,
        help_text="Current password, required for accounts that have a password.",
    )
    google_id_token = serializers.CharField(
        required=False,
        allow_blank=False,
        write_only=True,
        help_text="Recent Google ID token, required for Google-only accounts without a password.",
    )
    password = serializers.CharField(
        max_length=255, style={"input_type": "password"}, write_only=True
    )

    class Meta:
        fields = ["current_password", "google_id_token", "password"]

    def validate(self, attrs):
        password = attrs.get("password")
        user = self.context.get("user")

        if user.has_usable_password():
            current_password = attrs.get("current_password")
            if not current_password:
                raise serializers.ValidationError(
                    {"current_password": ["Current password is required."]}
                )
            matched, _ = check_password_readonly(current_password, user.password)
            if not matched:
                raise serializers.ValidationError(
                    {"current_password": ["Current password is incorrect."]}
                )
        else:
            google_id_token = attrs.get("google_id_token")
            if not google_id_token:
                raise serializers.ValidationError(
                    {
                        "google_id_token": [
                            "Sign in with Google again to confirm changing your password."
                        ]
                    }
                )
            failure = verify_recent_google_reauth(user, google_id_token)
            if failure is not None:
                _, message, status_code = failure
                if status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
                    raise GoogleReauthUnavailable(message)
                raise serializers.ValidationError({"google_id_token": [message]})

        _validate_new_password(password, user=user)

        def _apply_change():
            locked_user = User.objects.select_for_update().filter(pk=user.pk).first()
            if locked_user is None:
                raise SimpleJWTAuthenticationFailed("User not found", code="user_not_found")
            if locked_user.has_usable_password():
                current_password = attrs.get("current_password")
                if not current_password or not locked_user.check_password(current_password):
                    raise serializers.ValidationError(
                        {"current_password": ["Current password is incorrect."]}
                    )
            locked_user.set_password(password)
            locked_user.save(update_fields=["password", "updated_at"])
            _revoke_user_refresh_tokens(locked_user, lock_user=False)
            return locked_user.password, locked_user.updated_at

        new_password_hash, new_updated_at = run_in_atomic_with_retry(_apply_change)
        user.password = new_password_hash
        user.updated_at = new_updated_at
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
            _validate_new_password(password, user=user)

            def _apply_reset() -> None:
                locked_user = User.objects.select_for_update().get(pk=user.pk)
                if not PasswordResetTokenGenerator().check_token(locked_user, token):
                    raise serializers.ValidationError("Token is not Valid or Expired")
                locked_user.set_password(password)
                locked_user.save(update_fields=["password", "updated_at"])
                _revoke_user_refresh_tokens(locked_user, lock_user=False)

            run_in_atomic_with_retry(_apply_reset)
            return attrs

        except (DjangoUnicodeDecodeError, User.DoesNotExist, ValueError):
            raise serializers.ValidationError("Token is not Valid or Expired")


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


class CoordinatedTokenObtainPairSerializer(simplejwt_serializers.TokenObtainPairSerializer):
    """Serialize password-based token issuance against concurrent password change/reset.

    Runs a read-only password pre-check outside the transaction to reject invalid
    credentials without locking `account_user`, then locks the user row inside a
    retryable atomic transaction, re-validates the password and active rule
    against the current locked row on every attempt, mints session-tagged tokens,
    and touches the row for CockroachDB MVCC coordination.
    """

    token_class = SessionRefreshToken

    def validate(self, attrs):
        jwt_settings = simplejwt_serializers.api_settings
        username = attrs[self.username_field]
        password = attrs["password"]

        candidate = User.objects.filter(**{self.username_field: username}).first()
        if candidate is None:
            User().set_password(password)
            raise AuthenticationFailed(
                self.error_messages["no_active_account"],
                "no_active_account",
            )

        matched, needs_upgrade = check_password_readonly(password, candidate.password)
        if not matched or not jwt_settings.USER_AUTHENTICATION_RULE(candidate):
            raise AuthenticationFailed(
                self.error_messages["no_active_account"],
                "no_active_account",
            )

        candidate_pk = candidate.pk
        prechecked_hash = candidate.password

        def _issue_locked():
            locked_user = User.objects.select_for_update().filter(pk=candidate_pk).first()
            if locked_user is None or not jwt_settings.USER_AUTHENTICATION_RULE(locked_user):
                raise AuthenticationFailed(
                    self.error_messages["no_active_account"],
                    "no_active_account",
                )
            if not revalidate_password_for_locked_user(
                locked_user,
                password,
                verified_hash=prechecked_hash,
                needs_upgrade=needs_upgrade,
            ):
                raise AuthenticationFailed(
                    self.error_messages["no_active_account"],
                    "no_active_account",
                )

            refresh = self.get_token(locked_user)
            data = {
                "refresh": str(refresh),
                "access": str(refresh.access_token),
            }
            if jwt_settings.UPDATE_LAST_LOGIN:
                update_last_login(None, locked_user)
            touch_user_for_token_coordination(locked_user.pk)
            return locked_user, data

        self.user, data = run_in_atomic_with_retry(_issue_locked)
        return data


class CoordinatedTokenRefreshSerializer(simplejwt_serializers.TokenRefreshSerializer):
    """Serialize refresh validation and rotation against per-user credential revocation and logout.

    Acquires a `SELECT ... FOR UPDATE` lock on the token owner's `User` row inside
    a retryable atomic transaction before re-verifying the blacklist and minting
    any rotated refresh token, so concurrent password change, password reset,
    account deletion, or session logout cannot miss a newly rotated
    `OutstandingToken` across instances (with `BLACKLIST_AFTER_ROTATION` either
    off or on).
    """

    token_class = SessionRefreshToken

    def validate(self, attrs):
        # Fast pre-check rejects invalid, expired, or already-blacklisted tokens
        # without opening a transaction or locking the User row.
        initial = self.token_class(attrs["refresh"])
        jwt_settings = simplejwt_serializers.api_settings
        user_id = initial.payload.get(jwt_settings.USER_ID_CLAIM)
        if not user_id:
            return super().validate(attrs)

        def _refresh_locked():
            try:
                user = User.objects.select_for_update().get(
                    **{jwt_settings.USER_ID_FIELD: user_id}
                )
            except (User.DoesNotExist, ValueError, DjangoValidationError):
                raise AuthenticationFailed(
                    self.error_messages["no_active_account"],
                    "no_active_account",
                )
            if not jwt_settings.USER_AUTHENTICATION_RULE(user):
                raise AuthenticationFailed(
                    self.error_messages["no_active_account"],
                    "no_active_account",
                )

            refresh = self.token_class(attrs["refresh"])
            data = {"access": str(refresh.access_token)}

            if jwt_settings.ROTATE_REFRESH_TOKENS:
                session_id = refresh.session_id
                if jwt_settings.BLACKLIST_AFTER_ROTATION:
                    refresh.blacklist()

                refresh.payload[SESSION_ID_CLAIM] = session_id
                refresh.set_jti()
                refresh.set_exp()
                refresh.set_iat()
                refresh.outstand()

                data["refresh"] = str(refresh)
                touch_user_for_token_coordination(user.pk)

            return data

        return run_in_atomic_with_retry(_refresh_locked)


class RefreshedTokenSerializer(serializers.Serializer):
    access = serializers.CharField()
    refresh = serializers.CharField(
        required=False,
        help_text="Present when JWT_ROTATE_REFRESH_TOKENS is enabled.",
    )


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
