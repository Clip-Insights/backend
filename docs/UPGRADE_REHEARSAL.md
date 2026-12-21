# Migration upgrade rehearsal (I3)

Fresh-database migration tests run on every backend PR through `./scripts/verify` (`backend-verify`). When a change touches schema migrations relative to the trusted prior release baseline, the isolated test harness also rehearses the real upgrade from that seeded prior release onto the candidate migrations inside a `--network=none` container with an in-memory CockroachDB.

## Trusted prior baseline and provenance

The supported prior release is pinned in [`tests/upgrades/baseline.json`](../tests/upgrades/baseline.json):

| Field | Current value |
| --- | --- |
| Baseline ID | `2026-12-21-prod-00048` |
| Pinned commit | `23e18955d77e04a908c01a35e42a28f78f57f4f0` |
| Provenance source | Cloud Run revision `clipinsights-00048-v2c` and [verified source](https://github.com/Clip-Insights/backend/actions/runs/50857714838) |
| Target service | Cloud Run `clipinsights` in `europe-west1` |
| Migration tree SHA-256 | `b93a5da3b6d2af726e6a63ed3b618ba6a08be8ad52f53f7a2e3a1cc503ee3a43` |
| Deployment attestation | 100% of traffic observed on 21 December 2026. Image digest and Cloud Build ID recorded in the baseline manifest. |

**Do not assume `origin/main` is deployed.** `main` can contain merged PRs that have not yet rolled out to Cloud Run. Comparing candidate migrations against the pinned production baseline ensures undeployed migrations on `main` are still rehearsed until a newer revision is verified in production and `baseline.json` is updated in its own reviewed change.

**Anti-tampering:** `./scripts/test-backend` reads `tests/upgrades/baseline.json` from the trusted base revision (`CLIP_UPGRADE_BASE` / `CLIP_CONTRACT_BASE` in CI, or `git merge-base HEAD origin/main` locally), never from the PR's working tree (except on the initial bootstrap PR whose base predates the file). It also verifies the Git commit's canonical migration digest against `migrations_sha256` and fails closed on mismatch or a missing commit.

## Commands

All commands run strictly inside the existing `--network=none` container (`localhost/clipinsights-tests:*`) against an ephemeral loopback CockroachDB. Never run host `pytest` or host `manage.py migrate` without confirming `DATABASE_HOST` is local.

```sh
# Automatic mode: runs full rehearsal if candidate migrations differ from the
# trusted baseline; otherwise records explicit no-migration evidence.
./scripts/test-backend --upgrade-rehearsal

# Forced local rehearsal: always runs the full 3-phase baseline -> seed ->
# candidate migrate -> verify rehearsal even when there are no migration diffs.
./scripts/test-backend --upgrade-rehearsal --force

# Capture structured JSON evidence outside the repository:
CLIP_TEST_REPORT_DIR=/tmp/clip-reports ./scripts/test-backend --upgrade-rehearsal --force

# Run the full backend verifier with a forced upgrade rehearsal:
CLIP_UPGRADE_REHEARSAL_FORCE=1 ./scripts/verify
```

On GitHub Actions, `backend-verify` in [`.github/workflows/verify.yml`](../.github/workflows/verify.yml) stays active on every PR with no path filters, uploads `upgrade-rehearsal.json` as the `backend-upgrade-rehearsal` artifact, and prints the rehearsal verdict in the job summary. Maintainers can also trigger a forced rehearsal via `workflow_dispatch` with `force_upgrade_rehearsal=true`.

## Explicit no-migration evidence

When a PR changes no migration files relative to the trusted baseline (`23e1895`), the required `backend-verify` workflow still runs and stays green:

1. Fresh-database `manage.py check`, `makemigrations --check --dry-run`, and the full `pytest` suite (including always-on invariants in [`tests/upgrades/test_upgrade_invariants.py`](../tests/upgrades/test_upgrade_invariants.py)) execute normally.
2. The upgrade rehearsal step records structured JSON evidence (`mode: "inapplicable_no_migration_changes"`, `status: "inapplicable"`, `rehearsal_executed: false`) naming the baseline commit, provenance, identical migration digests, empty changed-file list, and explicit reason why full replay was inapplicable.

## What the 3-phase upgrade rehearsal checks

When migrations differ from the trusted baseline (or `--force` is used), [`scripts/isolation/start.py`](../scripts/isolation/start.py) and [`tests/upgrades/rehearsal.py`](../tests/upgrades/rehearsal.py) run against a dedicated disposable database (`clipinsights_upgrade`):

1. **Phase 1 — Baseline build & synthetic seed (`cwd=/baseline`, read-only `git archive` of pinned commit):**
   - Applies all baseline migrations (`manage.py migrate`).
   - Seeds synthetic, deterministic records (all `@example.test`, fixed UUIDs, zero customer data): regular/pro/downgraded/admin accounts, seeded plans & `cloud_sync` flags, `UserPlan` & `UsageEvent` rows, `PaddlePlanMap` & `Subscription`, `Folder` & `File` (`userspace`), `VideoTranscripts` (`textutils`), and `sync` records (`Note` live & tombstoned, `Screenshot` committed & pending, `Insight` summary & keypoints, downgraded `SyncState.read_only_since`, `ObjectDeletion`).
   - Captures pre-upgrade row counts and applied `django_migrations`.
2. **Phase 2 — Candidate upgrade (`cwd=/suite`):**
   - Applies candidate migrations on top of the seeded baseline database (`manage.py migrate`), verifies zero unapplied migrations (`migrate --check`), and runs `manage.py check --fail-level WARNING`.
3. **Phase 3 — Post-upgrade verification (`cwd=/suite`):**
   - **Data preservation:** pre-upgrade row counts and seeded record values are intact.
   - **Old-style user insert ([`account/migrations/0005_role_flag_db_defaults.py`](../account/migrations/0005_role_flag_db_defaults.py)):** executes a raw SQL `INSERT INTO account_user (...)` omitting `is_staff` and `is_superuser` to simulate a stale Cloud Run revision during rolling deploys. Verifies no `NotNullViolation`, DB defaults resolve to `false`, ORM reload succeeds, and `/api/account/profile/` + `/api/plans/me/` work for the inserted user.
   - **Defaults, dropped columns & preserved app labels:** confirms `is_staff` and `is_superuser` DB defaults, confirms `is_admin` and `allocated_space` remain dropped, confirms `files -> userspace` and `videos -> textutils` app labels, tables (`userspace_file`, `userspace_folder`, `textutils_videotranscripts`), and `django_migrations` entries.
   - **Feature indexes & constraints:** inspects CockroachDB catalog for required unique constraints and indexes (`account_user`, `plans_plan`, `plans_usageevent`, `billing_subscription`, `sync_note`, `sync_screenshot`, `sync_insight`) and dynamically proves unique constraints reject duplicates.
   - **Old and new access paths (reads & writes):** exercises legacy aliases (`/api/userspace/folders/`, `/api/userspace/files/`, `/api/textutils/tokenlimit/`) and canonical endpoints (`/api/files/folders/`, `/api/account/profile/` GET & PATCH, `/api/plans/`, `/api/plans/me/`, `/api/billing/catalog/`, `/api/sync/status/`, `/api/sync/changes/`, `/api/sync/content/`, `/api/sync/push/` for both `enabled` pro writes and `read_only` downgraded refusals).

## Schema evolution policy and irreversible changes

### Expand-and-contract (default for all schema changes)

Because Cloud Run serves old and new application containers concurrently during rollouts and rollbacks:

1. **Expand (release N):** add new nullable columns, columns with DB-level `DEFAULT` values (remember Django drops DB defaults after `AddField` backfill unless explicitly set via `db_default` or `RunSQL`, as in `account/0005`), new tables, or new indexes. Keep existing columns, app labels (`userspace`, `textutils`), and legacy routes working.
2. **Deploy readers & writers (release N):** ship code that reads and writes compatibly with both old and new shapes.
3. **Backfill & verify:** run idempotent backfill migrations or management commands and confirm zero rows violate the target invariant.
4. **Contract (release N+1):** remove obsolete columns or constraints only in a later release after no running or rollback revision reads or writes them.

### Irreversible migrations: forward-fix and restore rehearsal

When a migration cannot be safely reversed with `manage.py migrate <app> <previous>` (for example, destructive column drops, data-merging backfills, or table removals):

1. Document the irreversibility explicitly in the migration docstring and PR `## Recovery` section.
2. Rehearse a **forward fix** locally on disposable isolated CockroachDB data (never against hosted CockroachDB): apply the migration, simulate the rollback scenario (previous release reading/writing or corrective migration restoring required defaults/columns), and verify old and new paths recover.
3. For destructive changes requiring point-in-time recovery, confirm CockroachDB backup availability and rehearse restoring into a disposable instance before production rollout (tracked under L1 release readiness).

## Updating the baseline after deployment

Only after a newer revision is verified serving production traffic on Cloud Run (`clipinsights`, `europe-west1`):

1. Compute the canonical migration digest for the deployed commit:
   ```sh
   python3 tests/upgrades/manifest.py digest --repo . --commit <DEPLOYED_SHA>
   ```
2. Update `tests/upgrades/baseline.json` with the new `id`, full 40-char `commit`, `recorded_on`, `provenance`, `migrations_sha256`, and `leaf_migrations`.
3. Run a forced rehearsal (`./scripts/test-backend --upgrade-rehearsal --force`) and full `./scripts/verify`, and land the baseline update in its own reviewed PR.
