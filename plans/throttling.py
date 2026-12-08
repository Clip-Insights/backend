"""Per-user request throttling with the same structured 429 as plan limits.

Views opt in with `StructuredThrottleMixin` and a `throttle_scope`; rates
come from `settings.API_THROTTLE_RATES[scope]` (read per request, so they can
be tuned in settings or overridden in tests). Counters live in Django's cache:
the default local-memory cache is per process, so on several instances the
effective limit is per instance until a shared cache is configured.
"""
import math
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils.timezone import now
from rest_framework.throttling import ScopedRateThrottle

from .services import LimitExceeded


class ScopedUserThrottle(ScopedRateThrottle):
    """Keyed by user id (or client IP when anonymous) and the view's scope."""

    def get_rate(self):
        rates = getattr(settings, "API_THROTTLE_RATES", {})
        if self.scope not in rates:
            raise ImproperlyConfigured(f"No API_THROTTLE_RATES entry for scope {self.scope!r}")
        return rates[self.scope]


class RateLimited(LimitExceeded):
    def __init__(self, wait: float | None):
        seconds = max(1, math.ceil(wait or 1))
        super().__init__(
            reason="rate_limited",
            message=f"Too many requests. Try again in {seconds} seconds.",
            cta="wait",
            resets_at=now() + timedelta(seconds=seconds),
        )
        self.wait = seconds  # DRF turns this into a Retry-After header


class StructuredThrottleMixin:
    throttle_classes = [ScopedUserThrottle]

    def throttled(self, request, wait):
        raise RateLimited(wait)
