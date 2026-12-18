"""Guards that keep the test suite away from every database except a disposable one.

Plain Python with no Django import, so the guards can be tested on their own and
run before Django reads any settings. `core.settings_test` calls `test_database`
first; it raises unless the process runs inside the container that
`./scripts/test-backend` starts.

The container has no network interface except loopback and starts its own
in-memory CockroachDB, so the only database it can reach is the one it throws
away. A database name, or a host that merely looks local, proves nothing: an
SSH tunnel or a database proxy can listen on 127.0.0.1 and forward to a hosted
cluster. So the guard also checks that the network namespace holds loopback
alone and that a one-time token written by the container entrypoint is present.
"""
from collections.abc import Mapping
from pathlib import Path

SUPPORTED_COMMAND = "./scripts/test-backend"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
NET_DIR = Path("/sys/class/net")

# Providers that never leave the process. OAuth and transcription have no such
# provider in the registry: core/settings_test.py registers test doubles for them, which
# refuse every call so a test must patch them explicitly.
TEST_PROVIDERS = {
    "LLM_PROVIDER": "noop",
    "EMBEDDING_PROVIDER": "noop",
    "VECTORSTORE_PROVIDER": "memory",
    "STORAGE_PROVIDER": "memory",
    "PRIVATE_STORAGE_PROVIDER": "memory",
    "EMAIL_PROVIDER": "console",
    "ANALYTICS_PROVIDER": "noop",
    "PAYMENT_PROVIDER": "noop",
    "OAUTH_PROVIDER": "unconfigured",
    "TRANSCRIPTION_PROVIDER": "unconfigured",
    "LLM_API_KEYS": "test-key",
    "FIREWORKS_API_KEYS": "test-key",
}


class IsolationError(RuntimeError):
    """The test settings were loaded outside the isolated test container."""


def _refuse(reason: str) -> IsolationError:
    return IsolationError(
        f"Refusing to configure a test database: {reason}. "
        f"Run the backend tests with {SUPPORTED_COMMAND}."
    )


def require_network_isolation(net_dir: Path = NET_DIR) -> None:
    """Pass only when loopback is the sole network interface."""
    try:
        interfaces = sorted(entry.name for entry in net_dir.iterdir())
    except OSError as error:
        raise _refuse(f"cannot list network interfaces in {net_dir} ({error})") from None
    if interfaces != ["lo"]:
        raise _refuse(f"network interfaces other than loopback are present: {interfaces}")


def require_launcher_token(environ: Mapping[str, str]) -> None:
    """Pass only when the token file written by the container entrypoint matches."""
    token = environ.get("CLIP_TEST_TOKEN", "")
    token_file = environ.get("CLIP_TEST_TOKEN_FILE", "")
    if environ.get("CLIP_TEST_ISOLATED") != "1" or not token or not token_file:
        raise _refuse("the isolated test launcher did not start this process")
    try:
        expected = Path(token_file).read_text().strip()
    except OSError:
        raise _refuse(f"launcher token file {token_file} is missing") from None
    if token != expected:
        raise _refuse("launcher token does not match")


def database_target(environ: Mapping[str, str]) -> dict:
    """Return the connection fields for the disposable database, or raise."""
    host = environ.get("CLIP_TEST_DB_HOST", "")
    port = environ.get("CLIP_TEST_DB_PORT", "")
    user = environ.get("CLIP_TEST_DB_USER", "")
    name = environ.get("CLIP_TEST_DB_NAME", "")
    if host not in LOOPBACK_HOSTS:
        raise _refuse(f"database host {host!r} is not loopback")
    if not port.isdigit():
        raise _refuse(f"database port {port!r} is not a number")
    if not user or not name:
        raise _refuse("test database user or name is missing")
    return {"HOST": host, "PORT": port, "USER": user, "NAME": name, "PASSWORD": ""}


def test_database(environ: Mapping[str, str], net_dir: Path = NET_DIR) -> dict:
    """Run every guard, cheapest first, and return the database fields."""
    require_launcher_token(environ)
    require_network_isolation(net_dir)
    return database_target(environ)


# Not a test, despite the name: keep pytest from collecting it if imported.
test_database.__test__ = False
