"""I3: Rehearse schema upgrades for rolling-deploy backwards compatibility.

Cloud Run rolls out gradually, so the previously deployed revision continues
serving reads and writes against the migrated database. This module checks that:

1. Applied migration files present at the base revision are untouched.
2. Migrating a fresh database to the base revision's leaves, seeding rows via
   prior-state historical models, and applying the candidate migrations keeps
   old-code inserts, reads and updates working.
3. Current models can also insert and read every row back, with seeded rows
   still present and row counts matching what was seeded plus inserted.

Pure helpers (immutability check, target computation, FK ordering, value
generation) are separated from database execution so they can be unit-tested
directly in `tests/test_migration_rehearsal.py`.
"""
from __future__ import annotations

import heapq
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time as dt_time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from django.apps import apps as live_apps
from django.db import connections, models
from django.db.migrations.executor import MigrationExecutor
from django.db.models import Q
from django.db.models.signals import post_save

MigrationNode = tuple[str, str]  # (app_label, migration_name)

# First-party Django app package names whose concrete models are rehearsed.
# Package names map to Django app labels via AppConfig (e.g. files -> userspace,
# videos -> textutils).
FIRST_PARTY_APP_NAMES: tuple[str, ...] = (
    "account",
    "analytics",
    "billing",
    "files",
    "plans",
    "sync",
    "videos",
)

# Deterministic base timestamps and UUID namespace so runs are reproducible.
BASE_DATE = date(2026, 1, 1)
BASE_DATETIME = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
REHEARSAL_UUID_NAMESPACE = uuid.UUID("7f5b4a2e-3e0d-4f6a-9a4e-31a5b9d0c111")

# Explicit per-field overrides keyed by ("app_label.ModelName", "field_name") ->
# callable(seq) -> value. Keep this table minimal and document why each entry
# cannot be satisfied by the generic type-driven generator.
#
# Currently empty: all 15 concrete first-party models are satisfied generically.
# Note that UUIDField always receives a deterministic UUID from the generator
# rather than calling its Python default, which keeps values reproducible and
# avoids userspace.File.folder_id's legacy integer `default=0`.
FIELD_OVERRIDES: dict[tuple[str, str], Callable[[int], Any]] = {}

# Explicit per-model row overrides keyed by "app_label.ModelName" ->
# callable(seq, generated_values) -> adjusted_values, for multi-field
# CheckConstraints or cross-field invariants that single-field overrides cannot
# express. Keep minimal and justify each entry.
MODEL_OVERRIDES: dict[str, Callable[[int, dict[str, Any]], dict[str, Any]]] = {}


class RehearsalCycleError(ValueError):
    """Models contain a non-nullable FK cycle that cannot be ordered."""


@dataclass(frozen=True)
class ModelDependency:
    source: str
    target: str
    field_name: str
    nullable: bool


@dataclass(frozen=True)
class RehearsalFailure:
    phase: str
    target: str
    error: str


@dataclass
class RehearsalResult:
    base_revision: str
    base_migration_files: int = 0
    base_targets: int = 0
    candidate_migrations_applied: int = 0
    models_seeded: int = 0
    rows_seeded: int = 0
    old_models_total: int = 0
    old_inserts_ok: int = 0
    old_reads_ok: int = 0
    old_updates_ok: int = 0
    new_models_total: int = 0
    new_writes_ok: int = 0
    new_reads_ok: int = 0
    # True only when this run started from an empty database and left no migration unapplied.
    fresh_db_migrations_verified: bool = False
    duration_seconds: float = 0.0
    failures: list[RehearsalFailure] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failures


# --------------------------------------------------------------------------- #
# 1. Immutability check (pure)
# --------------------------------------------------------------------------- #
def discover_migration_files(root: Path) -> list[Path]:
    """Return sorted relative paths of every `*/migrations/*.py` file under `root`."""
    if not root.is_dir():
        return []
    found: list[Path] = []
    for path in root.rglob("*.py"):
        rel = path.relative_to(root)
        if len(rel.parts) >= 3 and rel.parts[-2] == "migrations":
            found.append(rel)
    return sorted(found)


def check_base_migrations_immutable(base_dir: Path, candidate_dir: Path) -> list[str]:
    """Verify every migration file present at `base_dir` is byte-identical in `candidate_dir`."""
    errors: list[str] = []
    for rel in discover_migration_files(base_dir):
        base_file = base_dir / rel
        candidate_file = candidate_dir / rel
        rel_posix = rel.as_posix()
        if not candidate_file.is_file():
            errors.append(f"deleted or renamed migration file: {rel_posix}")
            continue
        if base_file.read_bytes() != candidate_file.read_bytes():
            errors.append(f"modified migration file: {rel_posix}")
    return errors


