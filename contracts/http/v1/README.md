# HTTP Contract Examples (`v1`)

Backend-owned, versioned request and response examples for the HTTP operations the dashboard (`web-app`), the site (`main-site`) and the extension (`chrome-extension`) depend on. They extend the chat stream bundle in `contracts/chat/v1/` and are the K1 input for the K2 schema checks and the K3 consumer adoption work.

Every identifier, e-mail address, token and date is synthetic. Never add customer data.

## Files

| File | Operations (`id`) |
| --- | --- |
| `profile.json` | `profile_get` |
| `email_login.json` | `email_login` |
| `public_catalog.json` | `plans_list`, `billing_catalog` |
| `my_plan_and_quota.json` | `plans_me`, `summary_create`, `chat_limit_refusal` |
| `files_and_sync.json` | `sync_status`, `sync_changes`, `sync_content`, `sync_push`, `sync_screenshot_upload_url`, `sync_screenshot_commit`, `sync_screenshot_image_url`, `files_list`, `files_upload`, `files_update`, `files_delete`, `folders_list`, `folders_create`, `folders_update`, `folders_delete` |
| `account.json` | `signup`, `profile_update`, `password_change`, `password_reset_request`, `password_reset_confirm`, `token_obtain`, `token_refresh`, `logout`, `google_login`, `email_verify`, `verification_resend`, `account_delete` |
| `billing.json` | `billing_subscription`, `billing_checkout`, `billing_checkout_release`, `billing_cancel`, `billing_webhook` |
| `library_tools.json` | `folder_files`, `file_move`, `files_search`, `storage_info` |
| `token_limit.json` | `token_limit` |
| `manifest.json` | Exact `bytes` and `sha256` of every file above, plus each file's operation ids |

## Operation record

Each file is `{contract, version, description, operations[]}`. An operation holds:

| Key | Meaning |
| --- | --- |
| `id` | Short, unique identifier. |
| `supported_versions` | Contract versions that include the operation (`["v1"]`). |
| `method` | HTTP method of the canonical route. |
| `routes` | `canonical` plus `legacy_aliases`; old paths stay because installed clients still call them. |
| `required_headers` | Headers a caller must send (`<access-token>` is a placeholder). |
| `success` | A real, recorded 2xx response (`status`, optional `request`, `body`, `semantics`). Non-JSON streaming endpoints whose 2xx stream lives in another contract bundle (only `chat_limit_refusal`, referencing `contracts/chat/v1/manifest.json`) set `response_kind: "error_envelope"` so `success`/`null`/`extra_field`/`invalid_type` validate the structured 429 refusal schema directly. |
| `error` | Named error cases (4xx, plus `partial_error` per-item rejections inside a 200 batch). |
| `null` | Nullable and empty states: a `null` field, an empty list, an omitted key, or a rejected `null` input. |
| `extra_field` | The `success` body plus additive unknown fields that a tolerant client must ignore. |
| `invalid_type` | Synthetic negative bodies, each with `violations` (`path`, `expected` predicate, `actual` type). They are never produced by the server. |
| `optional_success_keys` | Keys of `success` that a real response can omit (only `email_verify`, whose `null` sample omits `token`). Every other key is required. |
| `null_matches_success` | Set when an empty input gets the success body on purpose (only `verification_resend`, so the answer never reveals whether an account exists). |
| `response_kind: "no_content"` | The success is a 204 without a body (only `billing_checkout_release`), so there is no `extra_field` or `invalid_type`. |
| `variants` | Optional extra named samples (outcomes, zero limit, empty library, and so on). |

`semantics` states what the client may rely on; read it with the body. Samples may carry `clock`, `plan`, `throttle_rate` and `response_headers` as setup hints for the test that replays them.

### Placeholders

Values that are not deterministic are placeholders the tests normalise before comparing: `<jwt>` (login tokens), `<cursor>` (the opaque sync cursor, which the test also checks equals the fixed clock minus the 10 second settle window), `<access-token>` (header).

### Fixed synthetic values

- Clock: `2026-01-15T12:00:00+00:00`. Timestamps appear in **two valid UTC ISO-8601 forms**: Python `.isoformat()` produces `+00:00` (used in `/api/plans/me/` usage counters and 429 `resets_at` fields), while DRF `DateTimeField` in UTC produces `Z` (used in files and folders). Consumer parsers in K3 must accept both `+00:00` and `Z` offsets.
- Sync epoch base `1768474800000` ms (`2026-01-15T11:00:00Z`).
- User `00000000-0000-4000-8000-0000000000a1`, `contract.user@example.test`. Folders `…f1`/`…f2`/`…f3`, files `…e1`/`…e2`/`…e3`, note `…c1`, screenshots `…d1` (committed) and `…d2` (tombstone). The nil UUID `00000000-0000-0000-0000-000000000000` is the "no folder" id. Server-generated UUIDs in `files_upload` and `folders_create` are checked as valid UUIDs and normalized in tests to `…e3` / `…f3`.
- Plan limits are the seeded values applied explicitly by the tests, so an admin edit in production does not change the contract.

