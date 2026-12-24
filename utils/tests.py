"""Requests waiting on an LLM must not hold a pooled DB connection."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import OperationalError, connection
from django.test import TestCase, TransactionTestCase

from utils.db import is_serialization_failure, release_connection, run_in_atomic_with_retry
from videos.services.chat import build_chat_stream
from videos.services.summarize import VideoSummary, generate_summary


class RecordingLLM:
    """Notes whether a DB connection was still held when the model was called."""

    held = None

    def chat_stream(self, messages, *, system=None, **kwargs):
        self.held = connection.connection is not None
        yield "Hi"

    def structured(self, prompt, response_model, **kwargs):
        self.held = connection.connection is not None
        return VideoSummary(summary="s", keypoints=["k"])


class ReleaseConnectionTests(TransactionTestCase):
    def setUp(self):
        connection.ensure_connection()
        self.llm = RecordingLLM()

    def test_chat_releases_before_streaming_and_can_query_afterwards(self):
        with patch("videos.services.chat.get_llm", return_value=self.llm):
            list(build_chat_stream("https://youtu.be/x", "q", ""))
        self.assertIs(self.llm.held, False)
        self.assertEqual(get_user_model().objects.count(), 0)

    def test_summary_releases_before_calling_the_model(self):
        with patch("videos.services.summarize.get_llm", return_value=self.llm):
            generate_summary("https://youtu.be/x", "transcript", -1)
        self.assertIs(self.llm.held, False)


class ReleaseConnectionInTransactionTests(TestCase):
    def test_keeps_the_connection_inside_a_transaction(self):
        release_connection()
        self.assertIsNotNone(connection.connection)


class _FakeSqlStateError(Exception):
    def __init__(self, sqlstate: str):
        super().__init__(f"sqlstate={sqlstate}")
        self.sqlstate = sqlstate


class SerializableRetryTests(TransactionTestCase):
    def _serialization_error(self) -> OperationalError:
        err = OperationalError("restart transaction")
        err.__cause__ = _FakeSqlStateError("40001")
        return err

    def test_retries_40001_until_success(self):
        calls = 0

        def flaky():
            nonlocal calls
            calls += 1
            if calls < 3:
                raise self._serialization_error()
            return "ok"

        self.assertEqual(run_in_atomic_with_retry(flaky, max_attempts=5), "ok")
        self.assertEqual(calls, 3)

    def test_does_not_retry_non_serialization_errors(self):
        calls = 0

        def broken():
            nonlocal calls
            calls += 1
            err = OperationalError("syntax error")
            err.__cause__ = _FakeSqlStateError("42601")
            raise err

        with self.assertRaises(OperationalError):
            run_in_atomic_with_retry(broken, max_attempts=5)
        self.assertEqual(calls, 1)
        self.assertFalse(is_serialization_failure(OperationalError("plain")))
        self.assertTrue(is_serialization_failure(self._serialization_error()))

    def test_retries_with_bounded_jittered_backoff_and_respects_max_elapsed(self):
        slept: list[float] = []
        calls = 0

        def flaky():
            nonlocal calls
            calls += 1
            if calls < 4:
                raise self._serialization_error()
            return "recovered"

        with (
            patch("utils.db.random.uniform", side_effect=lambda low, high: high),
            patch("utils.db.time.sleep", side_effect=slept.append),
        ):
            result = run_in_atomic_with_retry(
                flaky, max_attempts=5, base_backoff=0.01, max_backoff=0.025, max_elapsed=5.0
            )
        self.assertEqual(result, "recovered")
        self.assertEqual(calls, 4)
        self.assertEqual(slept, [0.01, 0.02, 0.025])

        # Stops once the elapsed budget is exhausted without sleeping further.
        exhausted_calls = 0

        def always_conflict():
            nonlocal exhausted_calls
            exhausted_calls += 1
            raise self._serialization_error()

        with (
            patch("utils.db.time.monotonic", side_effect=lambda: 100.0 if exhausted_calls == 0 else 100.6),
            patch("utils.db.time.sleep") as mock_sleep,
        ):
            with self.assertRaises(OperationalError):
                run_in_atomic_with_retry(
                    always_conflict, max_attempts=10, base_backoff=0.05, max_backoff=0.2, max_elapsed=0.5
                )
        self.assertEqual(exhausted_calls, 1)
        mock_sleep.assert_not_called()
