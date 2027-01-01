# Quota and subscription policy

Run `./scripts/verify` for the full isolated suite. To repeat these checks alone, run the following from the repository root.

```sh
./scripts/test-backend tests/invariants/test_quota_billing.py tests/invariants/test_quota_billing_i1.py \
  tests/invariants/test_quota_soft_cap_i1.py tests/invariants/test_paddle_event_order.py \
  tests/invariants/test_subscription_policy.py
```

The tests use synthetic users, a fixed clock, offline model and payment providers, and independent connections for the concurrent cases. They require no live checkout.

## Daily AI usage

The soft cap applies at admission. Requests admitted while a credit remains can finish concurrently. Each successful request records one event, so usage can exceed the limit. Subsequent requests receive HTTP 429 before generation until enough events leave the window. Provider failures and midstream disconnects before completion do not count.

A chat completes when the provider finishes successfully and Django has handed each answer frame to the server. An answer that reaches the output limit is complete: it ends with `[DONE]` and is charged. A premature provider EOF ends the stream with a provider error and no charge. A disconnect that reaches Django before completion cancels the stream, even after the last text chunk while the provider is still open. A failed usage write emits an accounting error without retry. The [wire contract](../contracts/chat/v1/README.md) requires the write before `[DONE]`, so receipt of that marker by the client cannot be a condition of the write.

**Cloud Run limitation.** [Google documents that HTTP/1.1 does not forward client disconnects to the container](https://docs.cloud.google.com/run/docs/troubleshooting). With the current Uvicorn server, a client may leave while the backend continues to completion and charges the request. The [socket tests](../videos/test_chat_asgi.py) cover disconnects visible to Uvicorn. Check the [deployed path](VALIDATION.md#chat-streaming) separately.

The rolling 24-hour cutoff includes the boundary. An event still counts at exactly its timestamp plus 24 hours and leaves the window one microsecond later. Both reset fields name the boundary in UTC.

- The usage counter in `/api/plans/me/` reports the next decrease in usage.
- A 429 reports the boundary after which a credit is available. When the user has exceeded a limit through overlap or a downgrade, several events may need to expire first. A zero allowance has no time-based reset.

[Quota boundary and failure tests](../tests/invariants/test_quota_billing.py) cover the cutoff, provider errors and the last credit. [Further cases](../tests/invariants/test_quota_billing_i1.py) cover disconnects, ledger failures and reduced limits. [Overlap tests](../tests/invariants/test_quota_soft_cap_i1.py) interleave chat streams and coordinate summary requests across two connections, then check charges and the next refusal.

## One active Paddle subscription per user

Checkout and webhook processing serialize on the user row. Checkout returns 409 with `subscription_active` while the subscription is active, trialing, paused or past due. Paused and past-due subscriptions can resume, so a new purchase stays blocked. Scheduled cancellation keeps this guard until cancellation takes effect. Plan access follows the separate entitlement expiry, including the two-day renewal grace period. A past-due subscription keeps access while Paddle retries the payment. A pause or cancellation ends it. If the mirror remains active after expiry, reconcile with Paddle before offering a new purchase.

Checkout returns a unique `checkout_id`. Until a subscription activates, a second attempt receives 409 with `checkout_pending`. Release a confirmed unpaid checkout by posting its ID to `/api/billing/checkout/release/` as the same user. A late close cannot release another attempt. An abandoned checkout expires after 30 minutes. Never release a completed or uncertain payment for automatic retry.

The guard coordinates application requests. An already issued Paddle overlay can outlive the local timeout. If a second subscription arrives while one is current, the backend records the conflicting event without replacing access. Investigate the warning in Paddle and reconcile duplicate charges manually. No automatic cancellation or refund occurs.

## Event ordering and rollout

[Paddle documents at-least-once delivery](https://developer.paddle.com/webhooks/about/how-webhooks-work/), in no guaranteed order. After signature verification, the service appends each `subscription.*` event to `billing.SubscriptionEvent`: event ID, user, subscription ID, occurrence time, status, price and plan, customer ID, period end and scheduled cancellation. It stores no raw payload. In the same transaction it recomputes access from all recorded events, so the result depends on which events arrived, not on their order.

1. **Per subscription:** a cancellation is final. Otherwise the event with the latest `occurred_at` decides, and the event ID settles equal timestamps.
2. **Per user:** the first subscription that is not canceled is current. A second one is recorded but does not replace access. It takes over when the first is canceled, whichever event arrives first.
3. **No change, no write:** a replay, an older event or a conflicting subscription leaves the entitlement, a requested cancellation and any newer checkout untouched.

An active, trialing or past-due event with an unknown price grants nothing, but stays recorded. Run `manage.py setup_billing`, then replay the event in Paddle to apply it. A cancellation or pause with an unknown price still applies. Active, trialing or past-due events without a valid period end are not recorded.

A subscription row written before the event table existed becomes a baseline event at its last local update. Older events cannot change that subscription, and older events of other subscriptions are ignored because the history before the baseline is unknown. Check provider history for delayed events during rollout.

[Event order tests](../tests/invariants/test_paddle_event_order.py) deliver every permutation of each scenario and then replay every event. [Subscription policy tests](../tests/invariants/test_subscription_policy.py) cover renewal replay, stale cancellation, simultaneous first delivery and checkout races.

Apply the additive billing migration before enabling the new backend, then deploy the dashboard. Older dashboards can leave an abandoned checkout blocked until timeout. If reverting, keep both tables and their records. Reconcile Paddle state before resuming an older handler that lacks ordering protection.
