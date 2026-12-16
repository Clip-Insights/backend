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

See the [validation baseline](docs/VALIDATION.md) for exact tool versions, safe checks, review ownership and deployment evidence.

Use Python 3.13.18 and uv 0.13.15. Follow the [development guide](./docs/DEVELOPMENT.md) and verify that the database target is local before applying migrations.

```bash
uv sync --locked
uv run python manage.py migrate
uv run python manage.py runserver
```

Only run `uv run pytest` with a verified disposable local database. The configured host may be a hosted cluster.

## Local checks

Git hooks run these checks on your machine through [prek](https://prek.j178.dev). There is no cloud CI.

```bash
uv tool install prek==0.6.1   # once per machine
prek install           # once per clone
```

| When | What runs |
| --- | --- |
| On commit | Ruff on staged files (syntax errors and undefined names only) |
| On push | Django system checks |

Every commit is also checked for private keys, merge conflict markers and files over 1 MB. To run everything by hand, use `prek run --all-files` and `prek run --all-files --stage pre-push`.

`pytest` is not in the hooks because it creates a test database on the server set by `DATABASE_HOST` in `.env`. Check that value is local before you run it.

## Explore further

[Detailed architecture](./ARCHITECTURE.md) · [Configuration and verification](./docs/DEVELOPMENT.md) · [Contributing](./AGENTS.md)

Part of [Clip Insights](https://github.com/Clip-Insights): [Chrome extension](https://github.com/Clip-Insights/chrome-extension) · [web app](https://github.com/Clip-Insights/web-app) · [public website](https://github.com/Clip-Insights/main-site).
