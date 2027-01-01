"""Offline negative tests for release gating, image qualification and scheduled checks.

No network, container engine, database or application import: Git runs on a
throwaway repository and the container engine is a recorded fake.
"""

import io
import json
import os
import re
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

import deploy_gate
import gate
import qualify_image as qi
import scheduled

HERE = Path(__file__).resolve().parent
WORKFLOWS = HERE.parents[1] / ".github" / "workflows"
POLICY = json.loads((HERE / "policy.json").read_text(encoding="utf-8"))


def clean_git_env():
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def sh(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, env=clean_git_env(), check=True, capture_output=True, text=True
    ).stdout.strip()


def make_repo(root: Path, previous: str) -> dict[str, str]:
    """main: A -> B, feature: B -> C (unmerged). Returns the SHAs."""
    sh(root, "-c", "init.defaultBranch=main", "init", "-q")
    sh(root, "config", "user.email", "release@example.invalid")
    sh(root, "config", "user.name", "Release test")
    files = {
        ".python-version": "3.13.18\n",
        ".tool-versions": "python 3.13.18\nuv 0.13.15\nprek 0.6.1\n",
        "uv.lock": "version = 1\n",
        "Dockerfile": "FROM scratch\n",
        "contracts/openapi/v1/openapi.json": "{}\n",
        "contracts/http/v1/examples.json": "{}\n",
        "contracts/chat/v1/frames.json": "{}\n",
        "scripts/release/previous_release.json": json.dumps({"baseline": {
            "id": "prod", "commit": previous,
            "provenance": {"deployment_verification_status": "recorded_pending_attestation"}}}),
    }
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    sh(root, "add", "-A")
    sh(root, "commit", "-qm", "A")
    a = sh(root, "rev-parse", "HEAD")
    (root / "app.py").write_text("x = 1\n")
    sh(root, "add", "-A")
    sh(root, "commit", "-qm", "B")
    b = sh(root, "rev-parse", "HEAD")
    sh(root, "checkout", "-qb", "feature")
    (root / "app.py").write_text("x = 2\n")
    sh(root, "commit", "-qam", "C")
    c = sh(root, "rev-parse", "HEAD")
    sh(root, "checkout", "-q", "main")
    return {"a": a, "b": b, "c": c}


def run(name, sha, conclusion="success", status="completed", started="2026-12-21T10:00:00Z", run_id=1,
        app="github-actions"):
    return {"id": run_id, "name": name, "head_sha": sha, "status": status, "conclusion": conclusion,
            "started_at": started, "app": {"slug": app}, "html_url": f"https://example.invalid/{run_id}"}


def runs(*items):
    return {"total_count": len(items), "check_runs": list(items)}


class RepoCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        self.prev = "f" * 40
        self.sha = make_repo(self.repo, self.prev)

    def tearDown(self):
        self.tmp.cleanup()

    def gate(self, sha, check_runs):
        return gate.gate(sha, check_runs, POLICY, "main", self.repo)


