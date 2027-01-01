# Backend architecture

The Clip Insights backend is a Python 3.13 application built with Django 6 and Django REST Framework. It serves the Chrome extension and web dashboard through a shared account model, document API, AI services, and plan system.

![Backend modules and request flow](./docs/diagrams/backend-architecture.svg)

[System architecture](https://github.com/Clip-Insights/.github/blob/main/docs/ARCHITECTURE.md) · [Local setup](./README.md) · [Contributor standards](./ENGINEERING.md)

## Module boundaries

| Module | Responsibility |
| --- | --- |
| `core` | Django settings, root URL routing, ASGI application, and health endpoint. |
| `account` | Email/password and Google sign-in, verification emails, password reset, JWT sessions, and logout. |
| `videos` | Structured summaries, key points, transcript budgets, and streamed video chat. |
| `files` | PDF upload, file and folder operations, search, and storage usage. |
| `plans` | Plan definitions, user entitlements, rolling usage windows, and request allowances. |
| `sync` | Paid-plan server copies of extension notes, screenshots, summaries, and key points. |
| `billing` | Purchase catalog, checkout configuration, subscription state, cancellation, and Paddle webhooks. |
| `analytics` | GA4 ingestion and administrative reporting. |
| `integrations` | Interfaces, provider implementations, configuration, and lazy provider resolution. |
| `utils` | Shared logging utilities. |

Requests enter through `core/urls.py`. DRF views validate input, apply authentication and plan checks, and call domain services. External service clients are resolved through `integrations/registry.py`.

### Where to put Django code

We use the [HackSoftware Django Styleguide](https://github.com/HackSoftware/Django-Styleguide) selectively. Start with the operation a reader needs to understand.

- **Views** handle HTTP. Parse the request, check permissions and map results to the response clients expect.
- **Serializers** validate input and format the data supplied by the view.
- **Selectors** handle database reads. Fetch related data once for the whole list. For example, `folder_stats_for` calculates counts and sizes for all folders before `FolderAPIView` passes them to `FolderSerializer`. In `files/selectors.py`, `file_search` scopes results to the owner before applying filters, ordering and limits. Pass the owner explicitly from the authenticated request.
- **Services** implement actions. `PATCH /api/files/files/` and `POST /api/files/move-file/` both call `file_update` in `files/services.py` after checking the destination. Uploads and renames share a naming rule but place the suffix differently. Uploading a duplicate produces `report (1).pdf`. Renaming to an existing name produces `report.pdf (1)`.

Keep simple field calculations on the model. Extract a function when it gives a rule a clear name or keeps callers from repeating it. Keep retries around database work only. For example, a retry after a PDF upload must never upload the object again.

## API surface

Paths below are relative to the backend base URL.

| Area | Routes | Access |
| --- | --- | --- |
| Service health | `GET /health/` | Public. |
| Accounts | `/api/account/` | Sign-up and sign-in are public; account operations require the relevant credentials. |
| Summary and key points | `POST /api/videos/summary/` | Authenticated, subject to plan allowance. |
| Video chat | `POST /api/videos/chat/` | Authenticated, subject to plan allowance. |
| Transcript budget | `GET /api/videos/tokenlimit/` | Public; resolves the caller's plan or guest plan. |
| Files and folders | `/api/files/` | Authenticated, scoped by user. |
| Plan catalog | `GET /api/plans/` | Public. |
| Plan and usage | `GET /api/plans/me/` | Authenticated. |
| Notes sync | `/api/sync/` (`status/`, `changes/`, `content/`, `push/`, `screenshots/…`) | Authenticated; writes require Pro or Premium. See [NOTES_SYNC.md](./docs/NOTES_SYNC.md). |
| Billing catalog | `GET /api/billing/catalog/` | Public. |
| Subscription and checkout | `/api/billing/subscription/`, `checkout/`, `cancel/` | Authenticated. |
| Paddle notifications | `POST /api/billing/webhook/` | Validated by webhook signature. |

The video and file APIs are also mounted at `/api/textutils/` and `/api/userspace/`. Their Django application labels are `textutils` and `userspace`; directory names are `videos` and `files`.

## Summary generation

The client supplies the video URL, transcript, and slice timing. `SummaryView` validates the request, resolves the user's plan, checks summary allowance, and bounds the transcript to the plan's token budget.

`videos/services/summarize.py` requests structured output through the selected LLM provider. A Pydantic `VideoSummary` contains `summary: str` and `keypoints: list[str]`. Both views in the extension use this single response. Each summary request generates a result from the supplied transcript; successful responses record one summary usage event.

## Video question answering

![Transcript indexing and retrieval for chat](./docs/diagrams/video-question-answering.svg)

`videos/services/chat.py` implements transcript retrieval and response streaming:

1. Accept the video URL, question, transcript, and conversation history.
2. Split usable transcript text into 800-character windows with 50-character overlap.
3. Resolve the embedding provider and vector store. The storage key combines embedding-model identity and video URL.
4. Index transcript chunks when that key has no stored vectors.
5. Embed the question and retrieve the three nearest chunks.
6. Return the database connection to the pool. Send the excerpts, question and up to three recent messages to the selected provider.
7. Yield each text chunk as a JSON string in an SSE `data:` event. After the provider finishes, record one usage event before sending `[DONE]`.

The system prompt is separate from the conversation messages. Retrieved excerpts are placed in the final user message by `build_chat_user_message`; prior turns retain their user/assistant roles.

When retrieval returns no usable result or a provider/store call fails, the service uses up to 4,000 characters of the supplied transcript as context. The LLM can also answer general questions; answers are not restricted to quotations from the video. Provider and accounting errors have distinct terminal frames in the [chat contract](contracts/chat/v1/README.md).

DRF runs authentication, permissions, throttling, validation and quota admission in the synchronous view. Under ASGI, Django runs that view in a request thread. The response uses the provider's native `achat_stream` iterator. A synchronous iterator here would make Django collect the entire response before sending it. WSGI and the synchronous API client still use `chat_stream`.

Django runs retrieval and accounting on the same request thread through `sync_to_async`. Fireworks and Gemini read the model response asynchronously, so cancellation can interrupt a pending read. The application requests the next chunk only after the previous send returns. If cancellation occurs during a send, `ChatStreamResponse` closes the suspended generator and its provider client. See [disconnect and billing semantics](docs/I1_QUOTA_BILLING_INVARIANTS.md#daily-ai-usage) for what Cloud Run reports.

The Cockroach vector-store adapter uses Django's database connection. Its `video_transcript_chunks` table stores content, chunk position, and vectors, with cosine-distance ordering for similarity search. Vector dimensions come from the embedding result.

## Accounts and sessions

`account.User` uses a UUID primary key and email as the login identifier. Email/password registration creates an inactive account and sends a verification link. Google sign-in validates a Google ID token through the OAuth provider.

DRF SimpleJWT issues access and refresh tokens. Access tokens last five minutes and refresh tokens last seven days. Each refresh blacklists the submitted token and returns a single-use replacement ([rollout](docs/RELEASE.md#jwt-refresh-token-rotation-and-installed-clients)). Logout blacklists every refresh token of the session. `POST /api/account/delete/` deletes an account after re-authentication (password, or a fresh Google sign-in for Google-only accounts) and is refused while a subscription is active; database records are removed in one transaction and storage objects through a retried deletion queue (see [NOTES_SYNC.md](./docs/NOTES_SYNC.md#account-deletion)). Clients manage access-token renewal and retry; authorization decisions remain on the backend. Django's built-in staff, superuser, and model-permission system controls administrative access.

## Plans and usage

`Plan` stores feature allowances, transcript budgets, note/screenshot caps, storage limits, per-file limits, and the `cloud_sync` feature flag. `UserPlan` assigns a plan and optional expiry to an account. Anonymous callers resolve to the guest plan; authenticated callers resolve to an active, unexpired entitlement or the free plan.

AI allowance is measured over a rolling 24-hour window using `UsageEvent` rows. The API returns used, limit, remaining, and reset time. A depleted allowance produces a structured HTTP 429 response with a reason and an upgrade or wait action. Note and screenshot caps are supplied by this API and applied in the extension, where that working data lives; the sync API enforces the same caps on items synced to the server.

## Documents and persistence

The `files` module stores PDF objects in AWS S3 and metadata in CockroachDB. Upload requests require authentication, a PDF content type, available account storage, and a permitted file size. File and folder queries are filtered by the requesting user.

Storage usage is the sum of saved file sizes and, while the plan includes cloud sync, synced screenshot sizes; the allowance comes from the user's effective plan. File deletion removes both the object and metadata. Folder deletion removes contained documents and reports partial failures when an object cannot be deleted.

| Data | Location |
| --- | --- |
| Accounts and verification state | CockroachDB. |
| Files, folders, and document metadata | CockroachDB. |
| PDF document objects | AWS S3. |
| Plans, usage events, and subscriptions | CockroachDB. |
| Retrieved transcript chunks and vectors | CockroachDB vector-store table. |
| Working notes and screenshots | Browser IndexedDB, managed by the extension. |
| Synced notes, summaries, key points, screenshot metadata (plans with `cloud_sync`) | CockroachDB (`sync` app). |
| Synced screenshot images | Private object-storage bucket, reached through presigned URLs. |

## Billing

The web app reads the plan and billing catalogs, requests checkout configuration, and opens Paddle checkout. Payment credentials and signature verification stay in the backend integration.

Verified `subscription.*` notifications update `billing.Subscription` and `plans.UserPlan` in a database transaction. Active or trialing subscriptions apply the mapped plan, with a two-day renewal grace period after the billing period. Other subscription states resolve the account to the free plan. Cancellation can be scheduled for the current period's end.

## Integration configuration

The registry maps service capabilities to provider classes and creates instances lazily. Protocols define the operations expected from each provider. Selection is controlled by environment variables, so domain services depend on capabilities rather than vendor clients.

| Capability | Selection | Purpose |
| --- | --- | --- |
| Language model | `LLM_PROVIDER` | Fireworks AI or Gemini; `noop` supports tests. |
| Embeddings | `EMBEDDING_PROVIDER` | Vector representation for transcript retrieval. |
| Vector store | `VECTORSTORE_PROVIDER` | CockroachDB or in-memory test store. |
| Document storage | `STORAGE_PROVIDER` | S3 upload and deletion. |
| Private storage | `PRIVATE_STORAGE_PROVIDER`, `PRIVATE_STORAGE_BUCKET_NAME` | Synced screenshots; presigned PUT/GET only. |
| Email | `EMAIL_PROVIDER` | SMTP, Resend, or console output. |
| OAuth | `OAUTH_PROVIDER` | Google ID-token verification. |
| Billing | `PAYMENT_PROVIDER` | Paddle or test provider. |
| Analytics | `ANALYTICS_PROVIDER` | GA4 or no-op provider. |

Model IDs, credentials, and tuning values are read from environment configuration. Fireworks and Gemini are selectable LLM providers; selecting Gemini is a configuration choice, not an automatic failover mechanism.

The extension reads captions through its platform adapter and supplies transcript text to chat and summary requests.

## Runtime and verification

The Docker build installs dependencies into a virtual environment, collects static assets, and packages the application with the database CA certificate. The container runs as a non-root user and starts Django's ASGI application through Granian, which accepts HTTP/1.1 and cleartext HTTP/2. Cloud Run supplies the listening port and connects over HTTP/2, so it can report a client that leaves; `/health/` returns a lightweight health response.

Configuration lives in `core/settings.py`; environment loading uses `python-dotenv`. The development settings include permissive CORS and host handling. Deployment settings and credentials should be reviewed for the target environment.

Tests use pytest and pytest-django. Provider doubles and an in-memory vector store isolate AI and payment calls. See the [README](./README.md) for setup and test commands.
