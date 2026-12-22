"""Release gate and evidence for the Cloud Run image (plan L1).

Standard library only, so it runs in a trusted release job without installing
the candidate's dependencies. It never deploys, pushes or calls a live service:
the workflow fetches check runs with a read-only token and passes them in.

    gate      The SHA is on the default branch and every required check passed on it.
    evidence  Combine the gate, image qualification, migration rehearsal, pins,
              contract digests and the previous known-good release into one record.
              Refuses to write a record with any missing or failed input.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
POLICY_PATH = Path(__file__).with_name("policy.json")
SHA = re.compile(r"^[0-9a-f]{40}$")
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


class GateError(Exception):
    """A release input is missing, failed or does not belong to this revision."""


def load_json(path: str | Path) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GateError(f"cannot read {path}: {exc}") from exc


def git(*args: str, repo: Path = ROOT) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(["git", *args], cwd=repo, env=env, capture_output=True, text=True, check=False)


def require_sha(value: str, what: str) -> str:
    if not SHA.match(value or ""):
        raise GateError(f"{what} must be a full 40-character lowercase SHA, got {value!r}")
    return value


def on_default_branch(sha: str, ref: str, repo: Path = ROOT) -> None:
    """The SHA must be the current tip of the fetched default branch."""
    if git("cat-file", "-e", f"{sha}^{{commit}}", repo=repo).returncode:
        raise GateError(f"{sha} is not a commit in this clone; fetch it first")
    if git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", repo=repo).returncode:
        raise GateError(f"default branch ref {ref} is missing; fetch it first")
    if git("rev-parse", f"{ref}^{{commit}}", repo=repo).stdout.strip() != sha:
        raise GateError(f"{sha} is not on {ref}: release only the latest merged revision")


def required_checks_passed(sha: str, check_runs: dict[str, Any], required: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Every required check has a completed, successful latest run on exactly this SHA.

    `check_runs` is the body of GET /repos/{repo}/commits/{sha}/check-runs.
    The latest attempt wins, so a failure followed by a successful re-run passes
    and a success followed by a failed re-run does not. Runs from another app
    with the same name do not count.
    """
    runs = check_runs.get("check_runs")
    if not isinstance(runs, list):
        raise GateError("check run response has no check_runs list")
    if check_runs.get("total_count", len(runs)) > len(runs):
        raise GateError("check run response is paginated; fetch every page")
    results = []
    for want in required:
        matching = [
            run for run in runs
            if run.get("name") == want["name"] and (run.get("app") or {}).get("slug") == want["app"]
        ]
        if not matching:
            raise GateError(f"required check {want['name']} has no run on {sha}")
        for item in matching:
            run_id = item.get("id")
            if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id <= 0:
                raise GateError(f"required check {want['name']} has invalid run id {run_id!r}")
        latest = max(matching, key=lambda run: run["id"])
        if latest.get("head_sha") != sha:
            raise GateError(f"required check {want['name']} ran on {latest.get('head_sha')}, not {sha}")
        if latest.get("status") != "completed" or latest.get("conclusion") != "success":
            raise GateError(
                f"required check {want['name']} is {latest.get('status')}/{latest.get('conclusion')} on {sha}"
            )
        results.append({"name": want["name"], "id": latest.get("id"), "url": latest.get("html_url"),
                        "conclusion": "success"})
    return results


def gate(sha: str, check_runs: dict[str, Any], policy: dict[str, Any], ref: str, repo: Path = ROOT) -> dict[str, Any]:
    require_sha(sha, "source SHA")
    on_default_branch(sha, ref, repo)
    return {
        "source_sha": sha,
        "default_branch": policy["default_branch"],
        "default_branch_ref": ref,
        "required_checks": required_checks_passed(sha, check_runs, policy["required_checks"]),
    }


def tree_digest(paths: list[str], sha: str, repo: Path = ROOT) -> str:
    """Digest of the committed files at the SHA, so local edits cannot change it."""
    listing = git("ls-tree", "-r", sha, "--", *paths, repo=repo)
    if listing.returncode or not listing.stdout.strip():
        raise GateError(f"no committed files under {paths} at {sha}")
    return "sha256:" + hashlib.sha256(listing.stdout.encode()).hexdigest()


def pins(sha: str, repo: Path = ROOT) -> dict[str, str]:
    def show(path: str) -> str:
        out = git("show", f"{sha}:{path}", repo=repo)
        if out.returncode:
            raise GateError(f"{path} is missing at {sha}")
        return out.stdout

    tools = dict(line.split(None, 1) for line in show(".tool-versions").splitlines() if line.strip())
    return {
        "python": show(".python-version").strip(),
        "uv": tools.get("uv", "").strip(),
        "uv_lock": "sha256:" + hashlib.sha256(show("uv.lock").encode()).hexdigest(),
        "dockerfile": "sha256:" + hashlib.sha256(show("Dockerfile").encode()).hexdigest(),
    }


def previous_release(policy: dict[str, Any], sha: str, repo: Path = ROOT) -> dict[str, Any]:
    record = git("show", f"{sha}:{policy['previous_release_record']}", repo=repo)
    if record.returncode:
        raise GateError(f"previous release record {policy['previous_release_record']} is missing at {sha}")
    baseline = json.loads(record.stdout)["baseline"]
    require_sha(baseline.get("commit", ""), "previous release commit")
    status = baseline.get("provenance", {}).get("deployment_verification_status", "unknown")
    return {"id": baseline["id"], "commit": baseline["commit"], "status": status,
            "revision": baseline.get("provenance", {}).get("revision"),
            "image_digest": baseline.get("provenance", {}).get("image_digest")}


