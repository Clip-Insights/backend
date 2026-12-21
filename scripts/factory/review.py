"""Advisory PR evidence. Uses only Git objects, never imports the application."""

import argparse
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

POLICY = json.loads(Path(__file__).with_name("policy.json").read_text())
COMMON = {
    "CI or release policy": r"^(\.github/|scripts/|\.env($|\.)|\.gcloudignore$|Dockerfile|entrypoint\.sh$|vercel\.json$|prek\.toml$|AGENTS\.md$|\.tool-versions$|\.nvmrc$|\.python-version$|\.cockroach-image$)",
    "Build or dependency configuration": r"^(package(-lock)?\.json|pyproject\.toml|uv\.lock|(?:vite|next|velite|eslint|vitest|playwright)\.config\..+|tsconfig\.json)$",
    "Shared contracts": r"^contracts/",
    "Schema migration": r"(^|/)migrations?(/|\.)",
    "Sensitive file": r"(^|/)(\.env($|\.)|[^/]+\.(pem|p12|key)$|credentials\.json$)",
}
TEST = re.compile(r"(^|/)(tests?\.py|test_[^/]+\.py|[^/]+_test\.py|[^/]+\.(test|spec)\.[cm]?[jt]sx?)$")


def assess(paths, lines):
    reasons = {}
    tests_only = bool(paths) and all(re.fullmatch(POLICY["test_path"], p) for p in paths)
    rules = COMMON if tests_only else {**COMMON, **POLICY["sensitive"]}
    for label, pattern in rules.items():
        hits = [p for p in paths if re.search(pattern, p, re.I)]
        if hits:
            reasons[label] = hits
    if not paths:
        reasons["Unknown scope"] = []
    if len(paths) > 30 or lines > 1000:
        reasons["Broad change"] = []
    if reasons:
        return "high", reasons
    if tests_only:
        return "medium", {"Tests only": paths}
    if all(re.fullmatch(r"(?:README|CONTRIBUTING|docs/.+)\.md", p) for p in paths):
        return "low", {"Documentation only": paths}
    return "medium", {"Review changed behavior": paths}


def section(body, name):
    start = re.search(rf"^##[ \t]+{re.escape(name)}[ \t]*$", body, re.I | re.M)
    if not start:
        return ""
    return re.split(r"^#{1,2}[ \t]", body[start.end() :], maxsplit=1, flags=re.M)[0].strip()


def intent(body):
    clean = re.sub(r"<!--.*?-->", "", body.replace("\r", ""), flags=re.S)
    issue = section(clean, "Issue")
    criteria = []
    for line in section(clean, "Acceptance criteria").splitlines():
        if not line.strip():
            continue
        item = re.fullmatch(r"\s*[-*]\s+\[([ xX])\]\s*(.*?)", line)
        text, _, proof = (item[2] if item else line).partition("|")
        criteria.append(
            {
                "outcome": text.strip(),
                "checked": bool(item and item[1].lower() == "x"),
                "evidence": proof.strip().strip("`"),
            }
        )
    missing = []
    if not re.search(r"(?:#|https://github\.com/[\w.-]+/[\w.-]+/issues/)[1-9]\d*\b", issue):
        missing.append("Link the issue under ## Issue.")
    for name in ("What changed", "Compatibility", "Recovery"):
        if section(clean, name).lower().strip(" -.*") in ("", "todo", "tbd", "n/a"):
            missing.append(f"Describe {name.lower()}.")
    if not criteria:
        missing.append("List at least one acceptance criterion.")
    return issue, criteria, missing


def evidence_status(row, tree, changed):
    if not row["outcome"] or not row["checked"]:
        return "Unchecked or malformed"
    path = row["evidence"]
    if path.startswith("manual:") and path[7:].strip():
        return "Manual observation to confirm"
    if path not in tree or not TEST.search(path):
        return "Missing test reference"
    return "Changed test" if path in changed else "Existing test"


def git(*args):
    return subprocess.check_output(["git", *args]).decode("utf-8", "replace")


def revision(ref):
    return git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").strip()


