# Release evidence and recovery

How a merged revision becomes a Cloud Run release candidate, which checks run where, and how to recover. Confirmed release approvers (promotion and rollback): `@anaswaleedtahir` and `@zubayr-ahmad` (recorded 21 December 2026; verification contact `@zubayr-ahmad`, see [policy.json](../scripts/release/policy.json)). These checks do not deploy. The Cloud Build trigger does, after the [deploy gate](#deploy-gate). Check contacts are for triage and confer no deployment authority on their own.

## Which checks run where

[scripts/release/policy.json](../scripts/release/policy.json) lists every check with its trigger, kind and owner. Offline tests in `scripts/release/test_release.py` enforce the separation below and run in `./scripts/verify --fast`.

| Trigger | What runs | On failure |
| --- | --- | --- |
| Commit and push | prek hooks, `./scripts/verify` | Explain the rule and how to reproduce it. |
| Pull request | `backend-verify` (offline, no secrets) | Block merge. |
| Pull request | [Pull request checks](../.github/workflows/pr-checks.yml): `image-build`, `dependency-review` (network, no secrets) | Fix before merging. The ruleset does not require them. |
| Default branch | [Release candidate](../.github/workflows/release-candidate.yml) after `Verify` succeeds on a push to `main` | Hold promotion. |
| Scheduled | [Scheduled checks](../.github/workflows/scheduled.yml): dependency advisories, live `/health/` | The named owner triages. Provider incidents are separate from code regressions. Never blocks a merge. |
| Release | Image qualification, migration rehearsal from the previous release | Hold the release until verified or resolved by the release owner. |

Scheduled live qualification policy (confirmed 21 December 2026): use existing approved test accounts where configured, with **no paid calls**. Currently no test-account variables or secrets are configured in GitHub Actions, so authenticated and sandbox checks remain disabled until configured:

- `live-model-eval` (`@anaswaleedtahir`): disabled by release policy — no paid calls in scheduled qualification. Model wording never becomes a required assertion.
- `live-billing-sandbox` (`@abdullahdotnet`): approved only for an existing configured Paddle sandbox test account with no paid calls; currently unconfigured in GitHub Actions.
- `live-authenticated-smoke` (`@zubayr-ahmad`): approved for existing configured read-only test accounts with no paid calls; currently unconfigured in GitHub Actions.
- `randomized-order` (`@zubayr-ahmad`): needs a reviewed order-randomizing pytest plugin.

To enable one, record the inputs, set `enabled` to `true` in a reviewed PR, add its job to `scheduled.yml` with a timeout, and keep its credentials out of every pull request workflow. `python3 -B scripts/release/scheduled.py require <id>` exits 78 until all of that is true. `live-health` runs only when the repository variable `CLIP_LIVE_API_ORIGIN` is set to an origin listed in `policy.json` (currently `https://clipinsights-159611886407.europe-west1.run.app`). It sends at most three GET requests with a 10-second timeout.

## Release evidence

The release candidate workflow runs on the exact SHA of a successful `Verify` push run. It holds a read-only token and no deployment credentials.

1. `gate.py gate` refuses the SHA unless it is the current tip of `origin/main` and the latest `backend-verify` run from GitHub Actions on that SHA completed successfully. A re-run that failed after a success holds the release. Missing, pending, skipped or same-named checks from another app also hold it.
2. The image is built with `SOURCE_REVISION=<sha>`, which sets the `org.opencontainers.image.revision` label. The CockroachDB certificate download happens here, in release setup, and never in offline tests.
3. `qualify_image.py` runs the image with `--network none` and checks the revision label, non-root user and entrypoint, installed packages against `uv export --frozen --no-dev`, a parseable certificate at `/app/root.crt`, the absence of `.env` files, an h2c request to the started server and its exit on SIGTERM, and `manage.py check --deploy` under `DJANGO_ENV=production` with a fresh synthetic secret and an unresolvable database host.
4. `./scripts/test-backend --rehearse-migrations` upgrades an empty database from the previous release commit in [previous_release.json](../scripts/release/previous_release.json) to the candidate, then checks that the previous release's models still read and write ([migration rehearsal](UPGRADE_REHEARSAL.md)).
5. `gate.py evidence` writes `release-evidence.json`. It refuses mismatched SHAs, a failed or unidentified image, or a rehearsal that did not run on this commit from the previous release. The record holds the source SHA, required check run IDs, Python and uv pins, `uv.lock` and Dockerfile digests, contract tree digests, the image ID, the target and the previous known-good release.

Download `release-evidence-<sha>` from the workflow run. Promote only an image whose ID matches `artifact.image_id`.

## Production migrations

Merging to `main` deploys automatically, and no step applies migrations. [cloudbuild.yaml](../cloudbuild.yaml) defines the deploy: Build, Push, Wait for GitHub checks, Check migrations, Deploy. The migration check runs `python manage.py migrate --check --plan` from the new image, against production, in a read-only session. If a migration is unapplied or the database can't be reached, the build fails before Deploy and the current revision keeps serving. It never applies anything.

A release approver applies additive migrations **before** merging:

1. Check out the reviewed commit of the pull request, with a `.env` that points at production.
2. Run `uv run python manage.py migrate --plan` and confirm that it lists only the expected migrations.
3. Run `uv run python manage.py migrate <app> <migration>`, then merge.

If the check stops a deploy, the build log lists the missing migrations. Apply them the same way, then rerun the build for the merged commit:

```sh
gcloud builds triggers run 8e0ed1b2-35c5-4d32-989d-8363865b1749 --region=global --sha=<merged-sha>
```

## Deploy gate

`Wait for GitHub checks` runs [deploy_gate.py](../scripts/release/deploy_gate.py). It waits up to 25 minutes for the required checks in [policy.json](../scripts/release/policy.json) to pass on the merged commit, then confirms that the commit is still the tip of `main`. A failed check, a newer commit or an unreachable GitHub stops the deploy, and the current revision keeps serving. After fixing the cause, rerun the build with the command above.

The gates apply only while the trigger reads `cloudbuild.yaml` from the repository. Check it with:

```sh
gcloud builds triggers describe 8e0ed1b2-35c5-4d32-989d-8363865b1749 --region=global --format='value(filename)'   # cloudbuild.yaml
```

An empty answer means the steps are stored in the trigger instead, and changes to `cloudbuild.yaml` have no effect. Deploying by hand with `gcloud run` skips every gate. A rollback moves traffic and does not use this pipeline.

## Reproduce locally

```sh
python3 -B -m unittest discover -s scripts/release -p 'test_*.py'   # offline, no Docker or database
python3 -B scripts/release/scheduled.py describe                      # owners and status
python3 -B scripts/release/gate.py gate --sha <sha> --check-runs runs.json --out gate.json
python3 -B scripts/release/qualify_image.py <image> --sha <sha> --lock-export lock.txt --out image.json
```

`runs.json` is the body of `gh api repos/Clip-Insights/backend/commits/<sha>/check-runs`. Fetch `origin/main` first.

## Recovery drill

Cloud Run keeps earlier revisions. Rolling back moves traffic. It does not revert migrations or data.

```sh
gcloud run revisions list --service clipinsights --region europe-west1          # read-only
gcloud run services describe clipinsights --region europe-west1 --format='value(status.traffic)'
# Only an approved release owner (@anaswaleedtahir or @zubayr-ahmad), after deciding the previous image is compatible with the current schema:
gcloud run services update-traffic clipinsights --region europe-west1 --to-revisions <previous-revision>=100
```

The HTTP/2 setting moves with the revision. A later deploy needs more care: see [HTTP/2 to the container](#http2-to-the-container).

After moving traffic, check `/health/`, then one existing read and one write with the controlled account once `live-authenticated-smoke` exists. Migrations in this repository are additive. If a migration is not, the release owner must confirm that the previous image can run against the new schema before releasing. Restore data only through a rehearsed, authorized CockroachDB procedure. None exists yet.

Record each rehearsal here with the date, operator, revisions involved, commands run and the time to recover. **No rehearsal has been recorded.**

## Security rollout prerequisites

### Backend-first publish order and client contract pins

Publish and merge the backend commit to `main` **before** merging client PRs (`web-app`, `chrome-extension`, `main-site`) that pin its contracts:

1. Apply additive backend migrations in production (`uv run python manage.py migrate plans 0006_throttle_attempt` for shared security throttling) before merging to `main` (see [Production migrations](#production-migrations)).
2. Merge the backend PR to `main` and note the final commit SHA on `origin/main`.
3. If the backend PR is squashed or rebased on merge, re-run `node scripts/http-contract.mjs /path/to/backend <final-main-sha>` in `web-app`, `chrome-extension`, and `main-site` (if catalog contracts changed) so every `contracts/http/lock.json` pins the real commit SHA on `origin/main`. Never fabricate a SHA.

### JWT refresh-token rotation and installed clients

Access tokens last 5 minutes (`JWT_ACCESS_TOKEN_LIFETIME_MINUTES`). `JWT_ROTATE_REFRESH_TOKENS` and `JWT_BLACKLIST_AFTER_ROTATION` default to `True`. Each refresh returns a new refresh token, and a rotated token works once.

Each successful refresh immediately blacklists the submitted token, including the original sign-in token. Clients must save the replacement. Extension 4.1.0 and older ignore it and receive a 401 on the next refresh. Those users must update and sign in again. Other sessions remain active.

- **Lost responses.** If a client never receives the answer to a rotated token, its next refresh gets `401` and the user signs in again. There is no grace period for rotated tokens.
- **Old web app tabs.** Tabs still running a version from before 24 December 2026 do not store rotated tokens. One that shares a browser with an updated tab can sign that browser out once. Reloading the tab fixes it.

Before the release, check that the service does not override the defaults. This prints variable names only:

```sh
gcloud run services describe clipinsights --region europe-west1 --format='value(spec.template.spec.containers[0].env[].name)' | tr ';' '\n' | grep '^JWT_'
```

An old `JWT_ROTATE_REFRESH_TOKENS=False` or `JWT_BLACKLIST_AFTER_ROTATION=False` on the service keeps rotation off. Schedule the [token cleanup](#scheduled-expired-token-and-throttle-history-cleanup) first, because every refresh now adds a database row.

**Turning it off.** Set `JWT_ROTATE_REFRESH_TOKENS=False`, or route traffic to the previous revision. Both accept the rotated tokens that clients already hold, so nobody is signed out. Tokens that are already blacklisted stay blacklisted.

### Scheduled expired-token and throttle-history cleanup

Because `token_blacklist_outstandingtoken` (and cascaded `token_blacklist_blacklistedtoken`) and `plans_throttleattempt` grow over time, schedule periodic cleanup outside the web request path. This repository does not manage Cloud Scheduler / Cloud Run Jobs as IaC; configure a Cloud Run Job using the deployed backend image (alongside `cleanup_sync`) and trigger it daily via Cloud Scheduler:

```sh
# Dry-run verification
uv run python manage.py cleanup_expired_tokens --dry-run

# Production scheduled command (deletes expired rows in bounded batches for CockroachDB safety)
python manage.py cleanup_expired_tokens --batch-size 1000
```

Password change, password reset, and account deletion revoke only **unexpired** `OutstandingToken` rows via batched `bulk_create(..., ignore_conflicts=True)`, so running `cleanup_expired_tokens` daily keeps both revocation and storage bounded. (SimpleJWT's built-in `flushexpiredtokens` also exists, but `cleanup_expired_tokens` deletes in bounded batches and also prunes expired `ThrottleAttempt` rows.)

### HTTP/2 to the container

Cloud Run reports a client that leaves only over HTTP/2 ([Google's documentation](https://docs.cloud.google.com/run/docs/troubleshooting#client-disconnect)). Without that signal, a chat runs to the end and charges someone who already left. Two settings work as a pair:

- [entrypoint.sh](../entrypoint.sh) starts Granian with `--http auto`, which accepts HTTP/1.1 and cleartext HTTP/2 (h2c) on one port.
- [cloudbuild.yaml](../cloudbuild.yaml) deploys with `--use-http2`.

| Image | HTTP/2 setting | Result |
| --- | --- | --- |
| Granian | on | Correct |
| Granian | off | Works over HTTP/1.1, but people who leave are charged again |
| Uvicorn (older images) | on | **Every request fails** |

`./scripts/verify` fails when the pair is broken, and [qualify_image.py](../scripts/release/qualify_image.py) sends an h2c request to the built image. Neither proves what Cloud Run does, so try the release without public traffic first.

**Try it without public traffic.** A merge to `main` deploys to everyone unless traffic is pinned first. Only a release approver runs these steps.

```sh
SVC="clipinsights --region europe-west1"   # in zsh, use ${=SVC}
TEST_HOST=h2c---clipinsights-159611886407.europe-west1.run.app

# 1. Note the serving revision and whether ALLOWED_HOSTS is set, then pin traffic.
gcloud run services describe $SVC --format='value(status.traffic)'
gcloud run services describe $SVC --format='value(spec.template.spec.containers[0].env[].name)'
gcloud run services update-traffic $SVC --to-revisions <serving-revision>=100

# 2. Merge. The new revision gets no traffic. Then make a test revision that accepts its own address.
#    If ALLOWED_HOSTS was set, start from its current value instead of this default list.
gcloud run services update $SVC --no-traffic --tag h2c --update-env-vars \
  "^@^ALLOWED_HOSTS=clipinsights-159611886407.europe-west1.run.app,api.clipinsights.org,localhost,127.0.0.1,$TEST_HOST"
gcloud run revisions describe <test-revision> --region europe-west1 --format='value(spec.containers[0].ports[0].name)'   # h2c

# 3. Run the checks below against the address that gcloud printed for the tag. If it is not $TEST_HOST,
#    repeat step 2 with the printed host.

# 4. Remove the test address (or restore the earlier value), then send traffic to the newest revision.
gcloud run services update $SVC --no-traffic --remove-env-vars ALLOWED_HOSTS
gcloud run services update-traffic $SVC --remove-tags h2c
gcloud run services update-traffic $SVC --to-latest
```

The test revision uses the production database and providers, so use a controlled account and an approved budget. Check:

1. `/health/`, `/static/admin/css/base.css`, sign-in, and a PDF upload.
2. The four [chat streaming checks](VALIDATION.md#chat-streaming). Leave once before the first token and once midway, and confirm that neither adds a use. Then confirm that the provider request stopped.
3. After traffic moves, one Paddle notification replayed from the dashboard returns 200.

**Roll back.** The HTTP/2 setting belongs to each revision, so moving traffic restores the old server and its setting together:

```sh
gcloud run services update-traffic $SVC --to-revisions <previous-revision>=100
```

Traffic then stays pinned. Later deploys receive none until someone runs `--to-latest`.

New revisions copy the HTTP/2 setting from the newest one, even after a traffic rollback. Reverting the commit removes `--use-http2` from the build, but Cloud Run keeps the setting on and Uvicorn would fail every request. So:

- **Reverting in Git:** in the same pull request, put `- --no-use-http2` where `- --use-http2` was in `cloudbuild.yaml`.
- **Deploying an older image by hand:** `gcloud run services update $SVC --image <old-image> --no-use-http2`.

**Request size.** Cloud Run limits HTTP/1 request bodies to 32 MiB and [does not limit them over HTTP/2](https://docs.cloud.google.com/run/quotas). [core/asgi.py](../core/asgi.py) keeps the 32 MiB limit and answers 413. The Premium plan lists 50 MB per file, which was already out of reach behind Cloud Run's limit.

### Conservative HSTS ramp-up

Production defaults to `SECURE_HSTS_SECONDS=300`, `SECURE_HSTS_INCLUDE_SUBDOMAINS=False`, and `SECURE_HSTS_PRELOAD=False`. After verifying HTTPS and redirects on `api.clipinsights.org` and the Cloud Run service URL, ramp `SECURE_HSTS_SECONDS` gradually (`300` -> `86400` -> `2592000` -> `31536000`). Enable `SECURE_HSTS_INCLUDE_SUBDOMAINS=True` and `SECURE_HSTS_PRELOAD=True` only after confirming every subdomain under the served host permanently supports HTTPS.

### Cloud Run `ALLOWED_HOSTS`, health probes, and Paddle webhooks

Production `ALLOWED_HOSTS` defaults to a tight allowlist derived from committed repository configuration: `clipinsights-159611886407.europe-west1.run.app`, `api.clipinsights.org`, `localhost`, and `127.0.0.1` (never add wildcard `.run.app` or `*`). Production `CORS_ALLOWED_ORIGINS` defaults strictly to `https://app.clipinsights.org`, `https://clipinsights.org`, `https://www.clipinsights.org`, `https://www.youtube.com`, and the published Chrome Web Store extension origin `chrome-extension://ccgechmifoecebnimnccgahnoklklilj`. The deterministic unpacked development extension origin (`chrome-extension://afdfonkbhihjnemcdjpgeohjhpjginff`) is allowlisted only in non-production environments (`DJANGO_ENV=staging` / `DJANGO_ENV=development`) and is never included in production defaults.

**Historical GA service-account key status:** As recorded in [docs/VALIDATION.md](VALIDATION.md#verify-a-change-b2), the legacy untracked `analytics/clip-insights-459600-ee0c751a2ac3.json` key was confirmed revoked by the repository owner on 21 December 2026; runtime GA4 credentials (if enabled) must be mounted only via Google Cloud Secret Manager and `GOOGLE_APPLICATION_CREDENTIALS` (never committed to Git).

**Live external verification status (pending operator action before deploy):** Automated verification could not query live Cloud Run or Paddle dashboards because local `gcloud` credentials require interactive re-authentication (`gcloud auth login`) and Paddle dashboard access is external. Before deploying this revision, an authorized release owner must run these read-only checks and set explicit Cloud Run env vars if any additional exact host or origin is in use:

- **Cloud Run serving URLs & env vars:** `gcloud run services describe clipinsights --region europe-west1 --format='value(status.url,metadata.annotations)'` (and inspect non-secret `ALLOWED_HOSTS` / `CORS_ALLOWED_ORIGINS` env vars). If any client, monitor, or webhook still hits a legacy hash URL (`clipinsights-<hash>-ew.a.run.app`), add that exact hostname to `ALLOWED_HOSTS` (and `CSRF_TRUSTED_ORIGINS` if browser forms use it).
- **Cloud Run startup/liveness probes:** `gcloud run services describe clipinsights --region europe-west1 --format='yaml(spec.template.spec.containers[0].startupProbe,spec.template.spec.containers[0].livenessProbe)'`. Default TCP probes and the container `HEALTHCHECK` (`http://localhost:$PORT/health/`, exempt from `SECURE_SSL_REDIRECT`) work with the default allowlist; if a custom HTTP probe sends an internal IP `Host` header, set an explicit `Host` header on the probe rather than loosening `ALLOWED_HOSTS`.
- **Paddle webhook destination URLs:** Inspect both live (`vendors.paddle.com`) and sandbox (`sandbox-vendors.paddle.com`) Developer Tools -> Notifications -> Destinations and confirm each destination hostname is in `ALLOWED_HOSTS` and uses `https://` (`POST /api/billing/webhook/`).

### Password change/reset session and shared throttling

- `POST /api/account/change-password/` (`THROTTLE_PASSWORD_CHANGE`, default `5/hour`) and `POST /api/account/delete/` (`THROTTLE_ACCOUNT_DELETE`, default `5/hour`) use `DatabaseScopedUserThrottle` backed by `plans.ThrottleAttempt` in CockroachDB, enforcing limits consistently across all Cloud Run instances with zero additional Redis/Memcached infrastructure. Under heavy concurrent bursts, `run_in_atomic_with_retry` applies bounded full-jitter exponential backoff for CockroachDB `40001` serialization conflicts, and `DatabaseScopedUserThrottle` fails closed with a structured `429` (`Retry-After` set) if retry budget is exhausted rather than returning `500` (unrelated database errors still propagate). **External prerequisite:** apply the additive migration `plans/0006_throttle_attempt.py` before merging to `main`. High-frequency `sync_*` throttles remain cache-backed (`LocMemCache` per instance) to avoid extra database writes on sync polling unless a shared cache backend is configured later.
- Password change, password reset, account deletion, password-based login/token issuance (`UserLoginView`, `CoordinatedTokenObtainPairSerializer`), Google login, email verification, session logout (`UserLogoutView`), and refresh token validation/rotation (`CoordinatedTokenRefreshSerializer`) coordinate on the user's `account_user` row lock (`SELECT ... FOR UPDATE`, with an MVCC coordination touch) inside retryable atomic transactions. This strictly orders password revalidation, session-scoped logout (`sid` claim with legacy `jti` fallback across rotated successors without affecting unrelated sessions), and bulk credential revocation against concurrent login or refresh rotation across instances whether `JWT_BLACKLIST_AFTER_ROTATION` is off or on, with no additional schema migration beyond `plans/0006_throttle_attempt.py`. Already-issued stateless access tokens remain valid until their short expiry (5 minutes by default). Because `change-password` keeps its v1 `{"msg": ...}` response without returning new tokens, the calling session will also re-authenticate when its current access token expires.

### Repository security automation (external GitHub settings)

`.github/dependabot.yml` configures weekly version-update PRs for `uv`, `docker`, and `github-actions` (without custom labels until repository labels are created), and `.github/workflows/codeql.yml` runs Python CodeQL analysis. Read-only GitHub API inspection confirmed that repository-level **Dependabot security updates**, **Secret scanning**, and **Secret scanning push protection** are currently **disabled** on all four public repositories (`backend`, `web-app`, `chrome-extension`, `main-site`), and **Dependabot alerts** are also **disabled** on `main-site`. Enabling these requires a repository administrator in GitHub Settings -> Code security and analysis (never mutated automatically by agents).

## Open release risks

- **Deployment path.** On 21 December 2026 the global Cloud Build trigger in project `clipinsights-502012` built, pushed and deployed on main independently of GitHub verification. [cloudbuild.yaml](../cloudbuild.yaml) makes it wait for the required checks and refuse unapplied migrations. It does not wait for the release candidate workflow, and manual deploys are not gated. The local image ID alone cannot establish what Cloud Run serves.
- **Previous release.** On 22 December 2026 Cloud Run served `clipinsights-00055-fjp` at `56722a7` with 100% traffic at observation. The baseline records its registry digest. Recheck traffic and schema compatibility before selecting a rollback target.
- **Build inputs.** Python and uv versions are pinned. Base image tags and apt repositories can change. Always compare the final registry digest before routing traffic.
- **Production settings.** An isolated local arm64 build passed the deployment check at ERROR level on 21 December 2026 with 39 warnings. Review the schema warnings and Django settings for HSTS, HTTPS redirects, session cookies and CSRF cookies with the service owner before release.
