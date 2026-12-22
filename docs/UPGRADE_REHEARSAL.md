# Migration rehearsal (I3)

There is one rehearsal: `manage.py rehearse_migrations` ([core/migration_rehearsal.py](../core/migration_rehearsal.py)). [VALIDATION.md](VALIDATION.md#migration-rehearsal-i3) lists what it checks. It runs only inside the network-less test container, on an empty disposable CockroachDB database, and refuses any other database.

| When | Upgrades from | Command |
| --- | --- | --- |
| Every `./scripts/verify` and pull request | The base revision: `CLIP_CONTRACT_BASE` in CI, or the merge base with `origin/main` | Part of `./scripts/verify --only test` |
| [Release candidate](../.github/workflows/release-candidate.yml) | The release last verified in production, from [previous_release.json](../scripts/release/previous_release.json) | `./scripts/test-backend --rehearse-migrations` |

`main` can hold merged migrations that production has not run, so a release is always rehearsed from the recorded production commit:

```sh
CLIP_CONTRACT_BASE=$(jq -r .baseline.commit scripts/release/previous_release.json) \
  CLIP_TEST_REPORT_DIR=/tmp/clip-reports ./scripts/test-backend --rehearse-migrations
```

## Report

With `CLIP_TEST_REPORT_DIR` set, the run writes `migration-rehearsal.json`:

- `candidate_revision` is the tested commit, with `-dirty` appended when the working tree has changes. `base_revision` is the starting point.
- `status` is `passed` only without failures. The `old_*` and `new_*` counts show how many models were inserted, read and updated.
- `fresh_db_migrations_verified` is `true` only when this run started from an empty database, passed, and left no migration unapplied.

The [release gate](../scripts/release/gate.py) refuses a report from another commit, from edited files, from a different previous release, or without every previous model exercised.

`tests/invariants/test_schema_compatibility.py` pins the schema that older clients and features depend on: role flag defaults, app labels, seeded plans, indexes and constraints.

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

## Recording a new production release

After a newer revision is verified serving production traffic on Cloud Run, update `id`, `commit`, `recorded_on` and `provenance` in [previous_release.json](../scripts/release/previous_release.json). Run the release command above and land the change in its own reviewed pull request.
