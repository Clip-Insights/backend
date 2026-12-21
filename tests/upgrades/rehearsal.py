"""Isolated 3-phase migration upgrade rehearsal runner (I3).

Executed ONLY inside the `--network=none` container started by
`./scripts/test-backend`, targeting the disposable loopback CockroachDB
database `clipinsights_upgrade`:

  Phase 1 (`seed`, cwd=/baseline):
    Seeds synthetic accounts, plans/usage, billing, files/folders, video
    transcripts, and sync records against the trusted prior baseline schema
    and records a pre-upgrade snapshot JSON.

  Phase 2 (`manage.py migrate`, cwd=/suite, run by start.py):
    Applies candidate migrations on top of the seeded baseline database.

  Phase 3 (`verify`, cwd=/suite):
    Verifies preserved data counts and values, executes an old-style SQL user
    insert omitting role flags (`account/0005`), verifies DB defaults,
    preserved app labels, required indexes/constraints, and exercises both
    legacy alias and canonical API reads & writes on the upgraded database.
"""
from __future__ import annotations

import argparse
import importlib.util
import ipaddress
import json
import os
import socket
import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

# Deterministic synthetic fixture identifiers (zero customer data).
REGULAR_USER_ID = uuid.UUID("11111111-1111-4111-8111-111111111101")
PRO_USER_ID = uuid.UUID("11111111-1111-4111-8111-111111111102")
DOWNGRADED_USER_ID = uuid.UUID("11111111-1111-4111-8111-111111111103")
ADMIN_USER_ID = uuid.UUID("11111111-1111-4111-8111-111111111104")
OLD_INSERT_USER_ID = uuid.UUID("11111111-1111-4111-8111-111111111105")

PRO_FOLDER_ID = uuid.UUID("22222222-2222-4222-8222-222222222201")
PRO_FILE_ID = uuid.UUID("22222222-2222-4222-8222-222222222202")
REGULAR_FILE_ID = uuid.UUID("22222222-2222-4222-8222-222222222203")
TRANSCRIPT_ID = uuid.UUID("22222222-2222-4222-8222-222222222204")

PRO_NOTE_LIVE_CLIENT_ID = uuid.UUID("33333333-3333-4333-8333-333333333301")
PRO_NOTE_TOMBSTONE_CLIENT_ID = uuid.UUID("33333333-3333-4333-8333-333333333302")
PRO_SHOT_COMMITTED_CLIENT_ID = uuid.UUID("33333333-3333-4333-8333-333333333303")
PRO_SHOT_PENDING_CLIENT_ID = uuid.UUID("33333333-3333-4333-8333-333333333304")
DOWNGRADED_NOTE_CLIENT_ID = uuid.UUID("33333333-3333-4333-8333-333333333305")
NEW_POST_UPGRADE_NOTE_CLIENT_ID = uuid.UUID("33333333-3333-4333-8333-333333333306")
DOWNGRADED_REJECTED_NOTE_CLIENT_ID = uuid.UUID("33333333-3333-4333-8333-333333333307")
DELETION_QUEUE_ID = uuid.UUID("44444444-4444-4444-8444-444444444401")

VIDEO_ID = "upgrVid0001"
VIDEO_URL = f"https://www.youtube.com/watch?v={VIDEO_ID}"


def _install_loopback_socket_guard() -> None:
    def _is_local(address) -> bool:
        if isinstance(address, (str, bytes)):
            return True
        host = address[0]
        if host == "localhost":
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def _guard(real):
        def wrapped(sock, address):
            if not _is_local(address):
                raise AssertionError(f"Upgrade rehearsal tried to connect outside loopback: {address!r}")
            return real(sock, address)

        return wrapped

    socket.socket.connect = _guard(real_connect)
    socket.socket.connect_ex = _guard(real_connect_ex)


