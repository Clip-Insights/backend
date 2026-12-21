"""Contract tests for the versioned chat SSE stream (contracts/chat/v1/).

Drives the authenticated ChatView across both `/api/videos/chat/` and its
legacy `/api/textutils/chat/` alias using an injected LLM spy, consumes each
streaming response completely, and asserts exact emitted UTF-8 bytes, terminal
markers, provider call counts, and UsageEvent deltas.

S3 emits `Error:`-prefixed frames for provider and accounting failures, records
usage once *before* emitting `data: [DONE]\\n\\n`, never emits `[DONE]` alongside
an error frame, and retains `legacy_error_*` fixtures as `legacy_compat` for
client compatibility testing.
"""
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from plans.models import Plan, UsageEvent
from plans.services import record_usage

User = get_user_model()

CONTRACT_DIR = Path(settings.BASE_DIR) / "contracts" / "chat" / "v1"
MANIFEST_PATH = CONTRACT_DIR / "manifest.json"
CHAT_ROUTES = ("/api/videos/chat/", "/api/textutils/chat/")
DONE_MARKER = b"data: [DONE]\n\n"

SYNTHETIC_PAYLOAD = {
    "youtube_url": "https://example.test/watch?v=contract-v1",
    "query": "Explain the key point",
    "transcription": "Short transcript.",
    "chat_history": [],
}


def _load_manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def _read_fixture(manifest: dict, fixture_id: str) -> bytes:
    entry = manifest["fixtures"][fixture_id]
    name = entry["file"]
    path = CONTRACT_DIR / name
    if name != f"{fixture_id}.sse" or path.name != name or path.is_symlink():
        raise ValueError(f"Unexpected chat fixture path for {fixture_id}")
    return path.read_bytes()


class RecordingStreamLLM:
    """Deterministic LLM double that replays scripted tokens and optional failure."""

    def __init__(self, tokens=(), error: Exception | None = None):
        self._tokens = list(tokens)
        self._error = error
        self.calls = 0

    def chat_stream(self, messages, *, system=None, **kwargs):
        self.calls += 1
        for token in self._tokens:
            yield token
        if self._error is not None:
            raise self._error


class ChatContractManifestTests(SimpleTestCase):
    """Verify contracts/chat/v1/ fixtures match their manifest digests and structure."""

    def test_manifest_matches_fixture_files_and_hashes(self):
        manifest = _load_manifest()
        self.assertEqual(manifest["contract"], "chat-stream")
        self.assertEqual(manifest["version"], "v1")
        self.assertEqual(tuple(manifest["routes"]), CHAT_ROUTES)
        self.assertEqual(manifest["content_type"], "text/event-stream")

        fixtures = manifest["fixtures"]
        expected_files = {entry["file"] for entry in fixtures.values()}
        actual_files = {p.name for p in CONTRACT_DIR.glob("*.sse")}
        self.assertEqual(
            actual_files,
            expected_files,
            "Every .sse fixture in contracts/chat/v1/ must be registered in manifest.json.",
        )

        for fixture_id, entry in fixtures.items():
            with self.subTest(fixture=fixture_id):
                raw = (CONTRACT_DIR / entry["file"]).read_bytes()
                self.assertEqual(len(raw), entry["bytes"])
                self.assertEqual(hashlib.sha256(raw).hexdigest(), entry["sha256"])
                self.assertTrue(
                    raw.endswith(b"\n\n"),
                    f"Fixture {fixture_id} must end with an SSE blank-line separator.",
                )

    def test_manifest_retains_legacy_compat_alongside_current_error_formats(self):
        manifest = _load_manifest()
        fixtures = manifest["fixtures"]

        for legacy_id, current_id in (
            ("legacy_error_before_token", "error_before_token"),
            ("legacy_error_after_token", "error_after_token"),
        ):
            self.assertEqual(fixtures[legacy_id]["producer_status"], "legacy_compat")
            self.assertEqual(fixtures[current_id]["producer_status"], "emitted_current")

            legacy_raw = _read_fixture(manifest, legacy_id)
            current_raw = _read_fixture(manifest, current_id)
            self.assertNotEqual(legacy_raw, current_raw)
            self.assertIn(b"data: Something went wrong\n\n", legacy_raw)
            self.assertNotIn(b"data: Error:", legacy_raw)
            self.assertIn(b"data: Error: Something went wrong\n\n", current_raw)