# --------------------------------------------------------------------------- #
# 2. Target computation (pure)
# --------------------------------------------------------------------------- #
def base_migration_nodes(
    base_dir: Path,
    app_dir_to_label: Mapping[Path, str],
) -> set[MigrationNode]:
    """Map base `*/migrations/*.py` files to `(app_label, migration_name)` nodes."""
    nodes: set[MigrationNode] = set()
    for rel in discover_migration_files(base_dir):
        if rel.name == "__init__.py":
            continue
        # rel is e.g. Path("files/migrations/0001_initial.py") -> app_dir is Path("files")
        app_dir = rel.parent.parent
        label = app_dir_to_label.get(app_dir)
        if label is not None:
            nodes.add((label, rel.stem))
    return nodes


def _ancestors(
    node: MigrationNode,
    graph_dependencies: Mapping[MigrationNode, Iterable[MigrationNode]],
) -> set[MigrationNode]:
    seen: set[MigrationNode] = set()
    stack = list(graph_dependencies.get(node, ()))
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        stack.extend(graph_dependencies.get(current, ()))
    return seen


def compute_base_targets(
    graph_dependencies: Mapping[MigrationNode, Iterable[MigrationNode]],
    base_nodes: Iterable[MigrationNode],
    app_labels: Iterable[str],
) -> list[MigrationNode]:
    """Compute the leaf migration node(s) of `base_nodes` for each app in `app_labels`.

    Apps absent from `base_nodes` start from zero (no target returned for them).
    A node in `base_nodes` is a leaf for its app when no other node of the same
    app in `base_nodes` depends on it (directly or transitively).
    """
    base_set = set(base_nodes)
    missing = sorted(base_set - set(graph_dependencies))
    if missing:
        raise ValueError(f"Base migration node(s) missing from candidate graph: {missing}")

    targets: list[MigrationNode] = []
    for app_label in sorted(set(app_labels)):
        app_base = {node for node in base_set if node[0] == app_label}
        if not app_base:
            continue
        non_leaves: set[MigrationNode] = set()
        for node in app_base:
            non_leaves.update(_ancestors(node, graph_dependencies) & app_base)
        targets.extend(sorted(app_base - non_leaves))
    return targets


def compute_third_party_base_leaves(
    graph_dependencies: Mapping[MigrationNode, Iterable[MigrationNode]],
    base_nodes: Iterable[MigrationNode],
    first_party_labels: Iterable[str],
) -> list[MigrationNode]:
    """Return leaf nodes of non-first-party apps whose first-party ancestors are all in `base_nodes`.

    On a real database at the base revision, Django contrib and third-party apps
    (such as `admin`, `sessions`, `token_blacklist`) are already migrated as long
    as their first-party dependencies existed at base. Including them at the prior
    state means step (d) applies only the candidate's own new migrations.
    """
    first_party_set = set(first_party_labels)
    base_set = set(base_nodes)
    third_party_nodes = {n for n in graph_dependencies if n[0] not in first_party_set}

    eligible: set[MigrationNode] = set()
    for node in third_party_nodes:
        anc = _ancestors(node, graph_dependencies)
        fp_anc = {a for a in anc if a[0] in first_party_set}
        if fp_anc <= base_set:
            eligible.add(node)

    leaves: list[MigrationNode] = []
    for app_label in sorted({n[0] for n in eligible}):
        app_nodes = {n for n in eligible if n[0] == app_label}
        non_leaves: set[MigrationNode] = set()
        for node in app_nodes:
            non_leaves.update(_ancestors(node, graph_dependencies) & app_nodes)
        leaves.extend(sorted(app_nodes - non_leaves))
    return leaves


