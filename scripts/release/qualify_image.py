"""Qualify a built Cloud Run image before anyone may promote it (plan L1).

Runs the image with no network, never pushes or deploys it, and writes a JSON
report that gate.py evidence requires. Inputs are the image reference, the
source SHA it was built from and `uv export --frozen --no-dev --no-hashes`
output for that SHA.

Checks: the revision label matches the SHA, the image runs as appuser through
the entrypoint, the installed packages match uv.lock, the CockroachDB
certificate is present and parses (it is downloaded while building, never in
offline tests), no .env file was copied in, the entrypoint answers cleartext
HTTP/2 as Cloud Run sends it and stops on SIGTERM, and Django's deployment
checks pass with production settings and synthetic, controlled inputs.
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

REVISION_LABEL = "org.opencontainers.image.revision"
ENGINE_ERROR = 125

PROBE = r"""
import json, os, ssl
from importlib import metadata
cert = os.environ.get("DATABASE_CERT_PATH", "/app/root.crt")
env_files = []
for base in ("/app", "/app/core"):
    if os.path.isdir(base):
        for entry in sorted(os.scandir(base), key=lambda e: e.name):
            if entry.is_file() and (entry.name == ".env" or entry.name.startswith(".env.")):
                env_files.append(entry.path)
state = {"env_files": env_files}
try:
    loaded = ssl.create_default_context(cafile=cert).get_ca_certs()
    state["cert"] = "ok" if loaded else "no certificates"
except Exception as exc:
    state["cert"] = f"{type(exc).__name__}: {exc}"
state["dists"] = {d.metadata["Name"]: d.version for d in metadata.distributions() if d.metadata["Name"]}
print(json.dumps(state))
"""

# Cloud Run sends cleartext HTTP/2 without an upgrade (--use-http2 in cloudbuild.yaml).
# The image has no HTTP/2 client, so this writes the frames of one GET /health/.
SERVER_PROBE = r"""
import os, signal, socket, subprocess, sys, time
os.environ["PORT"] = "8080"
server = subprocess.Popen(["/app/entrypoint.sh"], stdout=sys.stderr)
deadline = time.monotonic() + 60
while True:
    try:
        conn = socket.create_connection(("127.0.0.1", 8080), timeout=10)
        break
    except OSError:
        if server.poll() is not None or time.monotonic() > deadline:
            sys.exit("the server did not start")
        time.sleep(0.1)
def frame(kind, flags, stream, payload=b""):
    return len(payload).to_bytes(3, "big") + bytes([kind, flags]) + stream.to_bytes(4, "big") + payload
