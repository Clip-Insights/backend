"""The test-isolation guards in core.isolation and core.settings_test.

The first group is plain Python and also runs outside Django:
    uv run pytest -p no:django --noconftest core/test_isolation.py

The second group starts fresh interpreters on a copy of the settings with a
synthetic .env and a spy that records every connection attempt. Every host in
it is synthetic, but it only runs inside the isolated test container.
"""
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from core import isolation

BACKEND_DIR = Path(__file__).resolve().parent.parent
IN_CONTAINER = Path("/run/clip").is_dir()
DISALLOWED_HOST = "db.disallowed.invalid"


def launcher_env(tmp_path, **overrides):
    token_file = tmp_path / "token"
    token_file.write_text("t0ken")
    env = {
        "CLIP_TEST_ISOLATED": "1",
        "CLIP_TEST_TOKEN": "t0ken",
        "CLIP_TEST_TOKEN_FILE": str(token_file),
        "CLIP_TEST_DB_HOST": "127.0.0.1",
        "CLIP_TEST_DB_PORT": "26257",
        "CLIP_TEST_DB_USER": "clip_test",
        "CLIP_TEST_DB_NAME": "clipinsights",
    }
    env.update(overrides)
    return {key: value for key, value in env.items() if value is not None}


def net_dir(tmp_path, *names):
    directory = tmp_path / "net"
    directory.mkdir()
    for name in names:
        (directory / name).mkdir()
    return directory


# --------------------------------------------------------------------------- #
# Guards, without Django
# --------------------------------------------------------------------------- #
def test_accepts_the_launcher_environment(tmp_path):
    database = isolation.test_database(launcher_env(tmp_path), net_dir(tmp_path, "lo"))
    assert database["HOST"] == "127.0.0.1"
    assert database["PORT"] == "26257"


def test_refuses_without_the_launcher(tmp_path):
    with pytest.raises(isolation.IsolationError, match="scripts/test-backend"):
        isolation.test_database({"DATABASE_HOST": DISALLOWED_HOST}, net_dir(tmp_path, "lo"))


@pytest.mark.parametrize(
    "overrides",
    [
        {"CLIP_TEST_TOKEN": "forged"},
        {"CLIP_TEST_TOKEN": None},
        {"CLIP_TEST_TOKEN_FILE": "/nonexistent/token"},
        {"CLIP_TEST_ISOLATED": "0"},
    ],
)
def test_refuses_a_missing_or_forged_token(tmp_path, overrides):
    with pytest.raises(isolation.IsolationError):
        isolation.test_database(launcher_env(tmp_path, **overrides), net_dir(tmp_path, "lo"))


def test_refuses_when_another_network_interface_exists(tmp_path):
    with pytest.raises(isolation.IsolationError, match="eth0"):
        isolation.test_database(launcher_env(tmp_path), net_dir(tmp_path, "eth0", "lo"))


@pytest.mark.parametrize("host", [DISALLOWED_HOST, "10.0.0.5", "", "127.0.0.1.nip.io"])
def test_refuses_a_database_host_that_is_not_loopback(tmp_path, host):
    with pytest.raises(isolation.IsolationError, match="not loopback"):
        isolation.test_database(
            launcher_env(tmp_path, CLIP_TEST_DB_HOST=host), net_dir(tmp_path, "lo")
        )


@pytest.mark.parametrize("missing", ["CLIP_TEST_DB_USER", "CLIP_TEST_DB_NAME"])
def test_refuses_missing_test_credentials(tmp_path, missing):
    with pytest.raises(isolation.IsolationError, match="missing"):
        isolation.test_database(launcher_env(tmp_path, **{missing: None}), net_dir(tmp_path, "lo"))


def test_test_providers_never_select_a_network_provider():
    assert isolation.TEST_PROVIDERS["PAYMENT_PROVIDER"] == "noop"
    assert isolation.TEST_PROVIDERS["STORAGE_PROVIDER"] == "memory"
    assert isolation.TEST_PROVIDERS["PRIVATE_STORAGE_PROVIDER"] == "memory"
    assert isolation.TEST_PROVIDERS["LLM_PROVIDER"] == "noop"
    assert isolation.TEST_PROVIDERS["OAUTH_PROVIDER"] == "unconfigured"


