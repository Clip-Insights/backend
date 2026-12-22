# Clip Insights backend

Django REST API for video and PDF insights: transcription, summarization, RAG chat, file storage, plans, billing and paid-plan sync. This repository is the backend on its own. Every path below is relative to the repository root, and every command runs from it.

Read this file, then [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) for setup and [docs/VALIDATION.md](docs/VALIDATION.md) for how verification works.

## Layout

| Path | Purpose |
| --- | --- |
| `core/` | Settings, root URLs, health check, test isolation guards |
| `account/` | JWT auth, Google OAuth, email, account deletion |
| `files/` | User file storage (app label `userspace`) |
| `videos/` | Transcribe, summarize, chat (app label `textutils`) |
| `plans/` | Plans, per-user usage limits and enforcement (guest, free, pro, premium) |
| `billing/` | Checkout configuration, subscriptions and webhooks |
| `sync/` | Paid-plan sync of extension notes and screenshots |
| `analytics/` | GA4 ingest through a management command |
| `integrations/` | Swappable external services (Protocol plus an env-driven registry) |
| `utils/` | Shared non-integration utilities (logger) |
| `contracts/` | Versioned wire contracts shared with the clients |
| `tests/` | Cross-app invariants, contracts, architecture rules |
| `scripts/` | `bootstrap`, `verify`, `test-backend`, release and factory tooling |
| `docs/` | Runbooks, invariants and design notes |

## Toolchain

Pinned in [.python-version](.python-version) and [.tool-versions](.tool-versions): **Python 3.13.18, uv 0.13.15, prek 0.6.1**. Tests also need Docker, OrbStack or Podman (`CONTAINER_ENGINE=podman`). `scripts/toolchain` stops with exit 2 when a version differs.

```sh
uv python install 3.13.18
uv tool install prek==0.6.1          # once per machine
./scripts/bootstrap                  # once per clone: uv sync --locked, test image, Git hooks
./scripts/verify                     # every check CI runs; the pre-push hook
./scripts/verify --fast              # hygiene hooks, Ruff, mypy, release and factory tests; no container
./scripts/test-backend <path> -k <name>   # pytest, isolated
```

Run tests only through `./scripts/test-backend`. **Never run plain `pytest` or `manage.py test`**: they refuse to start outside the isolated container, because `.env` may point at the hosted CockroachDB cluster. Before any other `manage.py` command that touches the database (`migrate`, `makemigrations`, `shell`), print the host Django will use, as [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md#setup) shows. Shell variables override `.env`, so reading `.env` is not enough. If the host is not local, stop and ask.

No production credential is needed to bootstrap, verify or run the suite.

## Contracts and invariants

| Topic | Source of truth | Enforced by |
| --- | --- | --- |
| Chat stream wire format | [contracts/chat/v1](contracts/chat/v1/README.md) | `videos/test_chat_contract.py` |
| HTTP examples the clients pin | [contracts/http/v1](contracts/http/v1/README.md) | `tests/contracts/test_http_contracts.py`, `tests/contracts/test_http_contracts_recorded.py` |
| OpenAPI document and release compatibility (K2) | [contracts/openapi](contracts/openapi/README.md), `contracts/openapi/v1/openapi.json` | `tests/contracts/test_openapi.py` |
| Quota and billing invariants (I1) | [docs/I1_QUOTA_BILLING_INVARIANTS.md](docs/I1_QUOTA_BILLING_INVARIANTS.md) | `tests/invariants/` |
| Expand/contract migrations and upgrade rehearsal (I3) | [docs/UPGRADE_REHEARSAL.md](docs/UPGRADE_REHEARSAL.md) | `rehearse_migrations` in `./scripts/verify`, `tests/test_migration_rehearsal.py`, `tests/invariants/test_schema_compatibility.py` |
| Release evidence and recovery (L1, L2) | [docs/RELEASE.md](docs/RELEASE.md) | `scripts/release/test_release.py` |
| Metrics, exceptions, flaky tests and incidents (L3) | [docs/OPERATIONS.md](docs/OPERATIONS.md), [scripts/factory/governance.json](scripts/factory/governance.json) | `scripts/factory/test_metrics.py` |

A contract change is a cross-repository change. Update the contract here first, keep the old format readable for installed clients, then update the pin in the client repository.

## Architecture rules

- **The API contract is fixed.** Preserve request and response shapes. Old URL paths stay as aliases in `core/urls.py` (`/api/userspace/`, `/api/textutils/`).
- **Integrations are swappable through env vars.** Add a provider under `integrations/<category>/` and register it in `integrations/registry.py`. Do not import vendors in views; `tests/architecture/test_boundaries.py` fails on a new vendor import outside `integrations/`.
- **The Django ORM database is fixed** (CockroachDB or Postgres). Only the vector store layer is swappable.
- **Schema migrations are backwards-compatible (I3).** The previous release must run against the new schema. Never edit or delete an applied migration. Add columns nullable or with `db_default`; drop or rename them through expand/contract (`SeparateDatabaseAndState` first, drop in a later change). `./scripts/verify` checks this against the base revision (`origin/main` merge base, or `CLIP_CONTRACT_BASE` in CI).
- **Usage is recorded once, after success.** A provider error or a disconnect before completion is not charged (I1).
- **Minimal diff.** No plugin frameworks and no new dependencies unless necessary. Reuse existing patterns.
- **App labels are preserved.** `files` uses `label="userspace"` and `videos` uses `label="textutils"` for migration history.

## Key entry points

- URLs: `core/urls.py`
- Integration registry: `integrations/registry.py`
- Env key constants: `integrations/keys.py`
- Video services: `videos/services/`
- Test isolation guards: `core/isolation.py`, `core/settings_test.py`, `conftest.py`

## Testing rule

A change is done when its tests exist and `./scripts/verify` passes. New behavior needs a test at the layer where it can fail: a unit test, an invariant in `tests/invariants/`, or a contract fixture. Do not mark a test as skipped, retried or expected to fail to get a green run. Record a real exception in [scripts/factory/governance.json](scripts/factory/governance.json) with an owner, issue, expiry and replacement coverage, as [docs/OPERATIONS.md](docs/OPERATIONS.md) describes.

## Ownership

[.github/CODEOWNERS](.github/CODEOWNERS) assigns the verification mechanism, test isolation, contracts and runbooks. Confirmed release approvers, recorded 21 December 2026: `@anaswaleedtahir` and `@zubayr-ahmad`. Verification contact: `@zubayr-ahmad`. Scheduled live qualification makes no paid calls (see [docs/RELEASE.md](docs/RELEASE.md)).

## Stack

Python 3.13, Django 6, DRF, SimpleJWT, uv, CockroachDB, LangChain, Gemini, Fireworks and other providers through `integrations/`.
