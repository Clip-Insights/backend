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

## Reproduce the checks without a database

Use Python 3.13.18 from [.python-version](../.python-version), uv 0.13.15 and prek 0.6.1 from [.tool-versions](../.tool-versions). From the repository root run the following in a clean checkout.

```sh
uv sync --locked
uvx ruff@0.17.7 check --select E9,F63,F7,F82 .
uv tool install prek==0.6.1
prek install
prek run --all-files
```

On Linux x86-64 with cached packages, a clean locked environment took 0.47 s to install and Ruff passed in 0.27 s. uv copied files because its cache was on a different filesystem. These are single observations, not timing requirements. Both prek stages were registered through Git configuration. On this checkout, `git hook list pre-commit` and `git hook list pre-push` show them even when the hooks directory contains only samples. Commit checks cover conflict markers, private keys, added files above 1 MB and staged Python lint. Pre-push runs Django's system checks with the configured settings.

**Do not run database-backed checks in a checkout pointing at a hosted cluster.** The current pytest configuration selects `core.settings`. Both settings and account serializers load dotenv. Test database creation can still contact the configured server. Verify local disposable credentials and provider isolation before invoking Django checks, migrations or pytest. The planned isolated launcher is pending.

Static inspection counted 206 test definitions in 14 app modules matching `tests.py`, `test_*.py` or `*_test.py`. The ad-hoc scripts directory is excluded. No pytest pass count or duration is claimed. Once safely isolated, run `uv run --locked python manage.py check`, `uv run --locked python manage.py makemigrations --check --dry-run` and `uv run --locked pytest`. Keep migrations enabled. Preserve the `userspace` and `textutils` app labels and test old and new writes.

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
