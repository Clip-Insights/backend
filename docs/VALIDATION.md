# Backend validation baseline

## Source and release evidence

On 17 December 2026, local and hosted `main` both pointed to `c52f3512fdc245297f7f49a8299648a435e90a88`. This public repository belongs to a GitHub Free organization. GitHub Actions was enabled with no workflow in the inspected revision. The active `main` ruleset requires a PR, one approval and resolved review threads. It dismisses stale approvals and blocks deletion and force pushes. No status check or code owner review was required. Organization administrators can bypass the ruleset.

GitHub listed `anaswaleedtahir` and `zubayr-ahmad` as repository admins and `abdullahdotnet` with write access. These roles allow merging subject to the ruleset. Confirm availability before making any reviewer mandatory.

| Review area | Suggested lead | Paths to inspect |
| --- | --- | --- |
| Authentication, account deletion and ownership | `anaswaleedtahir` | `account/`, `files/tests.py`, `core/settings.py` |
| Billing and entitlements | `abdullahdotnet` | `billing/`, `plans/tests.py`, `plans/services.py` |
| Sync, storage and schema migrations | `zubayr-ahmad` | `sync/`, `integrations/storage/`, each app's migrations |
| AI provider changes and usage | `anaswaleedtahir` | `videos/`, `integrations/registry.py`, `plans/` |
| Hooks, CI and releases | `zubayr-ahmad` | `prek.toml`, `pyproject.toml`, `Dockerfile`, `entrypoint.sh` |

## Set up a clone