class GateTests(RepoCase):
    def test_merged_revision_with_passing_required_check(self):
        b = self.sha["b"]
        result = self.gate(b, runs(run("backend-verify", b)))
        self.assertEqual(result["source_sha"], b)
        self.assertEqual([c["name"] for c in result["required_checks"]], ["backend-verify"])

    def test_refuses_revision_not_on_default_branch(self):
        c = self.sha["c"]
        with self.assertRaisesRegex(gate.GateError, "not on main"):
            self.gate(c, runs(run("backend-verify", c)))

    def test_refuses_short_or_unknown_sha(self):
        with self.assertRaisesRegex(gate.GateError, "40-character"):
            self.gate(self.sha["b"][:12], runs())
        with self.assertRaisesRegex(gate.GateError, "not a commit"):
            self.gate("e" * 40, runs())

    def test_refuses_missing_failed_pending_or_foreign_checks(self):
        b = self.sha["b"]
        cases = {
            "has no run": runs(),
            "completed/failure": runs(run("backend-verify", b, conclusion="failure")),
            "in_progress/None": runs(run("backend-verify", b, status="in_progress", conclusion=None)),
            "completed/skipped": runs(run("backend-verify", b, conclusion="skipped")),
        }
        for message, payload in cases.items():
            with self.subTest(message), self.assertRaisesRegex(gate.GateError, re.escape(message)):
                self.gate(b, payload)
        with self.assertRaisesRegex(gate.GateError, "has no run"):
            self.gate(b, runs(run("backend-verify", b, app="some-other-app")))

    def test_refuses_check_that_ran_on_another_revision(self):
        b = self.sha["b"]
        with self.assertRaisesRegex(gate.GateError, "ran on"):
            self.gate(b, runs(run("backend-verify", self.sha["a"])))

    def test_latest_attempt_wins(self):
        b = self.sha["b"]
        rerun_fixed = runs(run("backend-verify", b, "failure", run_id=1),
                           run("backend-verify", b, started="2026-12-21T11:00:00Z", run_id=2))
        self.assertEqual(self.gate(b, rerun_fixed)["required_checks"][0]["id"], 2)
        rerun_broke = runs(run("backend-verify", b, run_id=1),
                           run("backend-verify", b, "failure", started="2026-12-21T11:00:00Z", run_id=2))
        with self.assertRaisesRegex(gate.GateError, "failure"):
            self.gate(b, rerun_broke)

    def test_stale_commit_and_queued_rerun_hold_release(self):
        a, b = self.sha["a"], self.sha["b"]
        with self.assertRaisesRegex(gate.GateError, "latest merged"):
            self.gate(a, runs(run("backend-verify", a)))
        with self.assertRaisesRegex(gate.GateError, "queued"):
            self.gate(b, runs(run("backend-verify", b),
                              run("backend-verify", b, None, "queued", None, 2)))

    def test_refuses_invalid_check_run_id(self):
        b = self.sha["b"]
        for bad_id in (None, 0, -1, True, "1"):
            with self.subTest(bad_id=bad_id), self.assertRaisesRegex(gate.GateError, "invalid run id"):
                self.gate(b, runs(run("backend-verify", b, run_id=bad_id)))

    def test_refuses_truncated_check_list(self):
        b = self.sha["b"]
        payload = runs(run("backend-verify", b))
        payload["total_count"] = 150
        with self.assertRaisesRegex(gate.GateError, "paginated"):
            self.gate(b, payload)

    def test_ambient_git_dir_in_linked_worktree_is_not_mutated(self):
        with tempfile.TemporaryDirectory() as outer:
            main_repo = Path(outer) / "main"
            wt = Path(outer) / "wt"
            sh(outer, "-c", "init.defaultBranch=main", "init", "-q", str(main_repo))
            sh(main_repo, "config", "user.name", "Original Dev")
            sh(main_repo, "config", "user.email", "orig@example.invalid")
            (main_repo / "README.md").write_text("hi\n")
            sh(main_repo, "add", "README.md")
            sh(main_repo, "commit", "-qm", "init")
            sh(main_repo, "worktree", "add", "-q", "-b", "wt", str(wt))
            wt_git_dir = sh(wt, "rev-parse", "--absolute-git-dir")
            config_path = main_repo / ".git" / "config"
            before = config_path.read_bytes()
            with tempfile.TemporaryDirectory() as inner, patch.dict(os.environ, {"GIT_DIR": wt_git_dir, "GIT_WORK_TREE": str(wt)}):
                inner_sha = make_repo(Path(inner), self.prev)
                result = gate.gate(inner_sha["b"], runs(run("backend-verify", inner_sha["b"])), POLICY, "main", Path(inner))
                self.assertEqual(result["source_sha"], inner_sha["b"])
            self.assertEqual(config_path.read_bytes(), before)