# --------------------------------------------------------------------------- #
# 3. FK dependency ordering (pure)
# --------------------------------------------------------------------------- #
def order_models(
    model_keys: Iterable[str],
    dependencies: Iterable[ModelDependency],
) -> tuple[list[str], set[tuple[str, str]]]:
    """Topologically order `model_keys` so FK targets precede their dependents.

    Returns `(ordered_keys, skipped_nullable_fields)` where `skipped_nullable_fields`
    contains `(model_key, field_name)` pairs that must be left `None` to break
    self-references or FK cycles. Raises `RehearsalCycleError` if a cycle contains
    no nullable FK.
    """
    keys = sorted(set(model_keys))
    key_set = set(keys)
    skipped: set[tuple[str, str]] = set()
    active_deps: list[ModelDependency] = []

    for dep in sorted(
        dependencies, key=lambda d: (d.source, d.target, d.field_name)
    ):
        if dep.source not in key_set or dep.target not in key_set:
            continue
        if dep.source == dep.target:
            if dep.nullable:
                skipped.add((dep.source, dep.field_name))
                continue
            raise RehearsalCycleError(
                f"Non-nullable self-referential FK {dep.source}.{dep.field_name}"
            )
        active_deps.append(dep)

    ordered: list[str] = []
    remaining = set(keys)

    while remaining:
        indegree: dict[str, int] = {k: 0 for k in remaining}
        dependents: dict[str, list[str]] = defaultdict(list)
        for dep in active_deps:
            if dep.source in remaining and dep.target in remaining:
                indegree[dep.source] += 1
                dependents[dep.target].append(dep.source)

        ready = [k for k, deg in indegree.items() if deg == 0]
        heapq.heapify(ready)
        progressed = False
        while ready:
            node = heapq.heappop(ready)
            ordered.append(node)
            remaining.remove(node)
            progressed = True
            for child in dependents[node]:
                indegree[child] -= 1
                if indegree[child] == 0:
                    heapq.heappush(ready, child)

        if not remaining:
            break
        if progressed:
            continue

        # Every remaining model is in (or blocked by) a cycle. Break one
        # deterministic nullable FK inside `remaining` and retry.
        breakable = [
            dep
            for dep in active_deps
            if dep.nullable and dep.source in remaining and dep.target in remaining
        ]
        if not breakable:
            cycle_models = ", ".join(sorted(remaining))
            raise RehearsalCycleError(
                f"Non-nullable FK cycle among models: {cycle_models}"
            )
        chosen = min(breakable, key=lambda d: (d.source, d.field_name, d.target))
        skipped.add((chosen.source, chosen.field_name))
        active_deps.remove(chosen)

    return ordered, skipped


def extract_model_dependencies(model_list: Iterable[type[models.Model]]) -> list[ModelDependency]:
    deps: list[ModelDependency] = []
    for model in model_list:
        source = model._meta.label
        for field_obj in model._meta.local_concrete_fields:
            if isinstance(field_obj, (models.ForeignKey, models.OneToOneField)):
                target = field_obj.remote_field.model._meta.label
                deps.append(
                    ModelDependency(
                        source=source,
                        target=target,
                        field_name=field_obj.name,
                        nullable=bool(field_obj.null),
                    )
                )
    return deps


# --------------------------------------------------------------------------- #
# 4. Deterministic value generator (pure)
# --------------------------------------------------------------------------- #
def _flatten_choices(choices: Any) -> list[Any]:
    values: list[Any] = []
    for key, label in choices:
        if isinstance(label, (list, tuple)):
            values.extend(_flatten_choices(label))
        else:
            values.append(key)
    return values


def _check_constraint_bounds(
    field_name: str,
    constraints: Iterable[Any],
) -> dict[str, Any]:
    """Extract simple single-field bounds from CheckConstraints (AND-joined Qs)."""
    bounds: dict[str, Any] = {}

    def walk(node: Any) -> None:
        if isinstance(node, Q):
            if node.negated or node.connector != Q.AND:
                return
            for child in node.children:
                walk(child)
        elif isinstance(node, tuple) and len(node) == 2:
            lookup, value = node
            if not isinstance(lookup, str):
                return
            if lookup == field_name:
                bounds["exact"] = value
            elif lookup.startswith(f"{field_name}__"):
                op = lookup[len(field_name) + 2 :]
                if op in {"gt", "gte", "lt", "lte", "in", "exact"}:
                    bounds[op] = value

    for constraint in constraints:
        if isinstance(constraint, models.CheckConstraint):
            condition = getattr(constraint, "condition", None) or getattr(constraint, "check", None)
            if condition is not None:
                walk(condition)
    return bounds


def _fit_string(prefix: str, suffix: str, max_length: int | None, seq: int) -> str:
    if max_length is None:
        return f"{prefix}{suffix}"
    if max_length <= 0:
        return ""
    candidate = f"{prefix}{suffix}"
    if len(candidate) <= max_length:
        return candidate
    if len(prefix) <= max_length:
        return prefix[:max_length]
    # Very short max_length: keep values distinct across seq.
    if max_length == 1:
        alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
        return alphabet[seq % len(alphabet)]
    token = str(seq)
    if len(token) <= max_length:
        return token.rjust(max_length, "r")[:max_length]
    return token[-max_length:]


