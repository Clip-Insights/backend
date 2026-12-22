# Pull request review

The required `Verify` job still controls the test result. The factory adds advisory evidence for a human reviewer. Neither report approves, merges, publishes, or changes branch protection.

## Write the PR

Use the [PR template](../../.github/pull_request_template.md). Link an issue with `#123`, `owner/repo#123` or its GitHub URL. Copy its acceptance criteria into the description. The reviewer reads those criteria and does not fetch the issue. Use one line per criterion. Check the box only after observing the behavior.

```markdown
## Acceptance criteria

- [x] Changing a workflow raises the risk level | scripts/factory/test_review.py
- [x] The report names the verification target | manual: compared the summary with the checkout SHA
```

Use a repository-relative test path without a line number. A reference to an existing test establishes that the file exists at the PR head. Confirm that the relevant assertion ran and inspect skipped tests. Manual observations always require confirmation. A blank template, missing test or unchecked criterion stays visible.

## Read the two reports

1. Open **Verify → Factory evidence** in Actions. Compare the base, head and verification target with the PR. A failure or a merge commit with unexpected parents is flagged. The job runs after the repository verifier, including on failure. Download the `factory-evidence-<attempt>` JSON artifact within 14 days for the full record. The checkout runs offline review tests without a model key. On the installation PR only, the summary identifies a preview using the proposed rules. Subsequent runs read the policy and reporter from the PR base.
2. Open **AI review** in Actions for the same PR head. Compare the base and description digest with the first report. Treat outdated, missing, skipped and **Unreviewed** results as missing evidence. A green workflow means the reporter ran. Read the findings and the assessment for each numbered criterion. A high-risk finding can increase review priority. A model response cannot lower the policy risk or override a failed check.
3. Send reproducible failures back to the author. On each push or description edit, use the new reports. Before merging, check compatibility and recovery. Existing approval rules remain in force.

Risk is high for changes to verification, deployments, contracts, dependencies, migrations, the sensitive paths in [policy.json](policy.json), unknown scope, or changes above 30 paths or 1,000 added and deleted lines. Both sides of a rename count. When every path matches the repository’s `test_path` pattern, product path rules alone do not raise risk above medium. Shared rules and size limits still apply. Small Markdown-only changes under `docs/` or to the top-level README or CONTRIBUTING file are low. Other changes are medium. These are starting thresholds. Confirm the actual effects, including sensitive behavior in unexpected paths.

## Run locally

From a clean clone with Git, Python 3.11+ and the base history available, save the proposed PR description outside the repository. Run the following from the repository root.

```sh
python3 -B -m unittest discover -s scripts/factory -p 'test_*.py'
python3 -B scripts/factory/review.py --base origin/main --head HEAD --body /tmp/pr.md --json /tmp/evidence.json
```

Only committed changes are compared. Omit `--body` to see what's missing. The local report deliberately leaves verification unconfirmed. Run `./scripts/verify` separately using the [repository setup instructions](../../docs/VALIDATION.md). The review tests use a temporary Git repository and fake API responses.

## Enable or stop model review

The [AI workflow](../../.github/workflows/ai-review.yml) takes effect on the default branch. A maintainer can opt in with a repository Actions variable `FACTORY_REVIEW_MODEL` containing an approved [Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs) model ID, and a dedicated, budgeted Actions secret `FACTORY_REVIEW_OPENAI_KEY`. Do not reuse application or deployment credentials. Clear the model variable to stop requests. Leave both unset to run the evidence checks without model calls.

Enabling this sends the repository name, PR title, numbered criteria with evidence, filenames and patches to the OpenAI Responses API. It uses one request per eligible event, `store: false`, no tools and at most 3,500 output tokens. PR edits and reruns can incur charges. The input filters catch common sensitive paths and credential patterns. They cannot guarantee secret detection. Only enable for code approved for that provider.

Only trusted default-branch code runs in the [pull_request_target](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target) job. Do not check out the candidate, install its dependencies, read its artifacts or execute generated output there. Forks, drafts, missing configuration, more than 60 files, inputs over 48,000 bytes, missing patches, stale revisions, refusals and invalid outputs require manual review. Raw patches and API responses stay out of the reports.

Keep this directory, the template and AI workflow in sync across the four repositories when changing shared behavior. Each repository owns its policy, verifier and tests. No sibling checkout is required.

## Governance and weekly metrics

[governance.json](governance.json) records the critical scenarios and their tests, active exceptions, intermittent tests, escaped incidents and the runbooks whose links must resolve. [metrics.py](metrics.py) validates it (`python3 -B scripts/factory/metrics.py validate`) pins the release approvers and the scenario inventory, and turns `gh api` workflow runs into the weekly review (`summarize`). Both are offline and use only the standard library. [test_metrics.py](test_metrics.py) runs with the other factory tests in `./scripts/verify` and in CI. See [docs/OPERATIONS.md](../../docs/OPERATIONS.md).

### Critical scenario mappings

`REQUIRED_TESTS` in [metrics.py](metrics.py) holds each repository's scenarios and the tests every scenario must list at least. `validate` compares them with [governance.json](governance.json) as exact text, so repointing, swapping or collapsing scenarios in the record fails. A scenario may list more tests. A new scenario needs an entry in `REQUIRED_TESTS` too, in all four repositories.

To rename, move or replace a required test:

1. Read the new test and confirm that it covers the scenario.
2. Change the reference in `REQUIRED_TESTS` and in `governance.json`, in the same PR. A reference is `path` or `path::test name`; for a Python method it is `path::Class::test_name`.
3. Copy `metrics.py`, `test_metrics.py` and this file to the other three repositories.
4. Run `./scripts/verify`.

Limits: the check establishes that a listed file or test name exists, not that it runs, passes or asserts the behavior. A skipped or emptied test still satisfies it, and so do extra assertions removed from a required file. Each repository validates only its own mapping, so nothing here detects drift between the four copies of `metrics.py`. A change to `metrics.py` and `governance.json` together can still weaken a mapping; human review is the control for that.
