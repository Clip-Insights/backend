from collections.abc import Callable
import random
import time
from typing import TypeVar

from django.db import DatabaseError, connection, transaction

T = TypeVar("T")

DEFAULT_MAX_RETRY_ATTEMPTS = 8
DEFAULT_BASE_BACKOFF_SECONDS = 0.01
DEFAULT_MAX_BACKOFF_SECONDS = 0.2
DEFAULT_MAX_RETRY_ELAPSED_SECONDS = 2.5


def release_connection() -> None:
    """Hand this request's DB connection back to the pool early.

    Django keeps it until the response ends, so requests waiting many seconds
    on an LLM would otherwise use up the pool while doing no database work.
    The next query checks one out again. Skipped inside a transaction, which
    closing would break.
    """
    if not connection.in_atomic_block:
        connection.close()


def is_serialization_failure(exc: BaseException) -> bool:
    """True when `exc` wraps a PostgreSQL/CockroachDB SQLSTATE 40001 retry error."""
    current: BaseException | None = exc
    while current is not None:
        if getattr(current, "sqlstate", None) == "40001" or getattr(current, "pgcode", None) == "40001":
            return True
        current = current.__cause__
    return False


def run_in_atomic_with_retry(
    fn: Callable[[], T],
    max_attempts: int = DEFAULT_MAX_RETRY_ATTEMPTS,
    *,
    base_backoff: float = DEFAULT_BASE_BACKOFF_SECONDS,
    max_backoff: float = DEFAULT_MAX_BACKOFF_SECONDS,
    max_elapsed: float | None = DEFAULT_MAX_RETRY_ELAPSED_SECONDS,
) -> T:
    """Run `fn` inside `transaction.atomic()`, retrying CockroachDB 40001 conflicts.

    Uses bounded full-jitter exponential backoff between serialization-failure
    retries so concurrent bursts do not exhaust retries immediately. Only
    retries at top-level transactions (when not already inside an outer atomic
    block, such as Django's TestCase transaction wrapper).
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1.")
    if base_backoff < 0 or max_backoff < 0:
        raise ValueError("backoff values must be non-negative.")

    attempts = max_attempts if not connection.in_atomic_block else 1
    deadline = (time.monotonic() + max_elapsed) if max_elapsed is not None else None

    for attempt in range(attempts):
        try:
            with transaction.atomic():
                return fn()
        except DatabaseError as exc:
            if attempt + 1 >= attempts or not is_serialization_failure(exc):
                raise
            cap = min(max_backoff, base_backoff * (2**attempt))
            delay = random.uniform(0.0, cap) if cap > 0 else 0.0
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                delay = min(delay, remaining)
            if delay > 0:
                time.sleep(delay)
    raise AssertionError("unreachable")
