"""Pytest bootstrap shared by the whole backend suite.

pyproject.toml selects core.settings_test, which refuses to load outside the
container that ./scripts/test-backend starts and forces offline providers
before Django reads settings. This file adds what needs Django loaded:
test doubles for providers without an offline implementation, a block on
outbound connections, and a reset of process-wide state between tests.
"""
import ipaddress
import socket

import pytest

from integrations import registry

registry._PROVIDERS["oauth"]["unconfigured"] = "core.doubles.UnconfiguredOAuth"
registry._PROVIDERS["transcription"]["unconfigured"] = "core.doubles.UnconfiguredTranscription"


class UnexpectedNetworkAccess(AssertionError):
    pass


def _is_local(address) -> bool:
    if isinstance(address, (str, bytes)):  # AF_UNIX path
        return True
    host = address[0]
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex


def _guarded(real):
    def connect(sock, address):
        if not _is_local(address):
            raise UnexpectedNetworkAccess(
                f"Test tried to connect to {address!r}. Mock the client or provider instead."
            )
        return real(sock, address)

    return connect


# The test container has no network anyway; this turns a hang or a DNS error
# into a message that names the address. Database traffic goes through libpq,
# not Python sockets, and stays on loopback.
socket.socket.connect = _guarded(_real_connect)
socket.socket.connect_ex = _guarded(_real_connect_ex)


def _reset_process_state():
    from django.core.cache import cache

    from plans import services as plan_services

    registry._singletons.clear()
    plan_services._plan_cache.clear()
    cache.clear()  # throttle counters


@pytest.fixture(autouse=True)
def _isolated_process_state():
    _reset_process_state()
    yield
    _reset_process_state()
