"""Offline policy, Git and model-boundary checks. No provider or application imports."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

try:
    from contextlib import chdir
except ImportError:
    from contextlib import contextmanager

    @contextmanager
    def chdir(path):
        previous = os.getcwd()
        os.chdir(path)
        try:
            yield
        finally:
            os.chdir(previous)

import ai_review as ai
import review

BODY = """## Issue
Fixes #12

## What changed
Show an interrupted message when streaming stops.

## Acceptance criteria
- [x] Keep partial text | `src/chat.test.ts`

## Compatibility
Existing error frames remain supported.

## Recovery
Revert the parser change.
"""
REPO = "Clip-Insights/" + review.POLICY["repository"]
PR = {
    "head": {"repo": {"full_name": REPO}, "sha": "a" * 40},
    "base": {"sha": "b" * 40},
    "number": 4,
    "title": "Handle errors",
    "body": BODY,
    "changed_files": 1,
    "state": "open",
    "draft": False,
}
FILE = {"filename": "src/chat.ts", "patch": "@@ -1 +1 @@\n-old\n+new", "changes": 2}
ROW = {"id": 1, "verdict": "unclear", "reason": "No test changes in the patch."}


def response(rows=None, findings=None):
    data = {"criteria": [ROW] if rows is None else rows, "findings": findings or []}
    return {
        "status": "completed",
        "output": [
            {"type": "reasoning"},
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(data)}]},
        ],
    }


class PolicyTests(unittest.TestCase):
    def test_all_risk_levels_and_unknown_scope(self):
        self.assertEqual(review.assess(["README.md", "docs/article.md"], 3)[0], "low")
        self.assertEqual(review.assess(["docs/article.md", "app/widget.ts"], 3)[0], "medium")
        for paths, lines in [
            ([], 0),
            (["README.md"], 1001),
            (["x"] * 31, 1),
            ([".github/workflows/verify.yml"], 1),
            (["contracts/chat/x"], 1),
            (["scripts/verify"], 1),
            ([".env.production"], 1),
        ]:
            self.assertEqual(review.assess(paths, lines)[0], "high")

    def test_only_small_test_changes_relax_product_rules(self):
        test = {
            "backend": "billing/tests.py",
            "chrome-extension": "src/background/sync/db.test.ts",
            "web-app": "src/pages/Files/Files.test.jsx",
            "main-site": "lib/pricing.test.ts",
        }[review.POLICY["repository"]]
        self.assertEqual(review.assess([test], 10), ("medium", {"Tests only": [test]}))
        for paths, lines in [
            ([test, "README.md"], 10),
            ([test + ".bak"], 10),
            ([test], 1001),
            ([test] * 31, 1),
            (["scripts/test_release.py"], 1),
            (["contracts/test_example.py"], 1),
            (["billing/migrations/test_upgrade.py"], 1),
        ]:
            self.assertEqual(review.assess(paths, lines)[0], "high", paths)

    def test_product_rules(self):
        cases = {
            "backend": [
                "account/models.py",
                "billing/views.py",
                "plans/services.py",
                "videos/views.py",
                "core/isolation.py",
                "sync/views.py",
                "files/views.py",
                "x/migrations/001.py",
            ],
            "chrome-extension": [
                "manifest.config.ts",
                "src/core/storage/clipDb.ts",
                "src/background/sync/db.ts",
                "src/core/auth/session.ts",
                "src/core/api/client.ts",
            ],
            "web-app": [
                "src/pages/Pricing/Pricing.jsx",
                "src/context/AuthContext.jsx",
                "src/services/fileService.js",
                "src/lib/allowance.js",
                "src/services/paddle.js",
            ],
            "main-site": ["app/pricing/page.tsx", "lib/pricing.ts", "lib/site.config.ts", "redirects.json"],
        }
        for name in cases[review.POLICY["repository"]]:
            self.assertEqual(review.assess([name], 1)[0], "high", name)

    def test_template_examples_cannot_supply_evidence(self):
        template = Path(__file__).parents[2] / ".github/pull_request_template.md"
        issue, rows, gaps = review.intent(template.read_text())
        self.assertFalse(issue)
        self.assertTrue(gaps)
        self.assertFalse(any(row["checked"] for row in rows))

    def test_proof_must_match_real_test_or_require_manual_review(self):
        _, rows, gaps = review.intent(BODY.replace("\n", "\r\n"))
        self.assertFalse(gaps)
        row = rows[0]
        tree = ["src/chat.test.ts", "src/chat.ts"]
        self.assertEqual(review.evidence_status(row, tree, []), "Existing test")
        self.assertEqual(review.evidence_status(dict(row, checked=False), tree, []), "Unchecked or malformed")
        for path in ["absent.test.ts", "src/chat.ts", "manual:"]:
            self.assertEqual(review.evidence_status(dict(row, evidence=path), tree, []), "Missing test reference")
        manual = dict(row, evidence="manual: observed a partial answer")
        self.assertIn("Manual", review.evidence_status(manual, tree, []))

    def test_real_git_merge_identity_rename_and_failed_verification(self):
        self._exercise_real_git_flow()

    def _clean_git_env(self, extra=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        if extra:
            env.update(extra)
        return env

    def _exercise_real_git_flow(self):
        git_identity = {
            "GIT_AUTHOR_NAME": "test",
            "GIT_COMMITTER_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }

        def git(*args):
            return subprocess.check_output(["git", *args], env=self._clean_git_env(git_identity), text=True).strip()

        with (
            tempfile.TemporaryDirectory() as root,
            chdir(root),
            patch.dict(os.environ, self._clean_git_env(git_identity), clear=True),
        ):
            git("init", "-q", "-b", "main")
            Path("scripts").mkdir()
            Path("scripts/verify").write_text("review\n")
            git("add", ".")
            base = git("commit-tree", git("write-tree"), "-m", "base")
            git("mv", "scripts/verify", "README.md")
            Path("src").mkdir()
            Path("src/chat.test.ts").write_text("test\n")
            git("add", ".")
            tree = git("write-tree")
            head = git("commit-tree", tree, "-p", base, "-m", "head")
            merge = git("commit-tree", tree, "-p", base, "-p", head, "-m", "merge")
            data = review.report(base, head, BODY, merge, "success")
            self.assertEqual(data["risk"], "high")
            self.assertIn("scripts/verify", data["reasons"]["CI or release policy"])
            self.assertEqual(data["criteria"][0]["status"], "Changed test")
            self.assertEqual(data["gaps"], [])
            self.assertEqual(review.report(base, head, BODY, head, "success")["verify"], "stale")
            self.assertEqual(review.report(base, head, BODY, None, "success")["verify"], "missing revision")
            self.assertTrue(review.report(base, head, BODY, merge, "failure")["gaps"])
            edited = review.report(base, head, BODY.replace("[x]", "[ ]"), merge, "success")
            self.assertNotEqual(data["body_sha256"], edited["body_sha256"])
            self.assertTrue(edited["gaps"])

            # Check the entry point used by Actions, including the report on a failed job.
            event = {"number": 42, "base": {"sha": base}, "head": {"sha": head}, "body": BODY}
            Path("pr.json").write_text(json.dumps({"pull_request": event}))
            env = {
                "GITHUB_EVENT_NAME": "pull_request",
                "GITHUB_EVENT_PATH": "pr.json",
                "GITHUB_RUN_ID": "15",
                "GITHUB_RUN_ATTEMPT": "2",
                "GITHUB_SHA": merge,
                "GITHUB_STEP_SUMMARY": "summary",
                "VERIFY_RESULT": "failure",
            }
            with patch.dict(os.environ, env), patch.object(sys, "argv", ["review", "--ci", "--json", "out.json"]):
                review.main()
            output = json.loads(Path("out.json").read_text())
            self.assertEqual((output["pr"], output["verify"], output["tested"]), (42, "failure", merge))
            self.assertIn("no successful result", Path("summary").read_text())

    def test_ambient_git_dir_in_linked_worktree_is_not_mutated(self):
        clean = self._clean_git_env()
        with tempfile.TemporaryDirectory() as outer:
            main_repo = Path(outer) / "main"
            wt = Path(outer) / "wt"
            subprocess.run(["git", "-c", "init.defaultBranch=main", "init", "-q", str(main_repo)], env=clean, check=True)
            subprocess.run(["git", "-C", str(main_repo), "config", "user.name", "Original Dev"], env=clean, check=True)
            subprocess.run(["git", "-C", str(main_repo), "config", "user.email", "orig@example.invalid"], env=clean, check=True)
            (main_repo / "README.md").write_text("hi\n")
            subprocess.run(["git", "-C", str(main_repo), "add", "README.md"], env=clean, check=True)
            subprocess.run(["git", "-C", str(main_repo), "commit", "-qm", "init"], env=clean, check=True)
            subprocess.run(["git", "-C", str(main_repo), "worktree", "add", "-q", "-b", "wt", str(wt)], env=clean, check=True)
            wt_git_dir = subprocess.check_output(
                ["git", "-C", str(wt), "rev-parse", "--absolute-git-dir"], env=clean, text=True
            ).strip()
            config_path = main_repo / ".git" / "config"
            before = config_path.read_bytes()
            with patch.dict(os.environ, {"GIT_DIR": wt_git_dir, "GIT_WORK_TREE": str(wt)}):
                self._exercise_real_git_flow()
            self.assertEqual(config_path.read_bytes(), before)


class ModelTests(unittest.TestCase):
    def run_review(self, pr=PR, key="test"):
        return ai.review(pr, REPO, "github-test", "review-model", key)

    @patch("ai_review.request")
    def test_missing_key_draft_and_fork_never_make_requests(self, request):
        for pr, key in [
            (PR, ""),
            (dict(PR, draft=True), "test"),
            (dict(PR, head={"repo": None}), "test"),
            (dict(PR, head={"repo": {"full_name": "other/fork"}}), "test"),
        ]:
            with self.assertRaises(ai.Skip):
                self.run_review(pr, key)
        request.assert_not_called()

    @patch("ai_review.request")
    def test_skips_incomplete_stale_or_sensitive_diff_before_sending(self, request):
        for current, files in [
            (dict(PR, changed_files=61), []),
            (dict(PR, title="Edited"), []),
            (PR, []),
            (PR, [dict(FILE, patch="")]),
            (PR, [dict(FILE, changes=3)]),
            (PR, [dict(FILE, previous_filename=".env")]),
            (PR, [dict(FILE, patch="-old\n+" + "x" * 48000)]),
            (PR, [dict(FILE, patch='-old\n+api_key = "synthetic-only"')]),
        ]:
            request.reset_mock()
            request.side_effect = [current, files]
            with self.assertRaises(ai.Skip):
                self.run_review()
            self.assertTrue(all(call.args[0] == "api.github.com" for call in request.call_args_list))

    def test_refusals_partial_results_bad_paths_and_invented_criteria(self):
        for bad in [
            {"status": "incomplete"},
            {"status": "completed", "output": [{"type": "message", "content": [{"type": "refusal"}]}]},
            response([]),
            response([ROW, ROW]),
            response([dict(ROW, id=2)]),
            response([dict(ROW, verdict="approved")]),
            response(findings=[{"file": "other.ts", "problem": "Wrong", "severity": "high"}]),
        ]:
            with self.assertRaises(ai.Skip):
                ai.validate(bad, [ROW], {"src/chat.ts"})

    @patch("ai_review.request")
    def test_scoped_tokens_and_untrusted_markdown(self, request):
        finding = {"file": FILE["filename"], "severity": "high", "problem": "`\n## fake heading\n![pixel](url)"}
        request.side_effect = [PR, [FILE], response(findings=[finding]), PR]
        summary = self.run_review()
        self.assertIn("unclear", summary)
        self.assertIn("**high**", summary)
        self.assertNotIn("\n## fake heading", summary)
        host, path, key, payload = request.call_args_list[2].args
        self.assertEqual((host, path, key), ("api.openai.com", "/v1/responses", "test"))
        self.assertFalse(payload["store"])
        self.assertNotIn("tools", payload)
        self.assertNotIn("github-test", json.dumps(payload))
        self.assertNotIn("Recovery", payload["input"])

    @patch("ai_review.request")
    def test_discard_review_if_revision_moves_during_inference(self, request):
        moved = deepcopy(PR)
        moved["head"]["sha"] = "f" * 40
        request.side_effect = [PR, [FILE], response(), moved]
        with self.assertRaisesRegex(ai.Skip, "Stale"):
            self.run_review()

    @patch("ai_review.request", side_effect=OSError("sensitive upstream error"))
    def test_failure_summary_does_not_echo_error_or_imply_success(self, request):
        with tempfile.TemporaryDirectory() as root:
            event, summary = Path(root) / "event", Path(root) / "summary"
            event.write_text(json.dumps({"pull_request": PR}))
            env = {
                "GITHUB_EVENT_NAME": "pull_request_target",
                "GITHUB_REPOSITORY": REPO,
                "GITHUB_EVENT_PATH": str(event),
                "GITHUB_STEP_SUMMARY": str(summary),
                "GH_TOKEN": "test",
                "REVIEW_KEY": "test",
                "REVIEW_MODEL": "test",
            }
            with patch.dict(os.environ, env), patch("builtins.print") as warning:
                ai.main()
            warning.assert_called_once()
            self.assertIn("Unreviewed", summary.read_text())
            self.assertNotIn("sensitive upstream", summary.read_text())
