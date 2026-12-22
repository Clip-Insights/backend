"""Offline L3 governance checks and weekly rollout metrics.

Standard library only. Reads local files and never touches the network or secrets.

    python3 -B scripts/factory/metrics.py validate [--today YYYY-MM-DD]
    python3 -B scripts/factory/metrics.py failed-runs --runs runs.json   # IDs whose jobs to fetch
    python3 -B scripts/factory/metrics.py summarize --runs runs.json [--jobs jobs.json] [--out metrics.json]

See docs/OPERATIONS.md for the weekly review and how to fetch the inputs with `gh api`.
"""

import argparse
import ast
import json
import math
import re
import statistics
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[2]
GOVERNANCE = Path(__file__).with_name("governance.json")
# Pinned here, so that a change to governance.json alone cannot replace who approves a release
# or drop a critical scenario. This file is identical in all four repositories.
RELEASE_APPROVERS = ("anaswaleedtahir", "zubayr-ahmad")
# The scenario inventory and the least each scenario must list, kept apart from governance.json
# so that editing the record alone cannot repoint a scenario at unrelated tests. A record may
# list more. To rename, move or replace a required test, change it here and in governance.json
# in one reviewed change, and copy this file to the other three repositories (README.md).
REQUIRED_TESTS = {
    "backend": {
        "Tests never reach a non-loopback database or network": (
            "core/test_isolation.py::test_refuses_a_database_host_that_is_not_loopback",
            "core/test_isolation.py::test_refuses_when_another_network_interface_exists",
            "core/test_isolation.py::test_direct_pytest_stops_before_any_connection",
        ),
        "Quota and billing invariants (I1)": (
            "tests/invariants/test_quota_billing.py",
            "tests/invariants/test_quota_billing_i1.py",
            "tests/invariants/test_paddle_event_order.py",
            "tests/invariants/test_quota_soft_cap_i1.py",
            "tests/invariants/test_quota_concurrency.py",
            "tests/invariants/test_subscription_policy.py",
        ),
        "Per-user ownership and account deletion": (
            "tests/invariants/test_ownership.py",
            "tests/invariants/test_deletion_retries.py",
            "account/test_deletion.py",
        ),
        "Chat stream wire format and usage accounting on both routes": (
            "videos/test_chat_contract.py::ChatStreamContractViewTests::test_emitted_current_fixtures_match_both_routes",
            "videos/test_chat_contract.py::ChatStreamContractViewTests::test_usage_is_recorded_after_provider_finishes_and_before_done",
        ),
        "HTTP and OpenAPI compatibility with released clients": (
            "tests/contracts/test_http_contracts.py",
            "tests/contracts/test_openapi.py::test_tracked_document_matches_generated_schema",
            "tests/contracts/test_openapi.py::test_candidate_is_compatible_with_every_supported_release",
        ),
        "Expand/contract migrations upgrade from the previous release (I3)": (
            "tests/test_migration_rehearsal.py::test_immutability_fails_on_edited_migration_and_names_the_file",
            "tests/invariants/test_schema_compatibility.py",
        ),
        "Vendor imports stay behind integrations/": (
            "tests/architecture/test_boundaries.py::VendorImportRuleTests::test_production_code_has_no_direct_vendor_sdk_imports",
        ),
        "Release gate refuses unverified SHAs and unqualified images": (
            "scripts/release/test_release.py::GateTests::test_refuses_missing_failed_pending_or_foreign_checks",
            "scripts/release/test_release.py::QualifyImageTests::test_each_defect_fails_its_own_check",
        ),
        "Paid-plan sync of notes and screenshots": (
            "sync/tests.py::GatingTests::test_free_user_without_data_is_refused_everywhere",
            "sync/tests.py::NotePushTests::test_last_write_wins",
            "sync/tests.py::ScreenshotUploadTests::test_full_upload_flow",
        ),
    },
    "web-app": {
        "Email and Google sign-in, 401 refresh, legacy token migration, auth guards, and password recovery": (
            "src/context/AuthContext.test.jsx::coalesces concurrent 401s into one refresh and retries each request once",
            "src/context/AuthContext.test.jsx::decrypts legacy tokens once, re-stores the refresh token in plain form and keeps the user signed in",
            "src/services/authService.test.js",
            "src/components/Auth/AuthGuard.test.jsx",
            "src/components/Auth/GoogleAuthButton.test.jsx",
            "src/pages/Signup/Signup.test.jsx",
            "src/pages/ResetPassword/Recovery.test.jsx",
        ),
        "Pro annual handoff preservation, explicit checkout confirmation, duplicate-checkout protection, and paused/past-due billing alignment": (
            "src/pages/Pricing/Handoff.test.jsx",
            "src/pages/Pricing/Pricing.test.jsx::prevents a second purchase for any plan while payment activation is pending",
            "src/pages/Login/PlanFlow.test.jsx",
            "src/hooks/usePlanActivation.test.jsx",
            "src/services/billingService.test.js",
            "src/services/paddle.test.js",
            "src/utils/planSelection.test.js",
        ),
        "File and folder CRUD, keyboard retry on failed delete, sidebar counts, storage usage, and AI allowance display": (
            "src/pages/Files/Files.test.jsx::keeps sidebar counts and storage unchanged on failure and updates both on keyboard retry",
            "src/pages/Folders/Folders.test.jsx",
            "src/services/fileService.test.js",
            "src/hooks/useLibrary.test.jsx",
            "src/context/AccountUsageContext.test.jsx",
            "src/components/Sidebar/Sidebar.test.jsx",
        ),
        "Pinned backend HTTP contracts, service-layer HTTP isolation, and production build environment guards": (
            "src/services/httpContracts.test.jsx",
            "src/services/httpContracts.typecheck.test.ts",
            "src/test/architecture.test.js",
            "src/config/buildEnv.test.js",
        ),
        "Real-browser Playwright verification of sign-in, library, error recovery, and layout against the built SPA": (
            "e2e/dashboard-files.spec.js::loads authenticated library, uploads, renames, moves, rejects quota 429, and recovers cleanly",
            "e2e/dashboard-files.spec.js::strict host isolation aborts and records unexpected external host requests",
        ),
        "Offline release qualification, sync-vercel promotion gate, read-only live probe classification, and factory governance": (
            "scripts/release.test.mjs",
            "scripts/factory/test_review.py",
            "scripts/factory/test_metrics.py",
        ),
    },
    "main-site": {
        "Anonymous plan and billing catalog validation, fallback on unavailable catalogs, and Pro annual dashboard handoff compatibility": (
            "lib/pricing.test.ts::does not substitute invented prices when the plan service fails",
            "lib/handoff.test.mjs",
        ),
        "Velite content schema parsing, article metadata, and frontmatter validation": (
            "lib/content.test.ts",
            "lib/article.test.ts",
            "lib/frontmatter.test.mjs",
        ),
        "Canonical URLs, legacy WordPress and policy redirects, and public site origin configuration": (
            "lib/redirects.test.ts",
            "lib/wp-redirects.test.mjs",
            "lib/seo.test.ts",
            "lib/site.test.ts",
        ),
        "Pure lib/ helpers stay free of runtime imports from #site/content, .velite, lib/content-index, and next/*": (
            "lib/architecture.test.ts",
        ),
        "Offline release qualification, read-only live probe classification, and factory governance": (
            "scripts/release.test.mjs",
            "scripts/factory/test_review.py",
            "scripts/factory/test_metrics.py",
        ),
    },
    "chrome-extension": {
        "Interrupted chat preserves partial text and reconciles usage": (
            "src/features/chat/useChat.test.ts::marks unexpected EOF as interrupted, preserves partial text, and reconciles usage",
            "src/core/api/sse.test.ts",
            "scripts/chat-matrix.test.mjs",
            "e2e/isolated/extension.spec.ts::3. failed chat stream renders partial answer and error visibly separate",
        ),
        "Chat and HTTP responses match the pinned backend contracts": (
            "src/core/api/client.test.ts",
            "src/core/api/contracts.test.ts",
        ),
        "Storage frame refuses ports that fail the nonce handshake": (
            "src/background/storageNonce.test.ts",
            "src/core/storage/protocol.test.ts::rejects a wrong, missing, short or differently typed nonce",
            "e2e/frame.spec.ts::a page script cannot talk to the storage frame",
        ),
        "Panel writes reach ClipInsightsDB in the extension origin": (
            "e2e/storage.spec.ts::panel writes land in ClipInsightsDB, readable by the service worker",
            "e2e/isolated/extension.spec.ts::1. note capture through the real UI lands in ClipInsightsDB visible to the service worker",
        ),
        "Legacy YouTubeNotesDatabase migration stays compatible": (
            "src/core/storage/legacy/mapping.test.ts",
            "e2e/migration.spec.ts::old notes, screenshots and insights move to ClipInsightsDB; a re-run is a no-op",
        ),
        "Outbox settles only when updatedAt still matches and never loses pending edits": (
            "src/background/sync/db.test.ts::rejects a stale update acknowledgement when revision B superseded A, and keeps B pending after reopen",
            "src/background/sync/db.test.ts::never overwrites or deletes a newer pending local edit when a stale server item or delete arrives",
            "src/background/sync/engine.test.ts",
            "src/background/sync/rules.test.ts",
        ),
        "Retention never deletes pending, error or synced records": ("src/core/storage/retention.test.ts",),
        "Tokens stay out of page-readable storage and expire safely": (
            "src/core/auth/tokens.test.ts",
            "src/core/auth/session.test.ts",
            "src/architecture.test.ts::rejects direct localStorage access in src/core/auth/** outside the approved migration file",
        ),
        "Plan limits and rolling usage windows": ("src/core/limits/limitService.test.ts",),
        "Packaged manifest keeps MV3 and the exact permissions": (
            "src/manifest.test.ts",
            "scripts/verify-artifact.test.mjs::fails when an extra host_permission is added",
        ),
        "Release gate refuses unverified SHAs and unqualified archives": ("scripts/release/release.test.mjs",),
    },
}
# How far ahead `expires` may be. Renewing needs a reviewed change each time.
MAX_DAYS = {"active_exceptions": 120, "intermittent_tests": 30}
TARGETS_STATUSES = ("establish_after_first_two_weeks", "established")
REQUIRED_RUNBOOKS = (
    "README.md",
    "AGENTS.md",
    "docs/DEVELOPMENT.md",
    "docs/VALIDATION.md",
    "docs/OPERATIONS.md",
    ".github/pull_request_template.md",
)
REQUIRED_RELEASE_RUNBOOKS = ("docs/RELEASE.md", "docs/RELEASE_AND_RECOVERY.md")
EXCEPTION_FIELDS = ("id", "owner", "reason", "issue", "expires", "replacement_coverage")
INTERMITTENT_FIELDS = ("test", "owner", "repro", "expires", "replacement_coverage")
INCIDENT_FIELDS = ("id", "date", "summary")
OWNER = re.compile(r"@[A-Za-z0-9][A-Za-z0-9-]*")
ISSUE = re.compile(r"[\w.-]+/[\w.-]+#\d+|https://github\.com/\S")
PYTHON_TEST_FILE = re.compile(r"(test_\w+|\w+_test|tests)\.py")
JS_TEST_FILE = re.compile(r".+\.(test|spec)\.[cm]?[jt]sx?")
JS_COMMENT = re.compile(r"^\s*(?://[^\n]*|/\*.*?\*/)", re.M | re.S)
JS_TEST = re.compile(r"\b(?:it|test)(?:\.(?!skip|todo|fixme|describe)\w+)*\s*[(`]")
FAILED = ("failure", "timed_out")
# [text](target) and ![alt](target), optionally followed by a "title".
INLINE_LINK = re.compile(r"!?\[(?:[^\]\\]|\\.)*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
REFERENCE_LINK = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*<?(\S+?)>?(?:\s+.*)?$", re.M)
FENCE = re.compile(r"^(\s{0,3})(`{3,}|~{3,}).*?^\1\2[`~]*\s*$", re.M | re.S)
INLINE_CODE = re.compile(r"(`+)(?:(?!\1).)+?\1", re.S)


# --------------------------------------------------------------------------- validate


def _parse_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError
    return date.fromisoformat(value)


def _inside(root, relative):
    """Resolve a repository-relative path, refusing anything outside the root."""
    target = (root / relative).resolve()
    if target != root and root not in target.parents:
        return None
    return target


def _is_text(value):
    return isinstance(value, str) and bool(value.strip())


def _split_test(reference):
    """`path/test_x.py::Case::name` and `e2e/a.spec.ts -g "name"` give the file and the test name."""
    path, separator, name = reference.partition("::")
    if separator:
        return path, name
    match = re.fullmatch(r"""(\S+)\s+-g\s+(["'])(.+)\2""", reference)
    return (match[1], match[3]) if match else (reference.split(" ", 1)[0], "")


def _python_tests(source):
    """`test_x` and `Case::test_x` for every test function in the file."""
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    names = set()
    for node in ast.parse(source).body:
        if isinstance(node, functions):
            names.add(node.name)
        elif isinstance(node, ast.ClassDef):
            names.update(f"{node.name}::{item.name}" for item in node.body if isinstance(item, functions))
    return {name for name in names if name.rpartition("::")[2].startswith("test")}


def _test_problem(root, reference, needs_name):
    """Why `reference` is not a test of this repository, or None if it is one."""
    if not _is_text(reference):
        return "must be text naming a test."
    path, name = _split_test(reference.strip())
    if needs_name and not name:
        return f"{reference!r} must name a test in the file: path::test_name, or path -g \"title\"."
    target = _inside(root, path)
    if target is None or not target.is_file():
        return f"{reference!r} does not exist."
    source = target.read_text(encoding="utf-8", errors="replace")
    if PYTHON_TEST_FILE.fullmatch(target.name):
        try:
            tests = _python_tests(source)
        except (SyntaxError, ValueError):
            tests = set()
        found = name.split("[", 1)[0] in tests
    elif JS_TEST_FILE.fullmatch(target.name):
        source = JS_COMMENT.sub("", source)
        tests = JS_TEST.search(source)
        # The title follows `it(` or `test(`, or the table of `it.each([...])(`.
        title = rf"""(?:\b(?:it|test)(?:\.(?!describe)\w+)*|\))\s*\(\s*(["'`]){re.escape(name)}\1"""
        found = re.search(title, source)
    else:
        return f"{reference!r} is not a test file."
    if not tests:
        return f"{reference!r} contains no test."
    if name and not found:
        return f"{path!r} has no test named {name!r}."
    return None


def _check_records(records, label, fields, today, errors):
    """Check the fields every record of a list needs. Return the records that are objects, with their names."""
    if not isinstance(records, list):
        errors.append(f"{label} must be a list.")
        return []
    checked, seen, latest = [], set(), None
    if label in MAX_DAYS:
        latest = today + timedelta(days=MAX_DAYS[label])
    for index, record in enumerate(records):
        name = f"{label}[{index}]"
        if not isinstance(record, dict):
            errors.append(f"{name} must be an object.")
            continue
        key = record.get("id") or record.get("test")
        name = f"{label} {key!r}" if isinstance(key, str) and key else name
        checked.append((name, record))
        for field in fields:
            if not _is_text(record.get(field)):
                errors.append(f"{name} needs a non-empty {field}.")
        if _is_text(key):
            if key in seen:
                errors.append(f"{name} is listed twice.")
            seen.add(key)
        if "owner" in fields and _is_text(record.get("owner")) and not OWNER.fullmatch(record["owner"]):
            errors.append(f"{name} owner must be a GitHub login with '@'.")
        if "issue" in fields and _is_text(record.get("issue")) and not ISSUE.match(record["issue"]):
            errors.append(f"{name} issue must start with owner/repository#number or a GitHub URL.")
        for field in ("expires", "date"):
            if field not in fields or not _is_text(record.get(field)):
                continue
            try:
                value = _parse_date(record[field])
            except ValueError:
                errors.append(f"{name} {field} must be YYYY-MM-DD, got {record[field]!r}.")
                continue
            if field == "date" and value > today:
                errors.append(f"{name} date {value.isoformat()} is in the future.")
            elif field == "expires" and value < today:
                errors.append(f"{name} expired on {value.isoformat()}. Renew it in review or remove it.")
            elif field == "expires" and latest and value > latest:
                errors.append(f"{name} expires more than {MAX_DAYS[label]} days ahead. The latest date is {latest.isoformat()}.")
    return checked


def strip_code(text):
    """Blank out fenced and inline code so example links are not checked."""
    text = FENCE.sub(lambda m: "\n" * m.group(0).count("\n"), text)
    return INLINE_CODE.sub("", text)


def markdown_links(text):
    text = strip_code(re.sub(r"<!--.*?-->", "", text, flags=re.S))
    return INLINE_LINK.findall(text) + REFERENCE_LINK.findall(text)


def broken_links(root, doc, github=None):
    """Links in `doc` to files of this repository that do not resolve to a file or folder.

    Relative links are checked, and so are absolute links to this repository on GitHub
    (`https://github.com/<github>/blob/<ref>/<path>`), which PR descriptions need.
    """
    source = root / doc
    problems = []
    own = re.compile(rf"https://github\.com/{re.escape(github)}/(?:blob|tree)/[^/#?]+/([^#?]*)", re.I) if github else None
    for target in markdown_links(source.read_text(encoding="utf-8")):
        match = own.match(target) if own else None
        if match:
            target_path = unquote(match[1])
            resolved = _inside(root, target_path)
            if resolved is None or not target_path or not resolved.exists():
                problems.append(f"{doc} links to a missing file in this repository: {target}")
            continue
        if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I) or target.startswith(("#", "//")):
            continue  # external URL, mailto: or same-page anchor
        path = unquote(re.split(r"[#?]", target, maxsplit=1)[0])
        if not path:
            continue
        resolved = _inside(root, path.lstrip("/") if path.startswith("/") else source.parent / path)
        if resolved is None:
            problems.append(f"{doc} links outside the repository: {target}")
        elif not resolved.exists():
            problems.append(f"{doc} links to a missing file: {target}")
    return problems


