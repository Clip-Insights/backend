# Quota and subscription policy

Run `./scripts/verify` for the full isolated suite. To repeat these checks alone, run the following from the repository root.

```sh
./scripts/test-backend tests/invariants/test_quota_billing_i1.py tests/invariants/test_quota_soft_cap_i1.py tests/invariants/test_subscription_policy.py
```

The tests use synthetic users, a fixed clock, offline model and payment providers, and independent connections for the concurrent cases. They require no live checkout.

## Daily AI usage

The soft cap applies at admission. Requests admitted while a credit remains can finish concurrently. Each successful request records one event, so usage can exceed the limit. Subsequent requests receive HTTP 429 before generation until enough events leave the window. Provider failures and midstream disconnects before completion do not count.

The rolling 24-hour cutoff includes the boundary. An event still counts at exactly its timestamp plus 24 hours and leaves the window one microsecond later. Both reset fields name the boundary in UTC.

- The usage counter in `/api/plans/me/` reports the next decrease in usage.
- A 429 reports the boundary after which a credit is available. When the user has exceeded a limit through overlap or a downgrade, several events may need to expire first. A zero allowance has no time-based reset.

[Quota boundary and failure tests](../tests/invariants/test_quota_billing_i1.py) cover provider errors, disconnects, ledger failures and reduced limits. [Overlap tests](../tests/invariants/test_quota_soft_cap_i1.py) interleave chat streams and coordinate summary requests across two connections, then check charges and the next refusal.

## One active Paddle subscription per user

Checkout and webhook processing serialize on the user row. Checkout returns 409 with `subscription_active` while the subscription is active, trialing, paused or past due. Paused and past-due subscriptions can resume, so a new purchase stays blocked. Scheduled cancellation keeps this guard until cancellation takes effect. Plan access follows the separate entitlement expiry, including the two-day renewal grace period. If the mirror remains active after expiry, reconcile with Paddle before offering a new purchase.

Checkout returns a unique `checkout_id`. Until a subscription activates, a second attempt receives 409 with `checkout_pending`. Release a confirmed unpaid checkout by posting its ID to `/api/billing/checkout/release/` as the same user. A late close cannot release another attempt. An abandoned checkout expires after 30 minutes. Never release a completed or uncertain payment for automatic retry.

The guard coordinates application requests. An already issued Paddle overlay can outlive the local timeout. If a second subscription arrives while one is current, the backend records the conflicting event without replacing access. Investigate the warning in Paddle and reconcile duplicate charges manually. No automatic cancellation or refund occurs.

## Event ordering and rollout

[Paddle documents at-least-once delivery](https://developer.paddle.com/webhooks/about/how-webhooks-work/). After signature verification, the service records the event ID, user, subscription ID, occurrence time and whether it applied the event. It stores no raw webhook payload. The receipt and entitlement updates commit together. A repeated ID has no effect. Older events cannot supersede newer applied events. At equal timestamps only a cancellation for the same subscription can supersede an earlier state. Canceled subscriptions cannot reactivate. A replacement can take over after cancellation, and old subscription IDs cannot change it.

Pre-migration rows use their local update time until the first ordered event. Check provider history for delayed events during rollout. Active or trialing events missing a valid period end cannot grant permanent access. [Subscription policy tests](../tests/invariants/test_subscription_policy.py) exercise these guards, renewal replay, stale cancellation, simultaneous first delivery, and checkout races.

Apply the additive billing migration before enabling the new backend, then deploy the dashboard. Older dashboards can leave an abandoned checkout blocked until timeout. If reverting, keep both tables and their records. Reconcile Paddle state before resuming an older handler that lacks ordering protection.