### Invalid-type predicates

`uuid-string`, `string`, `number`, `non-negative-integer`, `epoch-millis`, `boolean`, `iso-datetime-string`, `object`, `array`. A `violation.path` uses `a.b[0].c` (empty is the root); `actual` is `missing`, `null`, `string`, `number`, `boolean`, `array` or `object`.

## Verifying

```bash
./scripts/test-backend tests/contracts/test_http_contracts.py   # isolated container, never the hosted database
./scripts/verify                                                # the full required check
sha256sum contracts/http/v1/*.json                              # compare with manifest.json (not the manifest itself)
```

`tests/contracts/test_http_contracts.py` checks that:

1. every JSON file is registered in `manifest.json` with its exact size and SHA-256 digest;
2. every operation has the required metadata, resolvable canonical and legacy routes, and distinct `success`, `error`, `null`, `extra_field` and `invalid_type` samples;
3. the real Django/DRF views (with real serializers, in-memory providers and a pinned clock) render exactly the recorded `success`, `error`, `null` and variant samples, and each legacy alias renders the same body as its canonical route.

`tests/contracts/test_http_contracts_recorded.py` does the same for `account.json`, `billing.json`, `library_tools.json` and `token_limit.json`, and fails when a sample in those files is not compared with a real response.

After editing a fixture, regenerate the manifest entry (`bytes`, `sha256`) in the same commit. A digest change is a contract change and needs a reviewer who owns the affected clients.

## Contract notes the examples pin down

- Profile `id` is a UUID **string**. All consumers must type it as a string, never a number (aligned in `chrome-extension#24` and verified again in K3).
- Login: unverified accounts (whether `is_active=False` or `is_active=True, is_verified=False`) get `403` with `errors.non_field_errors[0]` ("Please verify your email before logging in."); wrong password and unknown email share one `401` ("Invalid Email or Password"). Errors from `UserRenderer` views are wrapped in `errors`; plain DRF views (`/api/plans/me/`, sync, files) use a bare `{"detail": …}` or `{"error": …}`.
  - **Tracked K3 consumer follow-up:** `chrome-extension` `login()` (`src/core/auth/session.ts`) currently reads `data.msg` on failure instead of `errors.non_field_errors[0]`; update it in K3 so extension users see the email-verification instruction.
- `/api/plans/me/` `usage.*.resets_at` is JSON `null` when nothing is counted; the quota `429` body **omits** `resets_at` when waiting does not help (a zero limit, `max_file_size`, `storage_limit`, or `sync_not_available`).
- Plan limit `429` (`code: limit_exceeded`, reason `daily_*_limit` / `max_file_size` / `storage_limit`, cta `upgrade` or `wait`) and throttling `429` (reason `rate_limited`, cta `wait`, `Retry-After` header) share one envelope and differ by `reason`.
- `/api/files/folders/` `GET` returns a bare JSON array; `/api/files/files/` `GET` returns `{"files": […]}`. Unfiled files use the nil UUID, never `null`, on both `GET` and `POST`. A `file_id`, `folder_id` or `number_of_files` that cannot be read is refused with 400. List order is not guaranteed for folders and for the billing catalog. Every file and folder verb (`GET`, `POST`, `PATCH`, `DELETE`) serves identical bodies on canonical `/api/files/...` and legacy `/api/userspace/...` routes.
- Account errors come in two shapes. Field and DRF errors are under `errors`; `google_login`, `email_verify` and `logout` refusals built by the view are a bare `{"error": …}`. `token_obtain` and `token_refresh` are simplejwt's own bodies without `errors`.
- `token_refresh` returns a rotated `refresh` token by default (`variants.rotated`). `success` is the same answer with rotation turned off. Clients accept both.
- `files_search` answers "no match" with a 404 and `message`, not an empty list. `folder_files` answers an empty folder with an empty list.
- `billing_subscription` sends `subscription: null` for a user who never subscribed. `billing_checkout` refuses with 409 and a `code`: `subscription_active` or `checkout_pending`.
- Sync timestamps are integer epoch milliseconds, not ISO strings. A stale push is HTTP 200 with `status: "stale"` and the winning `item`. `/api/sync/content/` omits tombstones and pending uploads; `/api/sync/screenshots/<id>/image-url/` returns 404 `not_found` for deleted or pending screenshots.

## Consumers (K2 and K3)

- **K2** generates and diffs the OpenAPI schema against these bodies: `success` and `null` must validate, `extra_field` must still validate (additive), and each `invalid_type` body must be rejected by the declared types.
- **K3** copies the files its client uses into its own `contracts/` with a lock record (source repository, immutable revision, digests from `manifest.json`), replays `success`, `null` and `extra_field` through its parser expecting acceptance, `invalid_type` expecting rejection, and asserts the user-facing outcome for each `error` sample.
- Supported versions: only `v1` exists. A breaking change needs a new `v2/` directory and a versioned endpoint; additive fields stay in `v1`.
