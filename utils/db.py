from django.db import connection


def release_connection() -> None:
    """Hand this request's DB connection back to the pool early.

    Django keeps it until the response ends, so requests waiting many seconds
    on an LLM would otherwise use up the pool while doing no database work.
    The next query checks one out again. Skipped inside a transaction, which
    closing would break.
    """
    if not connection.in_atomic_block:
        connection.close()