Install Python 3.13.18 from [.python-version](../.python-version), uv 0.13.15 and prek 0.6.1 from [.tool-versions](../.tool-versions), and Docker, OrbStack or Podman. The [development guide](DEVELOPMENT.md#prerequisites) has the macOS and Linux steps. No production credential is needed. Then run `./scripts/bootstrap` (with `CONTAINER_ENGINE=podman` for Podman, or with `--no-hooks` to leave Git hooks alone). It installs the locked dependencies, including Ruff, builds the test image and registers the prek hooks. Commit hooks cover conflict markers, private keys, added files above 1 MB and staged Python lint. The pre-push hook runs `./scripts/verify`.

## Run the test suite in isolation (B1)

`./scripts/test-backend` is the only supported way to run pytest. It needs Docker or Podman (`CONTAINER_ENGINE=podman`).

```sh
./scripts/test-backend --prepare      # once, and after uv.lock or a pin changes
./scripts/test-backend                # whole suite
./scripts/test-backend core -k pool   # any pytest arguments
```

Each run copies only the `.py` and `.html` files Git tracks or would track, plus `pyproject.toml`, into a temporary directory. `.env`, `.git` and the tracked analytics key file stay out. It then starts a container with no network except loopback. Inside it, [scripts/isolation/start.py](../scripts/isolation/start.py) starts an in-memory CockroachDB from the pinned image on 127.0.0.1. It creates a `clip_test` user that may only create databases, then runs pytest with a short allowlisted environment, `TZ=UTC` and a fixed hash seed. The container and the temporary directory are removed on success, failure and Ctrl-C. Concurrent runs use separate containers and databases.

Several layers keep tests away from any other database:

| Guard | Where |
| --- | --- |
| pytest selects `core.settings_test`, which disables dotenv and replaces `DATABASES` with the loopback node | `pyproject.toml`, `core/settings_test.py` |
| Whatever settings module is chosen (an exported `DJANGO_SETTINGS_MODULE`, `--ds` or an IDE), `core/settings.py` refuses to load under pytest unless the launcher's one-time token matches and loopback is the only network interface | `core/settings.py`, `core/isolation.py` |
| `manage.py test` always uses the test settings and rejects `--settings` | `manage.py` |
| Offline providers are forced. The OAuth test double refuses every call, and a socket guard rejects connections to anything but loopback | `core/isolation.py`, `core/doubles.py`, `conftest.py` |
| Registry singletons, the plan cache and Django's cache (throttle counters) are reset around every test | `conftest.py` |

`core/test_isolation.py` tests the guards. The pure guard tests also run without Django: `uv run pytest -p no:django --noconftest core/test_isolation.py`. Inside the container, two more tests start fresh interpreters on a copy of the code. That copy has a fake `.env` and a synthetic disallowed host, and a spy records every DNS lookup, socket and psycopg connection.

Evidence from 17 December 2026:

- A direct `pytest`, a `pytest` with `DJANGO_SETTINGS_MODULE=core.settings` or `--ds=core.settings`, a forged launcher marker, `manage.py test` and `manage.py test --settings=core.settings` were each run on the host under `unshare -rn` with `strace`. Each exited non-zero with the refusal message and made zero `AF_INET` connection attempts.
- With the `core/settings.py` guard removed, the spy test failed because Django tried to resolve the disallowed host. With the guard restored, all 16 isolation tests passed.
- Two concurrent runs of `plans` and `account` each passed 56 tests. An interrupted run exited with 130, and no containers or temporary directories were left behind.
- Whole suite: 207 passed in about 54 s, including about 20 s to create the test database. At that point `integrations/tests.py` could not be imported, because `integrations/embeddings/` had never been committed. It was rebuilt afterwards (see below).

## Verify a change (B2)

```sh
./scripts/verify              # fast, then test. This is the pre-push hook
./scripts/verify --fast       # hygiene hooks, Ruff, mypy, release and factory tests; no container
./scripts/verify --only test  # Django checks, migration drift and pytest
./scripts/test-backend --verify --ignore=integrations/tests.py  # the test group with pytest arguments
```

The `test` group is `./scripts/test-backend --verify`. In one container, it runs the following and stops at the first failure, naming the step:

1. `manage.py check --fail-level WARNING`
2. `manage.py makemigrations --check --dry-run`
3. `manage.py rehearse_migrations --base /suite/.contract-base` on a separate, freshly created `clip_rehearsal` database on the same disposable node (dropped immediately after)
4. `pytest` on its own `test_clipinsights` database, followed by a count of passed, failed, errored and skipped tests. Skip reasons and the 10 slowest tests are printed. Collecting no tests is a failure.
5. `coverage report` on the pytest run, which fails below `fail_under` in [pyproject.toml](../pyproject.toml). Tests, migrations and `scripts/` are left out, and a module that no test imports counts as uncovered. The step is skipped when pytest arguments narrow the run.

Set `CLIP_TEST_REPORT_DIR` to a directory outside the repository to keep the JUnit report as `junit.xml` and the rehearsal result as `migration-rehearsal.json`. Without it both are discarded.

| Failure | Recovery |
| --- | --- |
| Exit 2, wrong or missing uv, prek or Python | Select the pinned versions and rerun `./scripts/bootstrap` |
| Exit 2, outdated dependencies or `Run ./scripts/test-backend --prepare first` | Run `./scripts/bootstrap`. A change to `uv.lock`, `pyproject.toml` or a pin needs a new image |
| `django check failed` | Fix the reported error or warning |
| `makemigrations failed` | Write and review the migration for the model change. Do not run `makemigrations` on the host, because it connects to the database in `.env` |
| `migration rehearsal failed` | See [Migration rehearsal (I3)](#migration-rehearsal-i3) below: keep base migrations immutable, give new non-null columns a `db_default` (or make them nullable first), and use expand/contract before dropping or renaming columns |
| `pytest failed` | Narrow it down with `./scripts/test-backend <path> -k <name>` |
| `coverage failed` | Add tests for the new code. The report lists the files with uncovered lines. Do not lower `fail_under` to pass |
| Governance errors in the `fast` group | Run `python3 -B scripts/factory/metrics.py validate` and follow [OPERATIONS.md](OPERATIONS.md) |

[DEVELOPMENT.md](DEVELOPMENT.md#common-failures) lists more failures with their exact messages.

**Restored embeddings package.** `.gitignore` (`*embeddings*`) kept `integrations/embeddings/` out of Git, and `.gcloudignore` (`embeddings/`, added on 11 July 2026) kept it out of `gcloud --source` uploads. Chat catches retrieval errors, so it silently answered from the first 4,000 transcript characters. The production table holds vectors under one key, `models/gemini-embedding-001@768`, last written on 9 July 2026. The package was rebuilt so that the Gemini defaults produce exactly that key. It provides Gemini (768 dimensions, `LLM_API_KEYS`), Fireworks (`nomic-ai/nomic-embed-text-v1.5` with Nomic task prefixes) and a deterministic offline provider. `EMBEDDING_MODEL` and `EMBEDDING_DIMENSIONS` override the defaults, as [DEVELOPMENT.md](DEVELOPMENT.md) lists. Both ignore files now let the package through. Check `EMBEDDING_PROVIDER`, `EMBEDDING_MODEL` and `EMBEDDING_DIMENSIONS` in Cloud Run before deploying. With different values, every video is re-embedded under a new key.

**Untracked service-account key.** `analytics/clip-insights-459600-ee0c751a2ac3.json` held a private key in this public repository. It is now ignored and untracked, so `detect-private-key` passes. It remains in Git history. The owner confirmed on 21 December 2026 that the key is revoked. The `ga4` provider also cannot load from a locked install, because `google-analytics-data` is not a dependency. `integrations/test_registry.py` reports that as a visible skip.

The configured database identified itself as CockroachDB CCL v26.2.11 through a read-only version query. [.cockroach-image](../.cockroach-image) pins the matching multi-platform image by digest for the future disposable test service. Verify the raw registry manifest against that digest when updating. The registry digest was checked, but migrations, pooling, vector operations and transaction behavior are still untested on that image. Keep the production connection configuration separate.

## Client compatibility

Preserve these paths through deployment and rollback. No retirement date has been agreed.

| Client | Dependency |
| --- | --- |
| Dashboard | Retain `/api/userspace/` alongside `/api/files/`. Preserve nested login errors, status codes, allowances, storage totals and billing responses. |
| Public site | Keep `/api/plans/` and `/api/billing/catalog/` compatible with monthly and annual pricing and partial outages. |
| Extension | Retain `/api/textutils/` alongside `/api/videos/`. Keep structured 429 responses and sync modes. Check the 4.0.5 and 4.1.0 release tags before changing the chat protocol. |

Before removing any alias or reader, the release owner should record supported client usage by version, the observation period and the rollback build. A store listing alone cannot establish adoption.

### Chat streaming

Run `./scripts/test-backend videos/test_chat_asgi.py videos/test_chat_contract.py` in the isolated container. The socket tests start one Granian worker, the server in `entrypoint.sh`, and local Fireworks and Gemini HTTP doubles. The contract tests compare both aliases with the [v1 fixtures](../contracts/chat/v1/README.md). The backend emits `Error:` frames. The raw legacy error remains a client compatibility fixture.

[Cloud Run response streaming](https://docs.cloud.google.com/run/docs/triggering/https-request#response_streaming) works over HTTP/2 to the container. WhiteNoise serves compressed static assets. Chat has no gzip middleware or fixed content length. A buffering header cannot make a proxy relay disconnects. [Cloud Run downgrades requests to HTTP/1](https://docs.cloud.google.com/run/docs/configuring/http2) unless the service deploys with `--use-http2` and its server accepts cleartext HTTP/2. [RELEASE.md](RELEASE.md#http2-to-the-container) covers that pair and its rollback.

After deployment, use a dedicated test account and an approved test provider or approved live test budget. Use the same public hostname as the extension.

1. Record `usage.chat.used` from `GET /api/plans/me/`. Avoid concurrent use and expiring credits during the check.
2. Post a synthetic question with a long answer to each chat URL. Use a streaming reader such as `curl --no-buffer` and timestamp each frame. Check for separate arrivals before `[DONE]`, then confirm one additional use per completed answer.
3. Abort a fresh request during generation. Wait longer than a comparable complete answer and check usage again. A charge means the [disconnect rule](I1_QUOTA_BILLING_INVARIANTS.md#daily-ai-usage) failed on the deployed path. Record the revision, protocol and timestamps without credentials or message contents.
4. While several answers stream, check that `GET /health/` returns before they finish.

### OpenAPI schema and release compatibility (K2)

`contracts/openapi/v1/openapi.json` is generated by drf-spectacular and checked in. `contracts/openapi/v1/coverage.json` currently tracks 43 `modeled` canonical operations, 14 legacy `aliases` (verified to match their canonical operation's `responses` and `requestBody`), and 2 `pending` operations (the chat stream, which has its own contract in `contracts/chat/v1/`). The isolated suite fails when the document is stale, when an `/api/` operation is missing from `coverage.json` (or appears in more than one of `modeled`/`aliases`/`pending`), when an alias diverges from its canonical operation, when a recorded K1 body no longer matches its schema, and when the code under test has a breaking change against a supported release baseline. Each release promises only the operations its manifest entry lists in `operations` (those modeled or aliased when it was cut); every other operation's generated stub is stripped from that baseline before oasdiff runs. Baselines and their `operations` are read from the base revision (`CLIP_CONTRACT_BASE` in CI, else the merge base with `origin/main`). Regenerate the document with `./scripts/test-backend --export-openapi`. See [contracts/openapi/README.md](../contracts/openapi/README.md).

### Migration rehearsal (I3)

Cloud Run rolls out gradually, so the previously deployed revision keeps serving traffic while the candidate migrations are already applied. `./scripts/verify` (and `./scripts/verify --only test`) runs `manage.py rehearse_migrations` inside the isolated container against a separate disposable database (`clip_rehearsal`) to prove the upgrade is backwards-compatible with the prior revision.

The base revision is `CLIP_CONTRACT_BASE` in CI, or the merge base with `origin/main` locally. `./scripts/test-backend` archives every `*/migrations/*.py` file from that base revision into `.contract-base/` (treating an absent migrations tree as an empty prior state). The rehearsal then checks:

1. **Base migrations are immutable:** every migration file present at the base revision must still exist in the candidate, byte-identical. Editing, renaming or deleting an applied migration fails and names the file.
2. **Prior state seeded:** the fresh `clip_rehearsal` database is migrated to the base revision's leaf migration for each first-party app, and every concrete first-party model is seeded through its prior-state historical model.
3. **Candidate migrations applied:** the database is migrated forward to the candidate graph's leaf nodes.
4. **Old code still works:** using the prior-state historical models against the migrated schema, every model must still succeed on a new INSERT (old columns only), a SELECT over all old fields, and an UPDATE of an old field.
5. **New code works:** using the current models, every concrete first-party model writes a new row and reads every row back, verifying that seeded rows remain present and row counts match.

Even when base and candidate have identical migrations, steps 2–5 still run as a baseline check of the harness against the current schema.

**Expand/contract rules for schema changes:**

- **Adding a column:** new non-null columns must set a database default (`db_default=...`) or be added with `null=True` first (backfill and tighten in a later change). A Django Python `default=` alone drops the database default after backfill and breaks old-code inserts.
- **Dropping or renaming a column:** never drop or rename a column still referenced by the previous revision in one step. First remove the field from Django's model state only using `migrations.SeparateDatabaseAndState` (ensuring the column is nullable or has a DB default so new inserts omitting it succeed) and ship that change; drop or rename the physical column in a later change once no serving revision uses it.

[UPGRADE_REHEARSAL.md](UPGRADE_REHEARSAL.md) covers the release rehearsal from the production revision, the report and irreversible migrations.

## Cloud Run

The [development guide](DEVELOPMENT.md) documents the Docker image. The intended target is the `clipinsights` service in `europe-west1`. The health view reported healthy with version `unknown`. The Cloud Run credential required reauthentication and GitHub returned no deployment records. Current traffic revision, image digest, source commit, deployers and automation remain unverified. The production Dockerfile still uses floating Python 3.13 and uv versions. The exact tool pins here apply to local verification and future CI. [RELEASE.md](RELEASE.md) describes the release evidence, the separation of scheduled live checks from the PR gate and the Cloud Run recovery drill (L1, L2).

Before release, the operator should map the serving revision and image digest to a verified commit, record the last compatible revision and verify migration compatibility. For recovery, route traffic back to that compatible revision and check health, login, a read and a controlled write. If the old binary cannot use the current schema, prepare a compatible forward fix. No production change or rollback rehearsal was made for this baseline.

## CI

`.github/workflows/verify.yml` runs the `backend-verify` job on every pull request to `main`, on pushes to `main`, in the merge queue and on demand. It runs `./scripts/bootstrap --no-hooks` and then `./scripts/verify`, the same commands as the pre-push hook. The job has a read-only token and no secrets. Tests run in the same network-less container as locally. The JUnit report is uploaded as the `backend-junit` artifact for 14 days, and the job summary lists the tested revision and test counts. To reproduce a failure, run the `./scripts/verify --only <group>` command printed in the log.

`.github/workflows/pr-checks.yml` holds the pull request checks that need the network. `image-build` builds the production image and runs [qualify_image.py](../scripts/release/qualify_image.py) on it. `dependency-review` fails when the pull request adds a dependency version with a known advisory, in `uv.lock` or in a workflow. The ruleset requires only `backend-verify`, so a failure in these two is visible but does not stop a merge. [RELEASE.md](RELEASE.md#reproduce-locally) shows how to qualify an image locally.

## Pull request review

The [factory review guide](../scripts/factory/README.md) explains the acceptance criteria, risk report and optional AI review. The [PR template](../.github/pull_request_template.md) adds a review checklist for changed behavior, contracts, migrations, user-facing states and recovery. Keep the repository verifier and manual review in place.

## Maintaining the checks (L3)

[OPERATIONS.md](OPERATIONS.md) describes the weekly metrics review, the exception and intermittent test policy, dependency and Actions updates, and escaped incident response. [scripts/factory/governance.json](../scripts/factory/governance.json) records critical scenarios, exceptions and incidents. `./scripts/verify --fast` runs `python3 -B -m unittest discover -s scripts/factory -p 'test_*.py'`, the same factory tests as CI, which also validate that record and the links in these runbooks.
