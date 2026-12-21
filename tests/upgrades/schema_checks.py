"""Reusable CockroachDB schema, default, constraint, index, and app-label checks.

Shared between:
- `tests/upgrades/test_upgrade_invariants.py` (always-on checks on fresh DB in pytest)
- `tests/upgrades/rehearsal.py` (post-upgrade checks on the seeded upgraded DB)
"""
from __future__ import annotations

import uuid
from datetime import UTC, datetime

from django.apps import apps
from django.db import IntegrityError, connection, transaction

EXPECTED_SEEDED_PLANS = {
    "guest": {"cloud_sync": False},
    "free": {"cloud_sync": False},
    "pro": {"cloud_sync": True},
    "premium": {"cloud_sync": True},
}

EXPECTED_PRESERVED_TABLES = (
    "userspace_file",
    "userspace_folder",
    "textutils_videotranscripts",
)

# Expected constraints/indexes keyed by table -> list of (label, matcher)
# Matcher checks columns (tuple, order-sensitive) and whether unique/index is required.
REQUIRED_INDEXES_AND_CONSTRAINTS: dict[str, list[dict]] = {
    "account_user": [
        {"name": "email unique", "columns": ("email",), "unique": True},
        {"name": "username unique", "columns": ("username",), "unique": True},
    ],
    "plans_plan": [
        {"name": "slug unique", "columns": ("slug",), "unique": True},
    ],
    "plans_usageevent": [
        {"name": "usage rolling-window index", "columns": ("user_id", "kind", "created_at"), "index": True},
    ],
    "billing_subscription": [
        {"name": "paddle_subscription_id index", "columns": ("paddle_subscription_id",), "index": True},
        {"name": "user_id unique", "columns": ("user_id",), "unique": True},
    ],
    "sync_note": [
        {"name": "sync_note_user_client_id", "columns": ("user_id", "client_id"), "unique": True},
        {"name": "sync_note_cursor", "columns": ("user_id", "server_updated_at", "id"), "index": True},
        {"name": "sync_note_content", "columns": ("user_id", "platform", "content_id"), "index": True},
    ],
    "sync_screenshot": [
        {"name": "sync_screenshot_user_client_id", "columns": ("user_id", "client_id"), "unique": True},
        {"name": "sync_screenshot_cursor", "columns": ("user_id", "server_updated_at", "id"), "index": True},
        {"name": "sync_screenshot_content", "columns": ("user_id", "platform", "content_id"), "index": True},
        {"name": "sync_screenshot_pending", "columns": ("status", "upload_expires_at"), "index": True},
    ],
    "sync_insight": [
        {
            "name": "sync_insight_natural_key",
            "columns": ("user_id", "platform", "content_id", "kind"),
            "unique": True,
        },
        {"name": "sync_insight_cursor", "columns": ("user_id", "server_updated_at", "id"), "index": True},
    ],
}


def assert_account_user_role_defaults() -> dict[str, str]:
    """Verify migration 0005 DB defaults on is_staff/is_superuser and dropped legacy columns."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT column_name, is_nullable, column_default
            FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = 'account_user'
            """
        )
        columns = {name: (nullable, default) for name, nullable, default in cursor.fetchall()}

    assert "account_user" and columns, "account_user table columns could not be inspected"
    for dropped in ("is_admin", "allocated_space"):
        assert dropped not in columns, f"Dropped legacy column {dropped!r} reappeared on account_user"

    recorded: dict[str, str] = {}
    for flag in ("is_staff", "is_superuser"):
        assert flag in columns, f"Expected column {flag!r} missing from account_user"
        nullable, default = columns[flag]
        assert nullable == "NO", f"account_user.{flag} must remain NOT NULL, got is_nullable={nullable!r}"
        assert default is not None, (
            f"account_user.{flag} has no DB-level default (migration 0005 regression); "
            "old-style user inserts omitting role flags would fail with NotNullViolation."
        )
        normalized = str(default).strip().lower()
        assert normalized in {"false", "false::bool", "false::boolean"}, (
            f"account_user.{flag} DB default must be false, got {default!r}"
        )
        recorded[flag] = str(default)
    return recorded


def assert_old_style_user_insert(
    *,
    user_id: uuid.UUID,
    email: str,
    name: str,
) -> dict[str, object]:
    """Execute a raw SQL INSERT into account_user omitting is_staff and is_superuser.

    Reproduces the rolling-deploy skew documented in account/migrations/0005_role_flag_db_defaults.py,
    where a stale application binary inserts a user without specifying the built-in role flags.
    """
    from account.models import User

    now_utc = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO account_user (
                id, password, last_login, first_name, last_name, date_joined,
                email, name, username, is_active, created_at, updated_at, is_verified
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            [
                str(user_id),
                "!unusable-upgrade-rehearsal-password",
                None,
                "",
                "",
                now_utc,
                email,
                name,
                None,
                True,
                now_utc,
                now_utc,
                True,
            ],
        )

    user = User.objects.get(id=user_id)
    assert user.email == email
    assert user.name == name
    assert user.is_staff is False, "DB default for is_staff must resolve to False"
    assert user.is_superuser is False, "DB default for is_superuser must resolve to False"
    assert user.is_active is True
    assert user.is_verified is True
    return {
        "user_id": str(user.id),
        "email": user.email,
        "is_staff": user.is_staff,
        "is_superuser": user.is_superuser,
    }