def _apply_numeric_bounds(value: int | float | Decimal, bounds: Mapping[str, Any], seq: int):
    if "exact" in bounds:
        return bounds["exact"]
    if "in" in bounds and bounds["in"]:
        allowed = list(bounds["in"])
        return allowed[seq % len(allowed)]

    low = None
    if "gte" in bounds:
        low = bounds["gte"]
    if "gt" in bounds:
        step = Decimal("0.01") if isinstance(value, Decimal) else (0.1 if isinstance(value, float) else 1)
        gt_low = bounds["gt"] + step
        low = gt_low if low is None else max(low, gt_low)

    high = None
    if "lte" in bounds:
        high = bounds["lte"]
    if "lt" in bounds:
        step = Decimal("0.01") if isinstance(value, Decimal) else (0.1 if isinstance(value, float) else 1)
        lt_high = bounds["lt"] - step
        high = lt_high if high is None else min(high, lt_high)

    if low is not None and high is not None:
        if isinstance(value, int) and not isinstance(value, bool):
            span = int(high) - int(low) + 1
            return int(low) + (seq % max(span, 1))
        if value < low or value > high:
            return low
    elif low is not None and value < low:
        return low + (seq if isinstance(value, int) else 0)
    elif high is not None and value > high:
        return high
    return value


def _generate_decimal(field_obj: models.DecimalField, seq: int) -> Decimal:
    max_digits = field_obj.max_digits or 6
    decimal_places = field_obj.decimal_places or 0
    int_digits = max_digits - decimal_places
    quant = Decimal(10) ** (-decimal_places)
    if int_digits <= 0:
        max_frac = max((10 ** decimal_places) - 1, 1)
        units = (seq % max_frac) + 1
        return (Decimal(units) * quant).quantize(quant)
    max_whole = max((10 ** min(int_digits, 4)) - 1, 1)
    whole = (seq % max_whole) + 1
    return Decimal(whole).quantize(quant)


