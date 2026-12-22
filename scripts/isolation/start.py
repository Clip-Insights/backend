"""Entrypoint of the test container started by ./scripts/test-backend.

Starts an in-memory CockroachDB on loopback, creates a test user that may only
create databases, then runs pytest with a small allowlisted environment.
Arguments are passed to pytest unchanged. A leading `--verify` runs Django's
system checks, the migration drift check, migration rehearsal on a separate
fresh database, pytest with a summary of the run, and the upgrade rehearsal
gate. `--upgrade-rehearsal [--force]` runs that gate directly.
`--export-openapi` instead writes the OpenAPI document to the /export mount.
"""
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

RUN_DIR = Path("/run/clip")
# Mounted by the launcher only when CLIP_TEST_REPORT_DIR is set on the host.
REPORT_DIR = Path("/report")
# Mounted by the launcher only for `--export-openapi`.
EXPORT_DIR = Path("/export")
# Mounted read-only by the launcher when an upgrade rehearsal runs.
BASELINE_DIR = Path("/baseline")
UPGRADE_PLAN = Path("/suite/.upgrade-base/plan.json")
MANAGE = [sys.executable, "manage.py"]
SETTINGS = "--settings=core.settings_test"
HOST, PORT, HTTP_PORT = "127.0.0.1", "26257", "8080"
USER, NAME = "clip_test", "clipinsights"
REHEARSAL_NAME, UPGRADE_DB_NAME = "clip_rehearsal", "clipinsights_upgrade"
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


def summarize(junit: Path) -> None:
    try:
        suites = list(ET.parse(junit).getroot().iter("testsuite"))
    except (OSError, ET.ParseError) as error:
        print(f"test-backend: no test summary, the JUnit report is unreadable ({error})")
        return

    def total(attribute: str) -> int:
        return sum(int(suite.get(attribute, 0)) for suite in suites)

    collected, failed = total("tests"), total("failures")
    errors, skipped = total("errors"), total("skipped")
    duration = sum(float(suite.get("time", 0)) for suite in suites)
    print(
        f"test-backend: {collected} collected, {collected - failed - errors - skipped} passed, "
        f"{failed} failed, {errors} errors, {skipped} skipped, {duration:.1f}s"
    )


def _reset_rehearsal_database() -> None:
    setup = sql(
        f"DROP DATABASE IF EXISTS {REHEARSAL_NAME} CASCADE; "
        f"CREATE DATABASE {REHEARSAL_NAME} OWNER {USER};"
    )
    if setup.returncode != 0:
        fail(f"could not create the rehearsal database:\n{setup.stderr}")


def _drop_rehearsal_database() -> None:
    sql(f"DROP DATABASE IF EXISTS {REHEARSAL_NAME} CASCADE;")


def _copy_upgrade_report(report_path: Path) -> None:
    if report_path.exists() and REPORT_DIR.is_dir():
        shutil.copyfile(report_path, REPORT_DIR / "upgrade-rehearsal.json")


