# Chat Stream Contract (`v1`)

Versioned, literal UTF-8 SSE wire examples shared between `backend` and `chrome-extension`.

## Routes

- `/api/videos/chat/`
- `/api/textutils/chat/` (legacy alias kept for installed clients)

`Content-Type: text/event-stream`

## Wire framing

Each event is a `data: <payload>\n\n` frame:

- **Answer tokens:** JSON-encoded strings (e.g. `data: "Hi"\n\n`, `data: "\nworld"\n\n`) so newlines and literal error phrases survive SSE framing without being misclassified as control frames.
- **Success terminal frame:** `data: [DONE]\n\n` (emitted only after usage accounting succeeds)
- **Provider error frame (`emitted_current` since S3):** `data: Error: Something went wrong\n\n`
- **Accounting error frame (`emitted_current` since S3):** `data: Error: Could not record usage\n\n` (never preceded or followed by `[DONE]`)
- **Legacy error frame (`legacy_compat`, retained for client rollback/compatibility tests):** `data: Something went wrong\n\n`

## Rollout stages

1. **S1:** Froze the pre-S3 wire format (`legacy_error_*`), recorded the target S3 error format (`error_*`), and added view contract assertions across both routes.
2. **S2 (`chrome-extension`):** Pinned this bundle, accepted both `legacy_error_*` and `error_*` plus unexpected EOF (`truncated_eof.sse`), and kept quoted model text (`quoted_error_phrase.sse`) separate from errors.
3. **S3 (`backend`, current):** Switched `ChatView` to emit `Error:`-prefixed frames, moved `record_usage` ahead of `[DONE]` with a distinct accounting-failure path, and retained `legacy_error_*` as `legacy_compat` for client compatibility tests.

## Integrity

`manifest.json` records the exact byte size and SHA-256 digest of every `.sse` fixture. `videos/test_chat_contract.py` verifies all digests and asserts that every `emitted_current` fixture matches the actual bytes yielded by `ChatView`.

## Cross-repository replay

[Phase 2](https://github.com/Clip-Insights/backend/issues/72) adds two advisory
jobs for PRs touching chat, its dependencies or the compatibility workflow.
The ordinary required verifier still runs. The producer test covers both
routes in the isolated container. The consumer job checks out only the
candidate contract and runs [the extension harness](https://github.com/Clip-Insights/chrome-extension/pull/25)
at the exact revision in the workflow. The candidate supplies data only.

Reproduce from a clean backend checkout and a sibling extension clone with
full history at the pinned revision. Use each repository's pinned toolchain.

```sh
./scripts/test-backend videos/test_chat_contract.py
cd ../chrome-extension
npm ci --ignore-scripts --no-audit --no-fund
node scripts/chat-matrix.mjs run ../backend /tmp/chat-report.json
node scripts/chat-matrix.mjs check ../backend /tmp/chat-report.json
```

Read the producer result and the **Extension chat replay** summary together.
Check the PR head, test merge, manifest digest, client revisions and run attempt
in the 14-day JSON artifact. Missing, stale, incomplete and failed results need
investigation. Compare only reports from the current run. A reproducible
legacy text loss is a release warning even on a green run. Confirm which
clients are installed before a release decision. Review the extension changes
and its exact commit before moving the pin, including when a PR is squashed.
