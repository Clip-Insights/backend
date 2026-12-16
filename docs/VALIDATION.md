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

Install Python 3.13.18 from [.python-version](../.python-version), uv 0.13.15 and prek 0.6.1 from [.tool-versions](../.tool-versions), and Docker or Podman. Then run `./scripts/bootstrap` (with `CONTAINER_ENGINE=podman` for Podman, or with `--no-hooks` to leave Git hooks alone). It installs the locked dependencies, including Ruff, builds the test image and registers the prek hooks. Commit hooks cover conflict markers, private keys, added files above 1 MB and staged Python lint. The pre-push hook runs `./scripts/verify`.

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
| Offline providers are forced. OAuth and transcription get test doubles that refuse every call, and a socket guard rejects connections to anything but loopback | `core/isolation.py`, `core/doubles.py`, `conftest.py` |
| Registry singletons, the plan cache and Django's cache (throttle counters) are reset around every test | `conftest.py` |

`core/test_isolation.py` tests the guards. The pure guard tests also run without Django: `uv run pytest -p no:django --noconftest core/test_isolation.py`. Inside the container, two more tests start fresh interpreters on a copy of the code. That copy has a fake `.env` and a synthetic disallowed host, and a spy records every DNS lookup, socket and psycopg connection.

Evidence from 17 December 2026:

- A direct `pytest`, a `pytest` with `DJANGO_SETTINGS_MODULE=core.settings` or `--ds=core.settings`, a forged launcher marker, `manage.py test` and `manage.py test --settings=core.settings` were each run on the host under `unshare -rn` with `strace`. Each exited non-zero with the refusal message and made zero `AF_INET` connection attempts.
- With the `core/settings.py` guard removed, the spy test failed because Django tried to resolve the disallowed host. With the guard restored, all 16 isolation tests passed.
- Two concurrent runs of `plans` and `account` each passed 56 tests. An interrupted run exited with 130, and no containers or temporary directories were left behind.
- Whole suite: 207 passed in about 54 s, including about 20 s to create the test database. **`integrations/tests.py` cannot be imported:** `integrations/embeddings/` has never been committed because `.gitignore` contains `*embeddings*`. `videos/services/chat.py` imports it through the registry, so a checkout of this repository cannot serve chat. Until someone restores that package, run with `--continue-on-collection-errors` to see the rest of the suite.

## Verify a change (B2)

```sh
./scripts/verify              # fast, then test. This is the pre-push hook
./scripts/verify --fast       # hygiene hooks and Ruff, no container
./scripts/verify --only test  # Django checks, migration drift and pytest
./scripts/test-backend --verify --ignore=integrations/tests.py  # the test group with pytest arguments
```

The `test` group is `./scripts/test-backend --verify`. In one container, on one fresh database, it runs the following and stops at the first failure, naming the step:

1. `manage.py check --fail-level WARNING`
2. `manage.py makemigrations --check --dry-run`
3. `pytest`, followed by a count of passed, failed, errored and skipped tests. Skip reasons and the 10 slowest tests are printed. Collecting no tests is a failure.

Set `CLIP_TEST_REPORT_DIR` to a directory outside the repository to keep the JUnit report as `junit.xml`. Without it the report is discarded.

| Failure | Recovery |
| --- | --- |
| Exit 2, wrong or missing uv, prek or Python | Select the pinned versions and rerun `./scripts/bootstrap` |
| Exit 2, outdated dependencies or `Run ./scripts/test-backend --prepare first` | Run `./scripts/bootstrap`. A change to `uv.lock`, `pyproject.toml` or a pin needs a new image |
| `django check failed` | Fix the reported error or warning |
| `makemigrations failed` | Write and review the migration for the model change. Do not run `makemigrations` on the host, because it connects to the database in `.env` |
| `pytest failed` | Narrow it down with `./scripts/test-backend <path> -k <name>` |

**Known blocker:** a private key file is tracked in `analytics/`, so `detect-private-key` fails and `./scripts/verify` stops in the `fast` group on an unmodified checkout. The hook has no exclusion for it on purpose. The key owner needs to revoke the key and remove the file. Because the repository is public, removing the file alone is not enough.

**Known blocker:** until `integrations/embeddings/` is restored, `./scripts/verify` and therefore the pre-push hook fail in pytest, because `integrations/tests.py` cannot be imported. Use the `--ignore` command above to check everything else. `integrations/test_registry.py` imports every registered provider and skips the three embedding entries only while the package is absent. It also skips `ga4` while `google.analytics` cannot be imported: `google-analytics-data` is not a dependency in `pyproject.toml`, so that provider cannot load from a locked install. Both skip reasons are printed. `.gitignore` now lets the package be committed. `.gcloudignore` still excludes `embeddings/` from `gcloud --source` uploads, so check that when restoring it.

The configured database identified itself as CockroachDB CCL v26.2.11 through a read-only version query. [.cockroach-image](../.cockroach-image) pins the matching multi-platform image by digest for the future disposable test service. Verify the raw registry manifest against that digest when updating. The registry digest was checked, but migrations, pooling, vector operations and transaction behavior are still untested on that image. Keep the production connection configuration separate.

## Client compatibility

Preserve these paths through deployment and rollback. No retirement date has been agreed.

| Client | Dependency |
| --- | --- |
| Dashboard | Retain `/api/userspace/` alongside `/api/files/`. Preserve nested login errors, status codes, allowances, storage totals and billing responses. |
| Public site | Keep `/api/plans/` and `/api/billing/catalog/` compatible with monthly and annual pricing and partial outages. |
| Extension | Retain `/api/textutils/` alongside `/api/videos/`. Keep structured 429 responses and sync modes. Check the 4.0.5 and 4.1.0 release tags before changing the chat protocol. |

Both chat URLs currently send the raw failure frame `data: Something went wrong`. The extension recognizes an `Error:` prefix and may append the failure to an answer. Keep a regression case for both formats, normal JSON tokens and interrupted streams. Before removing any alias or reader, the release owner should record supported client usage by version, the observation period and the rollback build. A store listing alone cannot establish adoption.

## Cloud Run

The [development guide](DEVELOPMENT.md) documents a Docker image with Uvicorn. The intended target is the `clipinsights` service in `europe-west1`. The health view reported healthy with version `unknown`. The Cloud Run credential required reauthentication and GitHub returned no deployment records. Current traffic revision, image digest, source commit, deployers and automation remain unverified. The production Dockerfile still uses floating Python 3.13 and uv versions. The exact tool pins here apply to local verification and future CI.

Before release, the operator should map the serving revision and image digest to a verified commit, record the last compatible revision and verify migration compatibility. For recovery, route traffic back to that compatible revision and check health, login, a read and a controlled write. If the old binary cannot use the current schema, prepare a compatible forward fix. No production change or rollback rehearsal was made for this baseline.