def upgrade_rehearsal(env: dict[str, str]) -> int:
    """Run the I3 migration upgrade rehearsal gate inside the isolated container."""
    if not UPGRADE_PLAN.is_file():
        print("test-backend: missing .upgrade-base/plan.json", file=sys.stderr)
        return 1

    plan = json.loads(UPGRADE_PLAN.read_text(encoding="utf-8"))
    report_path = RUN_DIR / "upgrade-rehearsal.json"

    if not plan.get("run_rehearsal"):
        report = {
            "schema_version": 1,
            "status": "inapplicable",
            "rehearsal_executed": False,
            "mode": plan["mode"],
            "forced": bool(plan.get("forced", False)),
            "migration_changes_detected": False,
            "reason": plan["reason"],
            "baseline_id": plan["baseline_id"],
            "baseline_commit": plan["baseline_commit"],
            "baseline_source": plan["baseline_source"],
            "baseline_provenance": plan["baseline_provenance"],
            "baseline_migrations_sha256": plan["baseline_migrations_sha256"],
            "candidate_migrations_sha256": plan["candidate_migrations_sha256"],
            "changed_migrations": plan["changed_migrations"],
            "newly_applied_migrations": [],
            "fresh_db_migrations_verified": True,
            "recorded_at_utc": datetime.now(UTC).isoformat(),
        }
        report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        _copy_upgrade_report(report_path)
        print(
            f"test-backend: upgrade rehearsal inapplicable "
            f"(no migration changes vs baseline {plan['baseline_id']} @ {plan['baseline_commit'][:12]}; "
            f"digest {plan['candidate_migrations_sha256'][:12]})",
            flush=True,
        )
        return 0

    if not (BASELINE_DIR.is_dir() and (BASELINE_DIR / "manage.py").is_file()):
        print(
            "test-backend: upgrade rehearsal requested, but /baseline mount is missing",
            file=sys.stderr,
        )
        return 1

    print(
        f"test-backend: running upgrade rehearsal ({plan['mode']}: "
        f"baseline {plan['baseline_id']} @ {plan['baseline_commit'][:12]} -> candidate)",
        flush=True,
    )
    setup = sql(
        f"DROP DATABASE IF EXISTS {UPGRADE_DB_NAME} CASCADE; "
        f"CREATE DATABASE {UPGRADE_DB_NAME} OWNER {USER};"
    )
    if setup.returncode != 0:
        print(f"test-backend: could not create {UPGRADE_DB_NAME}:\n{setup.stderr}", file=sys.stderr)
        return 1

    snapshot_path = RUN_DIR / "baseline-snapshot.json"
    upgrade_env = {**env, "CLIP_TEST_DB_NAME": UPGRADE_DB_NAME}
    phases = [
        ("upgrade: baseline migrate", [*MANAGE, "migrate", "--noinput", SETTINGS], str(BASELINE_DIR)),
        (
            "upgrade: baseline seed",
            [sys.executable, "/suite/tests/upgrades/rehearsal.py", "seed", "--snapshot", str(snapshot_path)],
            str(BASELINE_DIR),
        ),
        ("upgrade: candidate migrate", [*MANAGE, "migrate", "--noinput", SETTINGS], "/suite"),
        ("upgrade: candidate migrate --check", [*MANAGE, "migrate", "--check", SETTINGS], "/suite"),
        ("upgrade: candidate django check", [*MANAGE, "check", "--fail-level", "WARNING", SETTINGS], "/suite"),
        (
            "upgrade: verify upgraded database",
            [
                sys.executable,
                "/suite/tests/upgrades/rehearsal.py",
                "verify",
                "--snapshot",
                str(snapshot_path),
                "--plan",
                str(UPGRADE_PLAN),
                "--report",
                str(report_path),
            ],
            "/suite",
        ),
    ]
    for label, command, cwd in phases:
        print(f"test-backend: running {label}", flush=True)
        code = subprocess.run(command, env=upgrade_env, cwd=cwd).returncode
        if code != 0:
            print(f"test-backend: {label} failed (exit {code})", file=sys.stderr)
            return 1

    _copy_upgrade_report(report_path)
    print(
        f"test-backend: upgrade rehearsal passed ({plan['mode']}: "
        f"baseline {plan['baseline_id']} @ {plan['baseline_commit'][:12]} -> candidate)",
        flush=True,
    )
    return 0


def verify(argv: list[str], env: dict[str, str]) -> int:
    junit = RUN_DIR / "junit.xml"
    rehearsal_env = {**env, "CLIP_TEST_DB_NAME": REHEARSAL_NAME}
    steps = [
        ("django check", [*MANAGE, "check", "--fail-level", "WARNING", SETTINGS], env),
        ("makemigrations", [*MANAGE, "makemigrations", "--check", "--dry-run", SETTINGS], env),
        (
            "migration rehearsal",
            [*MANAGE, "rehearse_migrations", "--base", "/suite/.contract-base", SETTINGS],
            rehearsal_env,
        ),
        (
            "pytest",
            [
                sys.executable, "-m", "pytest", "-p", "no:cacheprovider",
                f"--junitxml={junit}", "--durations=10", "-rfEs", *argv,
            ],
            env,
        ),
    ]
    for name, command, step_env in steps:
        print(f"test-backend: running {name}", flush=True)
        if name == "migration rehearsal":
            _reset_rehearsal_database()
        try:
            # Any non-zero code fails the step, including pytest's 5 (no tests collected).
            code = subprocess.run(command, env=step_env, cwd="/suite").returncode
        finally:
            if name == "migration rehearsal":
                _drop_rehearsal_database()
        if name == "pytest":
            summarize(junit)
            if junit.exists() and REPORT_DIR.is_dir():
                shutil.copyfile(junit, REPORT_DIR / "junit.xml")
        if code != 0:
            print(f"test-backend: {name} failed (exit {code})", file=sys.stderr)
            # 1, whatever the tool returned: 2 is reserved for missing prerequisites.
            return 1
    if upgrade_rehearsal(env) != 0:
        return 1
    return 0


def export_openapi(env: dict[str, str]) -> int:
    if not EXPORT_DIR.is_dir():
        fail("--export-openapi needs the /export mount from ./scripts/test-backend")
    command = [*MANAGE, "openapi_schema", str(EXPORT_DIR / "openapi.json"), SETTINGS]
    return subprocess.run(command, env=env, cwd="/suite").returncode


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
        if argv[:1] == ["--verify"]:
            return verify(argv[1:], env)
        if argv[:1] == ["--upgrade-rehearsal"]:
            return upgrade_rehearsal(env)
        if argv == ["--export-openapi"]:
            return export_openapi(env)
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
