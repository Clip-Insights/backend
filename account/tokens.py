"""Refresh token revocation, session tracking, and expired security-state housekeeping."""
import base64
from collections.abc import Callable
from datetime import timedelta
import json
from typing import Any

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password as django_check_password
from django.db import connection, transaction
from django.db.models import F
from django.utils.timezone import now
from rest_framework_simplejwt.settings import api_settings as simplejwt_api_settings
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken, Token, TokenError

from plans.models import ThrottleAttempt
from utils.db import run_in_atomic_with_retry

REVOKE_BATCH_SIZE = 500
DEFAULT_PURGE_BATCH_SIZE = 1000
SESSION_ID_CLAIM = "sid"


class SessionRefreshToken(RefreshToken):
    """Refresh token carrying a session-family claim (`sid`) preserved across rotations.

    The `sid` claim is excluded from minted access tokens so access-token payloads
    remain unchanged. Legacy refresh tokens without `sid` use their initial `jti`
    as their session identifier.
    """

    no_copy_claims = (*RefreshToken.no_copy_claims, SESSION_ID_CLAIM)

    def __init__(self, token=None, verify: bool = True, *, check_blacklist: bool = True) -> None:
        self._check_blacklist = check_blacklist
        super().__init__(token=token, verify=verify)
        if token is None:
            jti = self.payload.get(simplejwt_api_settings.JTI_CLAIM)
            if jti and SESSION_ID_CLAIM not in self.payload:
                self.payload[SESSION_ID_CLAIM] = str(jti)

    def verify(self, *args, **kwargs) -> None:
        if self._check_blacklist:
            self.check_blacklist()
        Token.verify(self)

    @property
    def session_id(self) -> str:
        sid = self.payload.get(SESSION_ID_CLAIM)
        if isinstance(sid, str) and sid:
            return sid
        return str(self.payload[simplejwt_api_settings.JTI_CLAIM])


def extract_token_session_id(raw_token: str, fallback_jti: str) -> str:
    """Read the `sid` claim from a persisted OutstandingToken JWT string, or fall back to its `jti`."""
    parts = raw_token.split(".")
    if len(parts) != 3:
        return fallback_jti
    segment = parts[1]
    padding = "=" * (-len(segment) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(segment + padding))
    except (ValueError, TypeError):
        return fallback_jti
    if isinstance(payload, dict):
        sid = payload.get(SESSION_ID_CLAIM)
        if isinstance(sid, str) and sid:
            return sid
    return fallback_jti


def check_password_readonly(raw_password: str, encoded: str) -> tuple[bool, bool]:
    """Verify `raw_password` against `encoded` without writing a hash upgrade outside a lock."""
    needs_upgrade = False

    def _mark_upgrade(_raw: str) -> None:
        nonlocal needs_upgrade
        needs_upgrade = True

    matched = django_check_password(raw_password, encoded, setter=_mark_upgrade)
    return matched, needs_upgrade


def revalidate_password_for_locked_user(
    locked_user,
    raw_password: str,
    *,
    verified_hash: str | None = None,
    needs_upgrade: bool = False,
) -> bool:
    """Re-validate `raw_password` against the locked `User` row inside an atomic transaction."""
    if verified_hash is not None and locked_user.password == verified_hash:
        if needs_upgrade:
            locked_user.set_password(raw_password)
            locked_user.save(update_fields=["password"])
        return True
    return locked_user.check_password(raw_password)


def touch_user_for_token_coordination(user_id) -> None:
    """Write a no-op MVCC revision on the locked User row during token issuance or revocation.

    Under CockroachDB SERIALIZABLE isolation, a read-only `SELECT ... FOR UPDATE`
    does not advance the row's MVCC write timestamp. Performing an idempotent
    same-value update on `is_active` (without altering `updated_at` or any field
    value) forces any concurrent credential change, refresh, or logout waiting on
    the User row lock to read `OutstandingToken` and `BlacklistedToken` at a
    timestamp strictly after this transaction commits.
    """
    get_user_model().objects.filter(pk=user_id).update(is_active=F("is_active"))


