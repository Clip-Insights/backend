"""Self-service account deletion.

Order of checks: an active paid subscription refuses the request (the user
must cancel first, so Paddle never bills a deleted account), then the caller
re-authenticates:

- accounts with a usable password send that password;
- Google-only accounts (unusable password) send a fresh Google ID token from
  a new Google sign-in. It must verify against our client ids, belong to the
  account's email and have been issued within GOOGLE_REAUTH_MAX_AGE, so a
  token captured earlier (or the long-lived JWT alone) cannot delete the
  account.

Both checks run again on the locked user row in every deletion attempt, since a
password change, reset or billing webhook can commit after the first check.

Deletion removes the user row inside one transaction. Database records
cascade or are removed by pre_delete signals (sync rows, files and folders,
which store user_id without a foreign key). Storage objects (screenshots,
PDFs) are queued in that transaction and deleted after commit; failures are
retried by `cleanup_sync` and never block the deletion. Outstanding refresh
tokens are blacklisted first, since their user link is SET_NULL.
"""
from datetime import UTC, datetime, timedelta

from django.contrib.auth import get_user_model
from django.utils.timezone import now
from rest_framework import status
from rest_framework.exceptions import APIException

from integrations.oauth.base import OAuthTransportError
from integrations.registry import get_oauth
from utils.db import run_in_atomic_with_retry
from .tokens import check_password_readonly, revalidate_password_for_locked_user, revoke_user_refresh_tokens

GOOGLE_REAUTH_MAX_AGE = timedelta(minutes=10)


class AccountDeletionRefused(APIException):
    def __init__(self, reason: str, message: str, status_code: int):
        self.status_code = status_code
        super().__init__(detail={"code": "account_deletion_refused", "reason": reason, "message": message})


def blocking_subscription(user):
    """The subscription that would keep billing a deleted account, if any.

    Anything not canceled and not already scheduled to cancel at period end
    (active, trialing, past_due with retries pending, paused).
    """
    from billing.models import Subscription

    subscription = Subscription.objects.filter(user=user).first()
    if subscription and subscription.status != "canceled" and not subscription.cancel_at_period_end:
        return subscription
    return None


def ensure_no_active_subscription(user) -> None:
    if blocking_subscription(user):
        raise AccountDeletionRefused(
            "active_subscription",
            "You have an active subscription. Cancel it first (Account > Billing), then delete your account.",
            status.HTTP_409_CONFLICT,
        )


def verify_recent_google_reauth(user, google_id_token: str | None) -> tuple[str, str, int] | None:
    """Verify a fresh Google ID token for a Google-only account.

    Returns None when valid, or (reason, message, http_status) when refused.
    """
    if not google_id_token:
        return (
            "credentials_required",
            "Sign in with Google again to confirm.",
            status.HTTP_400_BAD_REQUEST,
        )
    try:
        info = get_oauth().verify(google_id_token)
    except OAuthTransportError:
        return (
            "google_unavailable",
            "Could not reach Google. Please try again.",
            status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    except ValueError:
        return (
            "reauthentication_failed",
            "The Google sign-in could not be verified.",
            status.HTTP_403_FORBIDDEN,
        )
    if (info.get("email") or "").lower() != user.email.lower():
        return (
            "reauthentication_failed",
            "Sign in with the Google account of this profile.",
            status.HTTP_403_FORBIDDEN,
        )
    issued_at = info.get("issued_at")
    if not issued_at or now() - datetime.fromtimestamp(issued_at, tz=UTC) > GOOGLE_REAUTH_MAX_AGE:
        return (
            "reauthentication_stale",
            "Sign in with Google again to confirm; that sign-in is too old.",
            status.HTTP_403_FORBIDDEN,
        )
    return None


def _password_required() -> AccountDeletionRefused:
    return AccountDeletionRefused(
        "credentials_required", "Enter your password to delete your account.", status.HTTP_400_BAD_REQUEST
    )


def _password_incorrect() -> AccountDeletionRefused:
    return AccountDeletionRefused("reauthentication_failed", "The password is incorrect.", status.HTTP_403_FORBIDDEN)


def reauthenticate(user, password: str | None, google_id_token: str | None) -> str | None:
    """Check the caller's credentials and return the password hash they matched, or None for a Google proof."""
    if user.has_usable_password():
        if not password:
            raise _password_required()
        matched, _ = check_password_readonly(password, user.password)
        if not matched:
            raise _password_incorrect()
        return user.password

    if not google_id_token:
        raise AccountDeletionRefused(
            "credentials_required",
            "Sign in with Google again to confirm deleting your account.",
            status.HTTP_400_BAD_REQUEST,
        )
    failure = verify_recent_google_reauth(user, google_id_token)
    if failure is not None:
        reason, message, status_code = failure
        raise AccountDeletionRefused(reason, message, status_code)
    return None


def _ensure_still_reauthenticated(locked_user, password: str | None, verified_hash: str | None) -> None:
    if verified_hash is None and not locked_user.has_usable_password():
        return
    if not password:
        raise _password_required()
    if not revalidate_password_for_locked_user(locked_user, password, verified_hash=verified_hash):
        raise _password_incorrect()


def delete_account(user, password: str | None, verified_hash: str | None) -> bool:
    """Delete `user` and revoke refresh tokens atomically; returns False if already deleted.

    `verified_hash` is what `reauthenticate` returned for `password`. Billing
    webhooks lock the same user row, so the subscription check here cannot miss one.
    """
    def _delete() -> bool:
        locked_user = get_user_model().objects.select_for_update().filter(pk=user.pk).first()
        if locked_user is None:
            return False
        ensure_no_active_subscription(locked_user)
        _ensure_still_reauthenticated(locked_user, password, verified_hash)
        revoke_user_refresh_tokens(locked_user, lock_user=False)
        locked_user.delete()
        return True

    return run_in_atomic_with_retry(_delete)