class EvidenceTests(RepoCase):
    def inputs(self):
        b = self.sha["b"]
        gate_result = self.gate(b, runs(run("backend-verify", b)))
        image = {"source_sha": b, "result": "passed", "image_id": "sha256:" + "1" * 64, "checks": []}
        rehearsal = {"status": "passed", "candidate_revision": b, "base_revision": self.prev, "failures": [],
                     "fresh_db_migrations_verified": True, "candidate_migrations_applied": 1,
                     "models_seeded": 15, "old_models_total": 15,
                     "old_inserts_ok": 15, "old_reads_ok": 15, "old_updates_ok": 15}
        return gate_result, image, rehearsal

    def evidence(self, gate_result, image, rehearsal):
        return gate.evidence(gate_result, image, rehearsal, POLICY, self.repo)

    def test_complete_record(self):
        record = self.evidence(*self.inputs())
        self.assertEqual(record["source_sha"], self.sha["b"])
        self.assertEqual(record["artifact"]["image_id"], "sha256:" + "1" * 64)
        self.assertEqual(record["previous_known_good"]["commit"], self.prev)
        self.assertTrue(record["pins"]["uv_lock"].startswith("sha256:"))
        self.assertEqual(record["pins"]["uv"], "0.13.15")
        self.assertEqual(record["release_approvers"], ["anaswaleedtahir", "zubayr-ahmad"])
        self.assertEqual(record["live_qualification_policy"],
                         "existing_approved_test_accounts_where_configured_no_paid_calls")
        self.assertTrue(all(v.startswith("sha256:") for v in record["contracts"].values()))
        self.assertEqual(len(record["open_risks"]), 1)

    def test_contract_digest_reads_the_commit_not_the_working_tree(self):
        first = self.evidence(*self.inputs())["contracts"]["openapi"]
        (self.repo / "contracts/openapi/v1/openapi.json").write_text('{"edited": true}\n')
        self.assertEqual(self.evidence(*self.inputs())["contracts"]["openapi"], first)

    def test_refuses_mismatched_failed_or_unidentified_image(self):
        mutations = {
            "qualified for": lambda image: image.update(source_sha=self.sha["a"]),
            "qualification failed": lambda image: image.update(result="failed", failures=["revision label"]),
            "not a sha256 digest": lambda image: image.update(image_id="clipinsights:latest"),
        }
        for message, mutate in mutations.items():
            gate_result, image, rehearsal = self.inputs()
            mutate(image)
            with self.subTest(message), self.assertRaisesRegex(gate.GateError, message):
                self.evidence(gate_result, image, rehearsal)

    def test_refuses_failed_check(self):
        result, image, rehearsal = self.inputs()
        result["required_checks"][0]["conclusion"] = "failure"
        with self.assertRaisesRegex(gate.GateError, "unsuccessful"):
            self.evidence(result, image, rehearsal)

    def test_refuses_gate_without_checks(self):
        gate_result, image, rehearsal = self.inputs()
        gate_result["required_checks"] = []
        with self.assertRaisesRegex(gate.GateError, "no passed required checks"):
            self.evidence(gate_result, image, rehearsal)

    def test_migration_rehearsal_must_have_run_on_this_revision_and_passed(self):
        b = self.sha["b"]
        mutations = [
            ("ran on", {"candidate_revision": self.sha["a"]}),
            ("ran on", {"candidate_revision": f"{b}-dirty"}),
            ("ran on None", {"candidate_revision": None}),
            ("not the previous release", {"base_revision": self.sha["a"]}),
            ("fresh database", {"fresh_db_migrations_verified": False}),
            ("fresh database", {"fresh_db_migrations_verified": "true"}),
            ("'failed'", {"status": "failed"}),
            ("'inapplicable'", {"status": "inapplicable"}),
            ("not passed", {"failures": [{"phase": "old insert", "target": "x", "error": "y"}]}),
            ("every previous model", {"old_models_total": 0, "models_seeded": 0, "old_inserts_ok": 0,
                                      "old_reads_ok": 0, "old_updates_ok": 0}),
            ("every previous model", {"old_updates_ok": 14}),
        ]
        for message, change in mutations:
            gate_result, image, rehearsal = self.inputs()
            rehearsal.update(change)
            with self.subTest(change=change), self.assertRaisesRegex(gate.GateError, message):
                self.evidence(gate_result, image, rehearsal)


