"""The deployed server process, and request handling that depends on it."""
import hashlib
import hmac
import json
import os
import signal
import socket
import subprocess
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from core.server_testing import H2CConnection, serve, wait_until_listening
from integrations.payment.paddle import PaddlePayment

ROOT = Path(__file__).resolve().parents[1]


class EntrypointTests(SimpleTestCase):
    """entrypoint.sh as Cloud Run starts it: a process that gets PORT and SIGTERM."""

    @contextmanager
    def container(self):
        with socket.create_server(("127.0.0.1", 0)) as sock:
            port = sock.getsockname()[1]
        env = {**os.environ, "PORT": str(port), "DATABASE_CERT_PATH": __file__}
        process = subprocess.Popen(["sh", "entrypoint.sh"], cwd=ROOT, env=env)
        try:
            wait_until_listening(port, seconds=30)
            yield process, port
        finally:
            process.kill()
            process.wait()

    def test_serves_h2c_and_http1_and_finishes_open_requests_on_sigterm(self):
        with self.container() as (process, port), H2CConnection(port) as client:
            # The container health check and a rollback to HTTP/1 need HTTP/1.1 on the same port.
            probe = HTTPConnection("127.0.0.1", port, timeout=10)
            self.addCleanup(probe.close)
            probe.request("GET", "/health/", headers={"Connection": "close"})
            self.assertEqual(json.loads(probe.getresponse().read())["status"], "healthy")

            health = client.request("GET", "/health/")
            self.assertEqual(json.loads(client.read(health))["status"], "healthy")
            css = client.request("GET", "/static/admin/css/base.css")
            self.assertIn(b"--primary", client.read(css))
            self.assertEqual(client.status(css), 200)

            # HTTP/1.1, because the h2 client library cannot continue after the GOAWAY of a shutdown.
            upload = HTTPConnection("127.0.0.1", port, timeout=10)
            self.addCleanup(upload.close)
            upload.putrequest("GET", "/health/")
            upload.putheader("Content-Length", "9")
            upload.endheaders(b"first")
            # An answer to a later request shows that the server is already handling the upload.
            client.read(client.request("GET", "/health/"))
            process.send_signal(signal.SIGTERM)
            with self.assertRaises(subprocess.TimeoutExpired):
                process.wait(1)
            upload.send(b"last")
            self.assertEqual(json.loads(upload.getresponse().read())["status"], "healthy")
            self.assertEqual(process.wait(10), 0)


class RequestBodyTests(SimpleTestCase):
    def test_a_body_over_the_limit_is_refused_without_harming_the_connection(self):
        with patch("core.asgi.MAX_REQUEST_BODY_BYTES", 100_000), serve() as port, H2CConnection(port) as client:
            allowed = client.request("GET", "/health/", body=b"x" * 100_000)
            self.assertEqual(client.status(allowed), 200)
            unfinished = client.request("GET", "/health/", body=b"x" * 100_001, finish=False)
            self.assertEqual(client.status(unfinished), 413)
            self.assertEqual(client.status(client.request("GET", "/health/")), 200)

    def test_a_json_body_without_a_content_length_is_read(self):
        """HTTP/2 makes the header optional. `H2CConnection` never sends it."""
        with serve() as port, H2CConnection(port) as client:
            stream = client.request(
                "POST", "/api/account/refresh-token/", {"Content-Type": "application/json"}, b'{"refresh": "invalid"}'
            )
            self.assertEqual(client.status(stream), 401, client.read(stream))

    def test_paddle_signature_matches_a_body_split_over_frames(self):
        secret = "pdl_ntfset_synthetic"
        body = json.dumps({"event_type": "ping", "padding": "é" * 20_000}, ensure_ascii=False).encode()
        digest = hmac.new(secret.encode(), b"1:" + body, hashlib.sha256).hexdigest()
        with patch.dict(os.environ, PADDLE_WEBHOOK_SECRET=secret):
            payment = PaddlePayment()
        with patch("billing.views.get_payment", return_value=payment), serve() as port, H2CConnection(port) as client:
            for signature, expected in [(digest, 200), ("0" * 64, 400)]:
                headers = {"Content-Type": "application/json", "Paddle-Signature": f"ts=1;h1={signature}"}
                stream = client.request("POST", "/api/billing/webhook/", headers, body)
                self.assertEqual(client.status(stream), expected)
