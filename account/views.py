from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from django.conf import settings
from django.contrib.auth import get_user_model
from rest_framework.permissions import IsAuthenticated
from rest_framework_simplejwt.exceptions import AuthenticationFailed as SimpleJWTAuthenticationFailed
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer, TokenRefreshSerializer
from rest_framework_simplejwt.tokens import TokenError
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView
from core.api_schema import (
    AccountBadRequestSerializer,
    DetailErrorSerializer,
    ErrorMessageSerializer,
    ErrorOrDetailSerializer,
    ErrorOrWrappedDetailSerializer,
    LimitExceededSerializer,
    LoginBadRequestSerializer,
    LoginUnauthorizedSerializer,
    MsgSerializer,
    NonFieldErrorsSerializer,
    PlainBadRequestSerializer,
    WrappedDetailErrorSerializer,
)
from .renderers import UserRenderer
from .serializers import (
    AccountDeletedSerializer,
    AccountDeletionBadRequestSerializer,
    AccountDeletionRefusedSerializer,
    CoordinatedTokenObtainPairSerializer,
    CoordinatedTokenRefreshSerializer,
    DeleteAccountInputSerializer,
    EmailVerificationResponseSerializer,
    GoogleLoginInputSerializer,
    LoginResponseSerializer,
    LogoutInputSerializer,
    RefreshedTokenSerializer,
    ResendVerificationInputSerializer,
    SignupResponseSerializer,
    TokenPairSerializer,
    TokenRefusedSerializer,
    UserLoginSerializer,
    UserProfileSerializer,
    UserProfileUpdateSerializer,
    UserRegistrationSerializer,
    UserPasswordResetSerializer,
    UserChangePasswordSerializer,
    SendPasswordResetEmailSerializer,
)
import logging
from .utils import Util
from integrations.oauth.base import OAuthTransportError
from integrations.registry import get_oauth
from plans.throttling import SharedStructuredThrottleMixin
from utils.db import run_in_atomic_with_retry
from .deletion import delete_account, ensure_no_active_subscription, reauthenticate
from .tokens import (
    SessionRefreshToken,
    check_password_readonly,
    issue_token_pair_for_locked_user,
    revalidate_password_for_locked_user,
    revoke_session_refresh_tokens,
)
from django.utils.http import urlsafe_base64_decode
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.utils.encoding import smart_str, DjangoUnicodeDecodeError
from django.utils.translation import gettext_lazy as _

logger = logging.getLogger(__name__)

User = get_user_model()


def get_tokens_for_user(user):
    refresh = SessionRefreshToken.for_user(user)
    return {
        'refresh': str(refresh),
        'access': str(refresh.access_token),
    }


