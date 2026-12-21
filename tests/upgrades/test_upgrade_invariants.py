"""Always-on I3 upgrade-readiness, provenance, and schema invariant tests.

Runs in the normal isolated pytest suite (`./scripts/test-backend`, part of
`./scripts/verify`) on every PR, even when a PR adds no schema migrations:

1. Baseline provenance manifest (`tests/upgrades/baseline.json`) is valid,
   references a full 40-char commit with explicit provenance (never silently
   assuming `origin/main` is deployed), and preserves `userspace`/`textutils`.
2. Pure-Python migration change detection and no-migration evidence generation
   handle identical trees, added/modified/removed migrations, forced rehearsal,
   and corrupted digests accurately.
3. Current CockroachDB schema preserves the `account/0005` DB-level defaults so
   an old-style user SQL INSERT omitting `is_staff` and `is_superuser` succeeds,
   keeps dropped columns absent, preserves app labels and migration history,
   keeps seeded plans intact, and keeps feature-critical indexes & constraints.
"""
from __future__ import annotations

import copy
import json
import uuid
from pathlib import Path

import pytest

from . import manifest, schema_checks

ROOT = Path(__file__).resolve().parents[2]
BASELINE_PATH = ROOT / manifest.BASELINE_RELPATH
UPGRADE_PLAN_PATH = ROOT / ".upgrade-base" / "plan.json"


# --------------------------------------------------------------------------- #
# 1. Baseline provenance & launcher plan checks
# --------------------------------------------------------------------------- #
def test_baseline_manifest_has_valid_provenance_and_schema():
    data = manifest.load_baseline_manifest_from_path(BASELINE_PATH)
    baseline = data["baseline"]
    assert baseline["id"].strip()
    assert len(baseline["commit"]) == 40
    # Guard against accidental replacement with a symbolic ref or branch name.
    assert baseline["commit"] != "origin/main"
    assert "main" not in baseline["commit"]
    assert baseline["app_labels"] == {"files": "userspace", "videos": "textutils"}
    assert set(baseline["leaf_migrations"]) == {
        "account",
        "analytics",
        "billing",
        "plans",
        "sync",
        "textutils",
        "userspace",
    }


@pytest.mark.parametrize("revision", [None, "missing"])
def test_unavailable_base_cannot_trust_the_candidate_manifest(monkeypatch, revision):
    monkeypatch.setattr(manifest, "git_commit_exists", lambda *_: False)
    with pytest.raises(ValueError, match="Missing trusted base"):
        manifest.resolve_trusted_baseline_manifest(ROOT, revision, ROOT)


def test_launcher_prepared_trusted_upgrade_plan():
    """./scripts/test-backend always prepares .upgrade-base/plan.json from the trusted base."""
    assert UPGRADE_PLAN_PATH.is_file(), (
        "Missing .upgrade-base/plan.json. Run backend tests through ./scripts/test-backend."
    )
    plan = json.loads(UPGRADE_PLAN_PATH.read_text(encoding="utf-8"))
    assert plan["schema_version"] == 1
    assert plan["mode"] in {
        manifest.MODE_INAPPLICABLE,
        manifest.MODE_MIGRATION_CHANGES,
        manifest.MODE_FORCED,
    }
    assert plan["reason"].strip(), "Upgrade plan must explain why rehearsal runs or is inapplicable"
    assert len(plan["baseline_commit"]) == 40
    assert len(plan["baseline_migrations_sha256"]) == 64
    assert len(plan["candidate_migrations_sha256"]) == 64


# --------------------------------------------------------------------------- #
# 2. Pure migration-diff and no-migration evidence unit tests
# --------------------------------------------------------------------------- #
def _sample_manifest(files: dict[str, bytes]) -> dict:
    return {
        "schema_version": 1,
        "baseline": {
            "id": "2026-12-21-prod",
            "commit": "4e943d6fd8c2a38e4f310e77abaf7c88b5edea91",
            "recorded_on": "2026-12-21",
            "provenance": {
                "source": "contracts/openapi/releases/manifest.json",
                "evidence": "Recorded production revision",
                "cloud_run_service": "clipinsights",
                "cloud_run_region": "europe-west1",
                "deployment_verification_status": "recorded",
            },
            "migrations_sha256": manifest.migrations_digest(files),
            "app_labels": {"files": "userspace", "videos": "textutils"},
            "leaf_migrations": {"account": "0005_role_flag_db_defaults"},
        },
    }


def test_no_migration_changes_produces_explicit_inapplicable_evidence():
    base_files = {
        "account/migrations/0001_initial.py": b"# m1\n",
        "sync/migrations/0001_initial.py": b"# s1\n",
    }
    plan = manifest.build_rehearsal_plan(
        manifest=_sample_manifest(base_files),
        baseline_source="base_revision:abc",
        baseline_files=base_files,
        candidate_files=dict(base_files),
        forced=False,
    )
    assert plan["mode"] == manifest.MODE_INAPPLICABLE
    assert plan["run_rehearsal"] is False
    assert plan["migration_changes_detected"] is False
    assert plan["changed_migrations"]["all"] == []
    assert "inapplicable" in plan["reason"].lower()
    assert plan["baseline_migrations_sha256"] == plan["candidate_migrations_sha256"]


