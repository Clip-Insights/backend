# I1 · Quota and billing invariants

Phase 6, I1 in the guardrails plan (section 7). This page maps each invariant to the test that covers it, records the cutoff and reset semantics the code has today, and lists the gaps that need a policy decision before anyone fixes them.

| File | Role | Collected by `./scripts/verify` |
| --- | --- | --- |
| [tests/invariants/test_quota_billing_i1.py](../tests/invariants/test_quota_billing_i1.py) | Passing verification of current, documented behavior | Yes |
| [tests/invariants/repro_quota_billing_i1.py](../tests/invariants/repro_quota_billing_i1.py) | Reproductions of gaps. Each test asserts a candidate invariant and fails today | No. The file name matches no `python_files` pattern |

```sh
./scripts/test-backend tests/invariants/test_quota_billing_i1.py    # 16 pass
./scripts/test-backend tests/invariants/repro_quota_billing_i1.py   # 6 fail, by design
```

Time-sensitive assertions use an explicit instant (`T0 = 2026-12-01T12:00:00Z`) with `frozen_clock`. That helper patches `django.utils.timezone.now`, `plans.services.now` and `sync.services.now`. Usage events are seeded at exact timestamps. Thread coordination uses events with bounded timeouts. Payment events are synthetic Paddle-shaped envelopes. They go through the real webhook view with the offline `noop` payment provider, so no test contacts Paddle or a model provider.

## Coverage map

| Plan risk | Already covered before I1 | Added in I1 (passing) | Gap reproduction |
| --- | --- | --- | --- |
| Rolling window | `plans/tests.py`: events 25 h old are not counted, `limit_resets_at(skip=1)` is computed with ±1 min tolerance, and `usage_summary` shape and window | `RollingWindowCutoffTests`: an event counts at +24 h − 1 µs and at exactly +24 h, and drops at +24 h + 1 µs. Both reset fields equal event + 24 h when the user is not over the limit. The user is blocked at `resets_at` and allowed 1 µs later. `LoweredLimitSurplusTests`: with limit 2 and 3 events, `/plans/me/` `resets_at` (next counter decrease) and the 429 `resets_at` (next credit) differ. Each is checked 1 µs after its instant through the services and the API | GAP-1 |
| Last credit race | None for AI limits. Storage races are in `tests/invariants/test_quota_concurrency.py` | None. No hard-cap policy exists to verify | GAP-2 (chat, single thread; summary, two DB connections) |
| Failed AI request | `videos/test_chat_contract.py`: provider error before and after a token gives `usage_delta` 0, and an accounting failure gives no `[DONE]` and no retry. `videos/tests.py`: a mocked `generate_summary` returning 500 is not charged | `FailedAIRequestChargingTests`: chat that fails before a token, then fails after a token, then succeeds records exactly 1 event. A failed chat or summary does not use up the last credit. A summary where the provider raises gives 500 and no charge, and a retry gives exactly 1. A ledger write failure gives 500 and nothing recorded. A client disconnect mid-stream is not charged (current behavior, see D4) | None |
| Duplicate payment delivery | None | `DuplicatePaymentDeliveryTests`: an identical activation envelope sent twice leaves the rows unchanged after the second delivery, with one `Subscription`, one `UserPlan` and the original `expires_at`. A cancellation replay is idempotent | Covered by GAP-3b when the replay follows a renewal |
| Delayed payment event | None | None | GAP-3a (activation, cancellation, then an older activation), GAP-3c (cancellation for a superseded subscription) |
| Activation and expiry | `billing/tests.py`: an approximate expiry falls back to free, and cancel reverts to free. `plans/tests.py`: expired and inactive plans fall back to free | `ActivationAndExpiryTests`: at period end − 1 µs, period end, `expires_at` − 1 µs, `expires_at` and `expires_at` + 1 µs, the effective plan, `/plans/me/` plan, limit and `cloud_sync`, the sync status mode and plan, and the checkout result agree. A scheduled cancellation keeps access until `subscription.canceled`, then downgrades at once. `trialing` grants access. `past_due`, `paused` and `canceled` downgrade at once | None |

## Semantics today