class UserRegistrationView(APIView):
    renderer_classes = [UserRenderer]

    @extend_schema(
        auth=[],
        request=UserRegistrationSerializer,
        responses={
            201: SignupResponseSerializer,
            400: AccountBadRequestSerializer,
            401: WrappedDetailErrorSerializer,
        },
        description="201 also when the verification email could not be sent; `msg` says so. "
        "401: a rejected Authorization header.",
    )
    def post(self, request, format=None):
        serializer = UserRegistrationSerializer(data=request.data)
        if serializer.is_valid(raise_exception=True):
            user = serializer.save()

            if settings.ENVIRONMENT != "production":
                user.is_verified = True
                user.is_active = True
                user.save(update_fields=["is_verified", "is_active", "updated_at"])
                token = get_tokens_for_user(user)
                return Response(
                    {
                        'token': token,
                        'msg': 'Registration Successful. Account verified automatically',
                    },
                    status=status.HTTP_201_CREATED
                )

            try:
                Util.send_verification_email(user)
            except Exception as exc:
                logger.error(
                    "Failed to send verification email to %s: %s", user.email, exc
                )
                return Response(
                    {
                        'msg': (
                            'Registration Successful but we could not send the '
                            'verification email. Please use resend verification.'
                        )
                    },
                    status=status.HTTP_201_CREATED,
                )
            
            return Response(
                {'msg': 'Registration Successful. Please check your email to verify your account'},
                status=status.HTTP_201_CREATED
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class UserLoginView(APIView):
    renderer_classes = [UserRenderer]

    @extend_schema(
        auth=[],
        request=UserLoginSerializer,
        responses={
            200: LoginResponseSerializer,
            400: LoginBadRequestSerializer,
            401: LoginUnauthorizedSerializer,
            403: NonFieldErrorsSerializer,
        },
        description="400: invalid fields (`errors.<field>`) or an unparseable body (`errors.detail`). "
        "401: wrong email or password (`errors.non_field_errors[0]`), or a rejected Authorization "
        "header (`errors.detail`). 403: the email is not verified yet (production only).",
    )
    def post(self, request, format=None):
        serializer = UserLoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"]
        password = serializer.validated_data["password"]

        user = User.objects.filter(email=email).only("id", "password").first()
        if user is None:
            return Response(
                {"errors": {"non_field_errors": ["Invalid Email or Password"]}},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        matched, needs_upgrade = check_password_readonly(password, user.password)
        if not matched:
            return Response(
                {"errors": {"non_field_errors": ["Invalid Email or Password"]}},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        user_pk = user.pk
        prechecked_hash = user.password

        def _issue_locked():
            locked_user = User.objects.select_for_update().filter(pk=user_pk).first()
            if locked_user is None or not revalidate_password_for_locked_user(
                locked_user,
                password,
                verified_hash=prechecked_hash,
                needs_upgrade=needs_upgrade,
            ):
                return "unauthorized", None

            if not locked_user.is_active or not locked_user.is_verified:
                if settings.ENVIRONMENT != "production":
                    locked_user.is_active = True
                    locked_user.is_verified = True
                    locked_user.save(update_fields=["is_active", "is_verified", "updated_at"])
                else:
                    return "unverified", None

            return "ok", issue_token_pair_for_locked_user(locked_user)

        outcome, token_pair = run_in_atomic_with_retry(_issue_locked)
        if outcome == "unauthorized":
            return Response(
                {"errors": {"non_field_errors": ["Invalid Email or Password"]}},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        if outcome == "unverified":
            return Response(
                {
                    "errors": {
                        "non_field_errors": [
                            "Please verify your email before logging in."
                        ]
                    }
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        return Response(
            {"token": token_pair, "msg": "Login Successful"},
            status=status.HTTP_200_OK,
        )


class UserProfileView(APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: UserProfileSerializer, 401: WrappedDetailErrorSerializer})
    def get(self, request, format=None):
        serializer = UserProfileSerializer(request.user)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        request=UserProfileUpdateSerializer,
        responses={
            200: UserProfileSerializer,
            400: AccountBadRequestSerializer,
            401: WrappedDetailErrorSerializer,
        },
    )
    def patch(self, request, format=None):
        serializer = UserProfileUpdateSerializer(request.user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(UserProfileSerializer(request.user).data, status=status.HTTP_200_OK)


class UserChangePasswordView(SharedStructuredThrottleMixin, APIView):
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]
    throttle_scope = "password_change"

    @extend_schema(
        request=UserChangePasswordSerializer,
        responses={
            200: MsgSerializer,
            400: AccountBadRequestSerializer,
            401: WrappedDetailErrorSerializer,
            429: LimitExceededSerializer,
            503: WrappedDetailErrorSerializer,
        },
    )
    def post(self, request, format=None):
        serializer = UserChangePasswordSerializer(
            data=request.data, context={'user': request.user}
        )
        serializer.is_valid(raise_exception=True)
        return Response(
            {'msg': 'Password Changed Successfully'},
            status=status.HTTP_200_OK
        )


class SendPasswordResetEmailView(APIView):
    renderer_classes = [UserRenderer]

    @extend_schema(
        auth=[],
        request=SendPasswordResetEmailSerializer,
        responses={200: MsgSerializer, 400: AccountBadRequestSerializer, 401: WrappedDetailErrorSerializer},
        description="400 also when the email could not be sent (`errors.non_field_errors[0]`). "
        "401: a rejected Authorization header.",
    )
    def post(self, request, format=None):
        serializer = SendPasswordResetEmailSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(
            {'msg': 'Password Reset link send. Please check your Email'},
            status=status.HTTP_200_OK
        )


class UserPasswordResetView(APIView):
    renderer_classes = [UserRenderer]

    @extend_schema(
        auth=[],
        request=UserPasswordResetSerializer,
        responses={200: MsgSerializer, 400: AccountBadRequestSerializer, 401: WrappedDetailErrorSerializer},
        description="`uid` and `token` come from the emailed link. 401: a rejected Authorization header.",
    )
    def post(self, request, uid, token, format=None):
        serializer = UserPasswordResetSerializer(
            data=request.data, context={'uid': uid, 'token': token}
        )
        serializer.is_valid(raise_exception=True)
        return Response(
            {'msg': 'Password Reset Successfully'},
            status=status.HTTP_200_OK
        )


class UserLogoutView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=LogoutInputSerializer,
        responses={200: MsgSerializer, 400: ErrorOrDetailSerializer, 401: DetailErrorSerializer},
    )
    def post(self, request):
        try:
            revoke_session_refresh_tokens(request.user.id, request.data.get('refresh'))
            return Response({'msg': 'Successfully logged out'}, status=status.HTTP_200_OK)
        except TokenError:
            return Response({'error': 'Invalid token'}, status=status.HTTP_400_BAD_REQUEST)


class GoogleLoginView(APIView):
    renderer_classes = [UserRenderer]

    @extend_schema(
        auth=[],
        request=GoogleLoginInputSerializer,
        responses={
            200: LoginResponseSerializer,
            400: ErrorOrWrappedDetailSerializer,
            401: WrappedDetailErrorSerializer,
            503: ErrorMessageSerializer,
        },
        description="400: a missing or rejected Google token (`error`). 503: Google could not be reached. "
        "401: a rejected Authorization header, or the account was deleted during the sign-in.",
    )
    def post(self, request, format=None):
        try:
            token = request.data.get('token')
            if not token:
                return Response({'error': 'Token is required'}, status=status.HTTP_400_BAD_REQUEST)

            idinfo = get_oauth().verify(token)
            email = idinfo["email"]
            existing_pk = User.objects.filter(email=email).values_list("pk", flat=True).first()

            def _sign_in():
                if existing_pk is None:
                    user = User(
                        email=email,
                        name=idinfo.get("name", "") or email.split("@")[0],
                        is_verified=True,
                        is_active=True,
                    )
                    user.set_unusable_password()
                    user.save()
                else:
                    user = User.objects.select_for_update().filter(pk=existing_pk).first()
                    if user is None:
                        raise SimpleJWTAuthenticationFailed(_("User not found"), code="user_not_found")
                    if not user.is_active or not user.is_verified:
                        user.is_active = True
                        user.is_verified = True
                        user.save(update_fields=["is_active", "is_verified", "updated_at"])
                return issue_token_pair_for_locked_user(user)

            token = run_in_atomic_with_retry(_sign_in)
            return Response(
                {'token': token, 'msg': 'Login Successful'},
                status=status.HTTP_200_OK
            )

        except ValueError as e:
            logger.warning("Google login rejected: %s", e)
            return Response(
                {'error': 'Invalid Google token'},
                status=status.HTTP_400_BAD_REQUEST
            )
        except OAuthTransportError:
            return Response(
                {'error': 'Connection error with Google servers. Please try again.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE
            )


class DeleteAccountView(SharedStructuredThrottleMixin, APIView):
    """Permanently delete the caller's account after re-authentication.

    POST (not DELETE) because the request carries credentials in its body.
    Uses the default renderer so errors keep the structured
    `{code, reason, message}` shape. See account/deletion.py.
    """

    permission_classes = [IsAuthenticated]
    throttle_scope = "account_delete"

    @extend_schema(
        request=DeleteAccountInputSerializer,
        responses={
            200: AccountDeletedSerializer,
            400: AccountDeletionBadRequestSerializer,
            401: DetailErrorSerializer,
            403: AccountDeletionRefusedSerializer,
            409: AccountDeletionRefusedSerializer,
            429: LimitExceededSerializer,
            503: AccountDeletionRefusedSerializer,
        },
    )
    def post(self, request):
        user = request.user
        ensure_no_active_subscription(user)
        password = request.data.get("password")
        verified_hash = reauthenticate(user, password, request.data.get("google_id_token"))
        if not delete_account(user, password, verified_hash):
            raise SimpleJWTAuthenticationFailed(_("User not found"), code="user_not_found")
        logger.info("Account %s deleted by its owner", user.pk)
        return Response({"status": "deleted", "msg": "Your account and its data were deleted."}, status=status.HTTP_200_OK)


class EmailVerificationView(APIView):
    renderer_classes = [UserRenderer]

    @extend_schema(
        auth=[],
        responses={
            200: EmailVerificationResponseSerializer,
            400: ErrorMessageSerializer,
            401: WrappedDetailErrorSerializer,
            404: ErrorMessageSerializer,
        },
        description="`uid` and `token` come from the emailed link. 401: a rejected Authorization header.",
    )
    def get(self, request, uid, token, format=None):
        try:
            id = smart_str(urlsafe_base64_decode(uid))
            user = User.objects.get(id=id)

            if not PasswordResetTokenGenerator().check_token(user, token):
                return Response(
                    {'error': 'Token is not valid or expired'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            if user.is_verified:
                return Response(
                    {'msg': 'Email already verified'},
                    status=status.HTTP_200_OK
                )

            user_pk = user.pk

            def _verify_and_issue():
                locked_user = User.objects.select_for_update().filter(pk=user_pk).first()
                if locked_user is None:
                    return "not_found", None
                if not PasswordResetTokenGenerator().check_token(locked_user, token):
                    return "invalid", None
                if locked_user.is_verified:
                    return "already_verified", None

                locked_user.is_verified = True
                locked_user.is_active = True
                locked_user.save(update_fields=["is_verified", "is_active", "updated_at"])
                return "ok", issue_token_pair_for_locked_user(locked_user, touch_user=False)

            outcome, token_pair = run_in_atomic_with_retry(_verify_and_issue)
            if outcome == "not_found":
                return Response(
                    {'error': 'User not found'},
                    status=status.HTTP_404_NOT_FOUND
                )
            if outcome == "invalid":
                return Response(
                    {'error': 'Token is not valid or expired'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            if outcome == "already_verified":
                return Response(
                    {'msg': 'Email already verified'},
                    status=status.HTTP_200_OK
                )

            return Response(
                {'token': token_pair, 'msg': 'Email verified successfully'},
                status=status.HTTP_200_OK
            )
            
        except DjangoUnicodeDecodeError:
            return Response(
                {'error': 'Invalid token'},
                status=status.HTTP_400_BAD_REQUEST
            )
        except User.DoesNotExist:
            return Response(
                {'error': 'User not found'},
                status=status.HTTP_404_NOT_FOUND
            )


class ResendVerificationView(APIView):
    renderer_classes = [UserRenderer]

    @extend_schema(
        auth=[],
        request=ResendVerificationInputSerializer,
        responses={
            200: MsgSerializer,
            400: WrappedDetailErrorSerializer,
            401: WrappedDetailErrorSerializer,
            503: NonFieldErrorsSerializer,
        },
        description="200 has the same body whether or not an unverified account exists. "
        "400: an unparseable body. 401: a rejected Authorization header.",
    )
    def post(self, request, format=None):
        email = request.data.get("email", "").strip().lower()
        success_msg = {
            'msg': 'If an unverified account exists for that email, a verification link has been sent.'
        }

        if not email:
            return Response(success_msg, status=status.HTTP_200_OK)

        try:
            user = User.objects.get(email=email)
            if not user.is_verified:
                try:
                    Util.send_verification_email(user)
                except Exception as exc:
                    logger.error(
                        "Failed to resend verification email to %s: %s", email, exc
                    )
                    return Response(
                        {
                            'errors': {
                                'non_field_errors': [
                                    'Unable to send the verification email right now. '
                                    'Please try again later.'
                                ]
                            }
                        },
                        status=status.HTTP_503_SERVICE_UNAVAILABLE,
                    )
        except User.DoesNotExist:
            pass

        return Response(success_msg, status=status.HTTP_200_OK)


@extend_schema_view(
    post=extend_schema(
        auth=[],
        request=TokenObtainPairSerializer,
        responses={200: TokenPairSerializer, 400: PlainBadRequestSerializer, 401: DetailErrorSerializer},
    )
)
class ObtainTokenView(TokenObtainPairView):
    serializer_class = CoordinatedTokenObtainPairSerializer


@extend_schema_view(
    post=extend_schema(
        auth=[],
        request=TokenRefreshSerializer,
        responses={200: RefreshedTokenSerializer, 400: PlainBadRequestSerializer, 401: TokenRefusedSerializer},
    )
)
class RefreshTokenView(TokenRefreshView):
    serializer_class = CoordinatedTokenRefreshSerializer
