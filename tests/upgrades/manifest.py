"""Trusted baseline provenance and migration diff helper for I3 upgrade rehearsal.

Plain Python stdlib only (no Django import) so the host launcher
(`./scripts/test-backend`), CI workflows, the container entrypoint
(`scripts/isolation/start.py`), and pytest can all share the exact same
baseline validation, digest computation, and migration-change detection logic.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

BASELINE_RELPATH = "tests/upgrades/baseline.json"
EXCLUDED_TOP_LEVEL = frozenset({
    ".git",
    ".venv",
    "__pycache__",
    "contracts",
    "docs",
    "scripts",
    "tests",
})
_MIGRATION_PATH_RE = re.compile(r"^[^/]+/migrations/[^/]+\.py$")
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

MODE_INAPPLICABLE = "inapplicable_no_migration_changes"
MODE_MIGRATION_CHANGES = "rehearsal_executed_migration_changes"
MODE_FORCED = "rehearsal_executed_forced"


def _is_app_migration_path(rel_posix: str) -> bool:
    if not _MIGRATION_PATH_RE.match(rel_posix):
        return False
    top = rel_posix.split("/", 1)[0]
    if top.startswith(".") or top in EXCLUDED_TOP_LEVEL:
        return False
    return True


def _normalize_bytes(raw: bytes) -> bytes:
    # Normalize CRLF -> LF so digests are identical across platforms and git core.autocrlf.
    return raw.replace(b"\r\n", b"\n")


def migration_files_from_directory(root: Path) -> dict[str, bytes]:
    """Read every `<app>/migrations/*.py` file under `root`."""
    found: dict[str, bytes] = {}
    if not root.is_dir():
        raise ValueError(f"Directory does not exist: {root}")
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name.startswith(".") or entry.name in EXCLUDED_TOP_LEVEL:
            continue
        migrations_dir = entry / "migrations"
        if not migrations_dir.is_dir():
            continue
        for file_path in sorted(migrations_dir.iterdir()):
            if file_path.is_file() and file_path.suffix == ".py":
                rel = f"{entry.name}/migrations/{file_path.name}"
                found[rel] = _normalize_bytes(file_path.read_bytes())
    return found


def _clean_git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(repo: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=_clean_git_env(),
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"git {' '.join(args)} failed (exit {result.returncode}): {detail}")
    return result.stdout


def git_commit_exists(repo: Path, ref: str) -> bool:
    result = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "-e", f"{ref}^{{commit}}"],
        env=_clean_git_env(),
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


def migration_files_from_git(repo: Path, commit: str) -> dict[str, bytes]:
    """Read every `<app>/migrations/*.py` file from a pinned Git commit."""
    if not git_commit_exists(repo, commit):
        raise ValueError(
            f"Trusted baseline commit {commit} is not present in the local Git repository. "
            f"Run `git fetch --no-tags --depth=1 origin {commit}` (or fetch full history)."
        )
    tree_out = _git(repo, "ls-tree", "-r", "-z", "--name-only", commit)
    paths = [p for p in tree_out.decode("utf-8", "replace").split("\0") if p and _is_app_migration_path(p)]
    found: dict[str, bytes] = {}
    for rel in sorted(paths):
        blob = _git(repo, "cat-file", "-p", f"{commit}:{rel}")
        found[rel] = _normalize_bytes(blob)
    return found


def migrations_digest(files: Mapping[str, bytes]) -> str:
    """Deterministic SHA-256 over sorted (path, content-sha256) pairs."""
    hasher = hashlib.sha256()
    for path in sorted(files):
        content_hash = hashlib.sha256(_normalize_bytes(files[path])).hexdigest()
        hasher.update(f"{path}\t{content_hash}\n".encode("utf-8"))
    return hasher.hexdigest()


def diff_migrations(
    baseline_files: Mapping[str, bytes],
    candidate_files: Mapping[str, bytes],
) -> dict[str, Any]:
    """Compare baseline and candidate migration file maps."""
    base_keys = set(baseline_files)
    cand_keys = set(candidate_files)
    added = sorted(cand_keys - base_keys)
    removed = sorted(base_keys - cand_keys)
    modified = sorted(
        key
        for key in (base_keys & cand_keys)
        if _normalize_bytes(baseline_files[key]) != _normalize_bytes(candidate_files[key])
    )
    all_changed = sorted({*added, *modified, *removed})
    return {
        "added": added,
        "modified": modified,
        "removed": removed,
        "all": all_changed,
        "has_changes": bool(all_changed),
    }


def validate_baseline_manifest(data: Mapping[str, Any]) -> dict[str, Any]:
    """Validate required fields and provenance in `tests/upgrades/baseline.json`."""
    if data.get("schema_version") != 1:
        raise ValueError(f"Unsupported baseline schema_version: {data.get('schema_version')!r}")
    baseline = data.get("baseline")
    if not isinstance(baseline, dict):
        raise ValueError("Missing 'baseline' object in upgrade baseline manifest.")

    baseline_id = baseline.get("id")
    if not isinstance(baseline_id, str) or not baseline_id.strip():
        raise ValueError("Baseline 'id' must be a non-empty string.")

    commit = baseline.get("commit")
    if not isinstance(commit, str) or not _HEX40_RE.match(commit):
        raise ValueError(
            f"Baseline 'commit' must be a full 40-char lowercase Git SHA, got {commit!r}."
        )

    digest = baseline.get("migrations_sha256")
    if not isinstance(digest, str) or not _HEX64_RE.match(digest):
        raise ValueError(
            f"Baseline 'migrations_sha256' must be a 64-char lowercase SHA-256 hex digest, got {digest!r}."
        )

    provenance = baseline.get("provenance")
    if not isinstance(provenance, dict):
        raise ValueError("Baseline 'provenance' object is required.")
    for field in ("source", "evidence", "cloud_run_service", "cloud_run_region", "deployment_verification_status"):
        val = provenance.get(field)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"Baseline provenance field {field!r} must be a non-empty string.")

    app_labels = baseline.get("app_labels")
    if not isinstance(app_labels, dict) or app_labels.get("files") != "userspace" or app_labels.get("videos") != "textutils":
        raise ValueError("Baseline 'app_labels' must preserve files->userspace and videos->textutils.")

    leaf_migrations = baseline.get("leaf_migrations")
    if not isinstance(leaf_migrations, dict) or not leaf_migrations:
        raise ValueError("Baseline 'leaf_migrations' must be a non-empty mapping.")
    for app_label, mig_name in leaf_migrations.items():
        if not isinstance(app_label, str) or not app_label.strip() or not isinstance(mig_name, str) or not mig_name.strip():
            raise ValueError(f"Invalid leaf_migrations entry: {app_label!r}: {mig_name!r}")

    return dict(data)


def load_baseline_manifest_from_path(path: Path) -> dict[str, Any]:
    return validate_baseline_manifest(json.loads(path.read_text(encoding="utf-8")))


def resolve_trusted_baseline_manifest(
    repo: Path,
    base_rev: str | None,
    candidate_dir: Path,
) -> tuple[dict[str, Any], str]:
    """Load `tests/upgrades/baseline.json` from the trusted base revision when present.

    Once merged to main, a PR cannot silently rewrite `baseline.json` to evade
    upgrade rehearsal. Only when the base revision predates this file (initial
    bootstrap PR) does this fall back to the candidate directory's manifest.
    """
    if base_rev and git_commit_exists(repo, base_rev):
        resolved_base = _git(repo, "rev-parse", f"{base_rev}^{{commit}}").decode("utf-8").strip()
        check = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "-e", f"{resolved_base}:{BASELINE_RELPATH}"],
            env=_clean_git_env(),
            capture_output=True,
            check=False,
        )
        if check.returncode == 0:
            raw = _git(repo, "cat-file", "-p", f"{resolved_base}:{BASELINE_RELPATH}")
            manifest = validate_baseline_manifest(json.loads(raw.decode("utf-8")))
            return manifest, f"base_revision:{resolved_base}"
        candidate_manifest = load_baseline_manifest_from_path(candidate_dir / BASELINE_RELPATH)
        return candidate_manifest, f"bootstrap:base_{resolved_base[:12]}_predates_baseline_manifest"

    raise ValueError("Missing trusted base revision. Fetch origin/main or set CLIP_UPGRADE_BASE.")


def build_rehearsal_plan(
    *,
    manifest: Mapping[str, Any],
    baseline_source: str,
    baseline_files: Mapping[str, bytes],
    candidate_files: Mapping[str, bytes],
    forced: bool = False,
) -> dict[str, Any]:
    """Validate baseline migration digest and compute the rehearsal execution plan."""
    validated = validate_baseline_manifest(manifest)
    baseline = validated["baseline"]
    expected_digest = baseline["migrations_sha256"]
    actual_baseline_digest = migrations_digest(baseline_files)
    if actual_baseline_digest != expected_digest:
        raise ValueError(
            f"Trusted baseline {baseline['id']} ({baseline['commit'][:12]}) migration digest mismatch: "
            f"manifest expects {expected_digest}, Git commit has {actual_baseline_digest}."
        )

    candidate_digest = migrations_digest(candidate_files)
    diff = diff_migrations(baseline_files, candidate_files)
    has_changes = bool(diff["has_changes"])

    if has_changes:
        mode = MODE_MIGRATION_CHANGES
        run_rehearsal = True
        reason = (
            f"Detected {len(diff['all'])} migration file change(s) relative to trusted baseline "
            f"{baseline['id']} ({baseline['commit'][:12]}): {', '.join(diff['all'])}."
        )
    elif forced:
        mode = MODE_FORCED
        run_rehearsal = True
        reason = (
            f"Forced upgrade rehearsal requested against trusted baseline "
            f"{baseline['id']} ({baseline['commit'][:12]}) despite zero migration diffs."
        )
    else:
        mode = MODE_INAPPLICABLE
        run_rehearsal = False
        reason = (
            f"Candidate migration files match trusted baseline {baseline['id']} "
            f"({baseline['commit'][:12]}) with identical SHA-256 digest {candidate_digest[:12]}; "
            "full baseline-to-candidate upgrade replay is inapplicable. Fresh-database migration "
            "checks and upgrade invariant tests still run."
        )

    return {
        "schema_version": 1,
        "mode": mode,
        "run_rehearsal": run_rehearsal,
        "forced": bool(forced),
        "migration_changes_detected": has_changes,
        "reason": reason,
        "baseline_id": baseline["id"],
        "baseline_commit": baseline["commit"],
        "baseline_source": baseline_source,
        "baseline_provenance": baseline["provenance"],
        "baseline_migrations_sha256": actual_baseline_digest,
        "baseline_migration_count": len(baseline_files),
        "candidate_migrations_sha256": candidate_digest,
        "candidate_migration_count": len(candidate_files),
        "changed_migrations": diff,
        "expected_app_labels": baseline["app_labels"],
        "expected_baseline_leaf_migrations": baseline["leaf_migrations"],
    }


def extract_git_commit_tree(repo: Path, commit: str, dest: Path) -> None:
    """Export only tracked files from `commit` into `dest` (never `.env` or untracked files)."""
    dest.mkdir(parents=True, exist_ok=True)
    archive = subprocess.Popen(
        ["git", "-C", str(repo), "archive", "--format=tar", commit],
        env=_clean_git_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert archive.stdout is not None
    with tarfile.open(fileobj=archive.stdout, mode="r|") as tar:
        tar.extractall(path=dest, filter="data")
    _, stderr = archive.communicate()
    if archive.returncode != 0:
        raise RuntimeError(f"git archive {commit} failed: {stderr.decode('utf-8', 'replace').strip()}")


def _cmd_digest(args: argparse.Namespace) -> int:
    if args.commit:
        files = migration_files_from_git(Path(args.repo), args.commit)
    else:
        files = migration_files_from_directory(Path(args.repo))
    print(json.dumps({
        "count": len(files),
        "migrations_sha256": migrations_digest(files),
        "files": sorted(files),
    }, indent=2))
    return 0


def _cmd_resolve_commit(args: argparse.Namespace) -> int:
    repo = Path(args.repo)
    manifest, source = resolve_trusted_baseline_manifest(repo, args.base_rev or None, repo)
    if args.json:
        print(json.dumps({
            "baseline_id": manifest["baseline"]["id"],
            "baseline_commit": manifest["baseline"]["commit"],
            "baseline_source": source,
        }))
    else:
        print(manifest["baseline"]["commit"])
    return 0


def _cmd_prepare(args: argparse.Namespace) -> int:
    repo = Path(args.repo)
    candidate_dir = Path(args.candidate)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    manifest, source = resolve_trusted_baseline_manifest(repo, args.base_rev or None, candidate_dir)
    baseline_commit = manifest["baseline"]["commit"]
    baseline_files = migration_files_from_git(repo, baseline_commit)
    candidate_files = migration_files_from_directory(candidate_dir)
    plan = build_rehearsal_plan(
        manifest=manifest,
        baseline_source=source,
        baseline_files=baseline_files,
        candidate_files=candidate_files,
        forced=args.force,
    )
    (out_dir / "plan.json").write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")

    if plan["run_rehearsal"] and args.baseline_out:
        extract_git_commit_tree(repo, baseline_commit, Path(args.baseline_out))

    # Print machine-readable status line on stdout for scripts/test-backend.
    print(f"RUN_REHEARSAL={'1' if plan['run_rehearsal'] else '0'}")
    print(f"MODE={plan['mode']}")
    print(f"BASELINE_COMMIT={baseline_commit}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_digest = sub.add_parser("digest", help="Compute canonical migrations SHA-256")
    p_digest.add_argument("--repo", default=".")
    p_digest.add_argument("--commit", default="")
    p_digest.set_defaults(func=_cmd_digest)

    p_commit = sub.add_parser("resolve-commit", help="Print the trusted baseline commit SHA")
    p_commit.add_argument("--repo", default=".")
    p_commit.add_argument("--base-rev", default="")
    p_commit.add_argument("--json", action="store_true")
    p_commit.set_defaults(func=_cmd_resolve_commit)

    p_prep = sub.add_parser("prepare", help="Prepare .upgrade-base/plan.json and optional /baseline export")
    p_prep.add_argument("--repo", required=True)
    p_prep.add_argument("--candidate", required=True)
    p_prep.add_argument("--out-dir", required=True)
    p_prep.add_argument("--base-rev", default="")
    p_prep.add_argument("--baseline-out", default="")
    p_prep.add_argument("--force", action="store_true")
    p_prep.set_defaults(func=_cmd_prepare)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        print(f"upgrade-manifest: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
