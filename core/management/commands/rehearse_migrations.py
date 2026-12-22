"""Management command that runs the I3 migration rehearsal against the isolated DB."""
import json
import os
from dataclasses import asdict
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from core import isolation
from core.migration_rehearsal import run_rehearsal


class Command(BaseCommand):
    help = "Rehearse candidate schema migrations against the base revision (I3)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--base",
            type=Path,
            default=Path(settings.BASE_DIR) / ".contract-base",
            help="Directory containing REVISION and archived base migration files.",
        )

        parser.add_argument("--report", type=Path, help="Write the result as JSON for release evidence.")

    def handle(self, *args, base: Path, report: Path | None, **options):
        # Refuse to run outside the isolated test container even if invoked
        # without core.settings_test.
        try:
            isolation.test_database(os.environ)
        except isolation.IsolationError as error:
            raise CommandError(str(error)) from None

        result = run_rehearsal(base, Path(settings.BASE_DIR))
        if report:
            # The launcher records the tested commit, or marks it dirty, next to the base files.
            candidate = base / "CANDIDATE"
            report.write_text(json.dumps({
                "schema_version": 2,
                "status": "passed" if result.ok else "failed",
                "candidate_revision": candidate.read_text().strip() if candidate.is_file() else "unknown",
                **asdict(result),
            }, indent=2) + "\n", encoding="utf-8")

        self.stdout.write(
            f"migration-rehearsal: base={result.base_revision[:12]} "
            f"({result.base_migration_files} base migration files, "
            f"{result.base_targets} base targets, "
            f"{result.candidate_migrations_applied} candidate migrations applied)"
        )
        if result.models_seeded or result.old_models_total or result.new_models_total:
            self.stdout.write(
                f"migration-rehearsal: seeded {result.models_seeded}/{result.old_models_total} "
                f"models ({result.rows_seeded} rows) at prior schema"
            )
            self.stdout.write(
                f"migration-rehearsal: old code: "
                f"{result.old_inserts_ok}/{result.old_models_total} inserts, "
                f"{result.old_reads_ok}/{result.old_models_total} reads, "
                f"{result.old_updates_ok}/{result.old_models_total} updates"
            )
            self.stdout.write(
                f"migration-rehearsal: new code: "
                f"{result.new_writes_ok}/{result.new_models_total} writes, "
                f"{result.new_reads_ok}/{result.new_models_total} reads"
            )

        if not result.ok:
            self.stderr.write(
                f"migration-rehearsal: FAIL ({len(result.failures)} error(s), "
                f"{result.duration_seconds:.1f}s):"
            )
            for failure in result.failures:
                self.stderr.write(f"  - [{failure.phase}] {failure.target}: {failure.error}")
            raise CommandError("Migration rehearsal failed.")

        self.stdout.write(f"migration-rehearsal: OK ({result.duration_seconds:.1f}s)")