def get_tokens_for_user(user) -> dict[str, str]:
    """Mint a session-tagged refresh/access pair."""
    refresh = SessionRefreshToken.for_user(user)
    return {
        "refresh": str(refresh),
        "access": str(refresh.access_token),
    }


def issue_token_pair_for_locked_user(user) -> dict[str, str]:
    """Mint a token pair for a `User` locked in this transaction, coordinated with revocation."""
    tokens = get_tokens_for_user(user)
    touch_user_for_token_coordination(user.pk)
    return tokens


class PasswordRejected(Exception):
    """The password does not match the account, or the account is gone."""


def issue_token_pair_for_password(
    candidate,
    raw_password: str,
    *,
    admit: Callable[[Any], bool],
    precheck: Callable[[Any], bool] | None = None,
) -> tuple[Any, dict[str, str] | None]:
    """Exchange a password for tokens, safely against a concurrent password change, reset or deletion.

    The password is hashed against `candidate` outside any lock, so wrong
    credentials never lock `account_user`. Each transaction attempt then checks
    the locked row again before minting.

    The eligibility rules belong to the caller. `precheck` sees `candidate`
    after hashing, so a refusal takes as long as a wrong password. `admit` sees
    the locked row and may update it. When it returns False the tokens are None,
    and a hash upgrade still commits.

    Returns the locked user and the tokens. Raises `PasswordRejected`.
    """
    matched, needs_upgrade = check_password_readonly(raw_password, candidate.password)
    if not matched or (precheck is not None and not precheck(candidate)):
        raise PasswordRejected

    def _issue_locked() -> tuple[Any, dict[str, str] | None]:
        locked_user = get_user_model().objects.select_for_update().filter(pk=candidate.pk).first()
        if locked_user is None or not revalidate_password_for_locked_user(
            locked_user,
            raw_password,
            verified_hash=candidate.password,
            needs_upgrade=needs_upgrade,
        ):
            raise PasswordRejected
        if not admit(locked_user):
            return locked_user, None
        return locked_user, issue_token_pair_for_locked_user(locked_user)

    return run_in_atomic_with_retry(_issue_locked)


def _bulk_blacklist_token_ids(token_ids: list[int]) -> None:
    for offset in range(0, len(token_ids), REVOKE_BATCH_SIZE):
        batch = [
            BlacklistedToken(token_id=token_id)
            for token_id in token_ids[offset : offset + REVOKE_BATCH_SIZE]
        ]
        BlacklistedToken.objects.bulk_create(batch, ignore_conflicts=True)


def revoke_session_refresh_tokens(user_id, raw_refresh_token: object) -> None:
    """Revoke the refresh-token session identified by `raw_refresh_token` for `user_id`.

    Accepts a cryptographically valid, unexpired refresh token owned by `user_id`
    even if it was already blacklisted by strict rotation, so logging out with a
    stale token after a concurrent refresh still blacklists every unexpired
    successor in the same session family while leaving unrelated sessions intact.
    Raises `TokenError` when the token is invalid, expired, owned by another user,
    or the entire session is already revoked.
    """
    if not isinstance(raw_refresh_token, str) or not raw_refresh_token:
        raise TokenError("Token is invalid")

    token = SessionRefreshToken(raw_refresh_token, check_blacklist=False)
    if str(token.get(simplejwt_api_settings.USER_ID_CLAIM)) != str(user_id):
        raise TokenError("Invalid token")

    target_sid = token.session_id
    token_jti = str(token[simplejwt_api_settings.JTI_CLAIM])

    def _revoke_session() -> None:
        locked_user = get_user_model().objects.select_for_update().filter(pk=user_id).first()
        if locked_user is None:
            raise TokenError("Token is blacklisted")

        token_already_blacklisted = BlacklistedToken.objects.filter(token__jti=token_jti).exists()
        unblacklisted_rows = OutstandingToken.objects.filter(
            user=locked_user,
            expires_at__gt=now(),
            blacklistedtoken__isnull=True,
        ).only("id", "jti", "token")
        family_ids: list[int] = []
        token_row_present = False
        for row in unblacklisted_rows.iterator(chunk_size=REVOKE_BATCH_SIZE):
            if row.jti == target_sid or extract_token_session_id(row.token, row.jti) == target_sid:
                family_ids.append(row.id)
                if row.jti == token_jti:
                    token_row_present = True

        if token_already_blacklisted and not family_ids:
            raise TokenError("Token is blacklisted")

        if not token_already_blacklisted and not token_row_present:
            token.blacklist()
        if family_ids:
            _bulk_blacklist_token_ids(family_ids)
        touch_user_for_token_coordination(locked_user.pk)

    run_in_atomic_with_retry(_revoke_session)


