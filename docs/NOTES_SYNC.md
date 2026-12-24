# Notes sync for paid plans

**Status:** Phase A (backend) implemented on `feature/notes-sync`, including the owner's decisions on the review questions ([Review decisions](#review-decisions)). Phase B (extension) is proposed below.
**Date:** 2026-12-07

Today the extension keeps notes, screenshots, summaries and key points only in IndexedDB, and deletes them after five days. Paid users lose their work, and the local database grows heavy. This design adds server persistence for paid users. The extension stays local-first: it saves locally, shows the item at once, uploads in the background, and then treats local data as a cache.

## Decisions (fixed by the product owner)

1. Sync is for **paid plans only**: plans whose admin-editable `Plan.cloud_sync` flag is on, seeded for `pro` and `premium`. `guest` and `free` stay local-only.
2. Synced screenshots count toward the plan's **existing storage limit** (`storage_limit_mb`), shared with uploaded PDFs.
3. Conflicts are resolved by **last write wins** on a client-supplied `updated_at`. There is no merging.
4. Screenshot images live in **private object storage** and are reached only through short-lived presigned URLs. Clients upload bytes directly to the bucket; Django never proxies them.
5. **Deletes propagate** through tombstones.

## Contents

- [Data model](#data-model)
- [Access by plan](#access-by-plan)
- [Storage quota](#storage-quota)
- [Conflict rules](#conflict-rules)
- [Tombstones and retention](#tombstones-and-retention)
- [API contract](#api-contract)
- [Screenshot upload flow](#screenshot-upload-flow)
- [Incremental pull](#incremental-pull)
- [Downgrade: 90 days read-only](#downgrade-90-days-read-only)
- [Account deletion](#account-deletion)
- [Rate limits](#rate-limits)
- [Operations](#operations)
- [Phase B: extension](#phase-b-extension)
- [Review decisions](#review-decisions)

## Data model

New Django app `sync` (one app per domain, as in [ARCHITECTURE.md](../ARCHITECTURE.md#module-boundaries)). All three tables share these columns:

| Column | Purpose |
| --- | --- |
| `id` (UUID PK) | Server identity. Used only as the cursor tie-breaker. |
| `user` (FK, cascade) | Owner. Every query is scoped by it. |
| `platform` | `youtube` today; a choice list, so other platforms are additive. |
| `content_id` (≤512) | Platform content key. For YouTube this is the watch URL, the extension's `videoUrl`. |
| `client_updated_at` | The client clock of the last accepted write. This is the LWW clock. |
| `server_updated_at` | Set by the server on every change. This is the pull cursor, never the conflict clock. |
| `deleted_at` | Tombstone. Content is cleared when it is set. |

| Model | Identity | Extra fields |
| --- | --- | --- |
| `Note` | `(user, client_id)` unique; `client_id` is a client-generated UUID | `text`, `video_timestamp` (float seconds), `created_at` |
| `Screenshot` | `(user, client_id)` unique | `video_timestamp`, `width`, `height`, `created_at`, `content_type`, `size_bytes`, `storage_key`, `status` (`pending`/`committed`), `upload_expires_at` |
| `Insight` | `(user, platform, content_id, kind)` unique; `kind` is `summary` or `keypoints` | `text` (summary, or the stringified key-points list) |

Why the identities differ:

- Local IndexedDB ids are auto-increment integers per browser, so they collide across devices. The client generates a UUID per note or screenshot once and reuses it on every retry. This makes uploads idempotent.
- `client_id` is unique **per user**, not globally, and is never the primary key. Another user cannot collide with or probe someone else's ids.
- Summaries and key points are one per content per user. Two devices that both generate a summary for the same video must converge on one row, so their identity is the natural key. They have no `client_id`.

Indexes: `(user, server_updated_at, id)` on each table for the pull, and `(user, platform, content_id)` for per-video caps and re-hydration.

Two supporting tables:

| Model | Purpose |
| --- | --- |
| `SyncState` (one per user) | `read_only_since`: the start of the 90-day read-only clock after a user loses `cloud_sync`. See [Downgrade](#downgrade-90-days-read-only). |
| `ObjectDeletion` | Durable queue of storage objects to delete (`storage` = `private` for screenshots or `documents` for PDFs, `key`, `reason`, `attempts`, `last_error`). There is no FK, because the user may already be gone. |

## Access by plan

The server derives a **sync mode** from the effective plan (`plans.services.get_plan_for`) and the data already stored:

| Mode | When | Allowed |
| --- | --- | --- |
| `enabled` | The effective plan has `cloud_sync` (seeded: `pro`, `premium`) | Everything |
| `read_only` | No `cloud_sync`, but the user still has live synced items, for at most 90 days after losing `cloud_sync` | Pull, content, image URLs, **deletes** |
| `unavailable` | No `cloud_sync` and nothing stored (all `free` users who never paid, and read-only users after the 90 days) | Only `GET /api/sync/status/` |

- Gating reads `Plan.cloud_sync`, an admin-editable column like the other limits. It appears in the Plan admin and in `/api/plans/` and `/api/plans/me/`. Migration `plans/0005` adds it and turns it on for `pro` and `premium`.
- Guests are unauthenticated and get `401`, like every other gated view.
- Refusals reuse the structured error from `plans.services.LimitExceeded`. It is the same `429` shape as the PDF upload limits in `files/views.py`, so clients render it with existing code: `{"code": "limit_exceeded", "reason": "sync_not_available" | "sync_read_only", "message": "...", "cta": "upgrade"}`. Keeping 429 rather than 403 is a recorded decision.

## Storage quota

- `files.utils.storage_info` now reports `used_space = uploaded files + committed, non-deleted screenshot bytes`. Screenshot bytes count **only while the effective plan has `cloud_sync`**, so data retained read-only after a downgrade never blocks PDF uploads on Free. When the user re-upgrades, those bytes count again. `storage_info` also returns `file_space` and `screenshot_space` internally; the `/api/files/storage-info/` response shape is unchanged.
- Before an upload URL is issued, the declared `size_bytes` must fit in the remaining space minus the bytes **reserved by other pending uploads** (pending rows whose URL has not expired). Parallel requests therefore cannot oversubscribe the quota.
- At commit, the server reads the real object size (`HEAD`) and checks it again against committed usage. This check is authoritative. Rejected bytes are deleted and the reservation is released.
- Per-screenshot size cap: `min(5 MB, plan.max_file_size_mb)`. Screenshots are downscaled JPEGs, typically well under 500 KB.
- Text (notes, summaries, key points) does not count toward the quota.

**Server-side caps** use the existing plan columns:

| Cap | Enforced at | Counts |
| --- | --- | --- |
| `max_note_chars` | push, for every non-delete note write | `len(text)` |
| `max_notes_per_video` | push, when a note becomes live (create or revive) | live notes for `(platform, content_id)` |
| `max_screenshots_per_video` | upload URL request | committed plus unexpired pending screenshots for the content |

Two concurrent creates can each pass a per-video check and exceed a cap by one. This is accepted; the quota check is the one that protects cost.

## Conflict rules

Every write carries `updated_at` in client epoch milliseconds, the time of the user's change.

| Item | Rule |
| --- | --- |
| Note | Applied only if `updated_at` is **strictly newer** than the stored one. A newer write after a delete revives the note: an offline edit can bring back a note deleted on another device. This strict last-write-wins behaviour is an accepted decision. Content may not move to another `content_id` (`content_mismatch`). |
| Summary / key points | Same as notes, keyed by `(platform, content_id, kind)`. Regenerating after clearing must sync, so revival is expected. |
| Screenshot | Immutable after commit. The only change is a delete, which **always wins** whatever its clock, because there is no newer edit to lose. The tombstone is final: the same `client_id` cannot be uploaded again (`409 screenshot_deleted`). |

Outcomes per pushed item:

- `applied`: the write won.
- `unchanged`: the same write again (a retry). Nothing changed.
- `stale`: the server already has a newer or equal write. The response carries the server copy, and the client must replace its local copy with it.
- `rejected`: invalid or over a limit, with a `reason`.

Clock safety: `updated_at` more than 10 minutes ahead of the server clock is rejected. Otherwise a device with a wrong clock would win every future conflict. Equal timestamps keep the server copy.

## Tombstones and retention

- A delete sets `deleted_at` and clears content: note and insight text are emptied, and the screenshot object is queued in `ObjectDeletion` within the same transaction. The object is deleted right after commit; if that fails, `cleanup_sync` retries it. Tombstones appear in pulls with `"deleted": true`.
- A delete for an item the server never saw still stores a tombstone, so a delayed, older create for it loses.
- Tombstones are purged **90 days** after deletion (`TOMBSTONE_RETENTION`) by `cleanup_sync`. A client whose cursor is older than that gets `410 cursor_expired` and must resync from scratch. See [Incremental pull](#incremental-pull).

## API contract

Base path `/api/sync/`. Every endpoint requires a JWT (`Authorization: Bearer <access>`). Timestamps are integer **epoch milliseconds**, the unit the extension already stores. Identifiers are UUID strings.

| Method | Path | Mode needed | Purpose |
| --- | --- | --- | --- |
| GET | `status/` | any signed-in user | Sync mode, storage usage, per-video caps |
| GET | `changes/?since=<cursor>&limit=<1..500, default 200>` | read | Incremental pull, including tombstones |
| GET | `content/?platform=youtube&content_id=<url>` | read | All live items for one video, to re-hydrate an evicted cache |
| POST | `push/` | read (deletes) / enabled (writes) | Batch of up to 100 note, insight or screenshot-delete changes |
| POST | `screenshots/upload-url/` | enabled | Reserve quota; get a presigned PUT |
| POST | `screenshots/commit/` | enabled | Verify the uploaded object; publish the screenshot |
| GET | `screenshots/<client_id>/image-url/` | read | Fresh presigned GET for one screenshot |

### `GET status/`

```json
{
  "mode": "enabled",
  "plan": "pro",
  "read_only_since": null,
  "delete_after": null,
  "storage": {"used_space": 5243880, "screenshot_space": 1000, "allowed_space": 1073741824, "remaining_space": 1068497944},
  "limits": {"max_note_chars": 5000, "max_notes_per_video": 300, "max_screenshots_per_video": 100, "max_screenshot_bytes": 5242880}
}
```

In `read_only` mode, `read_only_since` and `delete_after` are ISO-8601 UTC times (`delete_after` = since + 90 days), so the clients can warn before the data goes. `screenshot_space` is then `0`, because retained bytes do not count.

### `POST push/`

Request:

```json
{
  "items": [
    {"type": "note", "client_id": "6f1c…", "platform": "youtube",
     "content_id": "https://www.youtube.com/watch?v=abc123",
     "text": "Key idea", "video_timestamp": 12.5,
     "created_at": 1765100000000, "updated_at": 1765100005000, "deleted": false},
    {"type": "summary", "content_id": "https://www.youtube.com/watch?v=abc123",
     "text": "…", "updated_at": 1765100006000},
    {"type": "keypoints", "content_id": "https://www.youtube.com/watch?v=abc123",
     "text": "[\"point one\",\"point two\"]", "updated_at": 1765100006000},
    {"type": "screenshot", "client_id": "9a2e…", "content_id": "https://www.youtube.com/watch?v=abc123",
     "updated_at": 1765100007000, "deleted": true}
  ]
}
```

- `platform` defaults to `youtube`.
- For notes, `created_at` defaults to `updated_at`. For a delete only the identity, `content_id` and `updated_at` matter.
- Screenshots can only be **deleted** through push. They are created through the upload flow.

Response `200`. Each item is reported separately, in request order:

```json
{
  "results": [
    {"type": "note", "client_id": "6f1c…", "content_id": "https://…", "status": "applied",
     "item": {"type": "note", "client_id": "6f1c…", "platform": "youtube", "content_id": "https://…",
              "updated_at": 1765100005000, "deleted": false, "text": "Key idea",
              "video_timestamp": 12.5, "created_at": 1765100000000}},
    {"type": "summary", "client_id": null, "content_id": "https://…", "status": "stale", "item": {"…": "server copy"}},
    {"type": "keypoints", "client_id": null, "content_id": "https://…", "status": "rejected",
     "reason": "invalid", "message": "The item failed validation.", "errors": {"updated_at": ["…"]}},
    {"type": "screenshot", "client_id": "9a2e…", "content_id": "https://…", "status": "applied",
     "item": {"type": "screenshot", "deleted": true, "image_url": null, "…": "…"}}
  ]
}
```

Per-item rejection reasons: `invalid` (with `errors`), `sync_read_only`, `note_too_long`, `notes_per_video_limit`, `content_mismatch`. A whole request is refused only for `401`, for `429 sync_not_available`, or for a malformed envelope (`400`: `items` missing, empty, or over 100).

### `POST screenshots/upload-url/`

```json
{"client_id": "9a2e…", "platform": "youtube", "content_id": "https://www.youtube.com/watch?v=abc123",
 "video_timestamp": 31.0, "width": 1280, "height": 720,
 "created_at": 1765100007000, "updated_at": 1765100007000,
 "content_type": "image/jpeg", "size_bytes": 184233}
```

`content_type` is one of `image/jpeg` (default), `image/png` or `image/webp`. `updated_at` defaults to `created_at`.

Response `200`:

```json
{
  "status": "upload_required",
  "screenshot": {"type": "screenshot", "client_id": "9a2e…", "status": "pending", "image_url": null, "…": "…"},
  "upload": {"method": "PUT", "url": "https://<private-bucket>/sync/<user>/screenshots/9a2e…?X-Amz-…",
             "headers": {"Content-Type": "image/jpeg"}, "expires_in": 600}
}
```

If the screenshot is already committed (a retry after a lost response), the endpoint returns `"status": "already_committed"` with `"upload": null`. A pending row gets a fresh URL, which overwrites the same key.

### `POST screenshots/commit/`

Request `{"client_id": "9a2e…"}`. Response `200`:

```json
{"status": "committed", "screenshot": {"type": "screenshot", "status": "committed", "size_bytes": 184233,
 "image_url": "https://…?X-Amz-Expires=900…", "…": "…"}}
```

A commit retry returns `"already_committed"`.

### `GET changes/`

See [Incremental pull](#incremental-pull).

```json
{"items": [{"type": "note", "…": "…"}, {"type": "screenshot", "image_url": "https://…", "…": "…"}],
 "next_cursor": "MjAyNi0xMi0wN1QxMTowNDo…", "has_more": false}
```

### `GET content/`

```json
{"items": [ /* live notes, committed screenshots (with image_url), summary, keypoints */ ]}
```

### `GET screenshots/<client_id>/image-url/`

```json
{"image_url": "https://…", "expires_in": 900}
```

### Error codes

| HTTP | Body `reason` | Endpoint(s) | Client action |
| --- | --- | --- | --- |
| 401 | DRF `detail` | all | Refresh the token or sign in |
| 429 | `sync_not_available` (`code: limit_exceeded`, `cta: upgrade`) | all but `status/` | Stay local-only; show the upgrade prompt |
| 429 | `rate_limited` (`cta: wait`, `resets_at`, `Retry-After` header) | all | Back off until `resets_at`; see [Rate limits](#rate-limits) |
| 429 | `sync_read_only` | `upload-url`, `commit` | Stop uploading; keep data local; show the read-only notice |
| 429 | `storage_limit` | `upload-url`, `commit` | Mark the item "not synced: storage full" |
| 429 | `max_file_size` | `upload-url` | Re-encode smaller or keep local |
| 429 | `screenshots_per_video_limit` | `upload-url` | Keep local; show the cap |
| 400 | DRF field errors | all POST, query params | Client bug: log it, do not retry |
| 400 | `invalid_cursor` (`code: sync_error`) | `changes/` | Drop the cursor; full resync |
| 410 | `cursor_expired` | `changes/` | Full resync (pull without `since`) |
| 404 | `not_found` | `commit`, `image-url` | Re-request the upload URL / drop the item |
| 409 | `upload_missing` | `commit` | PUT again (or request a new URL), then commit |
| 409 | `screenshot_deleted` | `upload-url`, `commit` | Delete locally |
| 409 | `content_mismatch` | `upload-url` | Client bug |
| 422 | `upload_size_mismatch` | `commit` | Request a new URL with the correct size |

## Screenshot upload flow

```
extension SW                     Django /api/sync/                 private bucket
    | POST screenshots/upload-url/ -->|                                  |
    |   (metadata, size_bytes)        | gate, caps, quota (+pending)     |
    |                                 | row: pending, expires in 10 min  |
    |<-- presigned PUT (10 min) ------|                                  |
    | PUT bytes, Content-Type ---------------------------------------->  |
    | POST screenshots/commit/ ------>| HEAD object -> real size ------->|
    |                                 | size <= declared, quota ok?      |
    |                                 | row: committed, enters feed      |
    |<-- screenshot + image_url ------|                                  |
```

- Object key: `sync/<user_id>/screenshots/<client_id>`. It is stable per screenshot, so retries overwrite instead of orphaning.
- The presigned PUT signs `Content-Type`. It cannot bound size, which is why commit checks it with `HEAD`.
- **Orphans.** An upload URL that is never committed leaves a pending row and possibly an object. Once `upload_expires_at` plus 1 hour has passed, `cleanup_sync` removes the row and queues the key in `ObjectDeletion`. Rejected commits delete the bytes and release their reservation at once. Every object delete goes through the queue, so a failed delete is retried on the next `cleanup_sync` run.

## Incremental pull

- The feed is a keyset scan over `(server_updated_at, id)`, merged across the three tables. The cursor is an opaque base64 of the last position. Clients store `next_cursor` and pass it as `since`.
- Pending (uncommitted) screenshots never appear. Tombstones do.
- `has_more: true`: call again immediately with `next_cursor`. Pages are exact, with no overlap.
- On the last page, `next_cursor` is held at least **10 seconds** (`FEED_SETTLE`) behind the server clock. A slower transaction can commit a row with an earlier `server_updated_at` after a pull has passed that point. Holding back makes the next pull see such rows. The cost is that items changed in the last 10 seconds can arrive twice. Applying an item is idempotent (LWW by `updated_at`), so clients just re-apply.
- A cursor older than 90 days (tombstone retention) returns `410 cursor_expired`. Do a full pull without `since`, then delete local **synced** items that were not returned.
- Screenshot items include a fresh `image_url` (15 minutes). Clients should download bytes lazily, when a screenshot is shown, and use `image-url/` when a URL has expired.

## Downgrade: 90 days read-only

A user who loses `cloud_sync` keeps their synced data **read-only for 90 days** (`READ_ONLY_RETENTION`); then it is deleted. This happens on a paid-to-free downgrade, when an entitlement expires, or when an admin turns the flag off for their plan.

- **While read-only**, the user can pull, view, export and delete. New writes and uploads get `sync_read_only`. Retained screenshot bytes **do not count** toward `storage_info`, so they never block PDF uploads on Free.
- **The clock** is `SyncState.read_only_since`. It is reconciled by `sync.services.read_only_clock` at three points, so every way of losing `cloud_sync` is caught:
  1. **On every `UserPlan` save** (`sync/signals.py`). Paddle webhooks (`billing.services.apply_subscription_event`), admin edits and signups all save `UserPlan`, so plan changes start or clear the clock immediately.
  2. **On every sync request.** This catches anything not saved, for example an entitlement whose `expires_at` simply passed.
  3. **On the hourly `cleanup_sync` sweep.** This covers users who never come back after a lapse.
- **Clock start time.** If the cause is an expired entitlement, the clock starts at its `expires_at`. Otherwise it starts at the moment the change is noticed, which is at most the sweep interval late.
- **Re-upgrading** within the 90 days clears the clock (on the `UserPlan` save, the next request, or the sweep) and restores `enabled` with nothing lost. Before purging anything, the sweep re-resolves the user's plan. A user who is back on `cloud_sync` is therefore never purged, even if a stale clock is still stored.
- **If a read-only user deletes all their synced items**, the clock is cleared and the mode becomes `unavailable`.
- **After 90 days**, `cleanup_sync` deletes every synced row of the user, tombstones included, and queues their screenshot objects in `ObjectDeletion`. The user is then `unavailable`; their devices keep local copies as local-only items (see B2).

## Account deletion

`POST /api/account/delete/` deletes the caller's account and its data. Required checks:

| Check | Failure |
| --- | --- |
| JWT | `401` |
| No subscription that would keep billing. Refused when a `billing.Subscription` exists whose status is not `canceled` and that is not already scheduled to cancel at period end (`active`, `trialing`, `past_due`, `paused`). Checked first, so a client can show the message before asking for credentials. | `409 active_subscription`: "You have an active subscription. Cancel it first (Account > Billing), then delete your account." |
| Re-authentication: accounts with a usable password send `password` | `400 credentials_required` (missing), `403 reauthentication_failed` (wrong) |
| Re-authentication: **Google-only accounts** (unusable password) send `google_id_token` from a **new** Google sign-in | `400 credentials_required`, `403 reauthentication_failed` (invalid token, or another Google account), `403 reauthentication_stale` (issued more than 10 minutes ago), `503 google_unavailable` |
| Rate limit `account_delete` (5/hour per user; this also bounds password guessing with a stolen access token) | `429 rate_limited` |

The subscription and password checks run again on the locked user row inside the deletion transaction, and on each retry. A subscription that became active, or a password that changed, after the first check refuses the deletion with the same errors. A Google-only account that got a password in between is refused with `400 credentials_required`.

Request and response:

```http
POST /api/account/delete/
Authorization: Bearer <access>

{"password": "…"}            // or, for Google-only accounts: {"google_id_token": "<fresh Google ID token>"}
```

```json
200 {"status": "deleted", "msg": "Your account and its data were deleted."}
409 {"code": "account_deletion_refused", "reason": "active_subscription", "message": "…"}
```

**Google-only re-authentication.**
- The client runs Google sign-in again (the web app's Google button, or the extension's Google flow) and sends the resulting ID token. The backend verifies it with the existing `GoogleOAuthVerifier`: signature, audience = our client ids, and expiry.
- The token's email must equal the account email, case-insensitively.
- Its `iat` must be at most 10 minutes old (`GOOGLE_REAUTH_MAX_AGE`), so a token captured earlier cannot be replayed.
- The long-lived JWT alone is never enough.
- Accounts that have a usable password must use the password. A Google token is not accepted in its place.

**What is deleted**, in one transaction:
1. All outstanding refresh tokens are blacklisted first. Their link to the user is `SET_NULL`, so without this they would survive.
2. The user row is deleted, which cascades: `UserPlan`, `UsageEvent`, `billing.Subscription`, and the sync `Note` / `Screenshot` / `Insight` / `SyncState` rows.
3. `pre_delete` signals remove what does not cascade:
   - `files.File` and `files.Folder`, matched on `user_id`, because they have no FK.
   - Queue entries for every PDF object (`documents` storage) and every screenshot object (`private` storage).

The objects are deleted right after commit; failures stay queued and `cleanup_sync` retries them, so a storage outage never blocks the deletion. The same signals run when an admin deletes a user. Paddle keeps its own customer record; a later webhook for the deleted user is logged and skipped, as before.

## Rate limits

Per-user DRF throttling (`plans/throttling.py`, `ScopedUserThrottle`) with rates in `settings.API_THROTTLE_RATES`. Each rate can be overridden from the environment:

| Scope | Endpoints | Default | Env override |
| --- | --- | --- | --- |
| `sync_read` | `status/`, `changes/`, `content/`, `screenshots/<id>/image-url/` | 120/min | `THROTTLE_SYNC_READ` |
| `sync_push` | `push/` (up to 100 items each) | 60/min | `THROTTLE_SYNC_PUSH` |
| `sync_upload` | `screenshots/upload-url/` | 30/min | `THROTTLE_SYNC_UPLOAD` |
| `sync_commit` | `screenshots/commit/` | 30/min | `THROTTLE_SYNC_COMMIT` |
| `account_delete` | `/api/account/delete/` | 5/hour | `THROTTLE_ACCOUNT_DELETE` |

- When a limit is hit, the response is the standard structured 429: `{"code": "limit_exceeded", "reason": "rate_limited", "message": "Too many requests. Try again in N seconds.", "cta": "wait", "resets_at": "…"}`, plus a `Retry-After` header.
- Counters use Django's cache. No `CACHES` is configured, so that is the per-process local-memory cache, and on several Cloud Run instances the effective limit is per instance. Configure a shared cache (for example Django's database cache table or Redis) if exact limits matter.

## Operations

| Item | Detail |
| --- | --- |
| New env | `PRIVATE_STORAGE_BUCKET_NAME` (required for sync uploads). Optional: `PRIVATE_STORAGE_ACCESS_KEY_ID` + `PRIVATE_STORAGE_SECRET_ACCESS_KEY` (a key scoped to the private bucket; both or neither, falling back to the document storage key), `PRIVATE_STORAGE_PROVIDER` (defaults to `STORAGE_PROVIDER`), and `THROTTLE_*` (see [Rate limits](#rate-limits)). Endpoint and region are shared with the document storage (`STORAGE_*`). |
| Why a separate bucket | PDF uploads return public URLs, so the document bucket cannot be assumed private. `PrivateS3Storage` refuses to start without its own bucket rather than fall back. |
| Migrations | `sync/0001_initial` and `sync/0002` (new tables only); `plans/0005` adds `Plan.cloud_sync` and sets it for `pro` and `premium`. |
| Scheduled job | `uv run python manage.py cleanup_sync` hourly (Cloud Scheduler / Cloud Run job). It removes abandoned uploads, runs the read-only sweep and purge, purges old tombstones, and drains the object-deletion queue. `--dry-run` prints counts. Rows in `ObjectDeletion` with growing `attempts` (visible in the admin) mean a storage problem. |
| Tests | `sync/tests.py`, `account/test_deletion.py` and `integrations/test_storage.py`. Storage is the in-memory provider (forced in `conftest.py`); S3 presigning is tested offline with `botocore.stub.Stubber`. |

**Recommended private bucket setup (Backblaze B2).** Verify the exact B2 field names against the B2 docs when applying these.
1. **Private bucket.** Create the bucket as `allPrivate`.
2. **Scoped application key.** Create a key restricted to that bucket with only `listFiles, readFiles, writeFiles, deleteFiles`. Set it as `PRIVATE_STORAGE_ACCESS_KEY_ID` / `PRIVATE_STORAGE_SECRET_ACCESS_KEY`. A leak of the document key then does not expose screenshots, and the reverse holds too.
3. **CORS.** Uploads and downloads made from the MV3 **service worker**, with the bucket host in `host_permissions`, are not subject to CORS. Anything done from a page or frame context needs a bucket CORS rule:
   - origin `chrome-extension://<extension id>`;
   - S3 operations PUT, GET and HEAD (B2: `s3_put`, `s3_get`, `s3_head`);
   - allowed header `content-type`;
   - exposed header `etag`;
   - a max age such as 3600 seconds.

   Add the web app origin only if it will display screenshots.
4. **Lifecycle.** B2 keeps file versions: an S3 delete hides a file, and an overwrite (a retried upload) keeps the old version. Set the lifecycle rule "keep only the last version" (`daysFromHidingToDeleting: 1`), so deleted and overwritten screenshot bytes are actually erased after about a day. Without it, deleted screenshots would keep using storage and stay recoverable. No rule is needed for abandoned uploads; `cleanup_sync` handles them.

## Phase B: extension

This outline is for review; nothing in the extension changes in Phase A.

**Prerequisite (first task of Phase B):** a spike that confirms whether Chrome partitions the storage of an extension-origin iframe embedded under `youtube.com`. Its result decides between option A in B1 and its fallback. The owner deferred it to the start of Phase B.

### B1. A new database in the extension origin

[ADR 0001](https://github.com/Clip-Insights/chrome-extension/blob/main/docs/adr/0001-indexeddb-schema-compatibility.md) freezes `YouTubeNotesDatabase` (opened from the content script, so in the `youtube.com` origin) and says new indexes or stores belong in a new database in the extension's own origin. Sync needs new indexes (`clientId`, `syncStatus`, `lastAccessedAt`), so Phase B creates `ClipInsightsDB` in the `chrome-extension://<id>` origin. A side benefit is that the **service worker can open the same database**, so uploads run without a YouTube tab and without copying Blobs between contexts.

Records gain `clientId` (UUID), `platform`, `contentId`, `updatedAt`, `syncStatus` (`local` | `pending` | `synced` | `error`), `syncError?`, `deleted` (a local tombstone until the server acknowledges it), `lastAccessedAt`, and for screenshots `blobEvicted`.

**How the panel (youtube.com content script) reaches that database.** `chrome.runtime` messaging is JSON-only, so Blobs cannot be sent through it. Options:

| Option | How | For | Against |
| --- | --- | --- | --- |
| **A. Extension-origin iframe + `MessageChannel`** (recommended) | The panel embeds a hidden `storage-frame.html` (a web-accessible resource). The content script and frame exchange a `MessagePort`; requests and Blobs travel by `postMessage`, which uses structured clone, so Blobs cost no copy or base64. | Blobs stay Blobs; the frame and the SW share one database; the panel keeps object-URL rendering. | One extra frame per YouTube tab (small). A web-accessible page can be framed by the page itself, so the frame must authenticate the port: the content script and frame each fetch a per-session nonce from the SW over `chrome.runtime` (which page scripts cannot call), and the frame ignores ports without it. Use `use_dynamic_url: true`. **Needs a spike:** confirm Chrome does not partition the frame's storage under the `youtube.com` top-level site (third-party storage partitioning; extensions with host permissions for the top site are reported exempt, but verify). |
| B. Offscreen document | `chrome.offscreen` creates a hidden extension page that owns the database. | Single owner. | Content scripts still reach it only through `chrome.runtime` (JSON), so the Blob problem stays. Only one offscreen document is allowed and it needs a declared reason. Not a fit. |
| C. SW owns the DB, Blobs as base64 or data URLs over messaging | Encode on every read and write. | Simplest wiring. | +33% size and main-thread encode/decode on every panel load: the slowness 4.0.6 removed. Rejected. |
| D. Keep Blobs in the youtube.com DB, metadata in the extension DB | Split storage. | No frame. | The SW cannot read the Blobs, so it cannot upload in the background, and two databases must be kept consistent. Rejected. |

If the partitioning spike fails, fall back to the SW owning the database and moving Blobs **only for upload and download** (the SW reads and writes IndexedDB itself), while the panel reads screenshots through a frame-free path: SW-returned presigned `image_url`s for synced items, plus a small local youtube.com cache for unsynced ones.

### B2. Outbox and background upload (service worker)

- Every local write sets `syncStatus = pending` for users in `enabled` mode, or `local` otherwise. It then pings the SW, which also wakes on `chrome.alarms` every few minutes and at startup.
- The SW drains the outbox:
  1. Notes, summaries and key points go in batches of up to 100 to `push/`.
  2. Each screenshot goes through `upload-url/`, then a `PUT` of the Blob, then `commit/`, with at most 2 at a time.
  3. Deletes are sent as tombstones.
- Results:
  - `applied` / `unchanged`: mark the item `synced`.
  - `stale`: overwrite the local copy with the returned server copy.
  - `rejected`: mark it `error` and show the reason (storage full, caps).
- Errors:
  - `sync_read_only` / `sync_not_available`: switch the mode, stop syncing, and keep items local.
  - In `read_only` mode, show `delete_after` from `status/` and offer export.
  - When the mode becomes `unavailable` after `read_only` (the 90 days passed), turn the remaining local copies into `local` items under the free retention. Their server copies are gone.
  - `rate_limited`: wait until `resets_at` (or `Retry-After`).
  - `401`: refresh the token and retry.
  - Network or 5xx: exponential backoff.
- MV3 workers can stop at any time, so every step is resumable from database state: a retried upload-url or commit is idempotent.
- Pull runs at startup, on the alarm and when a panel opens:
  1. Loop `changes/` until `has_more` is false.
  2. Apply each item by LWW on `updatedAt`.
  3. Apply tombstones as local deletes.
  4. Store screenshot metadata without the Blob, and download the Blob lazily on first display.

### B3. Eviction (cache behaviour)

- Only `synced` items can be evicted, never `pending` or `error`.
- A daily idle job (like today's retention job) evicts Blobs of synced screenshots not accessed for about 2 days (`blobEvicted = true`, metadata kept). It also evicts all items of content not opened for about 2 days.
- Opening a video whose items were evicted calls `content/` to re-hydrate them.
- The current 5-day retention stays for `local` items of guest and free users only. It must never delete a paid user's unsynced item.

### B4. Migration from the youtube.com database

- Only a `youtube.com` content script can read the old database. On load, the new content script copies records in batches through the frame port into `ClipInsightsDB`. It reads by cursor in key order and keeps a per-store high-water mark of copied ids in `chrome.storage.local`.
- Each copied record gets a fresh `clientId`, `updatedAt = createdAt`, and `syncStatus = pending` for paid users or `local` for others. Pre-4.0.6 data-URL screenshots are converted to Blobs.
- Tabs still running the old version keep writing to the old database until reloaded. The copy is therefore incremental, using the high-water mark, and repeats on each load. Copied records are deleted from the old database only after the new one confirms the write. The old schema is never upgraded, per ADR 0001.
- Ship migration and the new database first with sync disabled. Turn on sync in the following release.

### B5. Extension test plan

- Unit-test LWW apply, outbox state transitions and the eviction policy with Vitest.
- Extend the Playwright e2e suite with offline-then-online upload, two-profile conflict, delete propagation, downgrade to read-only, and migration from a seeded old database.

## Review decisions

The owner answered the Phase A review questions on 2026-12-07. The sections above reflect these answers.

1. **Downgrade.** Synced data stays **read-only for 90 days**, then `cleanup_sync` deletes it (rows and objects). While the user is not on a `cloud_sync` plan, their screenshot bytes do **not** count toward `storage_info`. Re-upgrading within 90 days restores writes with nothing lost. See [Downgrade](#downgrade-90-days-read-only) for how the clock is kept.
2. **"Not in your plan" stays HTTP 429** with the `limit_exceeded` shape, for consistency with the existing plan-limit handling in the clients.
3. **Gating uses an admin-editable `Plan.cloud_sync` flag** (default off; migration `plans/0005` turns it on for `pro` and `premium`). It is shown in the Plan admin and in the plan APIs. Gating and the quota rule both read it.
4. **Strict last-write-wins for notes is accepted:** an offline edit can revive a note deleted elsewhere. Screenshots remain delete-final.
5. **Tombstone retention of 90 days is accepted.**
6. **The owner creates the private B2 bucket.** An optional bucket-scoped key is supported (`PRIVATE_STORAGE_ACCESS_KEY_ID` / `PRIVATE_STORAGE_SECRET_ACCESS_KEY`, falling back to the document key). See the recommended setup under [Operations](#operations).
7. **Account deletion endpoint added** before launch: `POST /api/account/delete/`, with re-authentication and a refusal while a subscription is active. See [Account deletion](#account-deletion).
8. **Per-user rate limiting added** on the sync endpoints (and account deletion), with rates in settings. See [Rate limits](#rate-limits).
9. **Caps accepted:** 50,000 characters for summary and key-points text, and 5 MB per screenshot (or the plan's per-file limit, if lower).
10. **The iframe storage-partitioning spike is deferred** to the start of Phase B, as its prerequisite.