def assert_preserved_app_labels_and_migrations() -> dict[str, object]:
    """Verify files->userspace and videos->textutils labels, tables, and django_migrations history."""
    assert apps.get_app_config("userspace").name == "files"
    assert apps.get_app_config("textutils").name == "videos"

    existing_tables = set(connection.introspection.table_names())
    missing_tables = [t for t in EXPECTED_PRESERVED_TABLES if t not in existing_tables]
    assert not missing_tables, f"Preserved app tables missing: {missing_tables}"

    with connection.cursor() as cursor:
        cursor.execute("SELECT DISTINCT app FROM django_migrations ORDER BY app")
        migration_apps = [row[0] for row in cursor.fetchall()]

    assert "userspace" in migration_apps, f"userspace missing from django_migrations: {migration_apps}"
    assert "textutils" in migration_apps, f"textutils missing from django_migrations: {migration_apps}"
    assert "files" not in migration_apps, "files app label must never appear in django_migrations (use userspace)"
    assert "videos" not in migration_apps, "videos app label must never appear in django_migrations (use textutils)"

    return {
        "userspace_module": apps.get_app_config("userspace").name,
        "textutils_module": apps.get_app_config("textutils").name,
        "preserved_tables": list(EXPECTED_PRESERVED_TABLES),
        "migration_apps": migration_apps,
    }


def assert_seeded_plans() -> dict[str, dict[str, object]]:
    """Verify the four seeded plans and their cloud_sync defaults."""
    from plans.models import Plan

    plans_by_slug = {p.slug: p for p in Plan.objects.all()}
    for slug, expected in EXPECTED_SEEDED_PLANS.items():
        assert slug in plans_by_slug, f"Expected seeded plan {slug!r} missing (found {sorted(plans_by_slug)})"
        plan = plans_by_slug[slug]
        assert plan.cloud_sync is expected["cloud_sync"], (
            f"Plan {slug!r} expected cloud_sync={expected['cloud_sync']}, got {plan.cloud_sync}"
        )
    return {
        slug: {
            "cloud_sync": plans_by_slug[slug].cloud_sync,
            "is_active": plans_by_slug[slug].is_active,
            "daily_summaries": plans_by_slug[slug].daily_summaries,
            "daily_chat_messages": plans_by_slug[slug].daily_chat_messages,
        }
        for slug in sorted(EXPECTED_SEEDED_PLANS)
    }


def assert_required_indexes_and_constraints() -> dict[str, list[str]]:
    """Inspect CockroachDB constraints and indexes relied on by core features."""
    verified: dict[str, list[str]] = {}
    with connection.cursor() as cursor:
        for table, requirements in REQUIRED_INDEXES_AND_CONSTRAINTS.items():
            constraints = connection.introspection.get_constraints(cursor, table)
            matched_names: list[str] = []
            for req in requirements:
                want_cols = req["columns"]
                want_unique = req.get("unique", False)
                want_index = req.get("index", False)
                found = None
                for cname, info in constraints.items():
                    cols = tuple(info.get("columns") or ())
                    if cols != want_cols:
                        continue
                    if want_unique and not info.get("unique"):
                        continue
                    if want_index and not (info.get("index") or info.get("unique")):
                        continue
                    found = cname
                    break
                assert found is not None, (
                    f"Table {table!r} is missing required {req['name']} on columns {want_cols}. "
                    f"Available constraints/indexes: {constraints}"
                )
                matched_names.append(f"{req['name']} ({found})")
            verified[table] = matched_names
    return verified


def assert_unique_constraints_enforced(
    *,
    existing_email: str,
    pro_user,
    existing_note_client_id: uuid.UUID,
    existing_screenshot_client_id: uuid.UUID,
    existing_insight_content_id: str,
) -> list[str]:
    """Prove CockroachDB actively enforces key uniqueness constraints on write."""
    from account.models import User
    from sync.models import Insight, Note, Screenshot

    ts = datetime(2026, 12, 21, 12, 5, 0, tzinfo=UTC)
    checked: list[str] = []

    try:
        with transaction.atomic():
            User.objects.create(email=existing_email, name="Duplicate Email")
        raise AssertionError("Duplicate account_user.email was unexpectedly allowed")
    except IntegrityError:
        checked.append("account_user.email")

    try:
        with transaction.atomic():
            Note.objects.create(
                user=pro_user,
                client_id=existing_note_client_id,
                platform=Note.PLATFORM_YOUTUBE,
                content_id=existing_insight_content_id,
                text="duplicate",
                created_at=ts,
                client_updated_at=ts,
            )
        raise AssertionError("Duplicate sync_note (user, client_id) was unexpectedly allowed")
    except IntegrityError:
        checked.append("sync_note_user_client_id")

    try:
        with transaction.atomic():
            Screenshot.objects.create(
                user=pro_user,
                client_id=existing_screenshot_client_id,
                platform=Screenshot.PLATFORM_YOUTUBE,
                content_id=existing_insight_content_id,
                created_at=ts,
                client_updated_at=ts,
            )
        raise AssertionError("Duplicate sync_screenshot (user, client_id) was unexpectedly allowed")
    except IntegrityError:
        checked.append("sync_screenshot_user_client_id")

    try:
        with transaction.atomic():
            Insight.objects.create(
                user=pro_user,
                platform=Insight.PLATFORM_YOUTUBE,
                content_id=existing_insight_content_id,
                kind=Insight.KIND_SUMMARY,
                text="duplicate summary",
                client_updated_at=ts,
            )
        raise AssertionError("Duplicate sync_insight natural key was unexpectedly allowed")
    except IntegrityError:
        checked.append("sync_insight_natural_key")

    return checked