def revoke_user_refresh_tokens(user, *, lock_user: bool = True) -> int:
    """Blacklist all unexpired outstanding refresh tokens for `user`.

    Coordinates across instances by locking the user's row (`SELECT ... FOR UPDATE`)
    in the same transaction as the `OutstandingToken` snapshot and bulk blacklist
    insert, strictly serializing bulk revocation against concurrent refresh token
    rotation (`CoordinatedTokenRefreshSerializer`).

    Already-expired tokens are skipped because SimpleJWT rejects them by `exp`.
    Uses batched `bulk_create(..., ignore_conflicts=True)` so revoking a user
    with many sessions does not issue N+1 queries and remains idempotent if
    some tokens are already blacklisted.

    Existing stateless access tokens remain valid until their short expiry
    (5 minutes by default).
    """

    def _revoke() -> int:
        if lock_user:
            get_user_model().objects.select_for_update().filter(pk=user.pk).exists()
        unexpired_ids = list(
            OutstandingToken.objects.filter(user=user, expires_at__gt=now()).values_list("id", flat=True)
        )
        if not unexpired_ids:
            return 0

        _bulk_blacklist_token_ids(unexpired_ids)
        return len(unexpired_ids)

    if connection.in_atomic_block:
        return _revoke()
    return run_in_atomic_with_retry(_revoke)


def _delete_in_batches(queryset, batch_size: int) -> int:
    """Delete matching rows in bounded primary-key batches for CockroachDB safety."""
    deleted_rows = 0
    while True:
        pks = list(queryset.order_by("pk").values_list("pk", flat=True)[:batch_size])
        if not pks:
            break
        with transaction.atomic():
            queryset.model.objects.filter(pk__in=pks).delete()
        deleted_rows += len(pks)
    return deleted_rows


def purge_expired_tokens(
    *,
    batch_size: int = DEFAULT_PURGE_BATCH_SIZE,
    grace: timedelta = timedelta(),
    dry_run: bool = False,
) -> dict[str, int]:
    """Delete expired `OutstandingToken` (cascading to `BlacklistedToken`) and expired `ThrottleAttempt` rows."""
    if batch_size <= 0:
        raise ValueError("batch_size must be a positive integer.")
    if grace < timedelta():
        raise ValueError("grace must be non-negative.")

    cutoff = now() - grace
    expired_tokens_qs = OutstandingToken.objects.filter(expires_at__lte=cutoff)
    expired_throttles_qs = ThrottleAttempt.objects.filter(expires_at__lte=cutoff)

    if dry_run:
        return {
            "expired_tokens": expired_tokens_qs.count(),
            "expired_throttle_attempts": expired_throttles_qs.count(),
        }

    return {
        "expired_tokens": _delete_in_batches(expired_tokens_qs, batch_size),
        "expired_throttle_attempts": _delete_in_batches(expired_throttles_qs, batch_size),
    }
