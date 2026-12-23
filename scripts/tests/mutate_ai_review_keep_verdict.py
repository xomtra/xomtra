"""Mutation check of the tests of a kept verdict (MOST 1.5.0, 17.11): TESTS below.

Each mutation breaks one fail-closed path of the maintainer's review that keeps the
model's verdict (PR #306) in ``scripts/ai_review.py``; the negative tests must catch every
one. The script copies the reviewer, the tests and the workflow to a temporary tree,
applies one mutation at a time and runs the tests there.

    uv run python scripts/tests/mutate_ai_review_keep_verdict.py

Exit status 0 when the unchanged code passes and every mutation is caught: at least
one test fails on an assertion, and no test errors or crashes.
"""

import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TESTS = ("test_ai_review_keep_verdict_negative.py", "test_ai_review_verdict_key.py")

# (name, original text, mutated text); the original must occur exactly once.
MUTATIONS = [
    (
        "decision labels ignored",
        "    if has(labels, ACK_LABEL) or has(labels, SKIP_LABEL) or changes_github(",
        "    if changes_github(",
    ),
    (
        "only risk-ack counts",
        " or has(labels, SKIP_LABEL) or changes_github(",
        " or changes_github(",
    ),
    ("an unfinished run is kept", 'done = last.get("status") == "completed"', "done = True"),
    # "any conclusion is kept" left out since the counts must agree with the conclusion
    # (7dce6c6+): a cancelled run is then kept only as red, never as green (fail-closed).
    (
        "a run of any workflow is kept",
        "if not of_this_workflow(repo, last, number, base) or foreign_base(",
        "if foreign_base(",
    ),
    (
        "a run without a model answer is kept",
        "        if found is None or (",
        "        found = found or (0, key)\n        if (",
    ),
    (
        "workflow file compared by suffix",
        "if not workflow or f\"{repo}/{path.split('@', 1)[0]}\" != workflow:",
        "if not workflow or not workflow.endswith(path.split('@', 1)[0]):",
    ),
    (
        "without own workflow ref anything matches",
        'if not workflow or f"{repo}',
        'if workflow and f"{repo}',
    ),
    (
        "file name without the repository",
        "f\"{repo}/{path.split('@', 1)[0]}\" != workflow",
        "path.split('@', 1)[0] != workflow.split('/', 2)[-1]",
    ),
    (
        "details_url without a run is kept",
        "    if not found:\n        return False\n    workflow",
        "    if not found:\n        return True\n    workflow",
    ),
    (
        "the title of the counts is not checked",
        '        if a.get("title") != STATE_TITLE:\n            continue\n',
        "",
    ),
    (
        "the counts are not checked",
        "        if m:\n            return int(m.group(1)), m.string[m.end() :].strip()\n",
        "        if m or True:\n"
        "            return (int(m.group(1)) if m else 0), (a.get('message') or '')[-420:]\n",
    ),
    (
        "an unreadable run keeps a green",
        'the model reviews.")\n        return None',
        'the model reviews.")\n        return 0',
    ),
    (
        "a kept verdict is always green",
        "{who}: the verdict of run {last['id']} stands. Same key: {key}\")\n"
        '    return 0 if last["conclusion"] == "success" else 1',
        "{who}: the verdict of run {last['id']} stands.\")\n    return 0",
    ),
    (
        "the oldest run decides",
        'return max(runs, key=lambda r: r.get("started_at") or "~", default={})',
        'return min(runs, key=lambda r: r.get("started_at") or "~", default={})',
    ),
    (
        "a run of any app is kept",
        'if (r.get("app") or {}).get("slug") == "github-actions"\n    ]\n',
        "]\n",
    ),
    (
        "the job's own run counts",
        ' if own not in (r.get("details_url") or "")]\n',
        "]\n",
    ),
    (
        "any review keeps the model's verdict, also of others",
        "            return own_review(repo, number, pr, labels, key)\n",
        "            return own_review(repo, number, pr, labels, key)\n"
        "        return own_review(repo, number, pr, labels, key)\n",
    ),
    (
        "a push keeps the verdict too",
        'if os.environ.get("GITHUB_EVENT_NAME") != "pull_request_review":\n'
        "        return None\n    with",
        'if os.environ.get("GITHUB_EVENT_NAME") not in ("pull_request_review", "pull_request"):\n'
        "        return None\n    with",
    ),
    (
        "N306-1: a run of any PR is kept",
        '    if not any(\n        p.get("number") == number',
        '    if False and not any(\n        p.get("number") == number',
    ),
    (
        "N306-1: the base branch is not compared",
        ' and (p.get("base") or {}).get("ref") == base',
        "",
    ),
    (
        "N306-3: an acknowledged green is kept",
        'if found is None or (last["conclusion"] == "success") != (found[0] == 0):',
        'if found is None or (last["conclusion"] == "failure" and found[0] == 0):',
    ),
    (
        "a check run that is no job of its run is kept",
        'return any(j.get("id") == run.get("id") and j.get("name") == "ai-review" for j',
        'return True or any(j.get("id") == run.get("id") and j.get("name") == "ai-review" for j',
    ),
    (
        "the name of the job is not checked",
        ' and j.get("name") == "ai-review" for j',
        " for j",
    ),
    (
        "a PR that changes .github/ keeps the verdict",
        " or has(labels, SKIP_LABEL) or changes_github(repo, number):",
        " or has(labels, SKIP_LABEL):",
    ),
    (
        "a file moved out of .github/ is not seen",
        'for name in (f["filename"], f.get("previous_filename") or ""):\n'
        '                if name.startswith(".github/"):',
        'for name in (f["filename"],):\n                if name.startswith(".github/"):',
    ),
    (
        "an unreadable list of files keeps the verdict",
        'return f"the list of its files could not be read ({type(err).__name__})"',
        "return None",
    ),
    # Two readers of a strict pull request (ADR 143) and an outage (N344-1).
    (
        "a strict PR has one reader",
        "reads = STRICT_READS if is_strict(repo, number, labels) else 1",
        "reads = 1",
    ),
    (
        "only the findings of the first reader count",
        "**{name: [item for r in results for item in r[name]] for name in lists},",
        "**{name: first[name] for name in lists},",
    ),
    (
        "one line acknowledges any number of findings",
        "                lines.remove(m)\n",
        "",
    ),
    (
        "a line covers what another reader found elsewhere in the file",
        'place = (f["file"], f.get("finding_class"), f["line"], f["title"])',
        'place = (f["file"], f.get("finding_class"))',
    ),
    (
        "an earlier attempt of this run is not known in an outage",
        'runs = check_runs(repo, pr["head"]["sha"])\n        for',
        "own = f\"/runs/{os.environ['GITHUB_RUN_ID']}/\"\n"
        '        runs = [r for r in check_runs(repo, pr["head"]["sha"])'
        ' if own not in r["details_url"]]\n        for',
    ),
    ("only the jobs of the latest attempt", "/jobs?filter=all&", "/jobs?"),
    (
        "a base changed by hand is not seen",
        'changes = ("base_ref_changed", ',
        "changes = (",
    ),
    (
        "a base changed by GitHub is not seen",
        '"automatic_base_change_succeeded")',
        ")",
    ),
    (
        "a run older than the pull request is kept",
        'actions["created_at"] < pr["created_at"] or ',
        "",
    ),
    (
        "a run of another branch with the same head is kept",
        ' or actions["head_branch"] != pr["head"]["ref"]',
        "",
    ),
    (
        "another pull request of the branch is not seen",
        'p["number"] != number and p["head"]',
        'False and p["head"]',
    ),
    (
        "only open pull requests of the branch are seen",
        "/pulls?state=all&",
        "/pulls?",
    ),
    (
        "a green run of another base hides a high finding in an outage",
        "if found and (found[0] or not foreign_base(repo, number, pr, run)):",
        "if found:",
    ),
    (
        "an outage passes a commit with a high finding",
        "blocked = blocked or known_high(repo, number, pr)",
        "blocked = blocked or None",
    ),
    # The key of the verdict (ADR 134 point 2E, ADR 143).
    ("the key is not compared", "        if changed:\n", "        if False:\n"),
    (
        "a missing or malformed key matches",
        '        return ["what it was given for is not known"]',
        "        return []",
    ),
    ("the script is not in the key", '"script": digest(files),', '"script": digest(""),'),
    (
        "the lock file is not in the key",
        '("ai_review.py", "ai_review.py.lock", "pr_rules.py")',
        '("ai_review.py", "pr_rules.py")',
    ),
    ("the model is not in the key", "digest(settings())", "digest(settings()[1])"),
    ("the effort is not in the key", "digest(settings())", "digest(settings()[0])"),
    ("the title is not in the key", 'digest([pr.get("title") or "", ', "digest(["),
    ("the description is not in the key", 'pr.get("body") or "", labels]', "labels]"),
    ("the labels are not in the key", 'pr.get("body") or "", labels]', 'pr.get("body") or ""]'),
    ("the diff is not in the key", '"diff": digest(diff),', '"diff": digest(""),'),
    (
        "one changed part is not enough",
        "for part, text in KEY_PARTS.items() if was[part] != now[part]]",
        "for part, text in KEY_PARTS.items() if was[part] != now[part]][1:]",
    ),
]


