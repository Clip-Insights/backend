"""Requests waiting on an LLM must not hold a pooled DB connection."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, TransactionTestCase

from utils.db import release_connection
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
