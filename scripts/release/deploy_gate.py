"""Hold a Cloud Build deploy until GitHub has verified the revision (cloudbuild.yaml).

Cloud Build and the Verify workflow start on the same push. This waits until every
required check in policy.json has passed on the SHA, then confirms that the SHA is
still the tip of the default branch, so an older build cannot replace a newer one.
Anything else, including an unreachable GitHub, stops the deploy and the current
revision keeps serving.

Standard library only. It reads the public GitHub API without a token.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

import gate

API = "https://api.github.com"
TIMEOUT_SECONDS = 25 * 60
# Unauthenticated requests are limited to 60 an hour for each address.
POLL_SECONDS = 45


def fetch(path: str) -> Any:
    request = urllib.request.Request(f"{API}{path}", headers={"Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.load(response)


def checks_finished(check_runs: dict[str, Any], required: list[dict[str, str]]) -> bool:
    """Every required check has a run and its latest one has completed."""
    for want in required:
        matching = [
            run for run in check_runs["check_runs"]
            if run["name"] == want["name"] and run["app"]["slug"] == want["app"]
        ]
        if not matching or max(matching, key=lambda run: run["id"])["status"] != "completed":
            return False
    return True


def wait(
    sha: str,
    policy: dict[str, Any],
    get: Callable[[str], Any] = fetch,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> list[dict[str, Any]]:
    gate.require_sha(sha, "source SHA")
    repo, required = policy["repository"], policy["required_checks"]
    deadline = clock() + TIMEOUT_SECONDS
    state = "no answer from GitHub yet"
    while True:
        try:
            runs: list[dict[str, Any]] = []
            for want in required:
                name = urllib.parse.quote(want["name"])
                runs += get(f"/repos/{repo}/commits/{sha}/check-runs?check_name={name}&per_page=100")["check_runs"]
            check_runs = {"check_runs": runs}
            if checks_finished(check_runs, required):
                passed = gate.required_checks_passed(sha, check_runs, required)
                tip = get(f"/repos/{repo}/commits/{policy['default_branch']}")["sha"]
                if tip != sha:
                    raise gate.GateError(f"{policy['default_branch']} has moved to {tip}; its own build deploys it")
                return passed
            state = "required checks have not finished"
        except (OSError, ValueError, KeyError, TypeError) as exc:
            # Rate limits, outages and malformed answers: try again until the deadline.
            state = f"GitHub could not be read ({type(exc).__name__}: {exc})"
        if clock() + POLL_SECONDS > deadline:
            raise gate.GateError(f"gave up after {TIMEOUT_SECONDS // 60} minutes: {state}")
        print(f"deploy gate: waiting: {state}", flush=True)
        sleep(POLL_SECONDS)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sha", required=True)
    args = parser.parse_args(argv)
    try:
        passed = wait(args.sha, gate.load_json(gate.POLICY_PATH))
    except gate.GateError as exc:
        print(f"deploy gate: STOP: {exc}. See docs/RELEASE.md.", file=sys.stderr)
        return 1
    print(f"deploy gate: {', '.join(check['name'] for check in passed)} passed on {args.sha}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
