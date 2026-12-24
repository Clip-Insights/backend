"""Deterministic interleavings for auth race tests: no sleeps, no "probably blocked by now"."""
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
import threading
import time
from typing import Any

from django.db import close_old_connections, connection

RACE_TIMEOUT_SECONDS = 20.0


class PausePoint:
    """Hold the first thread that calls it until `release` is set; later callers pass through."""

    def __init__(self) -> None:
        self.reached = threading.Event()
        self.release = threading.Event()
        self._first_caller = threading.Lock()

    def __call__(self) -> None:
        if not self._first_caller.acquire(blocking=False):
            return
        self.reached.set()
        if not self.release.wait(RACE_TIMEOUT_SECONDS):
            raise AssertionError("PausePoint was never released")


def in_own_connection(action: Callable[[], Any]) -> Any:
    """Run `action` on another thread, so on its own database connection, and return its result."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(_closing_connection, action).result(RACE_TIMEOUT_SECONDS)


def race_for_user_lock(
    winner: Callable[[], Any], contender: Callable[[], Any], *, paused_in_lock: PausePoint
) -> tuple[Any, Any]:
    """Run both callables so that `winner` gets the User row lock and `contender` waits for it.

    The contender starts first and stops right before its own `FOR UPDATE`, so all
    its checks have passed on the old state. CockroachDB makes even plain reads
    wait for a locked row, so a contender started later would only see new state.
    `winner` must hit `paused_in_lock` while it holds the lock. It goes on once
    CockroachDB reports the contender's locking statement as still executing.
    """
    at_lock_attempt = PausePoint()

    def stop_at_lock_attempt(execute, sql, params, many, context):
        if 'FROM "account_user"' in sql and sql.endswith("FOR UPDATE"):
            at_lock_attempt()
        return execute(sql, params, many, context)

    def contend():
        with connection.execute_wrapper(stop_at_lock_attempt):
            return contender()

    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            contending = pool.submit(_closing_connection, contend)
            _poll(at_lock_attempt.reached.is_set, contending, "The contender finished without locking the User row")
            winning = pool.submit(_closing_connection, winner)
            _poll(paused_in_lock.reached.is_set, winning, "The winner finished without pausing inside the lock")
            at_lock_attempt.release.set()
            _poll(_user_lock_is_contended, contending, "The contender finished without waiting for the User lock")
        finally:
            at_lock_attempt.release.set()
            paused_in_lock.release.set()
        return winning.result(RACE_TIMEOUT_SECONDS), contending.result(RACE_TIMEOUT_SECONDS)


@contextmanager
def after_first_select(table: str, action: Callable[[], Any]):
    """Commit `action` from another connection right after this one first reads `table`."""
    pending = True

    def wrapper(execute, sql, params, many, context):
        nonlocal pending
        result = execute(sql, params, many, context)
        if pending and sql.startswith("SELECT") and f'FROM "{table}"' in sql:
            pending = False
            in_own_connection(action)
        return result

    with connection.execute_wrapper(wrapper):
        yield
    if pending:
        raise AssertionError(f"Nothing read {table}, so the interleaving never happened")


def _closing_connection(action: Callable[[], Any]) -> Any:
    close_old_connections()
    try:
        return action()
    finally:
        connection.close()


def _user_lock_is_contended() -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT query FROM [SHOW CLUSTER STATEMENTS] WHERE phase = 'executing'")
        return any("FROM account_user" in query and "FOR UPDATE" in query for (query,) in cursor.fetchall())


def _poll(condition: Callable[[], bool], running: Future, finished_early: str) -> None:
    deadline = time.monotonic() + RACE_TIMEOUT_SECONDS
    while not condition():
        if running.done():
            raise AssertionError(f"{finished_early}: {running.result()!r}")
        if time.monotonic() > deadline:
            raise AssertionError("Timed out setting up the lock race")
        time.sleep(0.01)