def check_rehearsal(rehearsal: dict[str, Any], previous_commit: str) -> None:
    """Migrations must upgrade from the previous release, or provably not change."""
    if rehearsal.get("baseline_commit") != previous_commit:
        raise GateError(f"migration rehearsal started from {rehearsal.get('baseline_commit')}, "
                        f"not the previous release {previous_commit}")
    if not rehearsal.get("fresh_db_migrations_verified"):
        raise GateError("migration rehearsal did not verify a fresh database")
    status = rehearsal.get("status")
    if status == "passed" and rehearsal.get("rehearsal_executed"):
        return
    unchanged = rehearsal.get("candidate_migrations_sha256") == rehearsal.get("baseline_migrations_sha256")
    if status == "inapplicable" and unchanged and not rehearsal.get("migration_changes_detected"):
        return
    raise GateError(f"migration rehearsal is {status!r} ({rehearsal.get('mode')}), not passed")


def evidence(gate_result: dict[str, Any], image: dict[str, Any], rehearsal: dict[str, Any],
             policy: dict[str, Any], repo: Path = ROOT) -> dict[str, Any]:
    sha = require_sha(gate_result.get("source_sha", ""), "gate source SHA")
    if not gate_result.get("required_checks"):
        raise GateError("gate result lists no passed required checks")
    checks = gate_result["required_checks"]
    if ([c.get("name") for c in checks] != [c["name"] for c in policy["required_checks"]]
            or any(c.get("conclusion") != "success" or not c.get("id") for c in checks)):
        raise GateError("missing or unsuccessful required check in gate record")
    if image.get("source_sha") != sha:
        raise GateError(f"image was qualified for {image.get('source_sha')}, not {sha}")
    if image.get("result") != "passed":
        raise GateError(f"image qualification {image.get('result')}: {image.get('failures')}")
    if not DIGEST.match(image.get("image_id", "")):
        raise GateError(f"image identifier {image.get('image_id')!r} is not a sha256 digest")
    previous = previous_release(policy, sha, repo)
    check_rehearsal(rehearsal, previous["commit"])
    try:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        digest = subprocess.run(
            [sys.executable, "-B", str(ROOT / "tests/upgrades/manifest.py"), "digest",
             "--repo", str(repo), "--commit", sha], text=True, capture_output=True, env=env, check=True,
        )
    except subprocess.CalledProcessError as exc:
        raise GateError(f"cannot compute candidate migrations digest for {sha}: {exc.stderr.strip()}") from exc
    expected = json.loads(digest.stdout)["migrations_sha256"]
    if rehearsal.get("candidate_migrations_sha256") != expected:
        raise GateError("migration rehearsal does not match the candidate migrations")
    return {
        "schema_version": 1,
        "repository": policy["repository"],
        "source_sha": sha,
        "release_approvers": policy.get("release_approvers", []),
        "live_qualification_policy": policy.get("live_qualification_policy"),
        "required_checks": gate_result["required_checks"],
        "pins": pins(sha, repo),
        "contracts": {"openapi": tree_digest(["contracts/openapi"], sha, repo),
                      "http": tree_digest(["contracts/http"], sha, repo),
                      "chat": tree_digest(["contracts/chat"], sha, repo)},
        "migrations": {"candidate_migrations_sha256": expected, "mode": rehearsal.get("mode"), "status": rehearsal["status"],
                       "baseline_commit": rehearsal.get("baseline_commit")},
        "artifact": {"kind": "container-image", "image_id": image["image_id"],
                     "registry_digest": image.get("registry_digest"), "checks": image.get("checks", [])},
        "target": policy["target"],
        "previous_known_good": previous,
        "promotion": "hold until an approved release owner (@anaswaleedtahir or @zubayr-ahmad) verifies the deployed digest and recovery plan",
        "open_risks": [
            "Cloud Build can deploy independently. Confirm host IAM/trigger enforcement, the registry digest, "
            "and rollback compatibility before release."
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    g = sub.add_parser("gate")
    g.add_argument("--sha", required=True)
    g.add_argument("--check-runs", required=True, help="JSON from the commit check-runs API")
    g.add_argument("--ref", default="origin/main")
    g.add_argument("--out", required=True)
    e = sub.add_parser("evidence")
    e.add_argument("--gate", required=True)
    e.add_argument("--image", required=True, help="JSON written by qualify_image.py")
    e.add_argument("--rehearsal", required=True, help="upgrade-rehearsal.json from ./scripts/test-backend")
    e.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    policy = load_json(POLICY_PATH)
    try:
        if args.command == "gate":
            result = gate(args.sha, load_json(args.check_runs), policy, args.ref)
        else:
            result = evidence(load_json(args.gate), load_json(args.image), load_json(args.rehearsal), policy)
    except GateError as exc:
        print(f"release {args.command}: HOLD: {exc}", file=sys.stderr)
        return 1
    Path(args.out).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"release {args.command}: passed for {result['source_sha']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