def report(base, head, body, tested=None, result="not run"):
    base, head = revision(base), revision(head)
    diff = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "-z", f"{base}...{head}"]
    # Treat renames as deletion + addition so moving sensitive code cannot lower risk.
    paths = git(*diff, "--name-only").split("\0")[:-1]
    stats = git(*diff, "--numstat").split("\0")[:-1]
    lines = sum(int(n) for stat in stats for n in stat.split("\t", 2)[:2] if n.isdigit())
    risk, reasons = assess(paths, lines)
    tree = set(git("ls-tree", "-r", "-z", "--name-only", head).split("\0")[:-1])
    issue, criteria, gaps = intent(body)
    for index, row in enumerate(criteria, 1):
        row["status"] = evidence_status(row, tree, paths)
        if row["status"] not in ("Changed test", "Existing test"):
            gaps.append(f"Criterion {index} needs human confirmation or test evidence.")
    if result == "success" and not tested:
        result = "missing revision"
    if tested:
        parents = git("show", "-s", "--format=%P", revision(tested)).split()
        if parents != [base, head]:
            gaps.append("Tested commit does not match this base and head.")
            result = "stale"
    if result != "success":
        gaps.append("Verify has no successful result for this revision.")
    return {
        "repository": POLICY["repository"],
        "base": base,
        "head": head,
        "tested": tested,
        "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
        "verify": result,
        "risk": risk,
        "reasons": reasons,
        "files": len(paths),
        "lines": lines,
        "issue": issue,
        "criteria": criteria,
        "gaps": gaps,
        "changed_tests": [p for p in paths if p in tree and TEST.search(p)],
        "review": "human required",
        "ai": "See AI review in Actions for this head and description. Missing results mean unreviewed.",
    }


def literal(value):
    # Keep filenames, issue text and model output out of Markdown and workflow commands.
    text = " ".join(str(value).replace("`", "'").split())[:320]
    return "`" + (text or "missing") + "`"


def markdown(data):
    lines = [
        f"## Factory evidence · {data['risk']} risk · human review required",
        f"**Verify** {literal(data['verify'])} · {data['files']} paths · {data['lines']} changed lines",
        f"- Base {literal(data['base'])}",
        f"- Head {literal(data['head'])}",
        f"- Verification target {literal(data['tested'] or 'none')}",
        f"- PR description SHA-256 {literal(data['body_sha256'])}",
        f"- Issue {literal(data['issue'] or 'missing')}",
        "",
        "### Risk factors",
    ]
    for reason, paths in data["reasons"].items():
        examples = ", ".join(map(literal, paths[:3]))
        lines.append(f"- {reason} {examples}" + (" …" if len(paths) > 3 else ""))
    lines += [
        "",
        "### Acceptance evidence",
        "Test references establish presence only. Confirm coverage and skips.",
        "",
    ]
    for i, row in enumerate(data["criteria"][:50], 1):
        lines.append(f"{i}. **{row['status']}** {literal(row['outcome'])} → {literal(row['evidence'] or 'none')}")
    if len(data["criteria"]) > 50:
        lines.append("Showing the first 50 criteria. See the JSON report for the full list.")
    lines += ["", "### Follow-up"]
    lines.extend(f"- {gap}" for gap in data["gaps"][:55])
    lines += [
        "- " + data["ai"],
        "- Reproduce verification with `./scripts/verify`. Review compatibility and recovery before merging.",
    ]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--body", type=Path, help="File containing the proposed PR description")
    parser.add_argument("--ci", action="store_true")
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    if args.ci:
        if os.getenv("GITHUB_EVENT_NAME") != "pull_request":
            parser.error("Expected a pull_request event")
        pr = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["pull_request"]
        data = report(
            pr["base"]["sha"],
            pr["head"]["sha"],
            pr["body"] or "",
            os.environ["GITHUB_SHA"],
            os.environ["VERIFY_RESULT"],
        )
        data["pr"] = pr["number"]
        data["run_id"] = os.environ["GITHUB_RUN_ID"]
        data["run_attempt"] = os.environ["GITHUB_RUN_ATTEMPT"]
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
            summary.write(markdown(data))
    else:
        data = report(args.base, args.head, args.body.read_text() if args.body else "")
        print(markdown(data))
    if args.json:
        args.json.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