def _bootstrap_django() -> None:
    """Import Django from the current working directory (/baseline or /suite) with strict isolation."""
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    os.environ["DJANGO_SETTINGS_MODULE"] = "core.settings_test"
    cwd = str(Path.cwd().resolve())
    if cwd not in sys.path:
        sys.path.insert(0, cwd)
    else:
        sys.path.remove(cwd)
        sys.path.insert(0, cwd)

    _install_loopback_socket_guard()

    from core import isolation

    # Refuse to run outside the isolated --network=none container.
    isolation.test_database(os.environ)

    import django

    django.setup()


def _table_counts() -> dict[str, int]:
    from account.models import User
    from billing.models import PaddlePlanMap, Subscription
    from files.models import File, Folder
    from plans.models import Plan, UsageEvent, UserPlan
    from sync.models import Insight, Note, ObjectDeletion, Screenshot, SyncState
    from videos.models import VideoTranscripts

    return {
        "account_user": User.objects.count(),
        "plans_plan": Plan.objects.count(),
        "plans_userplan": UserPlan.objects.count(),
        "plans_usageevent": UsageEvent.objects.count(),
        "billing_paddleplanmap": PaddlePlanMap.objects.count(),
        "billing_subscription": Subscription.objects.count(),
        "userspace_folder": Folder.objects.count(),
        "userspace_file": File.objects.count(),
        "textutils_videotranscripts": VideoTranscripts.objects.count(),
        "sync_note": Note.objects.count(),
        "sync_screenshot": Screenshot.objects.count(),
        "sync_insight": Insight.objects.count(),
        "sync_syncstate": SyncState.objects.count(),
        "sync_objectdeletion": ObjectDeletion.objects.count(),
    }


def _applied_migrations() -> dict[str, list[str]]:
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute("SELECT app, name FROM django_migrations ORDER BY app, id")
        grouped: dict[str, list[str]] = {}
        for app, name in cursor.fetchall():
            grouped.setdefault(app, []).append(name)
        return grouped