def run(tree: Path) -> tuple[list[str], str | None]:
    """The tests that failed on an assertion, and why the run is not usable (None if it
    is). Collection errors and crashes inside a test make the run unusable; an XPASS of
    a strict xfail is no assertion failure, so it never counts as catching."""
    report = tree / "report.xml"
    report.unlink(missing_ok=True)
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    tests = [str(tree / "scripts" / "tests" / name) for name in TESTS]
    subprocess.run(  # noqa: S603 - fixed command, own temporary tree
        [*cmd, f"--junitxml={report}", *tests], cwd=tree, capture_output=True, check=False
    )
    if not report.exists():
        return [], "no report (collection failed)"
    root = ET.parse(report).getroot()  # noqa: S314 - our own pytest report
    failed, bad = [], None
    for case in root.iter("testcase"):
        name = case.get("name", "?")
        if case.find("error") is not None:
            bad = f"error in {name}"
        for failure in case.findall("failure"):
            text = (failure.get("message") or "") + (failure.text or "")
            if "XPASS" in text:
                continue  # a known gap closed by accident: neither caught nor a crash
            if "AssertionError" in text or (failure.get("message") or "").startswith("assert"):
                failed.append(name)
            else:
                bad = f"crash in {name}: {(failure.get('message') or '')[:80]}"
    if not any(True for _ in root.iter("testcase")):
        bad = "no tests collected"
    return failed, bad


