## Issue

<!-- Link the ticket with #123, owner/repo#123 or a GitHub issue URL. -->

## What changed

<!-- Explain the user-visible outcome and why this change is needed. -->

## Acceptance criteria

<!-- One observable outcome per line. Use a test path relative to this repository.
- [x] A partial answer survives a disconnect | src/features/chat/useChat.test.ts
- [x] The previous answer remains readable | manual: disconnected after the first token and confirmed the text remained
-->
- [ ] <!-- Outcome --> | <!-- path to a test or manual: observation -->

## Before and after

<!-- For a fix, show the same request or regression test failing before and passing after.
For a performance change, include the benchmark command, workload, environment,
run count, metric, units and delta. Use identical conditions for both revisions.
For nonvisual work, show comparable test or command output. Redact sensitive
data. Use links reviewers can open. Explain any missing evidence. -->

- Scenario and steps:
- Before (base revision and evidence):
- After (tested revision and evidence):
- Observed difference:

## Verification

- [ ] Ran `./scripts/verify`
<!-- Include failed cases before the fix, skips and anything CI cannot verify. -->

## Compatibility

<!-- List affected API, storage or routing behavior, companion PRs and release order. Explain when there is no impact. -->

## Recovery

<!-- How can the release owner detect a failure and restore the previous behavior? -->

## Review checklist

<!-- Check an item once it is reviewed, or say under Compatibility or Recovery why it does not apply. These boxes are not acceptance evidence. -->
- [ ] Changed behavior: every acceptance criterion has a test that fails without this change, and `./scripts/verify` passed without new skips or retries ([validation](https://github.com/Clip-Insights/backend/blob/main/docs/VALIDATION.md))
- [ ] Contracts: chat, HTTP and OpenAPI changes are additive, `/api/textutils/` and `/api/userspace/` still work, and client pins are updated in companion PRs ([contracts](https://github.com/Clip-Insights/backend/blob/main/contracts/openapi/README.md))
- [ ] Migrations and storage: migrations are additive, the previous release runs on the new schema, and the migration rehearsal passed ([migration rehearsal](https://github.com/Clip-Insights/backend/blob/main/docs/UPGRADE_REHEARSAL.md))
- [ ] Quota and billing: usage is charged once and only after success ([I1 invariants](https://github.com/Clip-Insights/backend/blob/main/docs/I1_QUOTA_BILLING_INVARIANTS.md))
- [ ] User-facing states: errors, 401, 429 with reset times, partial streams and empty results stay readable by the extension, dashboard and site
- [ ] Rollback and recovery: the previous Cloud Run revision can serve traffic after this change, and the detection signal is named ([release](https://github.com/Clip-Insights/backend/blob/main/docs/RELEASE.md))
- [ ] Exceptions and incidents: any new exception, intermittent test or escaped incident is recorded with an owner and expiry ([operations](https://github.com/Clip-Insights/backend/blob/main/docs/OPERATIONS.md))
