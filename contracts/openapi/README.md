# OpenAPI document and release baselines (K2)

| Path | What it is |
| --- | --- |
| `v1/openapi.json` | The OpenAPI 3.0 document generated from the code by drf-spectacular (`core/openapi.py`). Never edit it by hand. |
| `v1/coverage.json` | Every operation in the document: `modeled` (43 canonical operations with explicit response schemas, mapped to the K1 operation in `contracts/http/v1/` that records their real bodies), `aliases` (14 legacy routes routed to the same view as a modeled canonical operation), or `pending` (the two chat stream routes, whose contract is `contracts/chat/v1/`). |
| `releases/manifest.json` | The supported backend releases, each with its baseline document and SHA-256. |
| `releases/<id>.json` | The OpenAPI document of that release. |

## What the checks enforce

`tests/contracts/test_openapi.py` runs in the isolated suite (`./scripts/test-backend`, part of `./scripts/verify`):

1. `v1/openapi.json` equals a fresh generation. If it fails, run `./scripts/test-backend --export-openapi` and review the diff.
2. Every operation Django routes under `/api/` appears in the document and in exactly one of `modeled`, `aliases` (whose target must be modeled and have identical responses and request body), or `pending` in `coverage.json`. New operations must be modeled, aliased, or listed as pending.
3. Every recorded K1 body of a modeled operation (`success`, `null`, `extra_field`, `error`, `variants`) validates against its schema, and every synthetic `invalid_type` body is rejected. The K1 tests tie these bodies to real responses, so the schema cannot drift from what the server sends.
4. The document generated from the code under test has no error-level breaking change (pinned oasdiff 1.42.0, `oasdiff breaking --fail-on ERR`) against each release in the manifest. **A release promises only the operations its manifest entry lists in `operations`: those modeled or aliased in `coverage.json` when it was cut.** Generated stubs of operations that were still pending are not contracts, even after those operations are modeled. **The baselines and their `operations` are read from the base revision**, never from the change's own files: `./scripts/test-backend` copies `contracts/openapi/` from `CLIP_CONTRACT_BASE` (set in CI) or from the merge base with `origin/main`. Editing a serializer and regenerating the snapshot together still fails. If no base revision is available, this test fails; run `git fetch origin main`.
5. The rules themselves are tested: a removed required property, a changed primitive type and a response field that became nullable are each reported as errors; an additive response field is not.

Additive response fields pass: v1 clients ignore unknown fields (see the K1 `extra_field` samples).

## Making a breaking change

A breaking change to a supported release fails by design. Either keep the old shape alongside the new one (add the new field, migrate every client, remove the old field after the support window), or add a new versioned endpoint. Removing a release from `releases/manifest.json` needs its own reviewed change, and takes effect only after it merges.

## Adding a release

After a backend revision deploys, add its document as `releases/<id>.json` (copy `v1/openapi.json` from that revision), with its SHA-256 in the manifest and, in `operations`, the sorted keys of that revision's `modeled` and `aliases` in `v1/coverage.json`. The new baseline applies to changes based on a revision that includes it.

Schema decorators (`extend_schema`) and the envelope serializers in `core/api_schema.py` and the apps' `serializers.py` only describe bodies; they never render one.
