# Operating the checks (L3)

How the backend's verification stays trustworthy after rollout: a weekly metrics review, the register of exceptions and intermittent tests, dependency and Actions updates, and what to do when a regression reaches production. The record lives in [scripts/factory/governance.json](../scripts/factory/governance.json). [scripts/factory/metrics.py](../scripts/factory/metrics.py) checks it and computes the measurements. Both use only the Python standard library, read local files, and need no network or credentials.

| Role | Who |
| --- | --- |
| Release approvers (promotion, rollback, renewing an exception) | `@anaswaleedtahir`, `@zubayr-ahmad` (confirmed 21 December 2026) |
| Verification contact (weekly review, triage of `backend-verify`) | `@zubayr-ahmad` |
| Owners of individual scheduled checks | [scripts/release/policy.json](../scripts/release/policy.json), described in [RELEASE.md](RELEASE.md) |

Scheduled live qualification uses existing approved test accounts where configured and makes **no paid calls**. Model wording is never a required assertion.

## Check the governance record

```sh
python3 -B scripts/factory/metrics.py validate                     # as of today (UTC)
python3 -B scripts/factory/metrics.py validate --today 2027-04-01  # what expires before a date
python3 -B -m unittest discover -s scripts/factory -p 'test_*.py'  # runs in ./scripts/verify --fast
```

`validate` exits 1 and lists every problem when:

- the flake policy allows retry-until-green or drops first-attempt failures;
- the release approvers differ from the two pinned in `metrics.py`, or a critical scenario pinned there is missing;
- a critical scenario points at a file that does not exist, is not a test file or contains no test;
- an active exception or intermittent test lacks an owner, issue or reproduction, expiry or replacement coverage, has expired, or expires more than 120 days ahead (30 for an intermittent test);
- a named test (`path::test_name`, or `path -g "title"`) does not exist in its file;
- an escaped incident has neither an existing, named regression test nor a recorded detection gap with its operational signal;
- a runbook is missing, or a relative Markdown link in one of them does not resolve to a file in this repository.

The factory unit tests validate the real record, so an expired exception fails `./scripts/verify` on the day after it expires. Renew it in a reviewed PR with a new date and a reason, or remove the exception.

`metrics.py` is the same file in all four repositories. Changing an approver, a pinned scenario or a limit means changing it in each of them.

## Weekly rollout metrics review

Once a week, the verification contact measures the last seven days of the `Verify` workflow and reviews the result with a release approver.

```sh
repo=Clip-Insights/backend
out=$(mktemp -d)
since=$(python3 -c 'import datetime as d; print(d.date.today() - d.timedelta(days=7))')
gh api --paginate --slurp -X GET "repos/$repo/actions/workflows/verify.yml/runs" \
  -f created=">=$since" -f per_page=100 > "$out/runs.json"
# Jobs of failed and re-run runs, with every attempt, for step-level failure times.
for id in $(python3 -B scripts/factory/metrics.py failed-runs --runs "$out/runs.json"); do
  gh api --paginate -X GET "repos/$repo/actions/runs/$id/jobs" -f filter=all -f per_page=100
done > "$out/jobs.json"
python3 -B scripts/factory/metrics.py summarize --runs "$out/runs.json" --jobs "$out/jobs.json" --out "$out/metrics.json"
```

`gh api` only reads. The `summarize` step itself is offline and prints a Markdown table to paste into the weekly review.

| Measure | Definition |
| --- | --- |
| Time to first useful failure, median and p95 | From the start of a failed attempt to its first failed step (or failed job without step data). Cancelled runs are excluded. Without `--jobs`, the whole run duration is used and the table counts these approximations. |
| Full PR duration, median and p95 | Start to finish of completed `pull_request` runs that passed or failed. |
| Repeat failures on an unchanged SHA | Failed attempts of the same workflow on a `head_sha` that had already failed, as a count and as a share of failures. |
| Pass after failure on an unchanged SHA | Commits that both failed and passed. Each one is a flake signal to triage. |
| Critical scenarios covered | Entries in `critical_scenarios`, each mapped to existing tests. |
| Active exceptions | Entries in `active_exceptions`, with those expiring within 30 days. |
| Escaped incidents | Entries in `escaped_incidents`. |

p95 uses the nearest-rank method. Earlier attempts of re-run runs are rebuilt from their jobs, so a retry that turned green still counts its first failure.

**Targets are not set yet** (`targets_status: establish_after_first_two_weeks`). After the first two weekly reviews, a release approver proposes targets from the measured values in a reviewed PR that adds `targets` to `governance.json` and sets `targets_status` to `established`. Until then, review trends and outliers only.

During the review:

1. Open each repeat failure and each pass after failure. A real regression goes back to its PR. Otherwise follow the intermittent test policy below.
2. Read the skip list printed by `./scripts/verify` in the latest `main` run. Every skip must match an entry in `active_exceptions`.
3. Renew or close exceptions that expire within 30 days.
4. Record new escaped incidents.