def validate(governance, root, today):
    """Return a list of problems. An empty list means the governance record is valid."""
    if not isinstance(governance, dict):
        return ["The governance record must be an object."]
    errors = []
    root = root.resolve()
    version = governance.get("schema_version")
    if type(version) is not int or version != 1:
        errors.append("schema_version must be 1.")
    repository = governance.get("repository")
    if not isinstance(repository, str) or repository not in REQUIRED_TESTS:
        errors.append(f"repository must be one of {', '.join(REQUIRED_TESTS)}.")
        repository = None
    github = governance.get("github_repository")
    if not isinstance(github, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", github):
        errors.append("github_repository must be owner/name, for example Clip-Insights/backend.")
        github = None
    elif repository and github != f"Clip-Insights/{repository}":
        errors.append(f"github_repository must be Clip-Insights/{repository}.")
    if governance.get("release_approvers") != list(RELEASE_APPROVERS):
        errors.append(f"release_approvers must be exactly {', '.join(RELEASE_APPROVERS)}.")
    if governance.get("verification_contact") not in RELEASE_APPROVERS:
        errors.append("verification_contact must be one of the release approvers.")
    if not _is_text(governance.get("required_check")):
        errors.append("required_check must name the check that protects main.")
    status = governance.get("targets_status")
    if status not in TARGETS_STATUSES:
        errors.append(f"targets_status must be one of {', '.join(TARGETS_STATUSES)}.")
    elif status == "established" and not isinstance(governance.get("targets"), dict):
        errors.append("Established targets must be recorded under targets.")

    policy = governance.get("flake_policy")
    if not isinstance(policy, dict):
        errors.append("flake_policy must be an object.")
    else:
        if policy.get("retry_until_green_allowed") is not False:
            errors.append("flake_policy.retry_until_green_allowed must be false: a retry that turns green is not a pass.")
        if policy.get("preserve_first_attempt_failures") is not True:
            errors.append("flake_policy.preserve_first_attempt_failures must be true.")
        if policy.get("require_owner_repro_expiry_replacement") is not True:
            errors.append("flake_policy.require_owner_repro_expiry_replacement must be true.")

    scenarios = governance.get("critical_scenarios")
    if not isinstance(scenarios, dict) or not scenarios:
        errors.append("critical_scenarios must map at least one scenario to its tests.")
        scenarios = {}
    for scenario, required in REQUIRED_TESTS.get(repository, {}).items():
        if scenario not in scenarios:
            errors.append(f"critical_scenarios must include {scenario!r}, which scripts/factory/metrics.py pins.")
        elif isinstance(scenarios[scenario], list):
            for reference in required:
                if reference not in scenarios[scenario]:
                    errors.append(
                        f"Critical scenario {scenario!r} must list {reference!r}, which scripts/factory/metrics.py requires."
                    )
    for scenario, tests in scenarios.items():
        if not isinstance(tests, list) or not tests:
            errors.append(f"Critical scenario {scenario!r} needs at least one test path.")
            continue
        for test in tests:
            problem = _test_problem(root, test, needs_name=False)
            if problem:
                errors.append(f"Critical scenario {scenario!r} test {problem}")

    _check_records(governance.get("active_exceptions"), "active_exceptions", EXCEPTION_FIELDS, today, errors)
    for name, record in _check_records(governance.get("intermittent_tests"), "intermittent_tests", INTERMITTENT_FIELDS, today, errors):
        problem = _test_problem(root, record.get("test"), needs_name=True)
        if problem:
            errors.append(f"{name} test {problem}")

    for name, record in _check_records(governance.get("escaped_incidents"), "escaped_incidents", INCIDENT_FIELDS, today, errors):
        gap_fields = ("detection_gap", "operational_detection")
        for field in gap_fields:
            if field in record and not _is_text(record[field]):
                errors.append(f"{name} {field} must be text.")
        if "regression_test" in record:
            problem = _test_problem(root, record["regression_test"], needs_name=True)
            if problem:
                errors.append(f"{name} regression_test {problem}")
        elif not all(_is_text(record.get(field)) for field in gap_fields):
            errors.append(
                f"{name} needs a regression_test, or a detection_gap "
                "and the operational_detection that would catch it again."
            )

    runbooks = governance.get("runbooks")
    if not isinstance(runbooks, list):
        errors.append("runbooks must be a list.")
        runbooks = []
    for required in REQUIRED_RUNBOOKS:
        if required not in runbooks:
            errors.append(f"runbooks must include {required}.")
    if not any(rel in runbooks for rel in REQUIRED_RELEASE_RUNBOOKS):
        errors.append(f"runbooks must include one of {', '.join(REQUIRED_RELEASE_RUNBOOKS)}.")
    for doc in runbooks:
        target = _inside(root, doc) if isinstance(doc, str) and doc else None
        if target is None or not target.is_file():
            errors.append(f"Runbook {doc!r} does not exist.")
        elif doc.endswith(".md"):
            errors.extend(broken_links(root, doc, github))
    return errors


# -------------------------------------------------------------------------- summarize


def load_json_stream(text):
    """Parse one JSON document, JSON Lines, or concatenated `gh api` pages."""
    decoder, values, index = json.JSONDecoder(), [], 0
    while True:
        while index < len(text) and text[index].isspace():
            index += 1
        if index >= len(text):
            return values
        value, index = decoder.raw_decode(text, index)
        values.append(value)


def _flatten(values, key):
    """Accept bare objects, lists of them, `{key: [...]}` pages and slurped page lists."""
    items = []
    for value in values:
        if isinstance(value, list):
            items.extend(_flatten(value, key))
        elif isinstance(value, dict) and isinstance(value.get(key), list):
            items.extend(value[key])
        elif isinstance(value, dict):
            items.append(value)
    return items


def _time(value):
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _seconds(start, end):
    start, end = _time(start), _time(end)
    if start is None or end is None or end < start:
        return None
    return (end - start).total_seconds()


def median(values):
    return float(statistics.median(values)) if values else None


def p95(values):
    """Nearest-rank 95th percentile: the smallest value at or above 95% of samples."""
    if not values:
        return None
    ordered = sorted(values)
    return float(ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)])


