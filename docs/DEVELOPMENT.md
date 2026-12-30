# Local development

Setup, configuration, build, and verification instructions for the backend.

## Prerequisites

| Tool | Version | Where it is pinned |
| --- | --- | --- |
| Python | 3.13.18 | [.python-version](../.python-version) |
| uv | 0.13.15 | [.tool-versions](../.tool-versions) |
| prek | 0.6.1 | [.tool-versions](../.tool-versions), [prek.toml](../prek.toml) |
| Docker, OrbStack or Podman | any current release | Runs the isolated tests. The CockroachDB test image is pinned by digest in [.cockroach-image](../.cockroach-image). |
| Git | any current release | Hooks and the review tooling |
| python3 | 3.11 or later on `PATH` | Runs the offline release and factory tooling, which use only the standard library |

`scripts/toolchain` compares each version exactly and exits 2 on a mismatch, so select the pinned versions before anything else.

**macOS.** Install uv with the [official installer](https://docs.astral.sh/uv/getting-started/installation/) and then pin it: `uv self update 0.13.15`. If Homebrew installs a newer `uv` earlier on your `PATH`, install the pinned binary alongside it (`uv tool install uv==0.13.15`) and prepend `~/.local/bin` when verifying or pushing so Git hooks use the exact pinned version without weakening them:

```bash
PATH="$HOME/.local/bin:$PATH" ./scripts/verify
PATH="$HOME/.local/bin:$PATH" git push
```

Install the interpreter with `uv python install 3.13.18`, and prek with `uv tool install prek==0.6.1`. Use Docker Desktop or OrbStack. Both provide the `docker` command that `./scripts/test-backend` calls. On Apple silicon the test image runs natively as arm64.

**Linux.** Install the same uv, Python and prek versions with the same commands. Use Docker Engine with your user in the `docker` group, or rootless Podman with `export CONTAINER_ENGINE=podman`. CI runs on `ubuntu-24.04` with Docker.

A database is only needed to run the server locally: CockroachDB **v25.1+** (pgvector-backed chat retrieval; older versions fall back to a transcript slice) or Postgres. Tests never use it. They start their own throwaway CockroachDB inside the container.

## Setup

```bash
# 1. Install locked dependencies, build the test image and register Git hooks
./scripts/bootstrap            # add --no-hooks to leave Git hooks alone

# 2. Create your environment file from the committed template (see the table below)
cp .env.example .env

# 3. Print the database host Django will really use. Shell variables override .env,
#    so reading .env is not enough. Continue only if it is localhost or 127.0.0.1.
DJANGO_SETTINGS_MODULE=core.settings uv run python -c \
  "from django.conf import settings; print(settings.DATABASES['default']['HOST'])"
uv run python manage.py migrate

# 4. Run the dev server
uv run python manage.py runserver
```

The API is served at `http://127.0.0.1:8000/`. Health check: `GET /health/`.

The extension reads video captions directly.

### Environment variables

Settings live in `core/settings.py` and are read from `.env` (via `python-dotenv`). `DEBUG` is on unless `DJANGO_ENV=production`. The most important keys:

| Variable | Purpose |
|---|---|
| `DJANGO_ENV` | Set to `production` to disable `DEBUG`, enforce strict CORS, HTTPS redirect, HSTS, and secure cookies |
| `SECRET_KEY` | Django secret key; also signs every JWT. **Required when `DJANGO_ENV=production`** (startup fails without it); development and tests fall back to a dev-only key. Generate one with `uv run python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())"`. Changing it signs all users out. |
| `ALLOWED_HOSTS` | Comma-separated allowed hostnames; production defaults to `clipinsights-159611886407.europe-west1.run.app`, `api.clipinsights.org`, `localhost`, and `127.0.0.1` (for the container health check). Keep this allowlist tight (never use wildcards like `.run.app`); if Cloud Run traffic, health probes, or Paddle webhooks use an alternate `*.a.run.app` URL, add that exact host via Cloud Run env vars. |
| `CORS_ALLOWED_ORIGINS` | Comma-separated allowed browser origins. Production always sets `CORS_ALLOW_ALL_ORIGINS=False` and defaults to first-party origins (`app.clipinsights.org`, `clipinsights.org`, `www.clipinsights.org`, `www.youtube.com`, and the published Chrome Web Store extension `chrome-extension://ccgechmifoecebnimnccgahnoklklilj`) when unset. Non-production (`DJANGO_ENV=staging` with strict CORS, or `DJANGO_ENV=development` with `CORS_ALLOW_ALL_ORIGINS=False`) also includes local dev origins and the deterministic unpacked development extension origin (`chrome-extension://afdfonkbhihjnemcdjpgeohjhpjginff`). Do not add wildcard preview domains or unpacked dev extension IDs in production. |
| `CSRF_TRUSTED_ORIGINS` | Comma-separated trusted HTTPS origins for CSRF checks in production |
| `SECURE_SSL_REDIRECT`, `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`, `SESSION_COOKIE_SAMESITE`, `CSRF_COOKIE_SAMESITE`, `SECURE_HSTS_SECONDS`, `SECURE_HSTS_INCLUDE_SUBDOMAINS`, `SECURE_HSTS_PRELOAD` | Production transport and cookie hardening; enabled automatically when `DJANGO_ENV=production` (`SECURE_PROXY_SSL_HEADER` honors `X-Forwarded-Proto: https` on Cloud Run, and `/health/` is exempt from redirects). HSTS defaults conservatively (`300` seconds, `includeSubDomains=False`, `preload=False`) for staged ramp-up; see [RELEASE.md](RELEASE.md). |
| `JWT_ACCESS_TOKEN_LIFETIME_MINUTES`, `JWT_REFRESH_TOKEN_LIFETIME_DAYS`, `JWT_ROTATE_REFRESH_TOKENS`, `JWT_BLACKLIST_AFTER_ROTATION` | JWT lifetimes (defaults: 5 min access, 7 days refresh) and refresh-token rotation + blacklisting (**both default to `False`** for backwards compatibility with older clients; follow the staged rollout in [RELEASE.md](RELEASE.md)). |
| `DATABASE_NAME` / `USER` / `PASSWORD` / `HOST` / `PORT` | CockroachDB connection |
| `DATABASE_CERT_PATH` | Path to the CockroachDB CA certificate (`sslmode=verify-full`) |
| `DB_POOL_MIN_SIZE` / `DB_POOL_MAX_SIZE` | Connection pool bounds (default 1 / 10) |
| `LLM_PROVIDER`, `LLM_MODEL`, `LLM_TEMPERATURE`, `LLM_MAX_OUTPUT_TOKENS` | LLM selection and tuning |
| `FIREWORKS_API_KEYS` / `LLM_API_KEYS` | Fireworks / Gemini keys for the selected provider (comma-separated, rotated round-robin) |
| `EMBEDDING_PROVIDER`, `EMBEDDING_MODEL`, `EMBEDDING_DIMENSIONS` | Embeddings for RAG |
| `VECTORSTORE_PROVIDER` | `cockroach` (prod) or `memory` (tests) |
| `STORAGE_PROVIDER`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_STORAGE_BUCKET_NAME`, `AWS_REGION` | S3 file storage |
| `PRIVATE_STORAGE_BUCKET_NAME`, `PRIVATE_STORAGE_PROVIDER` | Private bucket for synced screenshots (see [NOTES_SYNC.md](./NOTES_SYNC.md)); provider defaults to `STORAGE_PROVIDER` |
| `PRIVATE_STORAGE_ACCESS_KEY_ID`, `PRIVATE_STORAGE_SECRET_ACCESS_KEY` | Optional key scoped to the private bucket (both or neither); falls back to the document storage key |
| `THROTTLE_SYNC_READ`, `THROTTLE_SYNC_PUSH`, `THROTTLE_SYNC_UPLOAD`, `THROTTLE_SYNC_COMMIT`, `THROTTLE_ACCOUNT_DELETE`, `THROTTLE_PASSWORD_CHANGE` | Optional per-user rate overrides (e.g. `120/min`, `5/hour`); defaults in `API_THROTTLE_RATES` in `core/settings.py`. `password_change` and `account_delete` use shared CockroachDB-backed throttling (`plans.ThrottleAttempt`) across all Cloud Run instances; high-frequency `sync_*` throttles use Django's cache (`LocMemCache` per instance unless a shared cache backend is configured). |
| `EMAIL_PROVIDER`, `EMAIL_USERNAME`, `EMAIL_PASSWORD`, `EMAIL_URL_DOMAIN`, `RESEND_API_KEY` | Transactional email (`smtp` / `console` / `resend`) |
| `OAUTH_PROVIDER`, `GOOGLE_CLIENT_ID`, `GOOGLE_EXTENSION_CLIENT_ID` | Google sign-in (web app + extension client IDs) |
| `ANALYTICS_PROVIDER` | `ga4` or `noop` |
| `GOOGLE_APPLICATION_CREDENTIALS`, `GOOGLE_ANALYTICS_PROPERTY_ID` | Path to a runtime-mounted Google service account JSON file (never committed to Git) and the GA4 property ID when `ANALYTICS_PROVIDER=ga4` |

### Mounting Google service account credentials in production

Service account JSON files must never be committed to Git or baked into the container image (`.gitignore`, `.dockerignore`, and `.gcloudignore` exclude `analytics/*.json` and `*credentials*`). If `ANALYTICS_PROVIDER=ga4` is enabled on Cloud Run:

1. Store the JSON key in Google Cloud Secret Manager (for example `ga4-service-account`).
2. Mount that secret as a read-only file volume in the Cloud Run service (for example at `/secrets/ga4/service-account.json`).
3. Set `GOOGLE_APPLICATION_CREDENTIALS=/secrets/ga4/service-account.json` and `GOOGLE_ANALYTICS_PROPERTY_ID=<property-id>` on the Cloud Run service.

Provider names map to concrete classes in `integrations/registry.py`; env key constants live in `integrations/keys.py`. See [ARCHITECTURE.md](../ARCHITECTURE.md) for the complete matrix.

## Testing

```bash
./scripts/test-backend --prepare   # once, and after uv.lock or a pin changes (bootstrap does this)
./scripts/test-backend             # whole suite, in an isolated container
./scripts/test-backend videos -k chat   # any pytest arguments
./scripts/verify --fast            # hygiene hooks, Ruff, mypy, release and factory tests; no container
./scripts/verify                   # every check CI runs; the pre-push hook
```

Plain `pytest` and `manage.py test` refuse to run outside that container. `core/settings_test.py` forces safe providers (`LLM_PROVIDER=noop`, `EMBEDDING_PROVIDER=noop`, `VECTORSTORE_PROVIDER=memory`, and in-memory object storage via `STORAGE_PROVIDER=memory` / `PRIVATE_STORAGE_PROVIDER=memory`) so the suite, including the full RAG retrieval path, runs offline with no external calls. Per the testing rule in [ENGINEERING.md](../ENGINEERING.md), new functionality must keep existing tests green and add its own. [VALIDATION.md](VALIDATION.md) explains every guard and verification group.

## Common failures

| Symptom | Cause | Reproduce and recover |
| --- | --- | --- |
| `Expected … found …. Select the pinned tools and rerun ./scripts/bootstrap.` (or `Expected Python 3.13.18, found nothing`) and exit 2 | A tool version differs from the pins | `uv self update 0.13.15` (or `uv tool install uv==0.13.15` and run with `PATH="$HOME/.local/bin:$PATH"`), `uv tool install --force prek==0.6.1` or `uv python install 3.13.18`, then `./scripts/bootstrap` |
| `Missing or outdated dependencies. Run ./scripts/bootstrap.` and exit 2 | `.venv` is missing or no longer matches `uv.lock` | `./scripts/bootstrap` |
| `Refusing to configure a test database: … Run the backend tests with …` | Plain `pytest`, `manage.py test`, an IDE runner, or an exported `DJANGO_SETTINGS_MODULE` | Use `./scripts/test-backend <path> -k <name>`. Unset `DJANGO_SETTINGS_MODULE` and `PYTEST_ADDOPTS` |
| `Install Docker or set CONTAINER_ENGINE=podman.` and exit 2 | No container engine on `PATH` | Start Docker Desktop or OrbStack, or `export CONTAINER_ENGINE=podman` |
| `Run ./scripts/test-backend --prepare first.` and exit 2 | The test image for the current lock and pins was never built | `./scripts/test-backend --prepare` |
| `makemigrations failed` | A model changed without a migration | Write the migration and review it. Do not run `makemigrations` on the host unless the host printed in [Setup](#setup) step 3 is local |
| The OpenAPI test reports a stale document | Serializers or views changed | `./scripts/test-backend --export-openapi`, then review the diff |
| A chat or HTTP contract test fails after a fixture edit | The manifest digest no longer matches | Restore the fixture, or add a new versioned fixture and update `manifest.json` in a reviewed contract change. Then update the client pins |
| `governance.json` errors from `./scripts/verify --fast` | An exception expired or a runbook link broke | `python3 -B scripts/factory/metrics.py validate` lists each problem. See [OPERATIONS.md](OPERATIONS.md) |

Every failing `./scripts/verify` group prints `Reproduce with ./scripts/verify --only <group>`.

## Ownership

[.github/CODEOWNERS](../.github/CODEOWNERS) assigns reviewers for the verification mechanism, test isolation, contracts and runbooks. Release approvers: `@anaswaleedtahir` and `@zubayr-ahmad` (confirmed 21 December 2026). Verification contact: `@zubayr-ahmad`. Scheduled live qualification makes no paid calls. [RELEASE.md](RELEASE.md) covers releases and recovery, and [OPERATIONS.md](OPERATIONS.md) the weekly review, exceptions and incidents.

## Deployment

The `Dockerfile` is a multi-stage build (dependency install → slim production image) that runs `collectstatic`, drops to a non-root user, and starts via `entrypoint.sh` (verifies the DB certificate, then launches `uvicorn core.asgi:application`). A `HEALTHCHECK` hits `/health/`. The target platform is **Google Cloud Run**, which injects `$PORT`.

WhiteNoise serves `/static/` (the Django admin assets) from the app process, so no CDN or bucket is needed. `collectstatic` writes each file under its own name and under a name with a content hash, plus gzip copies. Pages link the hashed names, which are cached for ten years as `immutable`. Plain names are cached for 60 seconds. With `DEBUG` off, the admin fails with "Missing staticfiles manifest entry" if `collectstatic` has not run, so keep that step in the image build. `runserver` needs no `collectstatic`.

```bash
docker build -t clip-insights-be .
docker run -p 8080:8080 --env-file .env clip-insights-be
```

## Project layout

```
./  (repository root)
  core/           # settings, root URLs, ASGI/WSGI, health check
  account/        # custom User, auth, JWT, Google OAuth, email
  videos/         # AI features: chat (RAG), summary, key points
  files/          # user file/folder storage on S3 + quota
  plans/          # plans, per-user usage limits & enforcement
  sync/           # paid-plan sync of extension notes/screenshots (cleanup_sync command)
  billing/        # checkout configuration, subscriptions, and webhooks
  analytics/      # GA4 ingest + admin dashboard
  integrations/   # provider registry + one subpackage per external service
  utils/          # shared utilities (logger)
  contracts/      # versioned chat, HTTP and OpenAPI contracts
  tests/          # cross-app invariants, contracts, architecture rules
  scripts/        # bootstrap, verify, test-backend, release and factory tooling
  docs/           # runbooks, invariants and design notes
  manage.py, Dockerfile, entrypoint.sh, pyproject.toml, uv.lock
```

> Two Django app labels differ from their directory names for migration continuity: `videos/` has the label `textutils` and `files/` has `userspace`. The URL prefixes `/api/textutils/` and `/api/userspace/` are backward-compatible aliases for `/api/videos/` and `/api/files/`.