def _cmd_seed(args: argparse.Namespace) -> int:
    _bootstrap_django()

    from django.utils.timezone import now

    from account.models import User
    from billing.models import PaddlePlanMap, Subscription
    from files.models import File, Folder
    from plans.models import Plan, UsageEvent, UserPlan
    from sync.models import Insight, Note, ObjectDeletion, Screenshot, SyncState
    from videos.models import VideoTranscripts

    current_time = now()
    seed_time = current_time - timedelta(minutes=30)
    future_expiry = current_time + timedelta(days=30)
    read_only_started = current_time - timedelta(days=10)

    free_plan = Plan.objects.get(slug=Plan.FREE)
    pro_plan = Plan.objects.get(slug=Plan.PRO)
    assert pro_plan.cloud_sync is True, "Baseline pro plan must have cloud_sync=True"
    assert free_plan.cloud_sync is False, "Baseline free plan must have cloud_sync=False"

    def _create_user(uid, email, name, *, is_staff=False, is_superuser=False):
        user = User(
            id=uid,
            email=email,
            name=name,
            is_active=True,
            is_verified=True,
            is_staff=is_staff,
            is_superuser=is_superuser,
        )
        user.set_password("SyntheticUpgradePass!123")
        user.save()
        return user

    regular_user = _create_user(REGULAR_USER_ID, "upgrade.regular@example.test", "Upgrade Regular")
    pro_user = _create_user(PRO_USER_ID, "upgrade.pro@example.test", "Upgrade Pro")
    downgraded_user = _create_user(DOWNGRADED_USER_ID, "upgrade.downgraded@example.test", "Upgrade Downgraded")
    _create_user(ADMIN_USER_ID, "upgrade.admin@example.test", "Upgrade Admin", is_staff=True, is_superuser=True)

    UserPlan.objects.update_or_create(user=regular_user, defaults={"plan": free_plan, "expires_at": None})
    UserPlan.objects.update_or_create(user=pro_user, defaults={"plan": pro_plan, "expires_at": future_expiry})
    UserPlan.objects.update_or_create(user=downgraded_user, defaults={"plan": free_plan, "expires_at": None})

    UsageEvent.objects.create(user=pro_user, kind=UsageEvent.KIND_SUMMARY)
    UsageEvent.objects.create(user=pro_user, kind=UsageEvent.KIND_CHAT)
    UsageEvent.objects.create(user=pro_user, kind=UsageEvent.KIND_CHAT)
    UsageEvent.objects.create(user=regular_user, kind=UsageEvent.KIND_CHAT)

    PaddlePlanMap.objects.update_or_create(
        plan=pro_plan,
        defaults={
            "paddle_product_id": "pro_upgrade_synth",
            "paddle_price_id_monthly": "pri_upgrade_pro_m",
            "paddle_price_id_annual": "pri_upgrade_pro_a",
            "annual_price_usd": Decimal("50.00"),
        },
    )
    Subscription.objects.create(
        user=pro_user,
        plan=pro_plan,
        paddle_subscription_id="sub_upgrade_synth_01",
        paddle_customer_id="ctm_upgrade_synth_01",
        status="active",
        billing_cycle="monthly",
        current_period_end=future_expiry,
        cancel_at_period_end=False,
    )

    folder = Folder.objects.create(
        id=PRO_FOLDER_ID,
        name="Upgrade Pre-Seeded Folder",
        user_id=pro_user.id,
    )
    File.objects.create(
        id=PRO_FILE_ID,
        user_id=pro_user.id,
        path="https://memory.local/userspace/upgrade/pre-upgrade-notes.pdf",
        name="pre-upgrade-notes.pdf",
        folder_id=folder.id,
        size=4096.0,
        created_date=seed_time,
    )
    File.objects.create(
        id=REGULAR_FILE_ID,
        user_id=regular_user.id,
        path="https://memory.local/userspace/upgrade/regular-doc.pdf",
        name="regular-doc.pdf",
        folder_id=uuid.UUID(int=0),
        size=2048.0,
        created_date=seed_time,
    )

    VideoTranscripts.objects.create(
        id=TRANSCRIPT_ID,
        youtube_video_id=VIDEO_ID,
        transcript="Synthetic transcript seeded on baseline before upgrade.",
        updated=seed_time,
    )

    Note.objects.create(
        user=pro_user,
        client_id=PRO_NOTE_LIVE_CLIENT_ID,
        platform=Note.PLATFORM_YOUTUBE,
        content_id=VIDEO_URL,
        text="Pre-upgrade live note text",
        video_timestamp=42.5,
        created_at=seed_time,
        client_updated_at=seed_time,
        server_updated_at=seed_time,
    )
    Note.objects.create(
        user=pro_user,
        client_id=PRO_NOTE_TOMBSTONE_CLIENT_ID,
        platform=Note.PLATFORM_YOUTUBE,
        content_id=VIDEO_URL,
        text="",
        video_timestamp=10.0,
        created_at=seed_time,
        client_updated_at=seed_time,
        server_updated_at=seed_time,
        deleted_at=seed_time,
    )
    Screenshot.objects.create(
        user=pro_user,
        client_id=PRO_SHOT_COMMITTED_CLIENT_ID,
        platform=Screenshot.PLATFORM_YOUTUBE,
        content_id=VIDEO_URL,
        video_timestamp=60.0,
        width=1280,
        height=720,
        created_at=seed_time,
        client_updated_at=seed_time,
        server_updated_at=seed_time,
        content_type="image/jpeg",
        size_bytes=8192,
        storage_key="sync/upgrade/committed.jpg",
        status=Screenshot.STATUS_COMMITTED,
    )
    Screenshot.objects.create(
        user=pro_user,
        client_id=PRO_SHOT_PENDING_CLIENT_ID,
        platform=Screenshot.PLATFORM_YOUTUBE,
        content_id=VIDEO_URL,
        video_timestamp=90.0,
        width=640,
        height=360,
        created_at=seed_time,
        client_updated_at=seed_time,
        server_updated_at=seed_time,
        content_type="image/jpeg",
        size_bytes=4096,
        storage_key="sync/upgrade/pending.jpg",
        status=Screenshot.STATUS_PENDING,
        upload_expires_at=current_time + timedelta(minutes=10),
    )
    Insight.objects.create(
        user=pro_user,
        platform=Insight.PLATFORM_YOUTUBE,
        content_id=VIDEO_URL,
        kind=Insight.KIND_SUMMARY,
        text="Pre-upgrade synthetic summary.",
        client_updated_at=seed_time,
        server_updated_at=seed_time,
    )
    Insight.objects.create(
        user=pro_user,
        platform=Insight.PLATFORM_YOUTUBE,
        content_id=VIDEO_URL,
        kind=Insight.KIND_KEYPOINTS,
        text='["Key point 1", "Key point 2"]',
        client_updated_at=seed_time,
        server_updated_at=seed_time,
    )
    Note.objects.create(
        user=downgraded_user,
        client_id=DOWNGRADED_NOTE_CLIENT_ID,
        platform=Note.PLATFORM_YOUTUBE,
        content_id=VIDEO_URL,
        text="Retained note for downgraded user",
        video_timestamp=15.0,
        created_at=read_only_started,
        client_updated_at=read_only_started,
        server_updated_at=read_only_started,
    )
    SyncState.objects.update_or_create(
        user=downgraded_user,
        defaults={"read_only_since": read_only_started},
    )
    ObjectDeletion.objects.create(
        id=DELETION_QUEUE_ID,
        storage=ObjectDeletion.STORAGE_PRIVATE,
        key="sync/upgrade/queued-delete.jpg",
        reason="tombstone",
        attempts=1,
        last_error="simulated transient failure before upgrade",
    )

    snapshot = {
        "seeded_at_utc": datetime.now(UTC).isoformat(),
        "seed_time_ms": int(seed_time.timestamp() * 1000),
        "counts": _table_counts(),
        "applied_migrations": _applied_migrations(),
        "fixtures": {
            "regular_user_id": str(REGULAR_USER_ID),
            "pro_user_id": str(PRO_USER_ID),
            "downgraded_user_id": str(DOWNGRADED_USER_ID),
            "admin_user_id": str(ADMIN_USER_ID),
            "pro_folder_id": str(PRO_FOLDER_ID),
            "pro_file_id": str(PRO_FILE_ID),
            "video_url": VIDEO_URL,
        },
    }
    Path(args.snapshot).write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
    print(f"upgrade-rehearsal: seeded baseline database ({sum(snapshot['counts'].values())} total rows)")
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    _bootstrap_django()

    # Load shared schema_checks from /suite (cwd).
    from django.utils.timezone import now
    from rest_framework.test import APIClient

    from account.models import User
    from files.models import File, Folder
    from plans.models import Plan
    from sync.models import Insight, Note, ObjectDeletion, Screenshot, SyncState
    from sync.serializers import to_millis
    from videos.models import VideoTranscripts

    schema_checks_path = Path(__file__).resolve().with_name("schema_checks.py")
    spec = importlib.util.spec_from_file_location("upgrade_schema_checks", schema_checks_path)
    assert spec is not None and spec.loader is not None
    schema_checks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(schema_checks)

    snapshot = json.loads(Path(args.snapshot).read_text(encoding="utf-8"))
    plan_data = json.loads(Path(args.plan).read_text(encoding="utf-8"))

    # 1. Verify pre-upgrade seeded data counts survived candidate migrations intact.
    post_migrate_counts = _table_counts()
    assert post_migrate_counts == snapshot["counts"], (
        f"Data counts changed during candidate migration! "
        f"before={snapshot['counts']} after={post_migrate_counts}"
    )

    # 2. Verify seeded records remain readable with exact fidelity.
    regular_user = User.objects.get(id=REGULAR_USER_ID)
    pro_user = User.objects.get(id=PRO_USER_ID)
    downgraded_user = User.objects.get(id=DOWNGRADED_USER_ID)
    admin_user = User.objects.get(id=ADMIN_USER_ID)

    assert regular_user.email == "upgrade.regular@example.test"
    assert pro_user.email == "upgrade.pro@example.test"
    assert admin_user.is_staff is True and admin_user.is_superuser is True
    assert Folder.objects.get(id=PRO_FOLDER_ID).name == "Upgrade Pre-Seeded Folder"
    assert File.objects.get(id=PRO_FILE_ID).size == 4096.0
    assert VideoTranscripts.objects.get(id=TRANSCRIPT_ID).youtube_video_id == VIDEO_ID
    assert Note.objects.get(user=pro_user, client_id=PRO_NOTE_LIVE_CLIENT_ID).text == "Pre-upgrade live note text"
    assert Screenshot.objects.get(user=pro_user, client_id=PRO_SHOT_COMMITTED_CLIENT_ID).size_bytes == 8192
    assert Insight.objects.filter(user=pro_user, content_id=VIDEO_URL).count() == 2
    assert SyncState.objects.get(user=downgraded_user).read_only_since is not None
    assert ObjectDeletion.objects.get(id=DELETION_QUEUE_ID).attempts == 1

    # 3. Verify DB-level defaults, dropped legacy columns, app labels, seeded plans, indexes & constraints.
    role_defaults = schema_checks.assert_account_user_role_defaults()
    app_labels = schema_checks.assert_preserved_app_labels_and_migrations()
    plans_summary = schema_checks.assert_seeded_plans()
    indexes_constraints = schema_checks.assert_required_indexes_and_constraints()
    enforced_constraints = schema_checks.assert_unique_constraints_enforced(
        existing_email=pro_user.email,
        pro_user=pro_user,
        existing_note_client_id=PRO_NOTE_LIVE_CLIENT_ID,
        existing_screenshot_client_id=PRO_SHOT_COMMITTED_CLIENT_ID,
        existing_insight_content_id=VIDEO_URL,
    )

    # 4. Old-style raw SQL user insert omitting is_staff and is_superuser (migration 0005).
    old_insert = schema_checks.assert_old_style_user_insert(
        user_id=OLD_INSERT_USER_ID,
        email="upgrade.oldinsert@example.test",
        name="Legacy Insert User",
    )
    old_insert_user = User.objects.get(id=OLD_INSERT_USER_ID)
    old_client = APIClient()
    old_client.force_authenticate(user=old_insert_user)
    old_profile_resp = old_client.get("/api/account/profile/")
    assert old_profile_resp.status_code == 200, old_profile_resp.content
    old_profile = old_profile_resp.json()
    assert old_profile["id"] == str(OLD_INSERT_USER_ID)
    assert old_profile["email"] == "upgrade.oldinsert@example.test"
    old_plan_resp = old_client.get("/api/plans/me/")
    assert old_plan_resp.status_code == 200, old_plan_resp.content
    assert old_plan_resp.json()["plan"]["slug"] == Plan.FREE

    # 5. Exercise old (legacy alias) AND new (canonical) reads and writes on the upgraded DB.
    pro_client = APIClient()
    pro_client.force_authenticate(user=pro_user)
    reg_client = APIClient()
    reg_client.force_authenticate(user=regular_user)
    down_client = APIClient()
    down_client.force_authenticate(user=downgraded_user)

    exercised_paths: list[str] = []

    # 5a. Legacy alias reads
    legacy_folders = pro_client.get("/api/userspace/folders/")
    assert legacy_folders.status_code == 200, legacy_folders.content
    assert any(f["name"] == "Upgrade Pre-Seeded Folder" for f in legacy_folders.json())
    exercised_paths.append("GET /api/userspace/folders/ (legacy read)")

    legacy_files = pro_client.get("/api/userspace/files/")
    assert legacy_files.status_code == 200, legacy_files.content
    assert any(f["name"] == "pre-upgrade-notes.pdf" for f in legacy_files.json()["files"])
    exercised_paths.append("GET /api/userspace/files/ (legacy read)")

    pro_plan = Plan.objects.get(slug=Plan.PRO)
    legacy_limit = pro_client.get("/api/textutils/tokenlimit/")
    assert legacy_limit.status_code == 200, legacy_limit.content
    assert legacy_limit.json()["tokens"] == pro_plan.transcript_token_budget
    exercised_paths.append("GET /api/textutils/tokenlimit/ (legacy read)")

    # 5b. Legacy alias write -> canonical read
    legacy_create = pro_client.post("/api/userspace/folders/", {"name": "Legacy Alias Folder"}, format="json")
    assert legacy_create.status_code == 201, legacy_create.content
    exercised_paths.append("POST /api/userspace/folders/ (legacy write)")

    canonical_folders = pro_client.get("/api/files/folders/")
    assert canonical_folders.status_code == 200, canonical_folders.content
    folder_names = {f["name"] for f in canonical_folders.json()}
    assert {"Upgrade Pre-Seeded Folder", "Legacy Alias Folder"} <= folder_names
    exercised_paths.append("GET /api/files/folders/ (canonical read)")

    # 5c. Canonical write -> legacy alias read
    canonical_create = pro_client.post("/api/files/folders/", {"name": "Canonical Route Folder"}, format="json")
    assert canonical_create.status_code == 201, canonical_create.content
    exercised_paths.append("POST /api/files/folders/ (canonical write)")

    legacy_folders_after = pro_client.get("/api/userspace/folders/")
    assert legacy_folders_after.status_code == 200
    assert "Canonical Route Folder" in {f["name"] for f in legacy_folders_after.json()}

    # 5d. Account profile read/write, public plans, /plans/me/, billing catalog
    pro_profile = pro_client.get("/api/account/profile/")
    assert pro_profile.status_code == 200 and pro_profile.json()["email"] == pro_user.email
    exercised_paths.append("GET /api/account/profile/")

    reg_patch = reg_client.patch("/api/account/profile/", {"name": "Upgraded Regular Name"}, format="json")
    assert reg_patch.status_code == 200 and reg_patch.json()["name"] == "Upgraded Regular Name"
    regular_user.refresh_from_db()
    assert regular_user.name == "Upgraded Regular Name"
    exercised_paths.append("PATCH /api/account/profile/ (canonical write)")

    public_plans = APIClient().get("/api/plans/")
    assert public_plans.status_code == 200
    public_slugs = {p["slug"]: p["cloud_sync"] for p in public_plans.json()["plans"]}
    assert public_slugs["pro"] is True and public_slugs["free"] is False
    exercised_paths.append("GET /api/plans/")

    pro_me = pro_client.get("/api/plans/me/")
    assert pro_me.status_code == 200, pro_me.content
    me_body = pro_me.json()
    assert me_body["plan"]["slug"] == Plan.PRO
    assert me_body["usage"]["summary"]["used"] == 1
    assert me_body["usage"]["chat"]["used"] == 2
    exercised_paths.append("GET /api/plans/me/")

    catalog = APIClient().get("/api/billing/catalog/")
    assert catalog.status_code == 200, catalog.content
    assert any(p.get("paddle_price_id_monthly") == "pri_upgrade_pro_m" for p in catalog.json()["catalog"])
    exercised_paths.append("GET /api/billing/catalog/")

    sub_resp = pro_client.get("/api/billing/subscription/")
    assert sub_resp.status_code == 200, sub_resp.content
    assert sub_resp.json()["subscription"]["plan_slug"] == Plan.PRO
    assert sub_resp.json()["subscription"]["status"] == "active"
    exercised_paths.append("GET /api/billing/subscription/")

    # 5e. Sync reads & writes on upgraded seeded records
    pro_sync_status = pro_client.get("/api/sync/status/")
    assert pro_sync_status.status_code == 200 and pro_sync_status.json()["mode"] == "enabled"
    exercised_paths.append("GET /api/sync/status/ (pro enabled)")

    down_sync_status = down_client.get("/api/sync/status/")
    assert down_sync_status.status_code == 200
    down_status_body = down_sync_status.json()
    assert down_status_body["mode"] == "read_only"
    assert down_status_body["read_only_since"] is not None
    assert down_status_body["delete_after"] is not None
    exercised_paths.append("GET /api/sync/status/ (downgraded read_only)")

    changes_resp = pro_client.get("/api/sync/changes/")
    assert changes_resp.status_code == 200, changes_resp.content
    changes_items = changes_resp.json()["items"]
    returned_client_ids = {item["client_id"] for item in changes_items if item.get("client_id")}
    assert str(PRO_NOTE_LIVE_CLIENT_ID) in returned_client_ids
    assert str(PRO_NOTE_TOMBSTONE_CLIENT_ID) in returned_client_ids
    assert str(PRO_SHOT_COMMITTED_CLIENT_ID) in returned_client_ids
    assert str(PRO_SHOT_PENDING_CLIENT_ID) not in returned_client_ids, (
        "Pending screenshot must not leak into /api/sync/changes/"
    )
    returned_insight_types = {item["type"] for item in changes_items if item["type"] in {"summary", "keypoints"}}
    assert returned_insight_types == {"summary", "keypoints"}
    exercised_paths.append("GET /api/sync/changes/")

    content_resp = pro_client.get("/api/sync/content/", {"platform": "youtube", "content_id": VIDEO_URL})
    assert content_resp.status_code == 200, content_resp.content
    content_client_ids = {item["client_id"] for item in content_resp.json()["items"] if item.get("client_id")}
    assert str(PRO_NOTE_LIVE_CLIENT_ID) in content_client_ids
    assert str(PRO_NOTE_TOMBSTONE_CLIENT_ID) not in content_client_ids
    exercised_paths.append("GET /api/sync/content/")

    push_ts = to_millis(now())
    push_resp = pro_client.post(
        "/api/sync/push/",
        {
            "items": [
                {
                    "type": "note",
                    "client_id": str(PRO_NOTE_LIVE_CLIENT_ID),
                    "platform": "youtube",
                    "content_id": VIDEO_URL,
                    "text": "Updated pre-upgrade note after candidate migration",
                    "video_timestamp": 42.5,
                    "created_at": snapshot["seed_time_ms"],
                    "updated_at": push_ts,
                    "deleted": False,
                },
                {
                    "type": "note",
                    "client_id": str(NEW_POST_UPGRADE_NOTE_CLIENT_ID),
                    "platform": "youtube",
                    "content_id": VIDEO_URL,
                    "text": "Brand new note written after upgrade",
                    "video_timestamp": 120.0,
                    "created_at": push_ts,
                    "updated_at": push_ts,
                    "deleted": False,
                },
            ]
        },
        format="json",
    )
    assert push_resp.status_code == 200, push_resp.content
    push_results = push_resp.json()["results"]
    assert [r["status"] for r in push_results] == ["applied", "applied"], push_results
    exercised_paths.append("POST /api/sync/push/ (pro update + create)")

    changes_after_push = pro_client.get("/api/sync/changes/")
    assert changes_after_push.status_code == 200
    notes_by_cid = {
        item["client_id"]: item["text"]
        for item in changes_after_push.json()["items"]
        if item["type"] == "note"
    }
    assert notes_by_cid[str(PRO_NOTE_LIVE_CLIENT_ID)] == "Updated pre-upgrade note after candidate migration"
    assert notes_by_cid[str(NEW_POST_UPGRADE_NOTE_CLIENT_ID)] == "Brand new note written after upgrade"

    down_push = down_client.post(
        "/api/sync/push/",
        {
            "items": [
                {
                    "type": "note",
                    "client_id": str(DOWNGRADED_REJECTED_NOTE_CLIENT_ID),
                    "platform": "youtube",
                    "content_id": VIDEO_URL,
                    "text": "Must be rejected in read-only mode",
                    "video_timestamp": 5.0,
                    "created_at": push_ts,
                    "updated_at": push_ts,
                    "deleted": False,
                }
            ]
        },
        format="json",
    )
    assert down_push.status_code == 200, down_push.content
    down_results = down_push.json()["results"]
    assert len(down_results) == 1
    assert down_results[0]["status"] == "rejected"
    assert down_results[0]["reason"] == "sync_read_only"
    exercised_paths.append("POST /api/sync/push/ (downgraded read_only refusal)")

    post_applied = _applied_migrations()
    newly_applied: list[str] = []
    baseline_applied = snapshot["applied_migrations"]
    for app, names in sorted(post_applied.items()):
        prior = set(baseline_applied.get(app, []))
        for name in names:
            if name not in prior:
                newly_applied.append(f"{app}.{name}")

    report = {
        "schema_version": 1,
        "status": "passed",
        "rehearsal_executed": True,
        "mode": plan_data["mode"],
        "forced": plan_data["forced"],
        "migration_changes_detected": plan_data["migration_changes_detected"],
        "reason": plan_data["reason"],
        "baseline_id": plan_data["baseline_id"],
        "baseline_commit": plan_data["baseline_commit"],
        "baseline_source": plan_data["baseline_source"],
        "baseline_provenance": plan_data["baseline_provenance"],
        "baseline_migrations_sha256": plan_data["baseline_migrations_sha256"],
        "candidate_migrations_sha256": plan_data["candidate_migrations_sha256"],
        "changed_migrations": plan_data["changed_migrations"],
        "newly_applied_migrations": newly_applied,
        "fresh_db_migrations_verified": True,
        "pre_upgrade_counts": snapshot["counts"],
        "post_migrate_counts": post_migrate_counts,
        "post_exercise_counts": _table_counts(),
        "old_style_user_insert": old_insert,
        "account_user_role_defaults": role_defaults,
        "preserved_app_labels": app_labels,
        "seeded_plans": plans_summary,
        "verified_indexes_and_constraints": indexes_constraints,
        "enforced_unique_constraints": enforced_constraints,
        "exercised_access_paths": exercised_paths,
        "verified_at_utc": datetime.now(UTC).isoformat(),
    }
    Path(args.report).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(
        f"upgrade-rehearsal: verified upgraded DB "
        f"(newly applied: {len(newly_applied)}, exercised paths: {len(exercised_paths)})"
    )
    return 0


def _close_db_pools() -> None:
    try:
        from django.db import connections

        for conn in connections.all(initialized_only=True):
            close_pool = getattr(conn, "close_pool", None)
            if callable(close_pool):
                close_pool()
            else:
                conn.close()
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_seed = sub.add_parser("seed", help="Seed synthetic baseline data before upgrade")
    p_seed.add_argument("--snapshot", required=True)
    p_seed.set_defaults(func=_cmd_seed)

    p_verify = sub.add_parser("verify", help="Verify upgraded DB after candidate migrations")
    p_verify.add_argument("--snapshot", required=True)
    p_verify.add_argument("--plan", required=True)
    p_verify.add_argument("--report", required=True)
    p_verify.set_defaults(func=_cmd_verify)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    finally:
        _close_db_pools()


if __name__ == "__main__":
    sys.exit(main())