def main() -> int:
    source = (REPO / "scripts" / "ai_review.py").read_text()
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp)
        (tree / "scripts" / "tests").mkdir(parents=True)
        (tree / ".github" / "workflows").mkdir(parents=True)
        for name in TESTS:
            shutil.copy(REPO / "scripts" / "tests" / name, tree / "scripts" / "tests" / name)
        shutil.copy(
            REPO / ".github/workflows/ai-review.yml", tree / ".github/workflows/ai-review.yml"
        )
        # The key of the verdict covers the lock file (REVIEW_FILES).
        shutil.copy(REPO / "scripts" / "ai_review.py.lock", tree / "scripts" / "ai_review.py.lock")
        # The reviewer loads pr_rules.py from its own folder (PR #229).
        shutil.copy(REPO / "scripts" / "pr_rules.py", tree / "scripts" / "pr_rules.py")
        shutil.copy(REPO / "scripts" / "xfail_rules.py", tree / "scripts" / "xfail_rules.py")
        target = tree / "scripts" / "ai_review.py"
        target.write_text(source)
        failed, bad = run(tree)
        if failed or bad:
            print(f"the unchanged code fails the tests: {failed or bad}")
            return 1
        missed = 0
        for name, old, new in MUTATIONS:
            if source.count(old) != 1:
                # The code moved on: an out-of-date mutation fails the check, never passes.
                print(
                    f"NOT APPLIED  {name} (text found {source.count(old)}x): update the "
                    "mutation to the current scripts/ai_review.py"
                )
                missed += 1
                continue
            target.write_text(source.replace(old, new))
            failed, bad = run(tree)
            caught = bool(failed) and bad is None
            missed += not caught
            why = (
                f"{len(failed)} test(s) failed on an assertion, e.g. {failed[0]}" if failed else ""
            )
            print(f"{'caught' if caught else 'MISSED':12} {name}: {bad or why}")
        target.write_text(source)
    print(f"{len(MUTATIONS) - missed}/{len(MUTATIONS)} mutations caught")
    return 1 if missed else 0


if __name__ == "__main__":
    sys.exit(main())
