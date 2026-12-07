"""Housekeeping for sync and storage deletes. Run hourly (e.g. Cloud Scheduler):

    uv run python manage.py cleanup_sync [--dry-run]

1. Pending uploads never committed: past their URL expiry plus a grace
   period, the row is removed and the object (if uploaded) queued for deletion.
2. Read-only retention: users without cloud_sync who still have synced data
   get their read-only clock started (if a request did not already); users
   back on cloud_sync get it cleared; data whose clock is 90 days old is
   deleted, rows and objects.
3. Tombstones older than 90 days are purged; clients with older cursors get
   410 cursor_expired and resync from scratch.
4. Queued object deletes (screenshots and PDFs, e.g. from account deletion)
   are attempted; failures stay queued for the next run.
"""
from django.core.management.base import BaseCommand

from sync.services import cleanup


class Command(BaseCommand):
    help = "Clean up abandoned uploads, expired read-only data, old tombstones and queued object deletes."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Report counts without changing anything.")

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        counts = cleanup(dry_run=dry_run)
        prefix = "Would clean" if dry_run else "Cleaned"
        objects = (
            f"{counts['objects_deleted']} objects queued"
            if dry_run
            else f"{counts['objects_deleted']} objects deleted ({counts['object_errors']} failed, retried next run)"
        )
        self.stdout.write(
            f"{prefix}: {counts['expired_uploads']} expired uploads, "
            f"{counts['read_only_started']} read-only clocks started, "
            f"{counts['read_only_purged']} read-only users purged, "
            f"{counts['purged_tombstones']} tombstones; {objects}."
        )
