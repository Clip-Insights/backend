"""Database schema that older app versions and core features rely on (I3).

`rehearse_migrations` proves that the previous release still works after an
upgrade. These tests pin what a rehearsal from a newer base can no longer see:
database defaults, app labels, seeded plans and the indexes features depend on.
"""
import uuid

import pytest
from django.db import connection
from django.utils.timezone import now

from account.models import User
from plans.models import Plan

pytestmark = pytest.mark.django_db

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
    "plans_throttleattempt": [
        {"name": "throttle scope/key/expiry index", "columns": ("scope", "cache_key", "expires_at"), "index": True},
        {"name": "throttle expiry cleanup index", "columns": ("expires_at",), "index": True},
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


def test_user_insert_without_role_flags_uses_database_defaults():
    """An older revision inserts users without is_staff and is_superuser (account/0005)."""
    uid, at = uuid.uuid4(), now()
    row = {
        "id": str(uid), "password": "!", "first_name": "", "last_name": "", "date_joined": at,
        "email": "old-insert@example.test", "name": "Old Insert", "is_active": True, "created_at": at,
        "updated_at": at, "is_verified": True,
    }
    with connection.cursor() as cursor:
        cursor.execute(
            f"INSERT INTO account_user ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))})",
            list(row.values()),
        )
    user = User.objects.get(id=uid)
    assert (user.is_staff, user.is_superuser) == (False, False)


def test_app_labels_keep_their_tables_and_migration_history():
    tables = set(connection.introspection.table_names())
    assert {"userspace_file", "userspace_folder", "textutils_videotranscripts"} <= tables
    with connection.cursor() as cursor:
        cursor.execute("SELECT DISTINCT app FROM django_migrations")
        applied = {row[0] for row in cursor.fetchall()}
    assert {"userspace", "textutils"} <= applied
    assert not {"files", "videos"} & applied


def test_seeded_plans_exist_with_their_sync_setting():
    assert dict(Plan.objects.values_list("slug", "cloud_sync")) == {
        "guest": False, "free": False, "pro": True, "premium": True,
    }


@pytest.mark.parametrize("table", REQUIRED_INDEXES_AND_CONSTRAINTS)
def test_required_indexes_and_constraints_exist(table):
    with connection.cursor() as cursor:
        existing = connection.introspection.get_constraints(cursor, table).values()
    for wanted in REQUIRED_INDEXES_AND_CONSTRAINTS[table]:
        assert any(
            tuple(found["columns"] or ()) == wanted["columns"]
            and (found["unique"] if wanted.get("unique") else found["index"] or found["unique"])
            for found in existing
        ), f"{table} is missing {wanted['name']}"