class ChatStreamContractViewTests(APITestCase):
    """Exercise the real authenticated ChatView on both canonical and legacy routes."""

    def setUp(self):
        self.manifest = _load_manifest()
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="contract@example.test",
            name="Contract User",
            password="contract-pass-12345",
        )
        self.client.force_authenticate(user=self.user)

    def _chat_usage_count(self) -> int:
        return UsageEvent.objects.filter(user=self.user, kind=UsageEvent.KIND_CHAT).count()

    def _post_and_consume(self, route: str, llm: RecordingStreamLLM):
        before = self._chat_usage_count()
        with patch("videos.services.chat.get_llm", return_value=llm):
            response = self.client.post(route, SYNTHETIC_PAYLOAD, format="json")
            body = b"".join(response.streaming_content) if response.streaming else response.content
        delta = self._chat_usage_count() - before
        return response, body, delta

    def test_emitted_current_fixtures_match_both_routes(self):
        cases = [
            ("success", ["Hi", "\nworld"], None),
            ("quoted_error_phrase", ["Something went wrong", " and Error: quoted text"], None),
            ("error_before_token", [], RuntimeError("provider unavailable")),
            ("error_after_token", ["Hi"], RuntimeError("provider disconnected")),
        ]

        # accounting_error_after_tokens is verified in its own dedicated test below.
        emitted_ids = {
            fid
            for fid, entry in self.manifest["fixtures"].items()
            if entry["producer_status"] == "emitted_current"
        }
        self.assertEqual({c[0] for c in cases} | {"accounting_error_after_tokens"}, emitted_ids)

        for route in CHAT_ROUTES:
            for fixture_id, tokens, error in cases:
                with self.subTest(route=route, fixture=fixture_id):
                    entry = self.manifest["fixtures"][fixture_id]
                    expected_backend = entry["expected_backend"]
                    # Candidate metadata cannot redefine success or charging.
                    self.assertEqual(expected_backend, {
                        "http_status": 200,
                        "usage_delta": int(error is None),
                        "provider_calls": 1,
                        "has_done_marker": error is None,
                    })
                    expected_bytes = _read_fixture(self.manifest, fixture_id)
                    llm = RecordingStreamLLM(tokens=tokens, error=error)

                    response, body, usage_delta = self._post_and_consume(route, llm)

                    self.assertEqual(response.status_code, expected_backend["http_status"])
                    self.assertTrue(
                        response["Content-Type"].startswith(self.manifest["content_type"]),
                        f"Unexpected Content-Type: {response['Content-Type']!r}",
                    )
                    self.assertEqual(body, expected_bytes)
                    if error is not None:
                        self.assertTrue(body.endswith(b"data: Error: Something went wrong\n\n"))
                    self.assertEqual(body.count(DONE_MARKER), 1 if expected_backend["has_done_marker"] else 0)
                    self.assertEqual(usage_delta, expected_backend["usage_delta"])
                    self.assertEqual(llm.calls, expected_backend["provider_calls"])

    def test_usage_is_recorded_after_provider_finishes_and_before_done(self):
        """Charging must not happen before provider success and must commit before [DONE]."""
        for route in CHAT_ROUTES:
            with self.subTest(route=route):
                before = self._chat_usage_count()
                llm = RecordingStreamLLM(tokens=["Hi", "\nworld"])
                usage_after_chunk = []

                with patch("videos.services.chat.get_llm", return_value=llm):
                    response = self.client.post(route, SYNTHETIC_PAYLOAD, format="json")
                    chunks = []
                    for chunk in response.streaming_content:
                        chunks.append(chunk)
                        usage_after_chunk.append((chunk, self._chat_usage_count() - before))

                self.assertEqual(b"".join(chunks), _read_fixture(self.manifest, "success"))
                # During token frames the stream has not finished, so usage delta is still 0.
                self.assertEqual(usage_after_chunk[0], (b'data: "Hi"\n\n', 0))
                self.assertEqual(usage_after_chunk[1], (b'data: "\\nworld"\n\n', 0))
                # By the time [DONE] is emitted, usage has already been recorded exactly once.
                self.assertEqual(usage_after_chunk[2], (DONE_MARKER, 1))
                self.assertEqual(len(usage_after_chunk), 3)

    def test_unauthenticated_returns_401_without_provider_call_or_charge(self):
        self.client.force_authenticate(user=None)
        for route in CHAT_ROUTES:
            with self.subTest(route=route):
                llm = RecordingStreamLLM(tokens=["Should not stream"])
                response, _body, usage_delta = self._post_and_consume(route, llm)
                self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
                self.assertEqual(llm.calls, 0)
                self.assertEqual(usage_delta, 0)

    def test_exhausted_daily_limit_returns_429_without_provider_call_or_charge(self):
        limit = Plan.objects.get(slug=Plan.FREE).daily_chat_messages
        for _ in range(limit):
            record_usage(self.user, UsageEvent.KIND_CHAT)

        for route in CHAT_ROUTES:
            with self.subTest(route=route):
                llm = RecordingStreamLLM(tokens=["Should not stream"])
                response, _body, usage_delta = self._post_and_consume(route, llm)
                self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
                data = response.json()
                self.assertEqual(data["code"], "limit_exceeded")
                self.assertEqual(data["reason"], "daily_chat_limit")
                self.assertEqual(data["cta"], "upgrade")
                self.assertIsNotNone(data["resets_at"])
                self.assertEqual(llm.calls, 0)
                self.assertEqual(usage_delta, 0)

    def test_accounting_failure_emits_distinct_error_without_done_or_retry(self):
        """Accounting failure emits one Error: frame without [DONE] and does not retry."""
        expected_bytes = _read_fixture(self.manifest, "accounting_error_after_tokens")
        for route in CHAT_ROUTES:
            with self.subTest(route=route):
                llm = RecordingStreamLLM(tokens=["Hi", "\nworld"])
                with patch(
                    "videos.views.record_usage",
                    side_effect=RuntimeError("simulated usage write failure"),
                ) as mock_record_usage:
                    response, body, usage_delta = self._post_and_consume(route, llm)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(body, expected_bytes)
                self.assertEqual(body, (
                    b'data: "Hi"\n\n'
                    b'data: "\\nworld"\n\n'
                    b'data: Error: Could not record usage\n\n'
                ))
                mock_record_usage.assert_called_once_with(self.user, UsageEvent.KIND_CHAT)
                self.assertEqual(usage_delta, 0)
                self.assertEqual(llm.calls, 1)
