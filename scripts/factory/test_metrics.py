"""Offline tests for the L3 governance record and weekly metrics. No network, Git or application imports."""

import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import date, datetime, timezone
from pathlib import Path

import metrics
import review

ROOT = Path(__file__).resolve().parents[2]
TODAY = date(2027, 1, 15)
RUNBOOK_TEXT = "# Doc\n\n[Home](README.md)\n"


def governance():
    return {
        "schema_version": 1,
        "repository": "example",
        "github_repository": "Clip-Insights/example",
        "release_approvers": ["anaswaleedtahir", "zubayr-ahmad"],
        "targets_status": "establish_after_first_two_weeks",
        "flake_policy": {
            "retry_until_green_allowed": False,
            "preserve_first_attempt_failures": True,
            "require_owner_repro_expiry_replacement": True,
        },
        "critical_scenarios": {"Interrupted chat keeps partial text": ["tests/test_chat.py"]},
        "active_exceptions": [
            {
                "id": "boundary",
                "owner": "@owner",
                "reason": "Known import",
                "issue": "Clip-Insights/example#1",
                "expires": "2027-01-15",
                "replacement_coverage": "tests/test_chat.py",
            }
        ],
        "intermittent_tests": [
            {
                "test": "tests/test_chat.py::test_stream",
                "owner": "@owner",
                "repro": "./scripts/verify --only test at abc123, attempt 1",
                "expires": "2027-02-01",
                "replacement_coverage": "tests/test_chat.py::test_partial",
            }
        ],
        "escaped_incidents": [
            {"id": "inc-1", "date": "2027-01-02", "summary": "Lost partial text", "regression_test": "tests/test_chat.py"}
        ],
        "runbooks": [*metrics.REQUIRED_RUNBOOKS, "docs/RELEASE.md"],
    }