# --------------------------------------------------------------------------- #
# Fresh interpreters on a copy with a synthetic .env and a connection spy
# --------------------------------------------------------------------------- #
SPY = textwrap.dedent(
    """
    import os, socket
    _log = os.environ["CLIP_SPY_LOG"]

    def _record(what):
        with open(_log, "a") as f:
            f.write(what + "\\n")

    _connect = socket.socket.connect
    def connect(self, address):
        _record(f"socket {address!r}")
        return _connect(self, address)
    socket.socket.connect = connect

    _getaddrinfo = socket.getaddrinfo
    def getaddrinfo(host, *args, **kwargs):
        _record(f"dns {host!r}")
        return _getaddrinfo(host, *args, **kwargs)
    socket.getaddrinfo = getaddrinfo

    import psycopg, psycopg_pool
    _pg_connect = psycopg.Connection.connect.__func__
    def pg_connect(cls, *args, **kwargs):
        _record(f"psycopg {args!r} {kwargs!r}")
        return _pg_connect(cls, *args, **kwargs)
    psycopg.Connection.connect = classmethod(pg_connect)

    _pool_init = psycopg_pool.ConnectionPool.__init__
    def pool_init(self, *args, **kwargs):
        _record("pool")
        return _pool_init(self, *args, **kwargs)
    psycopg_pool.ConnectionPool.__init__ = pool_init
    """
)


@pytest.fixture
def project_copy(tmp_path):
    """Settings, apps and pytest config, plus a .env naming a disallowed server."""
    root = tmp_path / "project"
    root.mkdir()

    def source_only(directory, names):
        return [
            name for name in names
            if not (Path(directory, name).is_dir() and name != "__pycache__")
            and not name.endswith((".py", ".html"))
        ]

    # Every app, so that without the guard Django would get as far as connecting.
    for path in BACKEND_DIR.iterdir():
        if path.name not in {"scripts", ".venv"} and any(path.glob("*.py")):
            shutil.copytree(path, root / path.name, ignore=source_only)
    for name in ("pyproject.toml", "conftest.py"):
        shutil.copy(BACKEND_DIR / name, root / name)
    (root / ".env").write_text(
        f"DATABASE_HOST={DISALLOWED_HOST}\nDATABASE_PORT=26257\n"
        "DATABASE_USER=root\nDATABASE_NAME=defaultdb\nCLIP_DOTENV_SENTINEL=leaked\n"
    )
    spy_dir = tmp_path / "spy"
    spy_dir.mkdir()
    (spy_dir / "sitecustomize.py").write_text(SPY)
    log = tmp_path / "connections.log"
    log.touch()
    return root, spy_dir, log


def run(root, spy_dir, log, args, extra_env):
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(root),
        "PYTHONPATH": f"{spy_dir}{os.pathsep}{root}",
        "CLIP_SPY_LOG": str(log),
        "PYTHONDONTWRITEBYTECODE": "1",
        "DATABASE_HOST": DISALLOWED_HOST,
        **extra_env,
    }
    return subprocess.run(
        [sys.executable, *args], cwd=root, env=env, capture_output=True, text=True, timeout=120
    )


@pytest.mark.skipif(not IN_CONTAINER, reason="runs only inside ./scripts/test-backend")
def test_direct_pytest_stops_before_any_connection(project_copy):
    root, spy_dir, log = project_copy
    result = run(
        root, spy_dir, log,
        ["-m", "pytest", "-p", "no:cacheprovider", "core/tests.py"],
        {"DJANGO_SETTINGS_MODULE": "core.settings"},  # an inherited override must lose
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "Refusing to configure a test database" in output, output
    assert log.read_text() == "", log.read_text()


@pytest.mark.skipif(not IN_CONTAINER, reason="runs only inside ./scripts/test-backend")
def test_test_settings_ignore_dotenv_and_the_inherited_database(project_copy):
    root, spy_dir, log = project_copy
    launcher = {key: value for key, value in os.environ.items() if key.startswith("CLIP_TEST_")}
    result = run(
        root, spy_dir, log,
        ["-c", "import os, core.settings_test as s; "
               "print(os.environ.get('CLIP_DOTENV_SENTINEL'), s.DATABASES['default']['HOST'], "
               "os.environ['PAYMENT_PROVIDER'])"],
        {**launcher, "PAYMENT_PROVIDER": "paddle"},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["None", "127.0.0.1", "noop"]
    assert log.read_text() == "", log.read_text()
