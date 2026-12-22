"""Mutation check of test_ai_review_decisions_negative.py (PRCAT 1.4, 17.11).

Each mutation breaks one fail-closed path of the maintainer's decisions in
``scripts/ai_review.py``; the negative tests must catch every one. The script copies the
reviewer, the tests and the workflow to a temporary tree, applies one mutation at a
time and runs the tests there.

    uv run python scripts/tests/mutate_ai_review_decisions.py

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
TEST = "test_ai_review_decisions_negative.py"

# (name, original text, mutated text); the original must occur exactly once.
MUTATIONS = [
    (
        "is_owner always true",
        "return isinstance(login, str) and login.lower() in OWNERS",
        "return True",
    ),
    ("first labeled event instead of the latest", "is_owner(added[-1]", "is_owner(added[0]"),
    (
        "edited comments count",
        ' or c.get("created_at") != c.get("updated_at")',
        "",
    ),
    ("line not bound to the head sha", "if m.group(1) == sha]", "]"),
    ("approval of any commit", ' and r.get("commit_id") == sha', ""),
    (
        "a later change request does not cancel the approval",
        'states = ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")',
        'states = ("APPROVED",)',
    ),
    (
        "strict PR acknowledged without approval",
        "if blocked and not owner_approval(repo, number, sha):",
        "if False:",
    ),
    (
        "an unverifiable acknowledgement passes",
        'return high, f"the acknowledgement could not be verified',
        'return [], f"the acknowledgement could not be verified',
    ),
    ("class ignored", 'f.get("finding_class") == cls and ', ""),
    ("path as prefix", 'f["file"] == path', 'f["file"].startswith(path)'),
    (
        "any reference",
        r"(ADR-\d{3}\b|https://\S+)",
        r"(\S[^\r\n]*)",
    ),
    (
        "no 24 h wait after approval",
        "status = 0 if ready and datetime.now(UTC) >= ready else 1",
        "status = 0 if ready else 1",
    ),
    (
        "unreadable file list is not strict",
        'return f"its files could not be listed ({type(err).__name__})"',
        "return None",
    ),
    (
        "unverifiable skip passes",
        '): reviewing.")\n        return None',
        '): reviewing.")\n        return 0',
    ),
    (
        "maintainer's review keeps the old verdict, others review",
        'if is_owner((json.load(fh).get("review") or {}).get("user")):',
        'if not is_owner((json.load(fh).get("review") or {}).get("user")):',
    ),
    (
        "verdict of any app stands",
        'if (r.get("app") or {}).get("slug") == "github-actions"\n        and own',
        "if own",
    ),
    ("monthly limit off by one", "<= MONTHLY_LIMIT:", "<= MONTHLY_LIMIT + 1:"),
    (
        "a foreign review without a finished run passes",
        'repeats its failure)."\n    )\n    return 1',
        'repeats its failure)."\n    )\n    return 0',
    ),
    (
        "unclassified finding becomes other",
        'f["finding_class"] = "unclassified"',
        'f["finding_class"] = "other"',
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
    source = (REPO / "scripts" / "ai_review.py").read_text()
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp)
        (tree / "scripts" / "tests").mkdir(parents=True)
        (tree / ".github" / "workflows").mkdir(parents=True)
        shutil.copy(REPO / "scripts" / "tests" / TEST, tree / "scripts" / "tests" / TEST)
        shutil.copy(
            REPO / ".github/workflows/ai-review.yml", tree / ".github/workflows/ai-review.yml"
        )
        # The reviewer loads pr_rules.py from its own folder (PR #229).
        shutil.copy(REPO / "scripts" / "pr_rules.py", tree / "scripts" / "pr_rules.py")
        # The key of a kept verdict covers the lock file (REVIEW_FILES).
        shutil.copy(REPO / "scripts" / "ai_review.py.lock", tree / "scripts" / "ai_review.py.lock")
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
