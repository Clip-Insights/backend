"""Refresh token revocation and expired security-state housekeeping."""
from datetime import timedelta

from django.db import transaction
from django.utils.timezone import now
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

from plans.models import ThrottleAttempt

REVOKE_BATCH_SIZE = 500
DEFAULT_PURGE_BATCH_SIZE = 1000


def revoke_user_refresh_tokens(user) -> int:
    """Blacklist all unexpired outstanding refresh tokens for `user`.

    Already-expired tokens are skipped because SimpleJWT rejects them by `exp`.
    Uses batched `bulk_create(..., ignore_conflicts=True)` so revoking a user
    with many sessions does not issue N+1 queries and remains idempotent if
    some tokens are already blacklisted.

    Existing stateless access tokens remain valid until their short expiry
    (5 minutes by default).
    """
    unexpired_ids = list(
        OutstandingToken.objects.filter(user=user, expires_at__gt=now()).values_list("id", flat=True)
    )
    if not unexpired_ids:
        return 0

    for offset in range(0, len(unexpired_ids), REVOKE_BATCH_SIZE):
        batch = [
            BlacklistedToken(token_id=token_id)
            for token_id in unexpired_ids[offset : offset + REVOKE_BATCH_SIZE]
        ]
        BlacklistedToken.objects.bulk_create(batch, ignore_conflicts=True)
    return len(unexpired_ids)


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
