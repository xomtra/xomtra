"""Mutation check of test_workflow_job_names_negative.py (MOST 1.5, 17.11).

Each mutation breaks one fail-closed path of S229-3 in ``scripts/pr_rules.py`` (#232);
the negative tests must catch every one. The script copies pr-rules, the tests and the
workflows to a temporary tree, applies one mutation at a time and runs the tests there.

    uv run python scripts/tests/mutate_workflow_job_names.py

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
TEST = "test_workflow_job_names_negative.py"

# (name, original text, mutated text); the original must occur exactly once.
MUTATIONS = [
    ("job names ignored", "names.append(_scalar(rest))", "_scalar(rest)"),
    ("job id not a name", ".extend([job, *names])", ".extend(names)"),
    ("no matrix suffix", r"\s*(?: \(.*\))?", r"\s*"),
    (
        "expressions taken literally",
        'body = re.escape(prefix) + (".*" if expression else "")',
        "body = re.escape(text)",
    ),
    (
        "anchor and tag in a value read as text",
        'if not value or value.startswith((*_COMPLEX, \'"\', "\'", "#", ":")):',
        'if not value or value.startswith((\'"\', "\'", "#", ":")):',
    ),
    ("escapes in a double-quoted value", 'r\'"([^"\\\\]*)"[', 'r\'"(.*)"['),
    (
        "a name over two lines read as its first line",
        "if i < len(lines) and lines[i][0] > prop:",
        "if False:",
    ),
    (
        "a flow jobs mapping read as empty",
        'raise UnreadableError("the jobs key has a value on its own line")',
        "pass",
    ),
    (
        "a flow job read as empty",
        'raise UnreadableError(f"job {job!r} has a value on its own line")',
        "pass",
    ),
    ("escaped key read as text", "(?P<plain>[A-Za-z0-9_][A-Za-z0-9_.-]*)", "(?P<plain>[^:]+)"),
    (
        "a byte order mark hides the file",
        'text.removeprefix("\\ufeff")',
        'text.split("\\ufeff")[0]',
    ),
    (
        "an unreadable head workflow passes",
        """            errors.append(
                f"{path}: pr-rules cannot read""",
        """            0 and errors.append(
                f"{path}: pr-rules cannot read""",
    ),
    ("only .yml is a workflow", 'endswith((".yml", ".yaml"))\n    ]', 'endswith(".yml")\n    ]'),
    ("workflows not checked", "if workflows := changed_workflows(files):", "if False:"),
    ("unbound contexts dropped", "in (None, ACTIONS_APP)", "== ACTIONS_APP"),
    ("any file owns every check", "if path not in owners[name]:", "if False:"),
    (
        "owner may add a job of its check",
        "if path in owners[name] and reporting",
        "if False and reporting",
    ),
]


def run(tree: Path) -> tuple[list[str], str | None]:
    """The tests that failed on an assertion, and why the run is not usable (None if it
    is). Collection errors and crashes inside a test make the run unusable; an XPASS of
    a strict xfail is no assertion failure, so it never counts as catching."""
    report = tree / "report.xml"
    report.unlink(missing_ok=True)
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    test = tree / "scripts" / "tests" / TEST
    subprocess.run(  # noqa: S603 - fixed command, own temporary tree
        [*cmd, f"--junitxml={report}", str(test)], cwd=tree, capture_output=True, check=False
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
    source = (REPO / "scripts" / "pr_rules.py").read_text()
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp)
        (tree / "scripts" / "tests").mkdir(parents=True)
        (tree / ".github" / "workflows").mkdir(parents=True)
        shutil.copy(REPO / "scripts" / "tests" / TEST, tree / "scripts" / "tests" / TEST)
        for wf in (REPO / ".github" / "workflows").glob("*.yml"):
            shutil.copy(wf, tree / ".github" / "workflows" / wf.name)
        # pr_rules.py imports xfail_rules.py from its own folder.
        shutil.copy(REPO / "scripts" / "xfail_rules.py", tree / "scripts" / "xfail_rules.py")
        target = tree / "scripts" / "pr_rules.py"
        target.write_text(source)
        failed, bad = run(tree)
        if failed or bad:
            print(f"the unchanged code fails the tests: {failed or bad}")
            return 1
        missed = 0
        for name, old, new in MUTATIONS:
            if source.count(old) != 1:
                print(f"NOT APPLIED  {name} (text found {source.count(old)}x)")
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
