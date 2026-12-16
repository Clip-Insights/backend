"""Entrypoint of the test container started by ./scripts/test-backend.

Starts an in-memory CockroachDB on loopback, creates a test user that may only
create databases, then runs pytest with a small allowlisted environment.
Arguments are passed to pytest unchanged.
"""
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

RUN_DIR = Path("/run/clip")
HOST, PORT, HTTP_PORT = "127.0.0.1", "26257", "8080"
USER, NAME = "clip_test", "clipinsights"
READY_DEADLINE_SECONDS = 60


def fail(message: str, code: int = 2):
    print(f"test-backend: {message}", file=sys.stderr)
    sys.exit(code)


def sql(statement: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["cockroach", "sql", "--insecure", f"--host={HOST}:{PORT}", "-e", statement],
        capture_output=True,
        text=True,
        timeout=20,
    )


def start_database() -> subprocess.Popen:
    log = open(RUN_DIR / "cockroach.log", "w")
    node = subprocess.Popen(
        [
            "cockroach", "start-single-node", "--insecure",
            "--store=type=mem,size=2GiB",
            f"--listen-addr={HOST}:{PORT}", f"--http-addr={HOST}:{HTTP_PORT}",
            "--cache=256MiB", "--max-sql-memory=512MiB",
        ],
        stdout=log,
        stderr=subprocess.STDOUT,
        cwd=RUN_DIR,
    )
    deadline = time.monotonic() + READY_DEADLINE_SECONDS
    while time.monotonic() < deadline:
        if node.poll() is not None:
            fail(f"CockroachDB exited early:\n{(RUN_DIR / 'cockroach.log').read_text()[-4000:]}")
        if sql("SELECT 1").returncode == 0:
            return node
        time.sleep(0.5)
    node.kill()
    fail(f"CockroachDB was not ready after {READY_DEADLINE_SECONDS}s")


def main(argv: list[str]) -> int:
    if not RUN_DIR.is_dir():
        fail("run the backend tests with ./scripts/test-backend")
    sys.path.insert(0, "/suite")
    from core import isolation

    try:
        isolation.require_network_isolation()
    except isolation.IsolationError as error:
        fail(str(error))

    node = start_database()
    try:
        # Django's test runner creates test_<NAME>, so the user needs CREATEDB
        # and nothing else.
        setup = sql(
            f"CREATE USER {USER}; ALTER USER {USER} WITH CREATEDB; "
            f"CREATE DATABASE {NAME} OWNER {USER};"
        )
        if setup.returncode != 0:
            fail(f"could not create the test user:\n{setup.stderr}")

        token = secrets.token_hex(16)
        token_file = RUN_DIR / "token"
        token_file.write_text(token)
        token_file.chmod(0o600)

        env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG") if key in os.environ}
        env.update(
            TZ="UTC",
            PYTHONHASHSEED="0",
            PYTHONDONTWRITEBYTECODE="1",
            PYTHON_DOTENV_DISABLED="1",
            DJANGO_SETTINGS_MODULE="core.settings_test",
            CLIP_TEST_ISOLATED="1",
            CLIP_TEST_TOKEN=token,
            CLIP_TEST_TOKEN_FILE=str(token_file),
            CLIP_TEST_DB_HOST=HOST,
            CLIP_TEST_DB_PORT=PORT,
            CLIP_TEST_DB_USER=USER,
            CLIP_TEST_DB_NAME=NAME,
        )
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *argv],
            env=env,
            cwd="/suite",
        )
        return result.returncode
    finally:
        node.terminate()
        try:
            node.wait(timeout=15)
        except subprocess.TimeoutExpired:
            node.kill()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
