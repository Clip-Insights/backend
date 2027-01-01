# Backend performance: cold start & request latency

Measured 2026-07-10 (local, warm disk — Cloud Run cold starts multiply the
import numbers by roughly 3-10x because startup CPU is throttled).

| Cost | Measured | Root cause |
|------|----------|-----------|
| ASGI import + `django.setup()` | 0.56 s | module imports (see below) |
| **First DB query** | **2.29 s** | TLS handshake + session setup to CockroachDB Cloud (eu-central-1) |
| Subsequent query, reused connection | 0.14 s | network RTT only |

## Fixes applied in code

1. **Pooled DB connections** — `OPTIONS["pool"]` + `CONN_HEALTH_CHECKS`
   (`core/settings.py`). Under ASGI each request runs in a new thread, so
   thread-local persistent connections (`CONN_MAX_AGE`) were never reused and
   every API call paid the ~1-2 s TLS handshake. Django's psycopg pool is
   shared across threads. The health check costs one empty round trip per
   request (connection checkout), far less than a handshake.
2. **Bytecode precompiled at build** (`Dockerfile` `compileall`) — with
   `PYTHONDONTWRITEBYTECODE=1` every cold start was re-compiling every module;
   now the image ships `.pyc` files.
3. **Plan lookups cached in-process for 60 s** (`plans/services.py`) — every
   gated endpoint was fetching the Plan row per request.
4. **`--interface asginl`** in `entrypoint.sh` skips the ASGI lifespan events, which Django does not support.

## Cloud Run settings (not code — set on the service)

- `--min-instances=1` — the only way to actually eliminate cold starts for the
  first user of the day. Everything else just shrinks them.
- `--cpu-boost` — doubles CPU during startup; directly cuts import time.
- **Deploy in `europe-west3/4`** (or wherever is closest to the CockroachDB
  cluster in AWS eu-central-1). Every ORM query pays the Cloud Run ↔ DB RTT;
  a cross-continent region turns 5 queries into a visible delay.
- Keep `--concurrency` high (80 default is fine) — the app is I/O bound.

## Where the remaining latency lives

Chat time to first text includes retrieval and the model's time to first token.
A new transcript may need document embeddings as well as a query embedding.
Under ASGI, Django reads the next provider chunk after the previous send
returns. This keeps a slow reader from building an unbounded queue in the
application. The summary endpoint returns one JSON response after generation.
See [chat streaming checks](VALIDATION.md#chat-streaming) for the socket
test and the Cloud Run deployment check.
