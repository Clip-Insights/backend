"""Offline tests for the L3 governance record and weekly metrics. No network, Git or application imports."""

import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import metrics
import review

ROOT = Path(__file__).resolve().parents[2]
TODAY = date(2027, 1, 15)
RUNBOOK_TEXT = "# Doc\n\n[Home](README.md)\n"
SCENARIO = "Interrupted chat keeps partial text"


def setUpModule():
    """Pin an inventory for the throwaway repository too."""
    pinned = {**getattr(metrics, "REQUIRED_TESTS", {}), "example": {SCENARIO: ("tests/test_chat.py",)}}
    patch = mock.patch.object(metrics, "REQUIRED_TESTS", pinned, create=True)
    patch.start()
    unittest.addModuleCleanup(patch.stop)


def governance():
    return {
        "schema_version": 1,
        "repository": "example",
        "github_repository": "Clip-Insights/example",
        "release_approvers": ["anaswaleedtahir", "zubayr-ahmad"],
        "verification_contact": "zubayr-ahmad",
        "required_check": "example-verify",
        "targets_status": "establish_after_first_two_weeks",
        "flake_policy": {
            "retry_until_green_allowed": False,
            "preserve_first_attempt_failures": True,
            "require_owner_repro_expiry_replacement": True,
        },
        "critical_scenarios": {SCENARIO: ["tests/test_chat.py"]},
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
            {"id": "inc-1", "date": "2027-01-02", "summary": "Lost partial text", "regression_test": "tests/test_chat.py::test_stream"}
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
        self.write(
            "tests/test_chat.py",
            "def test_stream(): pass\n\n\nclass ChatTests:\n    def test_partial(self): pass\n\n    def helper(self): pass\n",
        )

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
        record["critical_scenarios"] = {SCENARIO: ["../outside.py"]}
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
        self.assertProblem(record, r"test 'tests/test_gone.py::test_x' does not exist")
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
        record["escaped_incidents"][0]["regression_test"] = "tests/test_gone.py::test_x"
        self.assertProblem(record, r"regression_test 'tests/test_gone.py::test_x' does not exist")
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

    def test_release_approvers_are_pinned(self):
        for approvers in (
            ["someone-else"],
            ["anaswaleedtahir"],
            ["anaswaleedtahir", "zubayr-ahmad", "someone-else"],
            "anaswaleedtahir",
            [True, "zubayr-ahmad"],
            None,
        ):
            record = governance()
            record["release_approvers"] = approvers
            self.assertProblem(record, r"release_approvers must be exactly anaswaleedtahir, zubayr-ahmad")
        record = governance()
        record["verification_contact"] = "someone-else"
        self.assertProblem(record, r"verification_contact must be one of the release approvers")

    def test_the_scenario_inventory_is_pinned(self):
        record = governance()
        record["critical_scenarios"] = {"Everything": ["tests/test_chat.py"]}
        self.assertProblem(record, rf"critical_scenarios must include '{SCENARIO}'")
        record["critical_scenarios"][SCENARIO] = ["tests/test_chat.py"]
        self.assertEqual(self.repo.validate(record), [])  # a repository may add more
        for repository in ("unknown", ["example"], None):
            record = governance()
            record["repository"] = repository
            self.assertProblem(record, r"repository must be one of .*example")
        record = governance()
        record["github_repository"] = "Clip-Insights/other"
        self.assertProblem(record, r"github_repository must be Clip-Insights/example")

    def test_scenarios_need_files_that_contain_tests(self):
        self.repo.write("tests/test_empty.py", '"""def test_in_text(): pass"""\n# def test_comment(): pass\ndef helper(): pass\n')
        self.repo.write("tests/test_broken.py", "def test_x(:\n")
        self.repo.write("src/empty.test.ts", "// it('is commented out', () => {})\nit.skip('later', () => {});\nit.todo('x');\n")
        self.repo.write("src/helper.ts", "it('is not collected', () => {});\n")
        for path in ("README.md", "tests", "tests/test_empty.py", "tests/test_broken.py", "src/empty.test.ts", "src/helper.ts"):
            record = governance()
            record["critical_scenarios"][SCENARIO] = ["tests/test_chat.py", path]
            self.assertProblem(record, rf"'{path}' (does not exist|is not a test file|contains no test)")
        for value in ([True], [{}], [""], "tests/test_chat.py", [["tests/test_chat.py"]]):
            record = governance()
            record["critical_scenarios"][SCENARIO] = value
            self.assertProblem(record, rf"Critical scenario '{SCENARIO}'")

    def test_named_tests_must_exist(self):
        self.repo.write(
            "e2e/panel.spec.ts",
            "// test('old name', async () => {});\nconst site = 'https://a.test/*';\n"
            "test('opens the panel', async () => {});\ntest.describe('group', () => {});\n"
            "it.each([\n  [1, 2],\n])('adds %i', () => {});\n/* */\n",
        )
        named = lambda test: {**governance(), "escaped_incidents": [{**governance()["escaped_incidents"][0], "regression_test": test}]}
        for good in (
            "tests/test_chat.py::test_stream",
            "tests/test_chat.py::test_stream[case-1]",
            "tests/test_chat.py::ChatTests::test_partial",
            'e2e/panel.spec.ts -g "opens the panel"',
            "e2e/panel.spec.ts::adds %i",
        ):
            self.assertEqual(self.repo.validate(named(good)), [], good)
        for bad in (
            "README.md::test_stream",
            "tests/test_chat.py::test_gone",
            "tests/test_chat.py::test_partial",
            "tests/test_chat.py::ChatTests",
            "tests/test_chat.py::ChatTests::helper",
            'e2e/panel.spec.ts -g "old name"',
            'e2e/panel.spec.ts -g "group"',
            'e2e/panel.spec.ts -g "opens"',
        ):
            self.assertProblem(named(bad), r"escaped_incidents 'inc-1' regression_test .*(is not a test file|has no test named)")
        for unnamed in ("tests/test_chat.py", "tests/test_chat.py::", "e2e/panel.spec.ts -g"):
            self.assertProblem(named(unnamed), r"regression_test .* must name a test")
        record = governance()
        record["intermittent_tests"][0]["test"] = "tests/test_chat.py"
        self.assertProblem(record, r"intermittent_tests .* must name a test")

    def test_exceptions_have_a_maximum_length(self):
        for field, days in (("active_exceptions", 120), ("intermittent_tests", 30)):
            record = governance()
            record[field][0]["expires"] = (TODAY + timedelta(days=days)).isoformat()
            self.assertEqual(self.repo.validate(record), [])
            for expires in ((TODAY + timedelta(days=days + 1)).isoformat(), "2036-01-01"):
                record[field][0]["expires"] = expires
                self.assertProblem(record, rf"{field} .* expires more than {days} days ahead")

    def test_field_types_are_enforced(self):
        for value in (True, False, 1, None, [], {}, ["tests/test_chat.py::test_stream"], ""):
            record = governance()
            record["escaped_incidents"][0]["regression_test"] = value
            self.assertProblem(record, r"escaped_incidents 'inc-1' regression_test must be text")
        for field in ("detection_gap", "operational_detection"):
            record = governance()
            record["escaped_incidents"][0][field] = True
            self.assertProblem(record, rf"{field} must be text")
        for field, value, message in (
            ("owner", "someone", r"owner must be a GitHub login with '@'"),
            ("owner", True, r"needs a non-empty owner"),
            ("issue", "later", r"issue must start with owner/repository#number or a GitHub URL"),
            ("id", 7, r"needs a non-empty id"),
            ("expires", 20270115, r"needs a non-empty expires"),
        ):
            record = governance()
            record["active_exceptions"][0][field] = value
            self.assertProblem(record, message)
        for change, message in (
            ({"schema_version": True}, "schema_version must be 1"),
            ({"schema_version": 1.0}, "schema_version must be 1"),
            ({"required_check": True}, "required_check must name"),
            ({"targets_status": ["established"]}, "targets_status must be one of"),
            ({"runbooks": [*governance()["runbooks"], True]}, "Runbook True does not exist"),
            ({"escaped_incidents": None}, "escaped_incidents must be a list"),
        ):
            self.assertProblem({**governance(), **change}, message)
        record = governance()
        record["escaped_incidents"][0]["date"] = "2027-01-16"
        self.assertProblem(record, r"date 2027-01-16 is in the future")
        self.assertEqual(metrics.validate([], self.repo.root, TODAY), ["The governance record must be an object."])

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


class ScenarioMappingTests(unittest.TestCase):
    """Mutations of this repository's own record. Each listed test stays real, so only the mapping can object."""

    UNRELATED = "scripts/factory/test_review.py"

    def setUp(self):
        self.record = json.loads(metrics.GOVERNANCE.read_text(encoding="utf-8"))
        self.scenarios = list(self.record["critical_scenarios"])

    def unmapped(self, record):
        """The scenarios the validator reports as missing a required test."""
        errors = metrics.validate(record, ROOT, datetime.now(timezone.utc).date())
        return {name for name in self.scenarios for e in errors if e.startswith(f"Critical scenario {name!r} must list")}

    def mutated(self, changes):
        record = deepcopy(self.record)
        record["critical_scenarios"].update(changes)
        return record

    def test_replacing_one_scenario_with_an_unrelated_test_fails(self):
        for name in self.scenarios:
            with self.subTest(name):
                self.assertEqual(self.unmapped(self.mutated({name: [self.UNRELATED]})), {name})

    def test_collapsing_every_scenario_to_one_file_fails(self):
        record = self.mutated({name: [self.UNRELATED] for name in self.scenarios})
        self.assertEqual(self.unmapped(record), set(self.scenarios))

    def test_swapping_any_two_scenarios_fails(self):
        tests = self.record["critical_scenarios"]
        for index, first in enumerate(self.scenarios):
            for second in self.scenarios[index + 1 :]:
                with self.subTest(f"{first} <-> {second}"):
                    record = self.mutated({first: tests[second], second: tests[first]})
                    self.assertEqual(self.unmapped(record), {first, second})

    def test_removing_any_required_reference_fails(self):
        for name, required in metrics.REQUIRED_TESTS[self.record["repository"]].items():
            for reference in required:
                with self.subTest(f"{name}: {reference}"):
                    remaining = [t for t in self.record["critical_scenarios"][name] if t != reference]
                    # A filler keeps the list non-empty. It must not be the reference just removed.
                    filler = "scripts/factory/test_metrics.py" if reference == self.UNRELATED else self.UNRELATED
                    self.assertEqual(self.unmapped(self.mutated({name: [*remaining, filler]})), {name})

    def test_a_scenario_may_list_more_tests(self):
        changes = {name: [*tests, self.UNRELATED] for name, tests in self.record["critical_scenarios"].items()}
        self.assertEqual(self.unmapped(self.mutated(changes)), set())

    def test_no_mapping_is_covered_by_another(self):
        for repository, scenarios in metrics.REQUIRED_TESTS.items():
            if repository == "example":
                continue
            for name, required in scenarios.items():
                for other, others in scenarios.items():
                    if name != other:
                        with self.subTest(f"{repository}: {name} / {other}"):
                            self.assertFalse(set(required) <= set(others))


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