## Exceptions

An exception is any rule that the checks knowingly do not enforce: an allowed boundary violation, a known skip, an advisory check that would otherwise block. Each one is recorded in `active_exceptions` with `id`, `owner`, `reason`, `issue`, `expires` (YYYY-MM-DD) and `replacement_coverage`, and in the code that applies it. Current exceptions:

| ID | Applied in | Expires |
| --- | --- | --- |
| `registry-ga4-provider-skip` | `_KNOWN_MISSING` in `integrations/test_registry.py` | 2027-03-31 |

## Intermittent tests

A test that fails and passes on the same SHA is treated as a defect, not as noise.

- **Never use retry-until-green as a pass policy.** Do not add automatic retries, rerun plugins or `continue-on-error` to `backend-verify`. A green re-run does not cancel the failed attempt, and reviewers read both.
- **Preserve first-attempt failures.** Keep the failed run and its `backend-junit` artifact. Download the artifact within its 14-day retention when the failure needs investigation.
- **Record before relaxing.** Before a test is made advisory, skipped or quarantined, add an entry to `intermittent_tests` with:
  - `test`: the test node, for example `sync/tests.py::SyncPushTests::test_name`;
  - `owner`: one person who will fix or remove it;
  - `repro`: the exact inputs: the command (`./scripts/test-backend sync/tests.py -k test_name`), the SHA, the failing run URL and attempt, and any order, time or concurrency that triggers it;
  - `expires`: at most 30 days ahead;
  - `replacement_coverage`: the test that keeps the behavior covered meanwhile. Add it first if none exists.
- Fix the cause (shared state, wall-clock time, ordering, concurrency) and delete the entry in the same PR.

## Dependency and GitHub Actions updates

- Dependencies are locked in `uv.lock`, and tools are pinned in `.python-version` and `.tool-versions`. Actions in `.github/workflows/` are pinned to full commit SHAs with the version in a comment.
- `uv.lock` is the pin. It fixes the exact version and hash of every package, direct and transitive, and the image installs it with `uv sync --frozen`. The ranges in `pyproject.toml` only state the oldest version the code supports, so do not turn them into `==`: that would pin the direct packages twice and the transitive ones not at all.
- List every package the code imports in `pyproject.toml`, even when another package already brings it in. `botocore` is the exception: it is part of `boto3`, which pins its release series.
- Update them only in reviewed PRs that pass `./scripts/verify`. Change one ecosystem per PR (Python packages, toolchain pins, or Actions), and rerun `./scripts/bootstrap` locally so the test image matches the new lock.
- Every commit and every verify run keeps the static checks mandatory: `detect-private-key`, `check-merge-conflict` and `check-added-large-files` (1 MB).
- External advisory feeds run separately in the scheduled `dependency-advisories` job ([scheduled.yml](../.github/workflows/scheduled.yml)). Its owner triages each advisory into an update PR, a recorded exception or a dismissal with a reason. On a pull request, `dependency-review` ([pr-checks.yml](../.github/workflows/pr-checks.yml)) reports only advisories in versions that the pull request itself adds. An advisory never blocks unrelated pull requests, and `backend-verify` stays a repeatable check on the source alone.
- A new toolchain pin needs a matching change to `scripts/toolchain`, the workflow and these runbooks in the same PR.

## Escaped incidents

When a regression reaches production:

1. Restore service first, following the recovery drill in [RELEASE.md](RELEASE.md).
2. Write the smallest reproducible failure at the layer that should have caught it: a unit test, an invariant in `tests/invariants/`, a contract fixture in `contracts/`, or a schema check in `tests/invariants/test_schema_compatibility.py`.
3. Prove it: the test fails on the faulty revision and passes with the fix. Put both results in the PR's verification section.
4. Record the incident in `escaped_incidents` with `id`, `date`, `summary` and `regression_test`.
5. When the failure cannot be reproduced deterministically (provider behavior, timing, infrastructure), record `detection_gap` and the `operational_detection` that would catch it again, such as a Cloud Run log query or a scheduled check. `gcloud run services logs read clipinsights --region europe-west1` reads the backend logs.

Recorded incidents:

| ID | Regression test | Remaining gap |
| --- | --- | --- |
| `embeddings-package-untracked` | `integrations/test_embedding_providers.py` | Chat still falls back to a transcript slice when retrieval fails. Compare the embedding settings in Cloud Run with the stored key before deploying. |

## Related runbooks

[README](../README.md) · [ENGINEERING.md](../ENGINEERING.md) · [Development](DEVELOPMENT.md) · [Validation](VALIDATION.md) · [Release](RELEASE.md) · [Upgrade rehearsal](UPGRADE_REHEARSAL.md) · [Quota and billing invariants](I1_QUOTA_BILLING_INVARIANTS.md) · [PR template](../.github/pull_request_template.md) · [Factory review guide](../scripts/factory/README.md)