class TestLauncherTests(unittest.TestCase):
    """./scripts/test-backend against a recorded container engine: what it mounts, and when it stops."""

    ENGINE = """#!/bin/sh
[ "$1" = run ] || exit 0
for arg in "$@"; do
  case "$arg" in
    *:/suite:Z) cp -R "${arg%:/suite:Z}/.contract-base/." "$RECORD" ;;
    *:/report:Z) [ -z "$REPORT" ] || echo "$REPORT" > "${arg%:/report:Z}/migration-rehearsal.json" ;;
  esac
done
exit "${ENGINE_EXIT:-0}"
"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.source, self.clone, self.record = root / "source", root / "clone", root / "record"
        self.record.mkdir()
        self.reports = root / "reports"
        self.engine = root / "engine"
        self.engine.write_text(self.ENGINE)
        self.engine.chmod(0o755)
        self.source.mkdir()
        make_repo(self.source, "0" * 40)
        for name in ("scripts/test-backend", "scripts/isolation/Containerfile", "pyproject.toml", ".cockroach-image"):
            target = self.source / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((HERE.parents[1] / name).read_bytes())
        (self.source / "scripts/test-backend").chmod(0o755)
        sh(self.source, "add", "-A")
        sh(self.source, "commit", "-qm", "launcher")
        sh(root, "clone", "-q", "--depth=1", f"file://{self.source}", str(self.clone))
        sh(self.clone, "update-ref", "-d", "refs/remotes/origin/main")

    def launch(self, *args, **env):
        return subprocess.run(
            ["./scripts/test-backend", *args], cwd=self.clone, capture_output=True, text=True,
            env={**clean_git_env(), "CONTAINER_ENGINE": str(self.engine), "RECORD": str(self.record), **env},
        )

    def test_focused_tests_run_in_a_shallow_clone_without_a_base_revision(self):
        result = self.launch("videos/test_chat_contract.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.record / "REVISION").exists())

    def test_report_names_the_tested_commit_and_marks_edited_files(self):
        self.launch("--rehearse-migrations")
        head = sh(self.clone, "rev-parse", "HEAD")
        self.assertEqual((self.record / "CANDIDATE").read_text().strip(), head)
        (self.clone / "new_migration.py").write_text("x = 1\n")
        self.launch("--rehearse-migrations")
        self.assertEqual((self.record / "CANDIDATE").read_text().strip(), f"{head}-dirty")

    def test_a_run_without_a_report_leaves_no_earlier_report(self):
        report = self.reports / "migration-rehearsal.json"
        env = {"CLIP_TEST_REPORT_DIR": str(self.reports)}
        self.assertEqual(self.launch("--rehearse-migrations", REPORT="{}", **env).returncode, 0)
        self.assertTrue(report.exists())
        self.assertEqual(self.launch("--rehearse-migrations", ENGINE_EXIT="1", **env).returncode, 1)
        self.assertFalse(report.exists())


SHA = "a" * 40
LOCK = """django==6.0.1
    # via clip-insights
