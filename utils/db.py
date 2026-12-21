from collections.abc import Callable
from typing import TypeVar

from django.db import DatabaseError, connection, transaction

T = TypeVar("T")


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


def run_in_atomic_with_retry(fn: Callable[[], T], max_attempts: int = 5) -> T:
    """Run `fn` inside `transaction.atomic()`, retrying CockroachDB 40001 conflicts.

    Only retries at top-level transactions (when not already inside an outer
    atomic block, such as Django's TestCase transaction wrapper).
    """
    attempts = max_attempts if not connection.in_atomic_block else 1
    for attempt in range(attempts):
        try:
            with transaction.atomic():
                return fn()
        except DatabaseError as exc:
            if attempt + 1 >= attempts or not is_serialization_failure(exc):
                raise
    raise AssertionError("unreachable")
