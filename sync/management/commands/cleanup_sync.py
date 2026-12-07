"""Remove abandoned screenshot uploads and old tombstones.

Run periodically (e.g. hourly from Cloud Scheduler):

    uv run python manage.py cleanup_sync [--dry-run]

1. Pending uploads never committed: past their URL expiry plus a grace
   period, the object (if any) and the row are removed.
2. Tombstoned screenshots whose object delete failed: the delete is retried.
3. Tombstones older than the retention window are purged; clients with older
   cursors get 410 cursor_expired and resync from scratch.
"""
from django.core.management.base import BaseCommand

from sync.services import cleanup


class Command(BaseCommand):
    help = "Clean up abandoned sync uploads, orphaned objects and expired tombstones."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Report counts without deleting anything.")

    def handle(self, *args, **options):
        counts = cleanup(dry_run=options["dry_run"])
        prefix = "Would clean" if options["dry_run"] else "Cleaned"
        self.stdout.write(
            f"{prefix}: {counts['expired_uploads']} expired uploads, "
            f"{counts['orphaned_objects']} orphaned objects, "
            f"{counts['purged_tombstones']} tombstones; {counts['errors']} errors."
        )
