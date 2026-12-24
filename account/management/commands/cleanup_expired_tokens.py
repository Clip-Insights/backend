"""Purge expired JWT outstanding/blacklisted tokens and expired throttle history.

Run on a schedule (e.g. daily Cloud Run Job triggered by Cloud Scheduler):

    uv run python manage.py cleanup_expired_tokens [--dry-run] [--batch-size 1000] [--grace-minutes 0]

Deletes expired `OutstandingToken` rows (which cascade to `BlacklistedToken`)
and expired `ThrottleAttempt` rows in bounded batches so CockroachDB
transactions remain small.
"""
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError

from account.tokens import DEFAULT_PURGE_BATCH_SIZE, purge_expired_tokens


class Command(BaseCommand):
    help = "Purge expired JWT outstanding/blacklisted tokens and expired shared throttle attempts in bounded batches."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report counts without deleting anything.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=DEFAULT_PURGE_BATCH_SIZE,
            help=f"Maximum rows deleted per transaction (default: {DEFAULT_PURGE_BATCH_SIZE}).",
        )
        parser.add_argument(
            "--grace-minutes",
            type=int,
            default=0,
            help="Additional age past expiry (in minutes) before deleting rows (default: 0).",
        )

    def handle(self, *args, **options):
        batch_size = options["batch_size"]
        grace_minutes = options["grace_minutes"]
        dry_run = options["dry_run"]
        if batch_size <= 0:
            raise CommandError("--batch-size must be a positive integer.")
        if grace_minutes < 0:
            raise CommandError("--grace-minutes must be zero or positive.")

        counts = purge_expired_tokens(
            batch_size=batch_size,
            grace=timedelta(minutes=grace_minutes),
            dry_run=dry_run,
        )
        prefix = "Would purge" if dry_run else "Purged"
        self.stdout.write(
            f"{prefix}: {counts['expired_tokens']} expired tokens, "
            f"{counts['expired_throttle_attempts']} expired throttle attempts."
        )
