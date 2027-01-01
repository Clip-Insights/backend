"""Run the deployed ASGI server in tests, and talk cleartext HTTP/2 (h2c) to it as Cloud Run does."""
import asyncio
import socket
from contextlib import contextmanager
from functools import partial
from threading import Event, Thread
from time import monotonic

import h2.config
import h2.connection
import h2.errors
import h2.events
from granian.constants import Interfaces
from granian.server.embed import Server

from core.asgi import application

WAIT_SECONDS = 10


@contextmanager
def serve(app=application):
    """Serve `app` from a thread, so a test can patch what it calls. Yields the port.

    entrypoint.sh runs the same Granian worker in a process of its own. Leaving the
    block waits for open requests, as a container shutdown does.
    """
    with socket.create_server(("127.0.0.1", 0)) as sock:
        port = sock.getsockname()[1]
    ready = Event()
    stop = None

    async def run():
        nonlocal stop
        server = Server(app, port=port, interface=Interfaces.ASGINL, websockets=False, log_enabled=False)
        stop = partial(asyncio.get_running_loop().call_soon_threadsafe, server.stop)
        ready.set()
        await server.serve()

    thread = Thread(target=lambda: asyncio.run(run()), daemon=True)
    thread.start()
    assert ready.wait(WAIT_SECONDS), "The ASGI server did not start"
    wait_until_listening(port)
    try:
        yield port
    finally:
        stop()
        thread.join(15)
        assert not thread.is_alive(), "ASGI requests did not finish"


def wait_until_listening(port, seconds=WAIT_SECONDS):
    deadline = monotonic() + seconds
    while True:
        try:
            return socket.create_connection(("127.0.0.1", port), timeout=1).close()
        except OSError:
            assert monotonic() < deadline, f"Nothing listens on port {port}"
            Event().wait(0.05)


class H2CConnection:
    """One HTTP/2 connection without TLS or an upgrade, carrying several requests at once.

    Cloud Run's front end keeps such a connection open and resets only the stream
    of a client that leaves, so the server never sees a closed socket.
    """

    def __init__(self, port):
        self._sock = socket.create_connection(("127.0.0.1", port), timeout=WAIT_SECONDS)
        self._h2 = h2.connection.H2Connection(h2.config.H2Configuration(header_encoding="utf-8"))
        self._h2.initiate_connection()
        self._flush()
        self.headers: dict[int, dict[str, str]] = {}
        self.body: dict[int, bytes] = {}
        self._ended: set[int] = set()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._sock.close()

    def _flush(self):
        self._sock.sendall(self._h2.data_to_send())

    def _pump(self, done, what):
        """Read frames until `done()` holds."""
        while not done():
            data = self._sock.recv(65536)
            assert data, f"The server closed the connection while waiting for {what}"
            for event in self._h2.receive_data(data):
                if isinstance(event, h2.events.ResponseReceived):
                    self.headers[event.stream_id] = dict(event.headers)
                elif isinstance(event, h2.events.DataReceived):
                    self.body[event.stream_id] += event.data
                    self._h2.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                elif isinstance(event, (h2.events.StreamEnded, h2.events.StreamReset)):
                    self._ended.add(event.stream_id)
            self._flush()

    def request(self, method, path, headers=None, body=b"", *, finish=True):
        """Start a request and return its stream. `finish=False` leaves the body open."""
        stream = self._h2.get_next_available_stream_id()
        self.body[stream] = b""
        pseudo = {":method": method, ":path": path, ":scheme": "http", ":authority": "localhost"}
        fields = pseudo | {name.lower(): value for name, value in (headers or {}).items()}
        self._h2.send_headers(stream, list(fields.items()))
        self.send(stream, body, finish=finish)
        return stream

    def send(self, stream, body=b"", *, finish=True):
        while body and stream not in self._ended:
            size = min(self._h2.local_flow_control_window(stream), self._h2.max_outbound_frame_size, len(body))
            if size:
                self._h2.send_data(stream, body[:size])
                body = body[size:]
                self._flush()
            else:
                self._pump(
                    lambda: stream in self._ended or self._h2.local_flow_control_window(stream), "a larger window"
                )
        if finish and stream not in self._ended:
            self._h2.end_stream(stream)
        self._flush()

    def status(self, stream):
        self._pump(lambda: stream in self.headers, "response headers")
        return int(self.headers[stream][":status"])

    def read(self, stream, size=None):
        """Return the body: once `size` bytes have arrived, or when the response ends."""
        self._pump(lambda: stream in self._ended or (size and len(self.body[stream]) >= size), "the response body")
        return self.body[stream]

    def reset(self, stream):
        """Cancel one request the way Cloud Run does, and keep the connection open."""
        self._h2.reset_stream(stream, h2.errors.ErrorCodes.CANCEL)
        self._flush()