def _start(run):
    return run.get("run_started_at") or run.get("created_at")


def _attempt(item):
    return int(item.get("run_attempt") or 1)


def _first_failure_seconds(run, jobs):
    """Run start to the first failed step (or job). Falls back to the whole run when jobs are absent."""
    ends = []
    for job in jobs:
        if job.get("conclusion") not in FAILED:
            continue
        steps = [s for s in job.get("steps") or [] if s.get("conclusion") in FAILED and s.get("completed_at")]
        ends.extend(s["completed_at"] for s in steps)
        if not steps and job.get("completed_at"):
            ends.append(job["completed_at"])
    durations = [d for d in (_seconds(_start(run), end) for end in ends) if d is not None]
    if durations:
        return min(durations), True
    return _seconds(_start(run), run.get("updated_at")), False


def _earlier_attempts(run, jobs_by_attempt):
    """Rebuild attempts that a re-run replaced, so a retry that turned green still shows its failure."""
    for attempt in range(1, _attempt(run)):
        jobs = jobs_by_attempt.get((run.get("id"), attempt))
        if not jobs:
            continue
        conclusions = {job.get("conclusion") for job in jobs}
        starts = sorted(j["started_at"] for j in jobs if j.get("started_at"))
        ends = sorted(j["completed_at"] for j in jobs if j.get("completed_at"))
        yield {
            **run,
            "run_attempt": attempt,
            "conclusion": "failure" if conclusions & set(FAILED) else "cancelled" if "cancelled" in conclusions else "success",
            "run_started_at": starts[0] if starts else _start(run),
            "updated_at": ends[-1] if ends else None,
        }


