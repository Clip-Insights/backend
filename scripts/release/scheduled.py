"""Scheduled and live checks, kept apart from the pull request gate (plan L2).

    describe [--trigger T]   List checks with their owner, kind and whether they may run.
    require ID               Exit 0 only if the check is enabled and its variables are set.
                             Disabled private or paid checks exit 78 with the reason.
    health --origin URL      Bounded, read-only availability check of /health/.

Nothing here runs in ./scripts/verify or on a pull request. Live checks use only
allowlisted origins, GET requests, short timeouts and a fixed attempt budget.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

POLICY_PATH = Path(__file__).with_name("policy.json")
LIVE_KINDS = {"live-public", "live-private", "live-paid"}
DISABLED = 78
ATTEMPTS = 3
TIMEOUT_SECONDS = 10

Fetch = Callable[[str, float], tuple[int, bytes]]


class CheckRefused(Exception):
    pass


def load_policy(path: Path = POLICY_PATH) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def find(policy: dict[str, Any], check_id: str) -> dict[str, Any]:
    for check in policy["checks"]:
        if check["id"] == check_id:
            return check
    raise CheckRefused(f"unknown check {check_id}")


def require(policy: dict[str, Any], check_id: str, env: Mapping[str, str]) -> dict[str, Any]:
    check = find(policy, check_id)
    if check["trigger"] in {"pull-request", "commit-push"}:
        raise CheckRefused(f"{check_id} belongs to the {check['trigger']} gate, not a scheduled job")
    if not check.get("enabled", False):
        raise CheckRefused(f"{check_id} is disabled: {check.get('disabled_reason', 'no reason recorded')}")
    missing = [name for name in check.get("requires_variables", []) if not env.get(name, "").strip()]
    if missing:
        raise CheckRefused(f"{check_id} is not configured: set {', '.join(missing)}")
    return check


def allowed_origin(policy: dict[str, Any], origin: str) -> str:
    parts = urlsplit(origin)
    clean = f"{parts.scheme}://{parts.netloc}"
    if parts.scheme != "https" or parts.username or parts.password or parts.path not in ("", "/") \
            or parts.query or parts.fragment:
        raise CheckRefused(f"origin must be a bare https origin, got {origin!r}")
    if clean not in policy["target"]["live_origins"]:
        raise CheckRefused(f"{clean} is not an approved live origin in policy.json")
    return clean


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def fetch(url: str, timeout: float) -> tuple[int, bytes]:
    request = urllib.request.Request(url, method="GET", headers={"User-Agent": "release-health-check"})
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=timeout) as response:  # noqa: S310 - https only, allowlisted
            return response.status, response.read(4096)
    except urllib.error.HTTPError as exc:
        return exc.code, b""


def health(policy: dict[str, Any], origin: str, get: Fetch = fetch,
           sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    url = allowed_origin(policy, origin) + "/health/"
    attempts = []
    for attempt in range(1, ATTEMPTS + 1):
        try:
            status, body = get(url, TIMEOUT_SECONDS)
            payload = json.loads(body or b"{}") if status == 200 else {}
            if status == 200 and payload.get("status") == "healthy":
                return {"url": url, "result": "available", "attempts": attempt,
                        "version": payload.get("version", "unknown")}
            attempts.append(f"HTTP {status} {str(payload)[:200]}")
        except (OSError, ValueError) as exc:
            attempts.append(f"{type(exc).__name__}: {exc}")
        if attempt < ATTEMPTS:
            sleep(2 * attempt)
    return {"url": url, "result": "unavailable", "attempts": ATTEMPTS, "errors": attempts}


def describe(policy: dict[str, Any], trigger: str | None, env: Mapping[str, str]) -> list[str]:
    lines = []
    for check in policy["checks"]:
        if trigger and check["trigger"] != trigger:
            continue
        state = "gate"
        if "enabled" in check:
            try:
                require(policy, check["id"], env)
                state = "enabled"
            except CheckRefused as exc:
                state = f"skipped ({exc})"
        lines.append(f"{check['id']}: trigger={check['trigger']} kind={check['kind']} owner=@{check['owner']} {state}")
    return lines


def main(argv: list[str] | None = None, env: Mapping[str, str] = os.environ) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("describe").add_argument("--trigger")
    sub.add_parser("require").add_argument("check_id")
    sub.add_parser("health").add_argument("--origin", required=True)
    args = parser.parse_args(argv)
    policy = load_policy()
    try:
        if args.command == "describe":
            print("\n".join(describe(policy, args.trigger, env)))
            return 0
        if args.command == "require":
            check = require(policy, args.check_id, env)
            print(f"{check['id']} enabled; owner @{check['owner']}")
            return 0
        require(policy, "live-health", {**env, "CLIP_LIVE_API_ORIGIN": args.origin})
        result = health(policy, args.origin)
    except CheckRefused as exc:
        print(f"skipped: {exc}", file=sys.stderr)
        return DISABLED
    print(json.dumps(result))
    if result["result"] != "available":
        owner = find(policy, "live-health")["owner"]
        print(f"live-health failed; owner @{owner}. Check provider status before treating it as a regression.",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
