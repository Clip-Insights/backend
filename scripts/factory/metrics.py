"""Offline L3 governance checks and weekly rollout metrics.

Standard library only. Reads local files and never touches the network or secrets.

    python3 -B scripts/factory/metrics.py validate [--today YYYY-MM-DD]
    python3 -B scripts/factory/metrics.py failed-runs --runs runs.json   # IDs whose jobs to fetch
    python3 -B scripts/factory/metrics.py summarize --runs runs.json [--jobs jobs.json] [--out metrics.json]

See docs/OPERATIONS.md for the weekly review and how to fetch the inputs with `gh api`.
"""

import argparse
import json
import math
import re
import statistics
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[2]
GOVERNANCE = Path(__file__).with_name("governance.json")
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


def _test_file(test):
    """`path/to/test_x.py::Case::name` and `e2e/a.spec.ts -g "name"` both name a file first."""
    return test.split("::", 1)[0].split(" ", 1)[0]


def _check_records(records, label, fields, today, root, errors, test_field=None):
    if not isinstance(records, list):
        errors.append(f"{label} must be a list.")
        return
    seen = set()
    for index, record in enumerate(records):
        name = f"{label}[{index}]"
        if not isinstance(record, dict):
            errors.append(f"{name} must be an object.")
            continue
        key = record.get("id") or record.get("test")
        name = f"{label} {key!r}" if isinstance(key, str) and key else name
        for field in fields:
            value = record.get(field)
            if not isinstance(value, str) or not value.strip():
                errors.append(f"{name} needs a non-empty {field}.")
        if isinstance(key, str) and key:
            if key in seen:
                errors.append(f"{name} is listed twice.")
            seen.add(key)
        if "expires" in fields and isinstance(record.get("expires"), str):
            try:
                expires = _parse_date(record["expires"])
            except ValueError:
                errors.append(f"{name} expires must be YYYY-MM-DD, got {record['expires']!r}.")
            else:
                if expires < today:
                    errors.append(f"{name} expired on {expires.isoformat()}. Renew it in review or remove it.")
        if "date" in fields and isinstance(record.get("date"), str) and record["date"].strip():
            try:
                _parse_date(record["date"])
            except ValueError:
                errors.append(f"{name} date must be YYYY-MM-DD, got {record['date']!r}.")
        if test_field and isinstance(record.get(test_field), str) and record[test_field].strip():
            path = _test_file(record[test_field].strip())
            target = _inside(root, path)
            if target is None or not target.is_file():
                errors.append(f"{name} {test_field} {path!r} does not exist.")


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
    errors = []
    root = root.resolve()
    if governance.get("schema_version") != 1:
        errors.append("schema_version must be 1.")
    if not isinstance(governance.get("repository"), str) or not governance["repository"]:
        errors.append("repository must name this repository.")
    github = governance.get("github_repository")
    if not isinstance(github, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", github):
        errors.append("github_repository must be owner/name, for example Clip-Insights/backend.")
        github = None
    approvers = governance.get("release_approvers")
    if not isinstance(approvers, list) or not approvers or not all(isinstance(a, str) and a and not a.startswith("@") for a in approvers):
        errors.append("release_approvers must list GitHub logins without '@'.")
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
    else:
        for scenario, paths in scenarios.items():
            if not isinstance(paths, list) or not paths:
                errors.append(f"Critical scenario {scenario!r} needs at least one test path.")
                continue
            for path in paths:
                target = _inside(root, path) if isinstance(path, str) and path else None
                if target is None or not target.is_file():
                    errors.append(f"Critical scenario {scenario!r} test {path!r} does not exist.")

    _check_records(governance.get("active_exceptions"), "active_exceptions", EXCEPTION_FIELDS, today, root, errors)
    _check_records(governance.get("intermittent_tests"), "intermittent_tests", INTERMITTENT_FIELDS, today, root, errors, test_field="test")

    incidents = governance.get("escaped_incidents")
    _check_records(incidents, "escaped_incidents", INCIDENT_FIELDS, today, root, errors, test_field="regression_test")
    for record in incidents if isinstance(incidents, list) else []:
        if not isinstance(record, dict) or record.get("regression_test"):
            continue
        if not all(isinstance(record.get(k), str) and record[k].strip() for k in ("detection_gap", "operational_detection")):
            errors.append(
                f"escaped_incidents {record.get('id')!r} needs a regression_test, or a detection_gap "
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
