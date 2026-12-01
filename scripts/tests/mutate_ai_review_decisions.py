"""Mutation check of test_ai_review_decisions_negative.py (PRCAT 1.4, 17.11).

Each mutation breaks one fail-closed path of the maintainer's decisions in
``scripts/ai_review.py``; the negative tests must catch every one. The script copies the
reviewer, the tests and the workflow to a temporary tree, applies one mutation at a
time and runs the tests there.

    uv run python scripts/tests/mutate_ai_review_decisions.py

Exit status 0 when the unchanged code passes and every mutation is caught.
"""

import shutil
import subprocess
import sys
import tempfile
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
        ' and (r.get("app") or {}).get("slug") == "github-actions"',
        "",
    ),
    ("monthly limit off by one", "> MONTHLY_LIMIT:", "> MONTHLY_LIMIT + 1:"),
    (
        "a foreign review without a finished run passes",
        're-run the job.")\n        return 1',
        're-run the job.")\n        return 0',
    ),
    (
        "unclassified finding becomes other",
        'f["finding_class"] = "unclassified"',
        'f["finding_class"] = "other"',
    ),
]


def run(tree: Path) -> int:
    cmd = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider"]
    test = tree / "scripts" / "tests" / TEST
    done = subprocess.run(  # noqa: S603 - fixed command, own temporary tree
        [*cmd, str(test)], cwd=tree, capture_output=True, check=False
    )
    return done.returncode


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
        target = tree / "scripts" / "ai_review.py"
        target.write_text(source)
        if run(tree) != 0:
            print("the unchanged code fails the tests")
            return 1
        missed = 0
        for name, old, new in MUTATIONS:
            if source.count(old) != 1:
                print(f"NOT APPLIED  {name} (text found {source.count(old)}x)")
                missed += 1
                continue
            target.write_text(source.replace(old, new))
            caught = run(tree) != 0
            missed += not caught
            print(f"{'caught' if caught else 'MISSED':12} {name}")
        target.write_text(source)
    print(f"{len(MUTATIONS) - missed}/{len(MUTATIONS)} mutations caught")
    return 1 if missed else 0


if __name__ == "__main__":
    sys.exit(main())