def summarize(runs, jobs, governance, today):
    jobs_by_attempt = {}
    for job in jobs:
        jobs_by_attempt.setdefault((job.get("run_id"), _attempt(job)), []).append(job)
    runs = [r for r in runs if r.get("status") == "completed"]
    runs += [a for r in runs for a in _earlier_attempts(r, jobs_by_attempt)]
    runs.sort(key=lambda r: (_start(r) or "", _attempt(r)))

    first_failure, approximated, pr_durations = [], 0, []
    failures, repeats = 0, 0
    failed_shas, outcomes = set(), {}
    for run in runs:
        conclusion = run.get("conclusion")
        key = (run.get("name") or run.get("workflow_id"), run.get("head_sha"))
        outcomes.setdefault(key, set()).add(conclusion)
        if run.get("event") == "pull_request" and conclusion in ("success", *FAILED):
            duration = _seconds(_start(run), run.get("updated_at"))
            if duration is not None:
                pr_durations.append(duration)
        if conclusion not in FAILED:
            continue
        failures += 1
        if key in failed_shas:
            repeats += 1  # the same workflow failed again on an unchanged commit
        failed_shas.add(key)
        seconds, exact = _first_failure_seconds(run, jobs_by_attempt.get((run.get("id"), _attempt(run)), []))
        if seconds is not None:
            first_failure.append(seconds)
            approximated += not exact
    flips = sum(1 for seen in outcomes.values() if "success" in seen and seen & set(FAILED))

    starts = [s for s in (_start(r) for r in runs) if s]
    exceptions = governance.get("active_exceptions") or []
    soon = [
        e.get("id")
        for e in exceptions
        if isinstance(e.get("expires"), str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", e["expires"])
        and (date.fromisoformat(e["expires"]) - today).days <= 30
    ]
    return {
        "repository": governance.get("repository"),
        "generated_on": today.isoformat(),
        "window": {"first_run": min(starts) if starts else None, "last_run": max(starts) if starts else None},
        "targets_status": governance.get("targets_status"),
        "runs_completed": len(runs),  # attempts, including those replaced by a re-run
        "time_to_first_useful_failure_seconds": {
            "samples": len(first_failure),
            "approximated_from_run_duration": approximated,
            "median": median(first_failure),
            "p95": p95(first_failure),
        },
        "pr_duration_seconds": {"samples": len(pr_durations), "median": median(pr_durations), "p95": p95(pr_durations)},
        "failures": failures,
        "repeat_failures_unchanged_sha": {"count": repeats, "rate": repeats / failures if failures else None},
        "pass_after_fail_unchanged_sha": flips,
        "critical_scenarios": len(governance.get("critical_scenarios") or {}),
        "active_exceptions": len(exceptions),
        "exceptions_expiring_within_30_days": soon,
        "intermittent_tests": len(governance.get("intermittent_tests") or []),
        "escaped_incidents": len(governance.get("escaped_incidents") or []),
    }


def _fmt(seconds):
    if seconds is None:
        return "n/a"
    minutes, rest = divmod(round(seconds), 60)
    return f"{minutes}m {rest:02d}s" if minutes else f"{rest}s"


def markdown(summary):
    ttf, pr, repeat = (
        summary["time_to_first_useful_failure_seconds"],
        summary["pr_duration_seconds"],
        summary["repeat_failures_unchanged_sha"],
    )
    rate = "n/a" if repeat["rate"] is None else f"{repeat['rate']:.0%}"
    window = summary["window"]
    lines = [
        f"## Weekly verification review · {summary['repository']}",
        "",
        f"Runs {window['first_run'] or 'n/a'} to {window['last_run'] or 'n/a'} · {summary['runs_completed']} completed · generated {summary['generated_on']}",
        "",
        "| Measure | Value |",
        "| --- | --- |",
        f"| Time to first useful failure, median / p95 | {_fmt(ttf['median'])} / {_fmt(ttf['p95'])} ({ttf['samples']} failures, {ttf['approximated_from_run_duration']} without job timing) |",
        f"| Full PR verification, median / p95 | {_fmt(pr['median'])} / {_fmt(pr['p95'])} ({pr['samples']} runs) |",
        f"| Repeat failures on an unchanged SHA | {repeat['count']} of {summary['failures']} failures ({rate}) |",
        f"| Pass after failure on an unchanged SHA (flake signal) | {summary['pass_after_fail_unchanged_sha']} |",
        f"| Critical scenarios covered | {summary['critical_scenarios']} |",
        f"| Active exceptions | {summary['active_exceptions']} (expiring within 30 days: {', '.join(summary['exceptions_expiring_within_30_days']) or 'none'}) |",
        f"| Intermittent tests | {summary['intermittent_tests']} |",
        f"| Escaped incidents | {summary['escaped_incidents']} |",
        "",
        f"targets_status: `{summary['targets_status']}`. "
        + (
            "No targets yet: they are set from the first two weeks of measurements."
            if summary["targets_status"] == "establish_after_first_two_weeks"
            else "Compare with the targets in governance.json."
        ),
    ]
    return "\n".join(lines)


# ------------------------------------------------------------------------------- CLI


def _today(value):
    return date.fromisoformat(value) if value else datetime.now(timezone.utc).date()


def _read(path):
    return load_json_stream(Path(path).read_text(encoding="utf-8"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--governance", type=Path, default=GOVERNANCE, help=argparse.SUPPRESS)
    parser.add_argument("--root", type=Path, default=ROOT, help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("validate", help="Check governance.json and the runbook links.")
    check.add_argument("--today", help="Evaluate expiry on this date (YYYY-MM-DD, default today in UTC).")
    failed = commands.add_parser("failed-runs", help="Print the IDs of failed or re-run runs, to fetch their jobs.")
    failed.add_argument("--runs", required=True)
    summary = commands.add_parser("summarize", help="Print the weekly Markdown review.")
    summary.add_argument("--runs", required=True, help="Workflow runs from `gh api .../actions/workflows/<file>/runs`.")
    summary.add_argument("--jobs", help="Optional jobs of failed runs, from `gh api .../actions/runs/<id>/jobs?filter=all`.")
    summary.add_argument("--out", help="Also write the measurements as JSON.")
    summary.add_argument("--today", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.command == "failed-runs":
        for run in _flatten(_read(args.runs), "workflow_runs"):
            if run.get("status") == "completed" and (run.get("conclusion") in FAILED or _attempt(run) > 1):
                print(run["id"])
        return 0
    governance = json.loads(args.governance.read_text(encoding="utf-8"))
    if args.command == "validate":
        errors = validate(governance, args.root, _today(args.today))
        for error in errors:
            print(f"error: {error}", file=sys.stderr)
        if errors:
            print(f"{len(errors)} governance problem(s). See docs/OPERATIONS.md.", file=sys.stderr)
            return 1
        print(f"governance.json is valid ({governance['repository']}).")
        return 0
    runs = _flatten(_read(args.runs), "workflow_runs")
    jobs = _flatten(_read(args.jobs), "jobs") if args.jobs else []
    today = _today(args.today)
    gov_errors = validate(governance, args.root, today)
    result = summarize(runs, jobs, governance, today)
    result["governance_errors"] = gov_errors
    if gov_errors:
        for error in gov_errors:
            print(f"warning: {error}", file=sys.stderr)
    if args.out:
        Path(args.out).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(markdown(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