class Repo:
    """A throwaway repository with every required runbook and one test file."""

    def __init__(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        for doc in (*metrics.REQUIRED_RUNBOOKS, "docs/RELEASE.md"):
            self.write(doc, RUNBOOK_TEXT if doc == "README.md" else "# Doc\n\n[Home](/README.md)\n")
        self.write("tests/test_chat.py", "def test_stream(): pass\n")

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def validate(self, record, today=TODAY):
        return metrics.validate(record, self.root, today)


class GovernanceTests(unittest.TestCase):
    def setUp(self):
        self.repo = Repo()
        self.addCleanup(self.repo.dir.cleanup)

    def assertProblem(self, record, pattern, today=TODAY):
        errors = self.repo.validate(record, today)
        self.assertTrue(any(re.search(pattern, e) for e in errors), errors)

    def test_valid_record_and_links_pass(self):
        self.repo.write(
            "docs/VALIDATION.md",
            "[Dev](DEVELOPMENT.md#setup) [Root](../README.md) [Up](../.github/pull_request_template.md)\n"
            "[Folder](../tests) [Web](https://example.com/x) [Mail](mailto:a@b.c) [Here](#section)\n"
            "![Diagram](../tests/test_chat.py \"title\")\n[ref]: ../README.md\n"
            "[Own](https://github.com/Clip-Insights/example/blob/main/docs/RELEASE.md#recovery)\n",
        )
        self.assertEqual(self.repo.validate(governance()), [])

    def test_missing_critical_scenario_test_fails(self):
        record = governance()
        record["critical_scenarios"]["Sync"] = ["tests/test_missing.py"]
        self.assertProblem(record, r"Critical scenario 'Sync' test 'tests/test_missing.py' does not exist")
        record["critical_scenarios"] = {"Escape": ["../outside.py"]}
        self.assertProblem(record, r"'../outside.py' does not exist")
        record["critical_scenarios"] = {}
        self.assertProblem(record, r"critical_scenarios must map")

    def test_exception_is_valid_through_its_expiry_date_and_fails_after(self):
        self.assertEqual(self.repo.validate(governance(), date(2027, 1, 15)), [])
        self.assertProblem(governance(), r"active_exceptions 'boundary' expired on 2027-01-15", date(2027, 1, 16))

    def test_exception_needs_every_field_and_a_real_date(self):
        for field in metrics.EXCEPTION_FIELDS:
            record = governance()
            del record["active_exceptions"][0][field]
            self.assertProblem(record, rf"needs a non-empty {field}")
        record = governance()
        record["active_exceptions"][0]["expires"] = "31/03/2027"
        self.assertProblem(record, r"expires must be YYYY-MM-DD")
        record = governance()
        record["active_exceptions"].append(deepcopy(record["active_exceptions"][0]))
        self.assertProblem(record, r"listed twice")

    def test_intermittent_test_needs_owner_repro_expiry_and_replacement(self):
        for field in ("owner", "repro", "expires", "replacement_coverage", "test"):
            record = governance()
            record["intermittent_tests"][0][field] = "  "
            self.assertProblem(record, rf"intermittent_tests .* needs a non-empty {field}")
        record = governance()
        record["intermittent_tests"][0]["test"] = "tests/test_gone.py::test_x"
        self.assertProblem(record, r"test 'tests/test_gone.py' does not exist")
        self.assertProblem(governance(), r"intermittent_tests .* expired on 2027-02-01", date(2027, 2, 2))

    def test_retry_until_green_and_dropping_first_failures_are_forbidden(self):
        record = governance()
        record["flake_policy"]["retry_until_green_allowed"] = True
        self.assertProblem(record, r"retry_until_green_allowed must be false")
        record = governance()
        del record["flake_policy"]["retry_until_green_allowed"]
        self.assertProblem(record, r"retry_until_green_allowed must be false")
        record = governance()
        record["flake_policy"]["preserve_first_attempt_failures"] = False
        self.assertProblem(record, r"preserve_first_attempt_failures must be true")
        record = governance()
        record["flake_policy"]["require_owner_repro_expiry_replacement"] = False
        self.assertProblem(record, r"require_owner_repro_expiry_replacement must be true")

    def test_broken_links_fail_and_code_examples_are_ignored(self):
        self.repo.write(
            "docs/OPERATIONS.md",
            "[Gone](RUNBOOK.md)\n[Escape](../../etc/passwd)\n"
            "[Gone on GitHub](https://github.com/Clip-Insights/example/blob/main/docs/GONE.md)\n"
            "```md\n[Example](not-checked.md)\n```\n`[inline](not-checked.md)`\n<!-- [hidden](hidden.md) -->\n",
        )
        errors = self.repo.validate(governance())
        self.assertEqual(len(errors), 3, errors)
        self.assertIn("docs/OPERATIONS.md links to a missing file: RUNBOOK.md", errors)
        self.assertIn("docs/OPERATIONS.md links outside the repository: ../../etc/passwd", errors)
        self.assertTrue(any("missing file in this repository" in e for e in errors), errors)

    def test_runbooks_must_exist_and_include_the_required_set(self):
        record = governance()
        record["runbooks"].remove("docs/OPERATIONS.md")
        record["runbooks"].remove("docs/RELEASE.md")
        record["runbooks"].append("docs/MISSING.md")
        self.assertProblem(record, r"runbooks must include docs/OPERATIONS.md")
        self.assertProblem(record, r"runbooks must include one of docs/RELEASE\.md, docs/RELEASE_AND_RECOVERY\.md")
        self.assertProblem(record, r"Runbook 'docs/MISSING.md' does not exist")

    def test_escaped_incident_needs_a_regression_test_or_a_detection_gap(self):
        record = governance()
        record["escaped_incidents"][0]["date"] = "not-a-date"
        self.assertProblem(record, r"date must be YYYY-MM-DD")
        record = governance()
        record["escaped_incidents"][0]["regression_test"] = "tests/test_gone.py"
        self.assertProblem(record, r"regression_test 'tests/test_gone.py' does not exist")
        del record["escaped_incidents"][0]["regression_test"]
        self.assertProblem(record, r"needs a regression_test, or a detection_gap")
        record["escaped_incidents"][0].update(detection_gap="Timing", operational_detection="Cloud Run logs")
        self.assertEqual(self.repo.validate(record), [])

    def test_schema_header_is_checked(self):
        record = governance()
        record.update(schema_version=2, release_approvers=["@someone"], targets_status="later", github_repository="x")
        errors = self.repo.validate(record)
        for pattern in ("schema_version", "release_approvers", "targets_status", "github_repository"):
            self.assertTrue(any(pattern in e for e in errors), (pattern, errors))
        record = governance()
        record["targets_status"] = "established"
        self.assertProblem(record, r"Established targets")

    def test_cli_exit_codes(self):
        path = self.repo.root / "governance.json"
        path.write_text(json.dumps(governance()))
        args = ["--governance", str(path), "--root", str(self.repo.root), "validate"]
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(metrics.main([*args, "--today", "2027-01-15"]), 0)
        self.assertIn("valid", out.getvalue())
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(metrics.main([*args, "--today", "2027-01-16"]), 1)
        self.assertIn("expired on 2027-01-15", err.getvalue())


class RepositoryRecordTests(unittest.TestCase):
    """The checked-in record. Fails once an exception expires, which is the point."""

    def test_this_repository_governance_is_valid_today(self):
        record = json.loads(metrics.GOVERNANCE.read_text(encoding="utf-8"))
        today = datetime.now(timezone.utc).date()
        self.assertEqual(metrics.validate(record, ROOT, today), [])
        self.assertEqual(record["repository"], review.POLICY["repository"])
        self.assertEqual(record["release_approvers"], ["anaswaleedtahir", "zubayr-ahmad"])
        self.assertEqual(record["intermittent_tests"], [])

    def test_pr_template_review_checklist_is_unchecked_and_supplies_no_evidence(self):
        body = (ROOT / ".github/pull_request_template.md").read_text(encoding="utf-8")
        clean = re.sub(r"<!--.*?-->", "", body, flags=re.S)
        items = [line for line in review.section(clean, "Review checklist").splitlines() if line.strip()]
        self.assertGreaterEqual(len(items), 5)
        for line in items:
            self.assertRegex(line, r"^- \[ \] \S")
        lowered = [line.lower() for line in items]
        for topic in ("changed behavior", "contracts", "user-facing states", "rollback"):
            self.assertTrue(any(topic in line for line in lowered), topic)
        for name in ("Issue", "What changed", "Compatibility", "Recovery"):
            self.assertEqual(review.section(clean, name), "", name)
        issue, rows, gaps = review.intent(body)
        self.assertFalse(issue or any(row["checked"] for row in rows))
        self.assertTrue(gaps)


def run(run_id, sha, conclusion, start, minutes, event="pull_request", attempt=1, name="Verify"):
    begin = datetime.fromisoformat(start).replace(tzinfo=timezone.utc)
    end = begin.timestamp() + minutes * 60
    return {
        "id": run_id,
        "name": name,
        "head_sha": sha,
        "event": event,
        "status": "completed",
        "conclusion": conclusion,
        "run_attempt": attempt,
        "run_started_at": begin.isoformat().replace("+00:00", "Z"),
        "updated_at": datetime.fromtimestamp(end, timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def job(run_id, attempt, conclusion, start, end, steps=()):
    return {
        "run_id": run_id,
        "run_attempt": attempt,
        "conclusion": conclusion,
        "started_at": start,
        "completed_at": end,
        "steps": [{"conclusion": c, "completed_at": t} for c, t in steps],
    }


class SummaryTests(unittest.TestCase):
    def test_percentiles(self):
        self.assertIsNone(metrics.median([]))
        self.assertIsNone(metrics.p95([]))
        self.assertEqual(metrics.median([3, 1, 2]), 2.0)
        self.assertEqual(metrics.median([1, 2, 3, 4]), 2.5)
        self.assertEqual(metrics.p95([5]), 5.0)
        self.assertEqual(metrics.p95(range(1, 21)), 19.0)
        self.assertEqual(metrics.p95(range(100, 0, -1)), 95.0)

    def test_durations_repeat_failures_and_flake_signal(self):
        runs = [
            run(1, "sha1", "failure", "2027-01-04T10:00:00", 2),
            run(2, "sha1", "failure", "2027-01-04T11:00:00", 4),  # same SHA fails again
            run(3, "sha2", "failure", "2027-01-04T12:00:00", 3),
            run(4, "sha2", "success", "2027-01-04T13:00:00", 10),  # passes on the same SHA
            run(5, "sha3", "success", "2027-01-04T14:00:00", 1),
            run(6, "main", "failure", "2027-01-04T15:00:00", 5, event="push"),
            run(7, "sha4", "cancelled", "2027-01-04T16:00:00", 1),
            dict(run(8, "sha5", None, "2027-01-04T17:00:00", 1), status="in_progress"),
        ]
        jobs = [
            job(1, 1, "failure", "2027-01-04T10:00:05Z", "2027-01-04T10:02:00Z",
                [("success", "2027-01-04T10:00:20Z"), ("failure", "2027-01-04T10:00:30Z")]),
            job(1, 1, "success", "2027-01-04T10:00:05Z", "2027-01-04T10:01:00Z"),
            job(3, 1, "failure", "2027-01-04T12:00:00Z", "2027-01-04T12:01:30Z"),  # no step data
        ]
        result = metrics.summarize(runs, jobs, governance(), TODAY)
        self.assertEqual(result["runs_completed"], 7)
        self.assertEqual(result["failures"], 4)
        self.assertEqual(result["repeat_failures_unchanged_sha"], {"count": 1, "rate": 0.25})
        self.assertEqual(result["pass_after_fail_unchanged_sha"], 1)
        # First failures: 30 s (step), 90 s (job), and 240 s and 300 s from whole runs.
        ttf = result["time_to_first_useful_failure_seconds"]
        self.assertEqual((ttf["samples"], ttf["approximated_from_run_duration"]), (4, 2))
        self.assertEqual((ttf["median"], ttf["p95"]), (165.0, 300.0))
        # PR runs that passed or failed: 2, 4, 3, 10 and 1 minutes. Push and cancelled runs are excluded.
        pr = result["pr_duration_seconds"]
        self.assertEqual((pr["samples"], pr["median"], pr["p95"]), (5, 180.0, 600.0))
        self.assertEqual(result["window"]["first_run"], "2027-01-04T10:00:00Z")
        self.assertEqual(
            (result["critical_scenarios"], result["active_exceptions"], result["intermittent_tests"], result["escaped_incidents"]),
            (1, 1, 1, 1),
        )
        self.assertEqual(result["exceptions_expiring_within_30_days"], ["boundary"])
        text = metrics.markdown(result)
        self.assertIn("| Repeat failures on an unchanged SHA | 1 of 4 failures (25%) |", text)
        self.assertIn("2m 45s / 5m 00s", text)
        self.assertIn("establish_after_first_two_weeks", text)

    def test_a_retry_that_turned_green_keeps_its_first_failure(self):
        runs = [run(9, "sha9", "success", "2027-01-05T10:10:00", 2, attempt=2)]
        jobs = [
            job(9, 1, "failure", "2027-01-05T10:00:00Z", "2027-01-05T10:03:00Z", [("failure", "2027-01-05T10:01:00Z")]),
            job(9, 2, "success", "2027-01-05T10:10:00Z", "2027-01-05T10:12:00Z"),
        ]
        result = metrics.summarize(runs, jobs, governance(), TODAY)
        self.assertEqual((result["runs_completed"], result["failures"]), (2, 1))
        self.assertEqual(result["pass_after_fail_unchanged_sha"], 1)
        self.assertEqual(result["time_to_first_useful_failure_seconds"]["median"], 60.0)
        self.assertEqual(result["pr_duration_seconds"]["samples"], 2)

    def test_empty_runs(self):
        record = governance()
        record.update(active_exceptions=[], intermittent_tests=[], escaped_incidents=[])
        result = metrics.summarize([], [], record, TODAY)
        self.assertEqual(result["runs_completed"], 0)
        self.assertEqual(result["repeat_failures_unchanged_sha"], {"count": 0, "rate": None})
        self.assertIsNone(result["time_to_first_useful_failure_seconds"]["median"])
        self.assertIsNone(result["pr_duration_seconds"]["p95"])
        text = metrics.markdown(result)
        self.assertIn("n/a / n/a", text)
        self.assertIn("0 of 0 failures (n/a)", text)
        self.assertIn("No targets yet", text)

    def test_reads_gh_api_pages_and_cli_writes_json(self):
        page = {"total_count": 2, "workflow_runs": [run(1, "a", "failure", "2027-01-04T10:00:00", 2)]}
        page2 = {"total_count": 2, "workflow_runs": [run(2, "a", "success", "2027-01-04T11:00:00", 2, attempt=2)]}
        values = metrics.load_json_stream(json.dumps(page) + json.dumps(page2) + "\n" + json.dumps([page]))
        self.assertEqual(len(metrics._flatten(values, "workflow_runs")), 3)
        repo = Repo()
        self.addCleanup(repo.dir.cleanup)
        with tempfile.TemporaryDirectory() as tmp:
            runs, jobs, out = Path(tmp, "runs.json"), Path(tmp, "jobs.json"), Path(tmp, "metrics.json")
            runs.write_text(json.dumps([page, page2]))  # gh api --paginate --slurp
            jobs.write_text(json.dumps({"jobs": []}) + "\n" + json.dumps({"jobs": []}))
            gov = repo.root / "governance.json"
            gov.write_text(json.dumps(governance()))
            with redirect_stdout(io.StringIO()) as listed:
                self.assertEqual(metrics.main(["failed-runs", "--runs", str(runs)]), 0)
            self.assertEqual(listed.getvalue().split(), ["1", "2"])
            with redirect_stdout(io.StringIO()) as printed, redirect_stderr(io.StringIO()) as err:
                code = metrics.main(
                    ["--governance", str(gov), "--root", str(repo.root), "summarize", "--runs", str(runs), "--jobs", str(jobs), "--out", str(out), "--today", "2027-01-15"]
                )
            self.assertEqual(code, 0)
            self.assertEqual(err.getvalue(), "")
            self.assertIn("Weekly verification review", printed.getvalue())
            written = json.loads(out.read_text())
            self.assertEqual(written["failures"], 1)
            self.assertEqual(written["governance_errors"], [])
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as expired_err:
                code = metrics.main(
                    ["--governance", str(gov), "--root", str(repo.root), "summarize", "--runs", str(runs), "--jobs", str(jobs), "--out", str(out), "--today", "2027-01-16"]
                )
            self.assertEqual(code, 0)
            self.assertIn("expired on 2027-01-15", expired_err.getvalue())
            self.assertTrue(json.loads(out.read_text())["governance_errors"])


if __name__ == "__main__":
    unittest.main()
