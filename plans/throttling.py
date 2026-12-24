"""Per-user request throttling with the same structured 429 as plan limits.

Views opt in with `StructuredThrottleMixin` (cache-backed, suitable for
high-frequency sync endpoints) or `SharedStructuredThrottleMixin`
(CockroachDB/Postgres-backed via `plans.ThrottleAttempt`, so low-frequency
security-sensitive endpoints such as `password_change` and `account_delete`
enforce limits consistently across all Cloud Run instances without requiring
Redis or Memcached).

Rates come from `settings.API_THROTTLE_RATES[scope]` (read per request, so
they can be tuned in settings or overridden in tests).
"""
import math
from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError
from django.utils.timezone import now
from rest_framework.throttling import ScopedRateThrottle

from utils.db import is_serialization_failure, run_in_atomic_with_retry

from .models import ThrottleAttempt
from .services import LimitExceeded


class ScopedUserThrottle(ScopedRateThrottle):
    """Keyed by user id (or client IP when anonymous) and the view's scope."""

    def get_rate(self):
        rates = getattr(settings, "API_THROTTLE_RATES", {})
        if self.scope not in rates:
            raise ImproperlyConfigured(f"No API_THROTTLE_RATES entry for scope {self.scope!r}")
        return rates[self.scope]


class DatabaseScopedUserThrottle(ScopedUserThrottle):
    """Shared cross-instance throttle backed by `plans.ThrottleAttempt`."""

    max_retry_attempts = 12
    retry_base_backoff = 0.01
    retry_max_backoff = 0.15
    retry_max_elapsed = 2.5
    contention_retry_after = 5.0

    def allow_request(self, request, view):
        self._contention_wait: float | None = None
        self.scope = getattr(view, self.scope_attr, None)
        if not self.scope:
            return True

        self.rate = self.get_rate()
        if self.rate is None:
            return True

        self.num_requests, self.duration = self.parse_rate(self.rate)
        self.key = self.get_cache_key(request, view)
        if self.key is None:
            return True

        self.now = self.timer()
        now_dt = datetime.fromtimestamp(self.now, tz=UTC)
        cutoff_dt = now_dt - timedelta(seconds=self.duration)
        expires_dt = now_dt + timedelta(seconds=self.duration)

        def check_and_record() -> tuple[bool, list[float]]:
            recent = list(
                ThrottleAttempt.objects.filter(
                    scope=self.scope,
                    cache_key=self.key,
                    created_at__gt=cutoff_dt,
                    expires_at__gt=now_dt,
                )
                .order_by("-created_at")
                .values_list("created_at", flat=True)
            )
            history = [ts.timestamp() for ts in recent]
            if len(history) >= self.num_requests:
                return False, history

            ThrottleAttempt.objects.create(
                scope=self.scope,
                cache_key=self.key,
                created_at=now_dt,
                expires_at=expires_dt,
            )
            history.insert(0, self.now)
            return True, history

        try:
            allowed, self.history = run_in_atomic_with_retry(
                check_and_record,
                max_attempts=self.max_retry_attempts,
                base_backoff=self.retry_base_backoff,
                max_backoff=self.retry_max_backoff,
                max_elapsed=self.retry_max_elapsed,
            )
        except DatabaseError as exc:
            if is_serialization_failure(exc):
                # Fail closed under extreme write contention on this throttle key
                # instead of returning 500; let unrelated DB errors propagate.
                self._contention_wait = self.contention_retry_after
                self.history = []
                return False
            raise
        return allowed

    def wait(self):
        if getattr(self, "_contention_wait", None) is not None:
            return float(self._contention_wait)
        return super().wait()


class RateLimited(LimitExceeded):
    def __init__(self, wait: float | None):
        seconds = max(1, math.ceil(wait or 1))
        super().__init__(
            reason="rate_limited",
            message=f"Too many requests. Try again in {seconds} seconds.",
            cta="wait",
            resets_at=now() + timedelta(seconds=seconds),
        )
        self.wait = seconds


class StructuredThrottleMixin:
    throttle_classes = [ScopedUserThrottle]

    def throttled(self, request, wait):
        raise RateLimited(wait)


# Cross-instance DB-backed throttle for sensitive security endpoints (no docstring so drf-spectacular
# does not inherit it into views without a class docstring).
class SharedStructuredThrottleMixin(StructuredThrottleMixin):
    throttle_classes = [DatabaseScopedUserThrottle]