- **Window cutoff.** `usage_in_window` counts `created_at >= now - 24h`. An event still counts at exactly 24 hours and stops 1 µs later.
- **`/plans/me/` `usage.*.resets_at`.** The time `used` next decreases: the oldest counted event + 24 h.
- **429 `resets_at`.** The time the next credit becomes available: the oldest event after skipping `used - limit` surplus events, + 24 h. When the user is over a lowered limit, it is later than the `/plans/me/` value.
- **Entitlement expiry.** `get_plan_for` requires `expires_at > now`, so access ends at exactly `expires_at`. `expires_at` is `current_billing_period.ends_at + RENEWAL_GRACE` (2 days).
- **Charging.** Chat records usage once, after the provider finishes and before `[DONE]`. Summary records only on HTTP 200. Neither reserves a credit at admission.

## Gaps that need a decision

None of these was fixed. Fix each one in a separate reviewed change after the policy is chosen.

**GAP-1 · Is the reset instant inclusive?** `resets_at` is documented as the moment an allowance returns, but enforcement still blocks at exactly that instant. The gap is one microsecond, so the practical impact is negligible, but the contract is inconsistent. Options:
- Make the window exclusive (`created_at__gt`). The passing test `test_allowance_returns_one_microsecond_after_the_advertised_reset` and the `+24h` row of `test_event_counts_until_exactly_24h_...` would then flip.
- Keep the inclusive window and change the documentation instead.

**GAP-2 · Is a daily AI limit a hard cap?** The limit is checked at admission and charged on completion, with nothing reserved in between. Every request admitted while a credit remains gets charged, so concurrent requests can exceed the limit. The overshoot is bounded only by concurrency. If it is a hard cap:
- Decide what the loser gets. A 429 `daily_*_limit` before any provider call fits the existing client handling.
- Use an atomic reservation that is released when the provider fails, so the failed-request invariants above still hold.
- Do not hold a DB transaction open while the model streams. `utils/db.release_connection` already closes the connection before provider calls.

The repro tests assert `charged <= limit` and that the second request gets 429.

**GAP-3 · Payment event ordering and identity.** `PaddleWebhookView` passes only `event_type` and `data` to `apply_subscription_event`. The envelope's `event_id`, `notification_id` and `occurred_at` are dropped. `data.updated_at` and `data.id` reach the service, but neither is used for ordering. `Subscription` has one row per user, matched by user rather than by Paddle subscription id. Current results:
- a. Activation, then cancellation, then a delayed older activation leaves the user on Pro, and the mirror reads `active`.
- b. Redelivering the first-period event after a renewal moves `expires_at` back one period.
- c. A cancellation for an old subscription revokes a newer one. Checkout does not stop a second purchase, so this can happen.

To decide:
- The ordering rule. For example, last-writer-wins by `data.updated_at` or `occurred_at` per Paddle subscription id, with a stored `event_id` for deduplication. The alternative is to reconcile with Paddle's subscription API on every event.
- Whether one user may hold more than one subscription.

The synthetic envelopes already carry `event_id`, `notification_id`, `occurred_at` and `data.updated_at`, so fixes can use them. [Paddle’s webhook guide](https://developer.paddle.com/webhooks/about/how-webhooks-work/) recommends deduplication by `event_id` and ordering by `occurred_at`. The fixtures use a null billing period for paused and canceled subscriptions as specified in the [subscription reference](https://developer.paddle.com/api-reference/subscriptions/get-subscription/).

## Behavior pinned as current but not yet endorsed

- **D1 · Checkout is not gated on entitlement.** A user who already has Pro gets 200 from checkout for Pro. This is asserted in `ActivationAndExpiryTests._expect` and is related to GAP-3c.
- **D2 · `/api/billing/subscription/` can disagree with `/plans/me/`.** After `expires_at` passes with no further webhook, the mirror still says `active` while the effective plan is free. This is not asserted. Decide whether clients may show the mirror's status.
- **D3 · An active event with no `current_billing_period` never expires.** It produces `expires_at = None`, which means no expiry. This is an untested malformed-input case. Paddle documents a null period for paused and canceled subscriptions.
- **D4 · Client disconnect mid-stream is not charged.** This is asserted in `test_client_disconnect_mid_stream_is_not_charged_current_behavior`. The provider cost is still incurred. Decide whether that is intended.

## Not covered here

- K3 covers allowance and reset parsing in both clients. Full billing lifecycle tests across clients remain outstanding.
- How a plan-limit edit spreads through the 60-second in-process plan cache.
- Concurrent first delivery of a webhook for a new user, where `update_or_create` on a one-to-one field can raise and Paddle retries.