psycopg==3.3.2
colorama==0.4.6 ; sys_platform == 'win32'
"""


class FakeEngine:
    def __init__(self, inspect=None, probe=None, deploy_rc=0, server_rc=0):
        self.inspect = inspect if inspect is not None else {
            "Id": "sha256:" + "2" * 64, "RepoDigests": [],
            "Config": {"User": "appuser", "Cmd": ["/app/entrypoint.sh"],
                       "Labels": {qi.REVISION_LABEL: SHA}}}
        self.probe = probe if probe is not None else {
            "env_files": [], "cert": "ok", "dists": {"Django": "6.0.1", "psycopg": "3.3.2", "pip": "25.0"}}
        self.deploy_rc = deploy_rc
        self.server_rc = server_rc
        self.calls = []

    def __call__(self, cmd):
        self.calls.append(list(cmd))
        if cmd[1:3] == ["image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps([self.inspect]), "")
        if qi.SERVER_PROBE in cmd:
            return subprocess.CompletedProcess(cmd, self.server_rc, "", "")
        if "-c" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "noise\n" + json.dumps(self.probe), "")
        return subprocess.CompletedProcess(cmd, self.deploy_rc, "", "" if self.deploy_rc == 0 else "SystemCheckError")


class QualifyImageTests(unittest.TestCase):
    def qualify(self, engine):
        return qi.qualify("clipinsights-release:test", SHA, LOCK, runner=engine)

    def test_good_image_passes_and_never_uses_the_network(self):
        engine = FakeEngine()
        report = self.qualify(engine)
        self.assertEqual(report["result"], "passed", report["failures"])
        self.assertEqual(report["image_id"], "sha256:" + "2" * 64)
        for call in engine.calls:
            if call[1] == "run":
                self.assertIn("--network", call)
                self.assertEqual(call[call.index("--network") + 1], "none")
                self.assertIn("never", call)
        deploy = engine.calls[-1]
        self.assertIn("DJANGO_ENV=production", deploy)
        keys = {arg for arg in deploy if arg.startswith("SECRET_KEY=")}
        self.assertEqual(len(keys), 1)
        self.assertNotIn(keys.pop(), {arg for arg in qi.controlled_env() if arg.startswith("SECRET_KEY=")})

    def failure(self, engine):
        return self.qualify(engine)["failures"]

    def test_each_defect_fails_its_own_check(self):
        inspect = FakeEngine().inspect
        cases = {
            "revision label": FakeEngine(inspect={**inspect, "Config": {
                **inspect["Config"], "Labels": {qi.REVISION_LABEL: "b" * 40}}}),
            "non-root user": FakeEngine(inspect={**inspect, "Config": {**inspect["Config"], "User": ""}}),
            "entrypoint": FakeEngine(inspect={**inspect, "Config": {**inspect["Config"], "Cmd": ["sh"]}}),
            "no environment files": FakeEngine(probe={**FakeEngine().probe, "env_files": ["/app/.env"]}),
            "database certificate": FakeEngine(probe={**FakeEngine().probe,
                                                      "cert": "FileNotFoundError: /app/root.crt"}),
            "cleartext HTTP/2 server": FakeEngine(server_rc=1),
            "production settings check": FakeEngine(deploy_rc=1),
        }
        for name, engine in cases.items():
            with self.subTest(name):
                self.assertEqual(self.failure(engine), [name])

    def test_installed_packages_must_match_the_lock(self):
        probe = deepcopy(FakeEngine().probe)
        probe["dists"]["Django"] = "6.0.2"
        del probe["dists"]["psycopg"]
        report = self.qualify(FakeEngine(probe=probe))
        detail = next(c["detail"] for c in report["checks"] if c["name"] == "locked production install")
        self.assertIn("psycopg is locked but not installed", detail)
        self.assertIn("django 6.0.2 is installed but uv.lock pins 6.0.1", detail)

    def test_development_dependencies_in_the_image_fail(self):
        probe = deepcopy(FakeEngine().probe)
        probe["dists"]["pytest"] = "9.0.0"
        report = self.qualify(FakeEngine(probe=probe))
        self.assertEqual(report["failures"], ["locked production install"])

    def test_platform_specific_lock_entries_are_optional(self):
        self.assertEqual(qi.compare_packages({"Django": "6.0.1", "psycopg": "3.3.2"},
                                             *qi.parse_lock_export(LOCK)), [])

    def test_unpinned_or_empty_lock_export_is_refused(self):
        with self.assertRaisesRegex(ValueError, "unpinned"):
            qi.parse_lock_export("django>=6\n")
        with self.assertRaisesRegex(ValueError, "no packages"):
            qi.parse_lock_export("# nothing\n")

    def test_engine_errors_hold_the_release(self):
        for engine in (FakeEngine(deploy_rc=qi.ENGINE_ERROR), FakeEngine(server_rc=qi.ENGINE_ERROR)):
            with self.assertRaisesRegex(RuntimeError, "container engine"):
                self.qualify(engine)


class ScheduledTests(unittest.TestCase):
    def test_private_and_paid_checks_are_disabled_with_a_reason_and_owner(self):
        for check in POLICY["checks"]:
            with self.subTest(check["id"]):
                self.assertTrue(check["owner"])
                if check["kind"] in {"live-private", "live-paid"}:
                    self.assertFalse(check["enabled"])
                    self.assertTrue(check["disabled_reason"])
                    with self.assertRaisesRegex(scheduled.CheckRefused, "disabled"):
                        scheduled.require(POLICY, check["id"], {v: "set" for v in check["requires_variables"]})

    def test_scheduled_checks_are_bounded(self):
        for check in POLICY["checks"]:
            if check["trigger"] == "scheduled" and check.get("enabled"):
                with self.subTest(check["id"]):
                    self.assertLessEqual(check["timeout_minutes"], 30)

    def test_gate_checks_cannot_run_as_scheduled_jobs(self):
        with self.assertRaisesRegex(scheduled.CheckRefused, "pull-request gate"):
            scheduled.require(POLICY, "backend-verify", {})

    def test_live_health_needs_its_variable(self):
        with self.assertRaisesRegex(scheduled.CheckRefused, "CLIP_LIVE_API_ORIGIN"):
            scheduled.require(POLICY, "live-health", {})

    def test_disabled_check_exits_78(self):
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(scheduled.main(["require", "live-model-eval"], env={}), scheduled.DISABLED)
        self.assertIn("disabled", err.getvalue())

    def test_only_bare_allowlisted_https_origins(self):
        for origin in ["http://clipinsights-159611886407.europe-west1.run.app", "https://clipinsights-159611886407.europe-west1.run.app/admin",
                       "https://user:pw@clipinsights-159611886407.europe-west1.run.app", "https://evil.example",
                       "https://clipinsights-159611886407.europe-west1.run.app?x=1"]:
            with self.subTest(origin), self.assertRaises(scheduled.CheckRefused):
                scheduled.allowed_origin(POLICY, origin)
        self.assertEqual(scheduled.allowed_origin(POLICY, "https://clipinsights-159611886407.europe-west1.run.app/"),
                         "https://clipinsights-159611886407.europe-west1.run.app")

    def test_health_is_bounded_and_reports_version(self):
        calls, sleeps = [], []

        def flaky(url, timeout):
            calls.append((url, timeout))
            return (503, b"") if len(calls) == 1 else (200, b'{"status": "healthy", "version": "abc"}')

        result = scheduled.health(POLICY, "https://clipinsights-159611886407.europe-west1.run.app", flaky, sleeps.append)
        self.assertEqual(result, {"url": "https://clipinsights-159611886407.europe-west1.run.app/health/", "result": "available",
                                  "attempts": 2, "version": "abc"})
        self.assertEqual(calls[0][1], scheduled.TIMEOUT_SECONDS)

        calls.clear()

        def down(url, timeout):
            calls.append(url)
            raise TimeoutError("timed out")

        result = scheduled.health(POLICY, "https://clipinsights-159611886407.europe-west1.run.app", down, sleeps.append)
        self.assertEqual(result["result"], "unavailable")
        self.assertEqual(len(calls), scheduled.ATTEMPTS)

    def test_unhealthy_body_is_not_available(self):
        result = scheduled.health(POLICY, "https://clipinsights-159611886407.europe-west1.run.app",
                                  lambda url, timeout: (200, b'{"status": "degraded"}'), lambda s: None)
        self.assertEqual(result["result"], "unavailable")

    def test_no_redirect_handler_refuses_redirects(self):
        handler = scheduled.NoRedirect()
        self.assertIsNone(handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example"))
        result = scheduled.health(POLICY, "https://clipinsights-159611886407.europe-west1.run.app",
                                  lambda url, timeout: (302, b""), lambda s: None)
        self.assertEqual(result["result"], "unavailable")


class DeployGateTests(unittest.TestCase):
    """The Cloud Build step that waits for GitHub, on a fake API and clock."""

    SHA = "a" * 40

    def wait(self, *answers, tip=SHA):
        """Each answer is a check-run list or an error; the last one repeats."""
        self.now, self.polls = 0.0, 0

        def get(path):
            if path.endswith("/commits/main"):
                return {"sha": tip}
            answer = answers[min(self.polls, len(answers) - 1)]
            self.polls += 1
            if isinstance(answer, Exception):
                raise answer
            return {"total_count": len(answer), "check_runs": answer}

        def sleep(seconds):
            self.now += seconds

        with redirect_stdout(io.StringIO()):
            return deploy_gate.wait(self.SHA, POLICY, get, lambda: self.now, sleep)

    def check(self, **kwargs):
        return run("backend-verify", self.SHA, **kwargs)

    def test_waits_until_the_check_exists_and_passes(self):
        running = self.check(status="in_progress", conclusion=None)
        passed = self.wait([], [running], URLError("rate limited"), [self.check()])
        self.assertEqual([c["name"] for c in passed], ["backend-verify"])
        self.assertEqual(self.polls, 4)

    def test_a_failed_check_stops_without_waiting(self):
        for conclusion in ("failure", "cancelled", "skipped", "timed_out"):
            with self.subTest(conclusion), self.assertRaisesRegex(gate.GateError, conclusion):
                self.wait([self.check(conclusion=conclusion)])
            self.assertEqual(self.now, 0)

    def test_a_running_retry_of_a_passed_check_is_waited_for(self):
        retry = self.check(status="queued", conclusion=None, run_id=2)
        with self.assertRaisesRegex(gate.GateError, "failure"):
            self.wait([self.check(), retry], [self.check(), self.check(conclusion="failure", run_id=2)])

    def test_gives_up_when_a_pass_never_arrives(self):
        foreign = run("backend-verify", self.SHA, app="someone-else")
        for name, answer in {"missing": [], "same name, other app": [foreign], "GitHub down": URLError("down")}.items():
            with self.subTest(name), self.assertRaisesRegex(gate.GateError, "gave up"):
                self.wait(answer)
            self.assertLessEqual(self.now, deploy_gate.TIMEOUT_SECONDS)

    def test_an_older_build_does_not_replace_a_newer_revision(self):
        with self.assertRaisesRegex(gate.GateError, "main has moved"):
            self.wait([self.check()], tip="b" * 40)

    def test_polling_stays_within_the_anonymous_api_limit(self):
        with self.assertRaises(gate.GateError):
            self.wait([])
        self.assertLess(self.polls, 60)

    def test_deploy_is_the_last_step_after_both_checks(self):
        text = (HERE.parents[1] / "cloudbuild.yaml").read_text(encoding="utf-8")
        steps = re.findall(r"(?m)^  - id: (.+)$", text)
        self.assertEqual(steps, ["Build", "Push", "Wait for GitHub checks", "Check migrations", "Deploy"])
        self.assertNotIn("allowFailure", text)
        self.assertNotIn("allowExitCodes", text)
        self.assertNotIn("waitFor", text)
        self.assertIn("args: [-B, scripts/release/deploy_gate.py, --sha, $COMMIT_SHA]", text)
        self.assertEqual(re.findall(r"manage\.py .*?(?= \|\|)", text), ["manage.py migrate --check --plan"])
        self.assertIn("PGOPTIONS=-c default_transaction_read_only=on", text)

    def test_http2_to_the_container_ships_with_a_server_that_accepts_it(self):
        """Either one alone breaks production: Cloud Run sends h2c to whatever entrypoint.sh starts."""
        root = HERE.parents[1]
        deploy = (root / "cloudbuild.yaml").read_text(encoding="utf-8").split("- id: Deploy\n")[1]
        self.assertRegex(deploy, r"(?m)^      - --use-http2$")
        server = re.search(r"(?m)^exec (?:.*\\\n)*.*$", (root / "entrypoint.sh").read_text(encoding="utf-8"))[0]
        self.assertRegex(server, r"\Aexec granian core\.asgi:application ")
        self.assertIn("--http auto", server)


class WorkflowSeparationTests(unittest.TestCase):
    """Live and external checks stay out of the PR gate; release jobs hold no credentials."""

    def read(self, name):
        return (WORKFLOWS / name).read_text(encoding="utf-8")

    def test_required_checks_are_jobs_of_the_verify_workflow(self):
        verify = self.read("verify.yml")
        for check in POLICY["required_checks"]:
            self.assertRegex(verify, rf"(?m)^\s+name: {re.escape(check['name'])}$")

    def test_pull_request_checks_in_the_policy_are_jobs_without_path_filters_or_secrets(self):
        workflows = {"verify.yml": ["backend-verify"], "pr-checks.yml": ["image-build", "dependency-review"]}
        self.assertEqual([c["id"] for c in POLICY["checks"] if c["trigger"] == "pull-request"],
                         [name for names in workflows.values() for name in names])
        for workflow, names in workflows.items():
            text = self.read(workflow)
            self.assertNotRegex(text, r"(?m)^\s+paths(-ignore)?:")
            self.assertNotIn("secrets.", text)
            for name in names:
                self.assertRegex(text, rf"(?m)^    name: {re.escape(name)}$")

    def test_a_push_is_compared_with_the_revision_it_replaced(self):
        base = re.search(r"CLIP_CONTRACT_BASE: \$\{\{ (.+) \}\}", self.read("verify.yml"))[1].split(" || ")
        self.assertLess(base.index("github.event.before"), base.index("github.sha"))

    def test_pull_request_workflows_never_run_live_checks(self):
        live = [c["id"] for c in POLICY["checks"] if c["kind"].startswith("live")]
        for path in WORKFLOWS.glob("*.yml"):
            text = path.read_text(encoding="utf-8")
            if re.search(r"(?m)^\s+(pull_request|pull_request_target|merge_group):", text):
                with self.subTest(path.name):
                    self.assertNotIn("scripts/release/scheduled.py", text)
                    self.assertNotIn("vars.CLIP_LIVE", text)
                    for check_id in live:
                        self.assertNotIn(check_id, text)

    def test_scheduled_workflow_is_not_a_gate_and_runs_no_private_checks(self):
        text = self.read("scheduled.yml")
        self.assertNotRegex(text, r"(?m)^\s+(pull_request|pull_request_target|merge_group|push):")
        self.assertNotIn("secrets.", text)
        for check in POLICY["checks"]:
            if not check.get("enabled", True):
                self.assertNotIn(check["id"], text)

    def test_release_workflow_cannot_publish_or_deploy(self):
        text = self.read("release-candidate.yml")
        for forbidden in ["secrets.", "docker push", "gcloud", "id-token", "contents: write", "packages: write"]:
            with self.subTest(forbidden):
                self.assertNotIn(forbidden, text)
        self.assertIn("head_repository.full_name == github.repository", text)
        self.assertIn("conclusion == 'success'", text)
        self.assertIn("event == 'push'", text)
        self.assertNotIn("git fetch", text)
        self.assertIn("refs/release/main", text)

    def test_security_scanning_dependabot_and_env_example_are_present(self):
        repo_root = HERE.parents[1]
        env_example = (repo_root / ".env.example").read_text(encoding="utf-8")
        for key in (
            "SECRET_KEY=",
            "CORS_ALLOWED_ORIGINS=",
            "CSRF_TRUSTED_ORIGINS=",
            "JWT_ACCESS_TOKEN_LIFETIME_MINUTES=",
            "JWT_ROTATE_REFRESH_TOKENS=True",
            "JWT_BLACKLIST_AFTER_ROTATION=True",
            "PADDLE_ENV=sandbox",
            "THROTTLE_PASSWORD_CHANGE=5/hour",
            "GOOGLE_APPLICATION_CREDENTIALS=",
        ):
            self.assertIn(key, env_example)
        self.assertNotIn("PADDLE_ENVIRONMENT=", env_example)
        active_lines = {
            line.strip()
            for line in env_example.splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
        for blank_optional in (
            "LLM_MODEL=",
            "LLM_TEMPERATURE=",
            "LLM_MAX_OUTPUT_TOKENS=",
            "EMBEDDING_MODEL=",
            "EMBEDDING_DIMENSIONS=",
            "STORAGE_PUBLIC_URL_BASE=",
            "PRIVATE_STORAGE_PROVIDER=",
        ):
            self.assertNotIn(blank_optional, active_lines)

        dependabot = (repo_root / ".github" / "dependabot.yml").read_text(encoding="utf-8")
        for ecosystem in ('package-ecosystem: "uv"', 'package-ecosystem: "docker"', 'package-ecosystem: "github-actions"'):
            self.assertIn(ecosystem, dependabot)
        self.assertNotIn("labels:", dependabot)

        codeql = self.read("codeql.yml")
        self.assertIn("github/codeql-action/init@", codeql)
        self.assertIn("github/codeql-action/analyze@", codeql)
        self.assertIn("languages: python", codeql)
        self.assertIn("security-events: write", codeql)


if __name__ == "__main__":
    unittest.main()
