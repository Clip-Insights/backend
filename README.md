# Clip Insights · Backend

### Shared intelligence, accounts, and storage.

The backend connects the Clip Insights Chrome extension and web dashboard. It turns video transcripts into useful insights and manages the documents and accounts behind the study workflow.

[Project overview](https://github.com/Clip-Insights) · [Website](https://clipinsights.org) · [Web app](https://app.clipinsights.org)

## What it powers

| Area | Role in the product |
| --- | --- |
| Video understanding | Generate summaries and key points, and stream answers about a video. |
| Accounts | Email and Google sign-in, verification, and account recovery. |
| Study library | Store PDFs, organize files and folders, and track available space. |
| Plans and subscriptions | Apply account allowances and manage billing state. |

## How it fits together

![Shared backend connecting study tools, accounts, AI, and storage](./docs/diagrams/backend-overview.svg)

The extension and dashboard share one backend. CockroachDB stores accounts and document metadata, while S3 holds saved PDFs. AI providers generate responses from the transcript context supplied by the study tools.

## How video chat finds context

![Transcript indexing, retrieval, and a streamed answer](./docs/diagrams/chat-overview.svg)

Retrieval-augmented generation (RAG) finds relevant passages from the video transcript for each question. Those passages and the recent conversation provide context for an answer that appears as it is generated.

## Built with

**Python 3.13 · Django 6 · Django REST Framework · CockroachDB · AWS S3**

Language-model providers are configurable, including Fireworks AI and Google Gemini. The application runs in a Docker container with Uvicorn and targets Google Cloud Run.

## Run locally

You need Python 3.13.18, uv 0.13.15, prek 0.6.1 and Docker, OrbStack or Podman on macOS or Linux. The [development guide](./docs/DEVELOPMENT.md#prerequisites) shows how to select those versions. No production credentials are needed to build, verify or test.

```bash
uv tool install prek==0.6.1   # once per machine
./scripts/bootstrap           # once per clone: locked dependencies, test image, Git hooks
./scripts/verify              # every check CI runs
```

[`./scripts/bootstrap`](./scripts/bootstrap) installs the locked dependencies, builds the isolated test image and registers the hooks. [`./scripts/verify`](./scripts/verify) gives the same verdict as the `backend-verify` job in CI. [`./scripts/test-backend`](./scripts/test-backend) runs pytest in a container with no network against a throwaway database. **Never run plain `pytest`**: it and `manage.py test` refuse to start, because `.env` may point at the hosted cluster.

To run the server, create `.env` as the [development guide](./docs/DEVELOPMENT.md) describes, confirm that the database host Django will use is local (the guide shows how; shell variables override `.env`), then:

```bash
uv run python manage.py migrate
uv run python manage.py runserver
```

## Local checks

`./scripts/verify` runs every check. Git hooks run it on your machine through [prek](https://prek.j178.dev), and GitHub Actions runs it on every pull request.

| When | What runs |
| --- | --- |
| On commit | Private keys, conflict markers, files over 1 MB, then Ruff and mypy when Python files are staged |
| On push | `./scripts/verify`: hygiene hooks, Ruff, mypy, the release and factory tests, then Django system checks, migration drift and the whole test suite in the isolated container |

To run everything by hand, use `prek run --all-files` and `prek run --all-files --stage pre-push`. [docs/VALIDATION.md](docs/VALIDATION.md) explains each check and its recovery, and [the common failures table](./docs/DEVELOPMENT.md#common-failures) lists exact messages and fixes.

## Releases and operations

- [Release evidence and recovery](./docs/RELEASE.md): which checks run where, release evidence and the Cloud Run rollback drill.
- [Operating the checks](./docs/OPERATIONS.md): weekly metrics review, exceptions, intermittent tests, dependency updates and escaped incidents.
- Contracts shared with the clients: [chat stream](./contracts/chat/v1/README.md), [HTTP examples](./contracts/http/v1/README.md) and [OpenAPI](./contracts/openapi/README.md).

Release approvers are `@anaswaleedtahir` and `@zubayr-ahmad` (confirmed 21 December 2026), and the verification contact is `@zubayr-ahmad`. [CODEOWNERS](./.github/CODEOWNERS) lists the reviewers for verification, contracts and runbooks. Scheduled live checks make no paid calls.

## Explore further

[Detailed architecture](./ARCHITECTURE.md) · [Configuration and verification](./docs/DEVELOPMENT.md) · [Validation](./docs/VALIDATION.md) · [Contributing](./ENGINEERING.md)

Part of [Clip Insights](https://github.com/Clip-Insights): [Chrome extension](https://github.com/Clip-Insights/chrome-extension) · [web app](https://github.com/Clip-Insights/web-app) · [public website](https://github.com/Clip-Insights/main-site).
