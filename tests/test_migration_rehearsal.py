"""Unit tests for the pure parts of core.migration_rehearsal (I3).

Covers:
- Base migration immutability checks (identical, added, edited, deleted, renamed, empty).
- Target computation on synthetic migration graphs.
- Deterministic value generation (choices, max_length, unique variation, CheckConstraints,
  DecimalField bounds, overrides) and FK dependency ordering with cycle breaking.

The end-to-end rehearsal against CockroachDB runs as a verify step in
scripts/isolation/start.py, not as a pytest test. Only its refusals are tested here.
"""
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest
from django.db import models
from django.db.models import Q

from core.migration_rehearsal import (
    ModelDependency,
    RehearsalCycleError,
    base_migration_nodes,
    check_base_migrations_immutable,
    compute_base_targets,
    compute_third_party_base_leaves,
    generate_field_value,
    order_models,
    run_rehearsal,
)


def _write(root: Path, rel: str, content: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


# --------------------------------------------------------------------------- #
# 1. Base migration immutability
# --------------------------------------------------------------------------- #
def test_immutability_passes_when_base_migrations_are_identical_and_new_ones_added(tmp_path):
    base = tmp_path / "base"
    cand = tmp_path / "cand"
    _write(base, "account/migrations/__init__.py", "")
    _write(base, "account/migrations/0001_initial.py", "# initial\n")
    _write(cand, "account/migrations/__init__.py", "")
    _write(cand, "account/migrations/0001_initial.py", "# initial\n")
    _write(cand, "account/migrations/0002_additive.py", "# new migration\n")

    assert check_base_migrations_immutable(base, cand) == []


def test_immutability_passes_when_base_has_no_migrations(tmp_path):
    base = tmp_path / "base"
    cand = tmp_path / "cand"
    base.mkdir()
    _write(cand, "account/migrations/0001_initial.py", "# initial\n")

    assert check_base_migrations_immutable(base, cand) == []


def test_immutability_fails_on_edited_migration_and_names_the_file(tmp_path):
    base = tmp_path / "base"
    cand = tmp_path / "cand"
    _write(base, "files/migrations/0001_initial.py", "operations = []\n")
    _write(cand, "files/migrations/0001_initial.py", "operations = []  # edited\n")

    errors = check_base_migrations_immutable(base, cand)
    assert len(errors) == 1
    assert "files/migrations/0001_initial.py" in errors[0]
    assert "modified" in errors[0]


def test_immutability_fails_on_deleted_migration_and_names_the_file(tmp_path):
    base = tmp_path / "base"
    cand = tmp_path / "cand"
    _write(base, "plans/migrations/0001_initial.py", "operations = []\n")
    _write(base, "plans/migrations/0002_seed.py", "operations = []\n")
    _write(cand, "plans/migrations/0001_initial.py", "operations = []\n")

    errors = check_base_migrations_immutable(base, cand)
    assert len(errors) == 1
    assert "plans/migrations/0002_seed.py" in errors[0]


def test_immutability_fails_on_renamed_migration_and_names_the_original_file(tmp_path):
    base = tmp_path / "base"
    cand = tmp_path / "cand"
    _write(base, "sync/migrations/0001_initial.py", "operations = []\n")
    _write(cand, "sync/migrations/0001_renamed.py", "operations = []\n")

    errors = check_base_migrations_immutable(base, cand)
    assert len(errors) == 1
    assert "sync/migrations/0001_initial.py" in errors[0]


# --------------------------------------------------------------------------- #
# 2. Target computation on a synthetic migration graph
# --------------------------------------------------------------------------- #
def test_compute_base_targets_on_synthetic_multi_app_graph():
    # Candidate graph:
    #   account: 0001 -> 0002 -> 0003 (candidate adds 0003)
    #   plans:   0001 -> 0002 (depends on account.0002); candidate adds 0003
    #   billing: 0001 (brand-new app absent at base)
    #   sync:    0001 -> (0002_a, 0002_b) -> 0003_merge (base had unmerged branch)
    graph = {
        ("auth", "0001_initial"): set(),
        ("account", "0001_initial"): {("auth", "0001_initial")},
        ("account", "0002_roles"): {("account", "0001_initial")},
        ("account", "0003_new"): {("account", "0002_roles")},
        ("plans", "0001_initial"): set(),
        ("plans", "0002_backfill"): {("plans", "0001_initial"), ("account", "0002_roles")},
        ("plans", "0003_new"): {("plans", "0002_backfill")},
        ("billing", "0001_initial"): {("plans", "0002_backfill")},
        ("sync", "0001_initial"): {("account", "0001_initial")},
        ("sync", "0002_a"): {("sync", "0001_initial")},
        ("sync", "0002_b"): {("sync", "0001_initial")},
        ("sync", "0003_merge"): {("sync", "0002_a"), ("sync", "0002_b")},
    }
    base_nodes = {
        ("account", "0001_initial"),
        ("account", "0002_roles"),
        ("plans", "0001_initial"),
        ("plans", "0002_backfill"),
        ("sync", "0001_initial"),
        ("sync", "0002_a"),
        ("sync", "0002_b"),
    }

    targets = compute_base_targets(
        graph,
        base_nodes,
        app_labels=["account", "billing", "plans", "sync"],
    )
    assert targets == [
        ("account", "0002_roles"),
        ("plans", "0002_backfill"),
        ("sync", "0002_a"),
        ("sync", "0002_b"),
    ]


def test_compute_base_targets_handles_empty_base_and_missing_node():
    graph = {("account", "0001_initial"): set()}
    assert compute_base_targets(graph, [], ["account"]) == []

    with pytest.raises(ValueError, match="missing from candidate graph"):
        compute_base_targets(graph, [("account", "0099_gone")], ["account"])


def test_compute_third_party_base_leaves_respects_first_party_dependencies():
    graph = {
        ("sessions", "0001_initial"): set(),
        ("account", "0001_initial"): set(),
        ("admin", "0001_initial"): {("account", "0001_initial")},
        ("admin", "0002_logentry"): {("admin", "0001_initial")},
    }
    # When account is absent at base, admin cannot be migrated yet, while sessions can.
    assert compute_third_party_base_leaves(graph, [], ["account"]) == [
        ("sessions", "0001_initial")
    ]
    # Once account.0001_initial is at base, admin's leaf is included too.
    assert compute_third_party_base_leaves(
        graph, [("account", "0001_initial")], ["account"]
    ) == [
        ("admin", "0002_logentry"),
        ("sessions", "0001_initial"),
    ]


def test_base_migration_nodes_maps_custom_app_labels(tmp_path):
    _write(tmp_path, "files/migrations/__init__.py", "")
    _write(tmp_path, "files/migrations/0001_initial.py", "")
    _write(tmp_path, "videos/migrations/0001_initial.py", "")
    _write(tmp_path, "videos/migrations/0002_cleanup.py", "")

    nodes = base_migration_nodes(
        tmp_path,
        {Path("files"): "userspace", Path("videos"): "textutils"},
    )
    assert nodes == {
        ("userspace", "0001_initial"),
        ("textutils", "0001_initial"),
        ("textutils", "0002_cleanup"),
    }


# --------------------------------------------------------------------------- #
# 3. Deterministic value generator
# --------------------------------------------------------------------------- #
def _named(field_obj: models.Field, name: str) -> models.Field:
    field_obj.set_attributes_from_name(name)
    return field_obj


def test_generator_respects_choices_flat_and_grouped():
    flat = _named(models.CharField(max_length=10, choices=[("a", "A"), ("b", "B")]), "status")
    assert generate_field_value("app.M", flat, 0) == "a"
    assert generate_field_value("app.M", flat, 1) == "b"
    assert generate_field_value("app.M", flat, 2) == "a"

    grouped = _named(
        models.CharField(
            max_length=10,
            choices=[("Group 1", [("x", "X")]), ("Group 2", [("y", "Y")])],
        ),
        "kind",
    )
    assert {generate_field_value("app.M", grouped, 0), generate_field_value("app.M", grouped, 1)} == {
        "x",
        "y",
    }


@pytest.mark.parametrize("max_length", [1, 3, 5, 10, 50])
def test_generator_respects_max_length_and_varies_across_rows(max_length):
    char_field = _named(models.CharField(max_length=max_length), "very_long_column_name")
    values = [generate_field_value("app.M", char_field, seq) for seq in range(1, 6)]
    assert all(isinstance(v, str) and 1 <= len(v) <= max_length for v in values)
    assert len(set(values)) == len(values)


def test_generator_varies_unique_types_deterministically():
    cases = [
        _named(models.EmailField(max_length=255, unique=True), "email"),
        _named(models.URLField(max_length=200, unique=True), "homepage"),
        _named(models.SlugField(max_length=30, unique=True), "slug"),
        _named(models.UUIDField(unique=True), "external_id"),
        _named(models.DateField(unique=True), "day"),
        _named(models.DateTimeField(unique=True), "recorded_at"),
        _named(models.IntegerField(unique=True), "rank"),
        _named(models.DecimalField(max_digits=6, decimal_places=2, unique=True), "amount"),
        _named(models.FloatField(), "ratio"),
        _named(models.JSONField(), "payload"),
        _named(models.BinaryField(), "raw"),
    ]
    for field_obj in cases:
        v1 = generate_field_value("app.M", field_obj, 1)
        v2 = generate_field_value("app.M", field_obj, 2)
        assert v1 == generate_field_value("app.M", field_obj, 1)  # deterministic
        assert v1 != v2, f"{field_obj.name} did not vary between rows"

    assert isinstance(generate_field_value("app.M", cases[3], 1), UUID)
    assert isinstance(generate_field_value("app.M", cases[4], 1), date)
    dt = generate_field_value("app.M", cases[5], 1)
    assert isinstance(dt, datetime) and dt.tzinfo == timezone.utc
    assert isinstance(generate_field_value("app.M", cases[7], 1), Decimal)
    assert isinstance(generate_field_value("app.M", cases[10], 1), bytes)


def test_generator_respects_decimal_digits_and_check_constraints():
    tiny_decimal = _named(models.DecimalField(max_digits=2, decimal_places=2), "rate")
    val = generate_field_value("app.M", tiny_decimal, 3)
    assert Decimal("0.00") < val < Decimal("1.00")

    score = _named(models.IntegerField(), "score")
    constraints = [
        models.CheckConstraint(condition=Q(score__gte=10, score__lte=20), name="score_range")
    ]
    for seq in range(1, 15):
        v = generate_field_value("app.M", score, seq, constraints=constraints)
        assert 10 <= v <= 20


def test_generator_honors_explicit_field_override():
    field_obj = _named(models.CharField(max_length=20), "code")
    overrides = {("app.M", "code"): lambda seq: f"CUSTOM-{seq}"}
    assert generate_field_value("app.M", field_obj, 7, overrides=overrides) == "CUSTOM-7"


# --------------------------------------------------------------------------- #
# 4. FK dependency ordering and cycle breaking
# --------------------------------------------------------------------------- #
def test_order_models_places_parents_before_children():
    deps = [
        ModelDependency("plans.UserPlan", "account.User", "user", nullable=False),
        ModelDependency("plans.UserPlan", "plans.Plan", "plan", nullable=False),
        ModelDependency("billing.Subscription", "account.User", "user", nullable=False),
        ModelDependency("billing.Subscription", "plans.Plan", "plan", nullable=False),
    ]
    ordered, skipped = order_models(
        ["billing.Subscription", "plans.UserPlan", "account.User", "plans.Plan"],
        deps,
    )
    assert skipped == set()
    assert ordered.index("account.User") < ordered.index("plans.UserPlan")
    assert ordered.index("plans.Plan") < ordered.index("plans.UserPlan")
    assert ordered.index("account.User") < ordered.index("billing.Subscription")
    assert ordered.index("plans.Plan") < ordered.index("billing.Subscription")


def test_order_models_skips_nullable_self_fk_and_breaks_nullable_cycles():
    deps = [
        ModelDependency("files.Folder", "files.Folder", "parent", nullable=True),
        ModelDependency("app.A", "app.B", "b", nullable=False),
        ModelDependency("app.B", "app.A", "a", nullable=True),
    ]
    ordered, skipped = order_models(["files.Folder", "app.A", "app.B"], deps)
    assert ("files.Folder", "parent") in skipped
    assert ("app.B", "a") in skipped
    assert ordered.index("app.B") < ordered.index("app.A")


def test_order_models_rejects_non_nullable_cycle():
    deps = [
        ModelDependency("app.A", "app.B", "b", nullable=False),
        ModelDependency("app.B", "app.A", "a", nullable=False),
    ]
    with pytest.raises(RehearsalCycleError, match="app.A"):
        order_models(["app.A", "app.B"], deps)


# --------------------------------------------------------------------------- #
# 5. Refusals: nothing is reported as verified unless the rehearsal ran
# --------------------------------------------------------------------------- #
@pytest.mark.django_db
def test_rehearsal_refuses_a_database_that_is_not_fresh(tmp_path):
    base = tmp_path / "base"
    _write(base, "REVISION", "a" * 40)
    result = run_rehearsal(base, tmp_path)
    assert [failure.phase for failure in result.failures] == ["setup"]
    assert "empty database" in result.failures[0].error
    assert result.fresh_db_migrations_verified is False


def test_rehearsal_of_an_edited_applied_migration_verifies_nothing(tmp_path):
    base, candidate = tmp_path / "base", tmp_path / "candidate"
    _write(base, "REVISION", "a" * 40)
    _write(base, "account/migrations/0001_initial.py", "operations = []\n")
    _write(candidate, "account/migrations/0001_initial.py", "operations = []  # edited\n")
    result = run_rehearsal(base, candidate)
    assert [failure.phase for failure in result.failures] == ["immutability"]
    assert result.fresh_db_migrations_verified is False
    assert result.candidate_migrations_applied == 0