get_http, path, authority = b"\x82\x86", b"\x04\x08/health/", b"\x01\x09localhost"
conn.sendall(b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n" + frame(4, 0, 0) + frame(1, 5, 1, get_http + path + authority))
reader = conn.makefile("rb")
while True:
    head = reader.read(9)
    if len(head) < 9 or head[:5] == b"HTTP/":
        sys.exit("the server does not speak cleartext HTTP/2")
    payload = reader.read(int.from_bytes(head[:3], "big"))
    if head[3] == 1:
        break
if payload[0] != 0x88:
    sys.exit("GET /health/ over HTTP/2 was not answered with status 200")
server.send_signal(signal.SIGTERM)
if server.wait(15) != 0:
    sys.exit(f"the server exited with {server.returncode} on SIGTERM")
"""

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


def run(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(cmd), capture_output=True, text=True, check=False, timeout=300)


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_lock_export(text: str) -> tuple[dict[str, str], set[str]]:
    """Return locked versions and the names that apply on every platform."""
    versions: dict[str, str] = {}
    unconditional: set[str] = set()
    for raw in text.splitlines():
        line = raw.split(" #", 1)[0].strip().rstrip("\\").strip()
        if not line or line.startswith(("#", "-")):
            continue
        requirement, _, marker = line.partition(";")
        name, sep, version = requirement.strip().partition("==")
        if not sep:
            raise ValueError(f"unpinned requirement in lock export: {raw!r}")
        versions[normalize(name)] = version.strip()
        if not marker.strip():
            unconditional.add(normalize(name))
    if not versions:
        raise ValueError("lock export lists no packages")
    return versions, unconditional


NOT_IN_LOCK = {"pip", "setuptools", "wheel", "uv", "clip-insights-be"}


def compare_packages(installed: dict[str, str], locked: dict[str, str], unconditional: set[str]) -> list[str]:
    have = {normalize(name): version for name, version in installed.items()}
    problems = [f"{name} is locked but not installed" for name in sorted(unconditional - have.keys())]
    problems += [f"{name} is installed but not in the production lock (development dependency?)"
                 for name in sorted(have.keys() - locked.keys() - NOT_IN_LOCK)]
    problems += [f"{name} {have[name]} is installed but uv.lock pins {locked[name]}"
                 for name in sorted(have.keys() & locked.keys()) if have[name] != locked[name]]
    return problems


def controlled_env() -> list[str]:
    """Production settings with synthetic values. Nothing here reaches a real service."""
    values = {
        "DJANGO_ENV": "production",
        "SECRET_KEY": secrets.token_urlsafe(48),
        "DATABASE_HOST": "release-check.invalid",
        "DATABASE_NAME": "release_check",
        "DATABASE_USER": "release_check",
        "DATABASE_PASSWORD": "synthetic",
        "DATABASE_PORT": "26257",
        "DATABASE_CERT_PATH": "/app/root.crt",
        "PYTHON_DOTENV_DISABLED": "1",
    }
    return [arg for key, value in values.items() for arg in ("-e", f"{key}={value}")]


def qualify(image: str, sha: str, lock_export: str, engine: str = "docker", runner: Runner = run) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def record(name: str, passed: bool, detail: str = "") -> None:
        checks.append({"name": name, "passed": passed, "detail": detail})

    inspected = runner([engine, "image", "inspect", image])
    if inspected.returncode:
        raise RuntimeError(f"cannot inspect {image}: {inspected.stderr.strip()}")
    info = json.loads(inspected.stdout)[0]
    config = info.get("Config") or {}
    image_id = info.get("Id", "")
    digests = [d.split("@", 1)[1] for d in info.get("RepoDigests") or [] if "@" in d]
    label = (config.get("Labels") or {}).get(REVISION_LABEL)
    record("revision label", label == sha, f"{REVISION_LABEL}={label!r}, expected {sha}")
    record("non-root user", config.get("User") == "appuser", f"User={config.get('User')!r}")
    record("entrypoint", config.get("Cmd") == ["/app/entrypoint.sh"], f"Cmd={config.get('Cmd')!r}")

    offline = [engine, "run", "--rm", "--network", "none", "--pull", "never"]
    probe = runner([*offline, "--entrypoint", "python", image, "-I", "-c", PROBE])
    if probe.returncode:
        raise RuntimeError(f"image probe failed: {probe.stderr.strip()[-2000:]}")
    state = json.loads(probe.stdout.strip().splitlines()[-1])
    record("no environment files", not state["env_files"], ", ".join(state["env_files"]))
    record("database certificate", state["cert"] == "ok", state["cert"])
    locked, unconditional = parse_lock_export(lock_export)
    problems = compare_packages(state["dists"], locked, unconditional)
    record("locked production install", not problems, "; ".join(problems[:20]))

    served = runner([*offline, *controlled_env(), "--entrypoint", "python", image, "-I", "-c", SERVER_PROBE])
    if served.returncode == ENGINE_ERROR:
        raise RuntimeError(f"container engine failed: {served.stderr.strip()}")
    record("cleartext HTTP/2 server", served.returncode == 0, served.stderr.strip()[-2000:])

    deploy = runner([*offline, *controlled_env(), "--entrypoint", "python", image,
                     "manage.py", "check", "--deploy", "--fail-level", "ERROR"])
    if deploy.returncode == ENGINE_ERROR:
        raise RuntimeError(f"container engine failed: {deploy.stderr.strip()}")
    record("production settings check", deploy.returncode == 0,
           (deploy.stderr or deploy.stdout).strip()[-2000:])

    failures = [c["name"] for c in checks if not c["passed"]]
    return {
        "source_sha": sha,
        "image": image,
        "image_id": image_id,
        "registry_digest": digests[0] if digests else None,
        "result": "failed" if failures else "passed",
        "failures": failures,
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("image")
    parser.add_argument("--sha", required=True)
    parser.add_argument("--lock-export", required=True)
    parser.add_argument("--engine", default="docker")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        report = qualify(args.image, args.sha, Path(args.lock_export).read_text(encoding="utf-8"), args.engine)
    except (OSError, RuntimeError, ValueError, KeyError, IndexError) as exc:
        print(f"image qualification: HOLD: {exc}", file=sys.stderr)
        return 1
    Path(args.out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    for check in report["checks"]:
        print(f"{'pass' if check['passed'] else 'FAIL'}  {check['name']}  {check['detail'] if not check['passed'] else ''}")
    return 0 if report["result"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