def test_forced_rehearsal_runs_even_without_migration_changes():
    base_files = {"account/migrations/0001_initial.py": b"# m1\n"}
    plan = manifest.build_rehearsal_plan(
        manifest=_sample_manifest(base_files),
        baseline_source="base_revision:abc",
        baseline_files=base_files,
        candidate_files=dict(base_files),
        forced=True,
    )
    assert plan["mode"] == manifest.MODE_FORCED
    assert plan["run_rehearsal"] is True
    assert plan["forced"] is True
    assert plan["migration_changes_detected"] is False
    assert "forced" in plan["reason"].lower()


@pytest.mark.parametrize(
    ("change_kind", "candidate_files", "expected_path"),
    [
        (
            "added",
            {
                "account/migrations/0001_initial.py": b"# m1\n",
                "account/migrations/0006_additive.py": b"# m6\n",
            },
            "account/migrations/0006_additive.py",
        ),
        (
            "modified",
            {"account/migrations/0001_initial.py": b"# m1 edited\n"},
            "account/migrations/0001_initial.py",
        ),
        (
            "removed",
            {},
            "account/migrations/0001_initial.py",
        ),
    ],
)
def test_migration_changes_trigger_rehearsal(change_kind, candidate_files, expected_path):
    base_files = {"account/migrations/0001_initial.py": b"# m1\n"}
    plan = manifest.build_rehearsal_plan(
        manifest=_sample_manifest(base_files),
        baseline_source="base_revision:abc",
        baseline_files=base_files,
        candidate_files=candidate_files,
        forced=False,
    )
    assert plan["mode"] == manifest.MODE_MIGRATION_CHANGES
    assert plan["run_rehearsal"] is True
    assert plan["migration_changes_detected"] is True
    assert expected_path in plan["changed_migrations"][change_kind]
    assert expected_path in plan["changed_migrations"]["all"]


def test_baseline_digest_mismatch_fails_closed():
    base_files = {"account/migrations/0001_initial.py": b"# m1\n"}
    bad = _sample_manifest(base_files)
    bad["baseline"]["migrations_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="digest mismatch"):
        manifest.build_rehearsal_plan(
            manifest=bad,
            baseline_source="base_revision:abc",
            baseline_files=base_files,
            candidate_files=dict(base_files),
        )


def test_manifest_rejects_missing_provenance_or_branch_ref():
    valid = _sample_manifest({"account/migrations/0001_initial.py": b"# m1\n"})

    bad_ref = copy.deepcopy(valid)
    bad_ref["baseline"]["commit"] = "origin/main"
    with pytest.raises(ValueError, match="40-char"):
        manifest.validate_baseline_manifest(bad_ref)

    missing_prov = copy.deepcopy(valid)
    missing_prov["baseline"]["provenance"]["evidence"] = ""
    with pytest.raises(ValueError, match="evidence"):
        manifest.validate_baseline_manifest(missing_prov)


def test_crlf_and_lf_produce_identical_migration_digest():
    lf = {"account/migrations/0001_initial.py": b"a = 1\nb = 2\n"}
    crlf = {"account/migrations/0001_initial.py": b"a = 1\r\nb = 2\r\n"}
    assert manifest.migrations_digest(lf) == manifest.migrations_digest(crlf)
    assert manifest.diff_migrations(lf, crlf)["has_changes"] is False


# --------------------------------------------------------------------------- #
# 3. Always-on database schema & compatibility invariants (isolated CockroachDB)
# --------------------------------------------------------------------------- #
@pytest.mark.django_db
def test_old_style_user_insert_omitting_role_flags_succeeds():
    """Migration 0005 contract: stale writers omitting is_staff/is_superuser must still insert."""
    uid = uuid.uuid4()
    result = schema_checks.assert_old_style_user_insert(
        user_id=uid,
        email=f"oldstyle.{uid.hex[:8]}@example.test",
        name="Old Style Insert",
    )
    assert result["is_staff"] is False
    assert result["is_superuser"] is False


@pytest.mark.django_db
def test_account_user_role_flag_db_defaults_and_dropped_columns():
    defaults = schema_checks.assert_account_user_role_defaults()
    assert set(defaults) == {"is_staff", "is_superuser"}


@pytest.mark.django_db
def test_preserved_app_labels_tables_and_migration_history():
    info = schema_checks.assert_preserved_app_labels_and_migrations()
    assert info["userspace_module"] == "files"
    assert info["textutils_module"] == "videos"


@pytest.mark.django_db
def test_seeded_plans_and_cloud_sync_defaults():
    plans_info = schema_checks.assert_seeded_plans()
    assert plans_info["pro"]["cloud_sync"] is True
    assert plans_info["free"]["cloud_sync"] is False


@pytest.mark.django_db
def test_required_feature_indexes_and_constraints_exist():
    verified = schema_checks.assert_required_indexes_and_constraints()
    assert set(verified) == set(schema_checks.REQUIRED_INDEXES_AND_CONSTRAINTS)
