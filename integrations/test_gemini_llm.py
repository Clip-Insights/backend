"""GeminiLLM against a local server that speaks the Gemini REST API. No call leaves loopback."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from integrations.llm import gemini


def _chunk(text: str, finish_reason: str | None = None) -> dict:
    candidate: dict = {"index": 0, "content": {"role": "model", "parts": [{"text": text}]}}
    if finish_reason:
        candidate["finishReason"] = finish_reason
    return {"candidates": [candidate]}


@pytest.fixture
def gemini_server(monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers["Content-Length"])
            self.server.requests.append(json.loads(self.rfile.read(length)))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for chunk in self.server.chunks:
                self.wfile.write(f"data: {json.dumps(chunk)}\r\n\r\n".encode())

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.requests, server.chunks = [], []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    yield server
    server.shutdown()
    server.server_close()


def test_chat_stream_sends_the_configured_limits(gemini_server):
    gemini_server.chunks = [_chunk("Hel"), _chunk("lo", "STOP")]

    tokens = list(gemini.GeminiLLM().chat_stream([{"role": "user", "content": "q"}], system="s"))

    assert tokens == ["Hel", "lo"]
    [request] = gemini_server.requests
    assert request["generationConfig"]["maxOutputTokens"] == gemini.LLM_MAX_OUTPUT_TOKENS
    assert request["generationConfig"]["temperature"] == gemini.LLM_TEMPERATURE


def test_chat_stream_cut_off_by_the_provider_raises(gemini_server):
    """Without an error the chat view would charge for half an answer and send [DONE]."""
    gemini_server.chunks = [_chunk("Hel"), _chunk("lo")]
    received = []

    with pytest.raises(Exception, match="finish"):
        for token in gemini.GeminiLLM().chat_stream([{"role": "user", "content": "q"}]):
            received.append(token)

    assert received == ["Hel", "lo"]