def generate_field_value(
    model_label: str,
    field_obj: models.Field,
    seq: int,
    *,
    constraints: Iterable[Any] = (),
    overrides: Mapping[tuple[str, str], Callable[[int], Any]] | None = None,
) -> Any:
    """Return a deterministic, valid value for `field_obj` varying with `seq`."""
    override_map = FIELD_OVERRIDES if overrides is None else overrides
    override = override_map.get((model_label, field_obj.name))
    if override is not None:
        return override(seq)

    bounds = _check_constraint_bounds(field_obj.name, constraints)
    if "exact" in bounds:
        return bounds["exact"]
    if "in" in bounds and bounds["in"]:
        allowed = list(bounds["in"])
        return allowed[seq % len(allowed)]

    if field_obj.choices:
        choice_values = _flatten_choices(field_obj.choices)
        if choice_values:
            return choice_values[seq % len(choice_values)]

    if isinstance(field_obj, models.UUIDField):
        return uuid.uuid5(REHEARSAL_UUID_NAMESPACE, f"{model_label}:{field_obj.name}:{seq}")

    if isinstance(field_obj, models.EmailField):
        domain = "@example.test"
        max_len = field_obj.max_length or 254
        local_budget = max(max_len - len(domain), 1)
        local = _fit_string(f"r{seq}", f".{field_obj.name}", local_budget, seq)
        return f"{local}{domain}"

    if isinstance(field_obj, models.URLField):
        base = "https://example.test/"
        max_len = field_obj.max_length or 200
        path_budget = max(max_len - len(base), 1)
        return f"{base}{_fit_string(f'r{seq}', '', path_budget, seq)}"

    if isinstance(field_obj, models.SlugField):
        clean_name = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in field_obj.name)
        return _fit_string(f"r-{seq}-", clean_name, field_obj.max_length, seq)

    if isinstance(field_obj, models.GenericIPAddressField):
        return f"192.0.2.{(seq % 250) + 1}"

    if isinstance(field_obj, models.CharField):
        return _fit_string(f"r{seq}_", field_obj.name, field_obj.max_length, seq)

    if isinstance(field_obj, models.TextField):
        return f"rehearsal-{field_obj.name}-{seq}"

    if isinstance(field_obj, models.BooleanField):
        return bool(seq % 2)

    if isinstance(field_obj, (models.PositiveSmallIntegerField, models.SmallIntegerField)):
        raw = (seq % 30000) + 1
        return _apply_numeric_bounds(raw, bounds, seq)

    if isinstance(
        field_obj,
        (models.PositiveIntegerField, models.PositiveBigIntegerField, models.IntegerField, models.BigIntegerField),
    ):
        raw = seq + 1
        return _apply_numeric_bounds(raw, bounds, seq)

    if isinstance(field_obj, models.DecimalField):
        raw_dec = _generate_decimal(field_obj, seq)
        bounded = _apply_numeric_bounds(raw_dec, bounds, seq)
        quant = Decimal(10) ** (-(field_obj.decimal_places or 0))
        return Decimal(bounded).quantize(quant)

    if isinstance(field_obj, models.FloatField):
        raw_float = float(seq) + 0.5
        return float(_apply_numeric_bounds(raw_float, bounds, seq))

    # DateTimeField inherits from DateField, so check it first.
    if isinstance(field_obj, models.DateTimeField):
        return BASE_DATETIME + timedelta(seconds=seq)

    if isinstance(field_obj, models.DateField):
        return BASE_DATE + timedelta(days=seq)

    if isinstance(field_obj, models.TimeField):
        return dt_time(hour=(seq // 3600) % 24, minute=(seq // 60) % 60, second=seq % 60)

    if isinstance(field_obj, models.DurationField):
        return timedelta(seconds=seq + 1)

    if isinstance(field_obj, models.JSONField):
        return {"rehearsal": seq}

    if isinstance(field_obj, models.BinaryField):
        return f"rehearsal-{seq}".encode("utf-8")

    if field_obj.has_default():
        return field_obj.get_default()

    if field_obj.null:
        return None

    raise ValueError(
        f"Unsupported field type {type(field_obj).__name__} on {model_label}.{field_obj.name}; "
        "add an entry to FIELD_OVERRIDES in core/migration_rehearsal.py."
    )


def _unique_field_names(model: type[models.Model]) -> set[str]:
    names: set[str] = set()
    for field_obj in model._meta.local_concrete_fields:
        if field_obj.unique:
            names.add(field_obj.name)
    for combo in model._meta.unique_together:
        names.update(combo)
    for constraint in model._meta.constraints:
        if isinstance(constraint, models.UniqueConstraint):
            names.update(constraint.fields)
    return names


def choose_update_field(model: type[models.Model]) -> models.Field | None:
    """Pick a deterministic non-PK, mutable concrete field to UPDATE."""
    unique_names = _unique_field_names(model)
    candidates = [
        f
        for f in model._meta.local_concrete_fields
        if not f.primary_key and not getattr(f, "generated", False)
    ]
    if not candidates:
        return None

    def is_rel(f: models.Field) -> bool:
        return isinstance(f, (models.ForeignKey, models.OneToOneField))

    def is_auto_time(f: models.Field) -> bool:
        return bool(getattr(f, "auto_now", False) or getattr(f, "auto_now_add", False))

    for predicate in (
        lambda f: not is_rel(f) and not is_auto_time(f) and f.name not in unique_names,
        lambda f: not is_rel(f) and not is_auto_time(f),
        lambda f: not is_rel(f),
        lambda f: True,
    ):
        for field_obj in candidates:
            if predicate(field_obj):
                return field_obj
    return None


# --------------------------------------------------------------------------- #
# 5. Database rehearsal runner
# --------------------------------------------------------------------------- #
def _first_party_app_dir_to_label(candidate_dir: Path) -> tuple[dict[Path, str], list[str]]:
    """Map relative app directories to Django app labels for first-party apps."""
    root = candidate_dir.resolve()
    dir_to_label: dict[Path, str] = {}
    labels: list[str] = []
    for app_config in live_apps.get_app_configs():
        top_pkg = app_config.name.split(".")[0]
        if top_pkg not in FIRST_PARTY_APP_NAMES:
            continue
        app_path = Path(app_config.path).resolve()
        try:
            rel = app_path.relative_to(root)
        except ValueError:
            continue
        dir_to_label[rel] = app_config.label
        labels.append(app_config.label)
    return dir_to_label, sorted(set(labels))


def _concrete_models_for_apps(apps_registry: Any, app_labels: Iterable[str]) -> list[type[models.Model]]:
    label_set = set(app_labels)
    found: list[type[models.Model]] = []
    for model in apps_registry.get_models():
        meta = model._meta
        if meta.app_label not in label_set:
            continue
        if meta.abstract or meta.proxy or meta.auto_created or not meta.managed:
            continue
        found.append(model)
    return sorted(found, key=lambda m: m._meta.label)


@contextmanager
def _mute_post_save():
    """Suspend post_save receivers while inserting synthetic rehearsal rows.

    App-level signals (such as `plans.signals.create_default_user_plan`) create
    side-effect rows in related OneToOne tables, which would collide when the
    rehearsal inserts its own row for that table and skew row-count checks.
    """
    saved_receivers = list(post_save.receivers)
    post_save.receivers = []
    post_save.sender_receivers_cache.clear()
    try:
        yield
    finally:
        post_save.receivers = saved_receivers
        post_save.sender_receivers_cache.clear()


class _RowFactory:
    """Builds and inserts deterministic rows while tracking FK/O2O parent PKs."""

    def __init__(self, using: str):
        self.using = using
        self._seq = 0
        # model_label -> list of created PKs (in creation order)
        self.created_pks: dict[str, list[Any]] = defaultdict(list)
        # (model_label, field_name) -> set of parent PKs already bound to a unique/O2O FK
        self.used_unique_fk_pks: dict[tuple[str, str], set[Any]] = defaultdict(set)

    def next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _pick_parent_pk(
        self,
        model: type[models.Model],
        field_obj: models.ForeignKey | models.OneToOneField,
        apps_registry: Any,
        phase_pks: Mapping[str, list[Any]],
    ) -> Any:
        target_model_cls = field_obj.remote_field.model
        target_label = target_model_cls._meta.label
        needs_unique = isinstance(field_obj, models.OneToOneField) or bool(field_obj.unique)
        used = self.used_unique_fk_pks[(model._meta.label, field_obj.name)]

        # Candidate parent PKs: prefer rows created in the current phase, then
        # earlier phases, then pre-existing DB rows (e.g. data-migrated Plans).
        candidates: list[Any] = []
        candidates.extend(reversed(phase_pks.get(target_label, ())))
        for pk in reversed(self.created_pks.get(target_label, ())):
            if pk not in candidates:
                candidates.append(pk)

        if needs_unique:
            for pk in candidates:
                if pk not in used:
                    used.add(pk)
                    return pk
        elif candidates:
            return candidates[0]

        # Look up existing rows in the DB for this target model.
        try:
            target_model = apps_registry.get_model(target_label)
        except LookupError:
            target_model = target_model_cls
        existing_pks = list(
            target_model._base_manager.using(self.using).values_list("pk", flat=True)[:50]
        )
        for pk in existing_pks:
            if not needs_unique or pk not in used:
                if needs_unique:
                    used.add(pk)
                return pk

        # Lazily seed an external FK target (e.g. auth.Group or contenttypes.ContentType).
        if target_model._meta.app_label not in set(FIRST_PARTY_APP_NAMES) | {"userspace", "textutils"}:
            created = self.insert_row(target_model, apps_registry, skipped_fields=set(), phase_pks=phase_pks)
            if needs_unique:
                used.add(created.pk)
            return created.pk

        raise RuntimeError(
            f"No available parent row in {target_label} for {model._meta.label}.{field_obj.name}"
        )

    def build_values(
        self,
        model: type[models.Model],
        apps_registry: Any,
        skipped_fields: set[tuple[str, str]],
        phase_pks: Mapping[str, list[Any]],
    ) -> dict[str, Any]:
        seq = self.next_seq()
        model_label = model._meta.label
        constraints = model._meta.constraints
        values: dict[str, Any] = {}

        for field_obj in model._meta.local_concrete_fields:
            if getattr(field_obj, "generated", False):
                continue
            if isinstance(field_obj, models.AutoField):
                continue
            if getattr(field_obj, "auto_now", False) or getattr(field_obj, "auto_now_add", False):
                continue
            if (model_label, field_obj.name) in skipped_fields:
                values[field_obj.attname] = None
                continue
            if isinstance(field_obj, (models.ForeignKey, models.OneToOneField)):
                parent_pk = self._pick_parent_pk(model, field_obj, apps_registry, phase_pks)
                values[field_obj.attname] = parent_pk
                continue
            values[field_obj.attname] = generate_field_value(
                model_label,
                field_obj,
                seq,
                constraints=constraints,
            )

        model_override = MODEL_OVERRIDES.get(model_label)
        if model_override is not None:
            values = model_override(seq, values)
        return values

    def insert_row(
        self,
        model: type[models.Model],
        apps_registry: Any,
        *,
        skipped_fields: set[tuple[str, str]],
        phase_pks: dict[str, list[Any]],
    ) -> models.Model:
        values = self.build_values(model, apps_registry, skipped_fields, phase_pks)
        obj = model._base_manager.using(self.using).create(**values)
        label = model._meta.label
        self.created_pks[label].append(obj.pk)
        phase_pks.setdefault(label, []).append(obj.pk)
        return obj


def _format_db_error(exc: Exception) -> str:
    message = " ".join(str(exc).strip().splitlines())
    return f"{type(exc).__name__}: {message}"


def run_rehearsal(
    base_dir: Path,
    candidate_dir: Path,
    *,
    using: str = "default",
) -> RehearsalResult:
    """Execute the full I3 migration rehearsal against the isolated database `using`."""
    started = time.monotonic()

    revision_file = base_dir / "REVISION"
    if not revision_file.is_file():
        return RehearsalResult(
            base_revision="missing",
            duration_seconds=time.monotonic() - started,
            failures=[
                RehearsalFailure(
                    phase="setup",
                    target=str(base_dir),
                    error=(
                        "No base revision for migration rehearsal. Run `git fetch origin main` "
                        "(the base is the merge base with origin/main) or set CLIP_CONTRACT_BASE."
                    ),
                )
            ],
        )

    base_revision = revision_file.read_text(encoding="utf-8").strip()
    result = RehearsalResult(
        base_revision=base_revision,
        base_migration_files=len(discover_migration_files(base_dir)),
    )

    # (a) Base migrations are immutable.
    immutability_errors = check_base_migrations_immutable(base_dir, candidate_dir)
    if immutability_errors:
        result.failures.extend(
            RehearsalFailure(phase="immutability", target="migrations", error=err)
            for err in immutability_errors
        )
        result.duration_seconds = time.monotonic() - started
        return result

    connection = connections[using]
    dir_to_label, first_party_labels = _first_party_app_dir_to_label(candidate_dir)

    # (b) Compute base leaf targets and migrate the fresh DB to that prior schema.
    executor = MigrationExecutor(connection)
    if executor.loader.applied_migrations:
        result.failures.append(
            RehearsalFailure(
                phase="setup",
                target=str(connection.settings_dict["NAME"]),
                error="the rehearsal needs an empty database, but migrations are already applied",
            )
        )
        result.duration_seconds = time.monotonic() - started
        return result
    graph_deps = {
        key: {parent.key for parent in node.parents}
        for key, node in executor.loader.graph.node_map.items()
    }
    base_nodes = base_migration_nodes(base_dir, dir_to_label)
    base_targets = compute_base_targets(graph_deps, base_nodes, first_party_labels)
    third_party_targets = compute_third_party_base_leaves(
        graph_deps, base_nodes, first_party_labels
    )
    all_base_targets = sorted(set(base_targets) | set(third_party_targets))
    result.base_targets = len(base_targets)

    base_plan = executor.migration_plan(all_base_targets)
    inserted_before_base = sorted(
        (m.app_label, m.name)
        for m, backwards in base_plan
        if not backwards
        and m.app_label in set(first_party_labels)
        and (m.app_label, m.name) not in base_nodes
    )
    if inserted_before_base:
        result.failures.extend(
            RehearsalFailure(
                phase="graph",
                target=f"{app}.{name}",
                error="candidate migration is ordered before an already-applied base migration",
            )
            for app, name in inserted_before_base
        )
        result.duration_seconds = time.monotonic() - started
        return result

    prior_state = executor.loader.project_state(all_base_targets)
    prior_apps = prior_state.apps

    if all_base_targets:
        executor.migrate(all_base_targets, plan=base_plan)

    # (c) Seed at the prior schema using prior-state historical models.
    prior_models = _concrete_models_for_apps(prior_apps, first_party_labels)
    prior_by_label = {m._meta.label: m for m in prior_models}
    prior_order, prior_skipped = order_models(
        prior_by_label.keys(), extract_model_dependencies(prior_models)
    )
    result.old_models_total = len(prior_order)

    pre_seed_counts: dict[str, int] = {}
    for label in prior_order:
        pre_seed_counts[label] = prior_by_label[label]._base_manager.using(using).count()

    factory = _RowFactory(using)
    seeded_pks: dict[str, list[Any]] = defaultdict(list)

    for label in prior_order:
        model = prior_by_label[label]
        try:
            factory.insert_row(
                model,
                prior_apps,
                skipped_fields=prior_skipped,
                phase_pks=seeded_pks,
            )
            result.models_seeded += 1
            result.rows_seeded += 1
        except Exception as exc:
            result.failures.append(
                RehearsalFailure(phase="seed", target=label, error=_format_db_error(exc))
            )

    if result.failures:
        result.duration_seconds = time.monotonic() - started
        return result

    # (d) Apply the candidate migrations (to full candidate graph leaves).
    executor = MigrationExecutor(connection)
    full_targets = executor.loader.graph.leaf_nodes()
    candidate_plan = executor.migration_plan(full_targets)
    result.candidate_migrations_applied = len(candidate_plan)
    try:
        executor.migrate(full_targets, plan=candidate_plan)
    except Exception as exc:
        result.failures.append(
            RehearsalFailure(
                phase="migrate",
                target="candidate",
                error=_format_db_error(exc),
            )
        )
        result.duration_seconds = time.monotonic() - started
        return result

    # Record row counts immediately after candidate migrations (before old/new inserts).
    current_models = _concrete_models_for_apps(live_apps, first_party_labels)
    current_by_label = {m._meta.label: m for m in current_models}
    current_order, current_skipped = order_models(
        current_by_label.keys(), extract_model_dependencies(current_models)
    )
    result.new_models_total = len(current_order)

    post_migrate_counts: dict[str, int] = {}
    for label in current_order:
        model = current_by_label[label]
        try:
            count = model._base_manager.using(using).count()
            post_migrate_counts[label] = count
            min_expected = pre_seed_counts.get(label, 0) + len(seeded_pks.get(label, ()))
            if count < min_expected:
                result.failures.append(
                    RehearsalFailure(
                        phase="post-migrate count",
                        target=label,
                        error=f"expected at least {min_expected} row(s) after migrate, found {count}",
                    )
                )
        except Exception as exc:
            result.failures.append(
                RehearsalFailure(phase="post-migrate count", target=label, error=_format_db_error(exc))
            )

    # (e) Old code still works against the migrated schema.
    old_inserted_pks: dict[str, list[Any]] = defaultdict(list)
    for label in prior_order:
        old_model = prior_by_label[label]
        old_attnames = [f.attname for f in old_model._meta.local_concrete_fields]

        # Old INSERT (only old columns)
        try:
            factory.insert_row(
                old_model,
                prior_apps,
                skipped_fields=prior_skipped,
                phase_pks=old_inserted_pks,
            )
            result.old_inserts_ok += 1
        except Exception as exc:
            result.failures.append(
                RehearsalFailure(phase="old insert", target=label, error=_format_db_error(exc))
            )

        # Old SELECT over all old fields
        try:
            pks = seeded_pks[label]
            rows = list(
                old_model._base_manager.using(using)
                .filter(pk__in=pks)
                .values(*old_attnames)
            )
            if len(rows) != len(pks):
                raise RuntimeError(f"expected {len(pks)} seeded row(s), read back {len(rows)}")
            result.old_reads_ok += 1
        except Exception as exc:
            result.failures.append(
                RehearsalFailure(phase="old read", target=label, error=_format_db_error(exc))
            )

        # Old UPDATE of one old field
        update_field = choose_update_field(old_model)
        if update_field is None:
            result.old_updates_ok += 1
        else:
            try:
                if isinstance(update_field, (models.ForeignKey, models.OneToOneField)):
                    new_value = factory._pick_parent_pk(
                        old_model, update_field, prior_apps, old_inserted_pks
                    )
                else:
                    new_value = generate_field_value(
                        label,
                        update_field,
                        factory.next_seq(),
                        constraints=old_model._meta.constraints,
                    )
                updated = (
                    old_model._base_manager.using(using)
                    .filter(pk=seeded_pks[label][0])
                    .update(**{update_field.attname: new_value})
                )
                if updated != 1:
                    raise RuntimeError(f"expected 1 row updated on {update_field.name}, got {updated}")
                result.old_updates_ok += 1
            except Exception as exc:
                result.failures.append(
                    RehearsalFailure(
                        phase=f"old update ({update_field.name})",
                        target=label,
                        error=_format_db_error(exc),
                    )
                )

    # (f) New code works: create a row per concrete model and read every row back.
    new_inserted_pks: dict[str, list[Any]] = defaultdict(list)
    with _mute_post_save():
        for label in current_order:
            current_model = current_by_label[label]
            try:
                factory.insert_row(
                    current_model,
                    live_apps,
                    skipped_fields=current_skipped,
                    phase_pks=new_inserted_pks,
                )
                result.new_writes_ok += 1
            except Exception as exc:
                result.failures.append(
                    RehearsalFailure(phase="new write", target=label, error=_format_db_error(exc))
                )

    for label in current_order:
        current_model = current_by_label[label]
        attnames = [f.attname for f in current_model._meta.local_concrete_fields]
        pk_attname = current_model._meta.pk.attname
        try:
            rows = list(current_model._base_manager.using(using).values(*attnames))
            returned_pks = {row[pk_attname] for row in rows}
            expected_pks = (
                set(seeded_pks.get(label, ()))
                | set(old_inserted_pks.get(label, ()))
                | set(new_inserted_pks.get(label, ()))
            )
            missing_pks = expected_pks - returned_pks
            if missing_pks:
                raise RuntimeError(f"missing {len(missing_pks)} seeded/inserted row(s) after migration")
            if label in post_migrate_counts:
                expected_count = (
                    post_migrate_counts[label]
                    + len(old_inserted_pks.get(label, ()))
                    + len(new_inserted_pks.get(label, ()))
                )
                if len(rows) != expected_count:
                    raise RuntimeError(f"expected {expected_count} row(s), found {len(rows)}")
            result.new_reads_ok += 1
        except Exception as exc:
            result.failures.append(
                RehearsalFailure(phase="new read", target=label, error=_format_db_error(exc))
            )

    executor = MigrationExecutor(connection)
    unapplied = executor.migration_plan(executor.loader.graph.leaf_nodes())
    result.fresh_db_migrations_verified = result.ok and not unapplied
    result.duration_seconds = time.monotonic() - started
    return result
