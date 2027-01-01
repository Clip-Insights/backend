"""Loopback only. Drive the deployed ASGI app and real provider SDKs over HTTP."""
import asyncio
import json
import os
from contextlib import ExitStack, contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from time import monotonic, sleep
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TransactionTestCase
from rest_framework.throttling import UserRateThrottle
from rest_framework_simplejwt.tokens import AccessToken

from core.asgi import application
from core.server_testing import H2CConnection, serve
from plans.models import Plan, UsageEvent
from videos.test_chat_contract import CHAT_ROUTES, DONE_MARKER, SYNTHETIC_PAYLOAD

FIRST = b'data: "Hi"\n\n'
LAST = b'data: "\\nworld"\n\n'
ERROR = b"data: Error: Something went wrong\n\n"


class Provider(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.server.reply(self)

    def token(self, text, finish=None):
        choice = {"delta": {"content": text}, "index": 0, "finish_reason": finish}
        self.wfile.write(b"data: " + json.dumps({"choices": [choice]}).encode() + b"\n\n")

    def gemini_token(self, text, finish=None):
        candidate = {"index": 0, "content": {"role": "model", "parts": [{"text": text}]}}
        if finish:
            candidate["finishReason"] = finish
        self.wfile.write(b"data: " + json.dumps({"candidates": [candidate]}).encode() + b"\r\n\r\n")

    def done(self):
        self.token("", "stop")
        self.wfile.write(b"data: [DONE]\n\n")

    def log_message(self, *args):
        pass


class ChatASGITests(TransactionTestCase):
    def _post_teardown(self):
        # Keep migration-seeded plans for other transaction tests.
        plans = list(Plan.objects.values())
        super()._post_teardown()
        Plan.objects.bulk_create([Plan(**row) for row in plans])

    def setUp(self):
        self.plan, _ = Plan.objects.get_or_create(
            slug=Plan.FREE, defaults={"daily_chat_messages": 15, "max_chat_query_chars": 1000}
        )
        self.user = get_user_model().objects.create(email="socket@example.test", name="Socket", is_active=True)
        self.headers = {
            "Content-Type": "application/json",
            "Accept-Encoding": "gzip",
            "Authorization": f"Bearer {AccessToken.for_user(self.user)}",
        }
        self.usage = UsageEvent.objects.filter(user=self.user, kind=UsageEvent.KIND_CHAT)
        self.provider = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Provider))
        Thread(target=self.provider.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(self.provider.shutdown)
        url = f"http://127.0.0.1:{self.provider.server_port}"
        self.enterContext(patch.dict(os.environ, LLM_PROVIDER="fireworks", GOOGLE_GEMINI_BASE_URL=url))
        self.enterContext(patch("integrations.fireworks.FIREWORKS_BASE_URL", url))

    @contextmanager
    def post(self, port, route=CHAT_ROUTES[0], *, body=SYNTHETIC_PAYLOAD, headers=None):
        client = HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            client.request("POST", route, json.dumps(body), self.headers if headers is None else headers)
            with client.getresponse() as response:
                yield response
        finally:
            client.close()

    def assert_only_the_test_thread_holds_a_connection(self):
        # pool_size also counts connections that are still opening, so wait for it to settle.
        deadline = monotonic() + 10
        while True:
            stats = connection.pool.get_stats()
            in_use = stats["pool_size"] - stats["pool_available"]
            if in_use == 1 or monotonic() > deadline:
                break
            sleep(0.05)
        self.assertEqual(in_use, 1)

    def test_concurrent_chats_stream_before_provider_finishes(self):
        finish = Event()

        def reply(handler):
            handler.token("Hi")
            if finish.wait(20):
                handler.token("\nworld")
                handler.done()

        self.provider.reply = reply
        with serve() as port, ExitStack() as clients:
            clients.callback(finish.set)
            chats = [clients.enter_context(self.post(port, route)) for route in (*CHAT_ROUTES, CHAT_ROUTES[0])]
            for response in chats:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["Content-Type"], "text/event-stream")
                self.assertEqual(response.headers["Transfer-Encoding"], "chunked")
                self.assertNotIn("Content-Encoding", response.headers)
                self.assertNotIn("Content-Length", response.headers)
                self.assertEqual(response.read(len(FIRST)), FIRST)

            self.assertEqual(self.usage.count(), 0)
            self.assert_only_the_test_thread_holds_a_connection()
            health = HTTPConnection("127.0.0.1", port, timeout=5)
            self.addCleanup(health.close)
            health.request("GET", "/health/")
            self.assertEqual(json.loads(health.getresponse().read())["status"], "healthy")
            finish.set()
            for response in chats:
                self.assertEqual(response.read(), LAST + DONE_MARKER)
        self.assertEqual(self.usage.count(), len(chats))

    def test_disconnect_closes_upstream_before_first_between_and_after_last_token(self):
        for provider, tokens, expected in [
            ("fireworks", (), b""),
            ("fireworks", ("Hi",), FIRST),
            ("fireworks", ("Hi", "\nworld"), FIRST + LAST),
            ("gemini", ("Hi",), FIRST),
        ]:
            waiting, closed = Event(), Event()

            def reply(handler):
                for text in tokens:
                    if provider == "gemini":
                        handler.gemini_token(text)
                    else:
                        handler.token(text, "stop" if text == "\nworld" else None)
                waiting.set()
                handler.connection.settimeout(10)
                try:
                    if not handler.connection.recv(1):
                        closed.set()
                except ConnectionResetError:
                    closed.set()
                except TimeoutError:
                    handler.done()

            self.provider.reply = reply
            with self.subTest(provider=provider, tokens=tokens), patch.dict(os.environ, LLM_PROVIDER=provider):
                with serve() as port:
                    with self.post(port) as response:
                        self.assertEqual(response.status, 200)
                        self.assertTrue(waiting.wait(10))
                        if expected:
                            self.assertEqual(response.read(len(expected)), expected)
                    self.assertTrue(closed.wait(5), "upstream socket still open")
                self.assertEqual(self.usage.count(), 0)

    def test_h2c_stream_reset_closes_upstream_and_keeps_the_connection(self):
        """Cloud Run reports a client that left by resetting its stream on a shared connection."""
        for tokens, expected in [((), b""), (("Hi",), FIRST), (("Hi", "\nworld"), FIRST + LAST)]:
            waiting, closed, finish = Event(), Event(), Event()

            def abandoned(handler):
                for text in tokens:
                    handler.token(text, "stop" if text == "\nworld" else None)
                waiting.set()
                handler.connection.settimeout(10)
                try:
                    if not handler.connection.recv(1):
                        closed.set()
                except ConnectionResetError:
                    closed.set()
                except TimeoutError:
                    handler.done()

            def completed(handler):
                handler.token("Hi")
                if finish.wait(10):
                    handler.token("\nworld")
                    handler.done()

            body = json.dumps(SYNTHETIC_PAYLOAD).encode()
            with self.subTest(tokens=tokens), serve() as port, H2CConnection(port) as client:
                self.usage.all().delete()
                self.provider.reply = abandoned
                left = client.request("POST", CHAT_ROUTES[0], self.headers, body)
                self.assertTrue(waiting.wait(10))
                if expected:
                    self.assertEqual(client.read(left, len(expected)), expected)
                self.provider.reply = completed
                stayed = client.request("POST", CHAT_ROUTES[0], self.headers, body)
                self.assertEqual(client.read(stayed, len(FIRST)), FIRST)

                client.reset(left)
                self.assertTrue(closed.wait(2), "upstream socket still open")
                finish.set()
                self.assertEqual(client.read(stayed), FIRST + LAST + DONE_MARKER)
                self.assertEqual(self.usage.count(), 1)
            self.assertEqual(self.usage.count(), 1)

    def test_h2c_chat_streams_on_both_routes_and_is_charged_once(self):
        finish = Event()

        def reply(handler):
            handler.token("Hi")
            if finish.wait(10):
                handler.token("\nworld")
                handler.done()

        self.provider.reply = reply
        with serve() as port, H2CConnection(port) as client:
            body = json.dumps(SYNTHETIC_PAYLOAD).encode()
            streams = [client.request("POST", route, self.headers, body) for route in CHAT_ROUTES]
            for stream in streams:
                self.assertEqual(client.read(stream, len(FIRST)), FIRST)
                self.assertEqual(client.status(stream), 200)
                self.assertEqual(client.headers[stream]["content-type"], "text/event-stream")
                self.assertNotIn("content-encoding", client.headers[stream])
            self.assertEqual(self.usage.count(), 0)
            finish.set()
            for stream in streams:
                self.assertEqual(client.read(stream), FIRST + LAST + DONE_MARKER)
        self.assertEqual(self.usage.count(), len(CHAT_ROUTES))

    def test_blocked_send_does_not_read_ahead_and_closes_on_disconnect(self):
        advanced, closed = Event(), Event()

        class Source:
            async def achat_stream(self, *args, **kwargs):
                try:
                    yield "Hi"
                    advanced.set()
                    yield "next"
                finally:
                    closed.set()

        async def slow_client(scope, receive, send):
            async def blocked_send(message):
                await send(message)
                if message.get("body") == FIRST:
                    await asyncio.Event().wait()

            await application(scope, receive, blocked_send)

        with patch("videos.services.chat.get_llm", return_value=Source()), serve(slow_client) as port:
            with self.post(port) as response:
                self.assertEqual(response.read(len(FIRST)), FIRST)
            self.assertTrue(closed.wait(5))
            self.assertFalse(advanced.is_set())
        self.assertEqual(self.usage.count(), 0)

    def test_provider_eof_error_and_accounting_failure(self):
        def truncated(handler):
            handler.token("Hi")

        def failed(handler):
            handler.wfile.write(b'data: {"error":{"message":"failed"}}\n\n')

        def completed(handler):
            handler.token("Hi")
            handler.done()

        with serve() as port:
            for route in CHAT_ROUTES:
                for reply, expected in [(truncated, FIRST + ERROR), (failed, ERROR)]:
                    self.provider.reply = reply
                    with self.post(port, route) as response:
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.read(), expected)
                self.provider.reply = completed
                with patch("videos.views.record_usage", side_effect=RuntimeError) as record:
                    with self.post(port, route) as response:
                        self.assertEqual(response.read(), FIRST + b"data: Error: Could not record usage\n\n")
                    record.assert_called_once_with(self.user, UsageEvent.KIND_CHAT)
        self.assertEqual(self.usage.count(), 0)

    def test_answer_that_reaches_the_output_limit_completes_and_is_charged(self):
        def limited(handler):
            handler.token("Hi", "length")
            handler.token("")  # a later chunk without a reason must not undo the finish
            handler.wfile.write(b"data: [DONE]\n\n")

        self.provider.reply = limited
        with serve() as port:
            for charged, route in enumerate(CHAT_ROUTES, start=1):
                with self.post(port, route) as response:
                    self.assertEqual(response.read(), FIRST + DONE_MARKER)
                self.assertEqual(self.usage.count(), charged)

    def test_gemini_completion_and_premature_eof(self):
        def reply(handler):
            handler.gemini_token("Hi")
            handler.gemini_token("\nworld", finish)

        self.provider.reply = reply
        with patch.dict(os.environ, LLM_PROVIDER="gemini"), serve() as port:
            for finish, terminal, charged in [(None, ERROR, 0), ("MAX_TOKENS", DONE_MARKER, 1), ("STOP", DONE_MARKER, 2)]:
                with self.post(port) as response:
                    self.assertEqual(response.read(), FIRST + LAST + terminal)
                self.assertEqual(self.usage.count(), charged)

    def test_drf_rejects_before_opening_provider(self):
        class DenyChat(UserRateThrottle):
            rate = "0/min"

            def wait(self):
                return 60

        with serve() as port, patch("videos.services.chat.get_llm") as provider:
            for route in CHAT_ROUTES:
                with self.post(port, route, headers={}) as response:
                    self.assertEqual(response.status, 401)
                with self.post(port, route, headers={"Authorization": "Bearer invalid"}) as response:
                    self.assertEqual(response.status, 401)
                with self.post(port, route, body={}) as response:
                    self.assertEqual(response.status, 400)
                    self.assertEqual(set(json.loads(response.read())), {"youtube_url", "query"})
                with patch("videos.views.ChatView.throttle_classes", [DenyChat]), self.post(port, route) as response:
                    self.assertEqual(response.status, 429)
                    self.assertEqual(response.headers["Retry-After"], "60")
            for _ in range(self.plan.daily_chat_messages):
                self.usage.create(user=self.user, kind=UsageEvent.KIND_CHAT)
            for route in CHAT_ROUTES:
                with self.post(port, route) as response:
                    self.assertEqual(response.status, 429)
                    self.assertEqual(json.loads(response.read())["reason"], "daily_chat_limit")
            provider.assert_not_called()
        self.assertEqual(self.usage.count(), self.plan.daily_chat_messages)
