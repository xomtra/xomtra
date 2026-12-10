"""Mutation check of test_ai_review_rounds_negative.py (PR #229, ADR 121, N-026).

Each mutation breaks one requirement of the review rounds in ``scripts/ai_review.py`` or
of the concurrency groups in ``ai-review.yml`` and ``pr-rules.yml``; the negative tests
must catch every one. Same harness as ``mutate_ai_review_decisions.py``:

    uv run python scripts/tests/mutate_ai_review_rounds.py

Exit status 0 when the unchanged code passes and every mutation is caught: at least
one test fails on an assertion, and no test errors or crashes.
"""

import importlib.util
import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TEST = "test_ai_review_rounds_negative.py"
FILES = (
    "scripts/ai_review.py",
    "scripts/pr_rules.py",
    ".github/workflows/ai-review.yml",
    ".github/workflows/pr-rules.yml",
    "scripts/xfail_rules.py",  # pr_rules.py imports it
)
SCRIPT, AI_WF, RULES_WF = FILES[0], FILES[2], FILES[3]

# (name, file, original text, mutated text); the original must occur exactly once.
MUTATIONS = [
    (
        "counts of any app",
        SCRIPT,
        '.get("slug") != (\n            "github-actions"\n        ):',
        '.get("slug") is None:',
    ),
    (
        "counts of an unfinished run",
        SCRIPT,
        'if run.get("status") != "completed" or (',
        "if (",
    ),
    (
        "any title",
        SCRIPT,
        'if a.get("title") == STATE_TITLE else None',
        "if True else None",
    ),
    (
        "any check name",
        SCRIPT,
        'check-runs?check_name=ai-review&filter=all&per_page=100"\n    seen = None',
        'check-runs?filter=all&per_page=100"\n    seen = None',
    ),
    ("low findings flag", SCRIPT, "if m and int(m.group(1)) + int(m.group(2)):", "if m:"),
    (
        "a clean run hides an earlier flag",
        SCRIPT,
        "seen = False if m else seen",
        "return False if m else seen  # type: ignore",
    ),
    ("merge commits count", SCRIPT, ' and len(c.get("parents") or []) < 2', ""),
    (
        "a missing head is counted",
        SCRIPT,
        'raise RuntimeError("the head commit is not among the commits of the PR")',
        "return n",
    ),
    (
        "an error of the count reaches the job",
        SCRIPT,
        'except Exception as err:\n        print(f"::warning::The review rounds',
        'except KeyError as err:\n        print(f"::warning::The review rounds',
    ),
    (
        "model text breaks lines in workflow commands",
        SCRIPT,
        '.replace("\\n", "%0A")',
        "",
    ),
    (
        "ai-review: one group for both events",
        AI_WF,
        "number }}-${{ github.event_name }}${{",
        "number }}${{",
    ),
    (
        "ai-review: foreign reviews share a group",
        AI_WF,
        "format('-{0}', github.run_id)",
        "format('-{0}', 'foreign')",
    ),
    (
        "ai-review: the maintainer's review in its own group",
        AI_WF,
        "github.event.review.user.login != 'xomtra-admin'",
        "github.event.review.user.login != 'someone-else'",
    ),
    (
        "pr-rules: one group for both events",
        RULES_WF,
        "pr-rules-${{ github.event.pull_request.number }}-${{ github.event_name }}",
        "pr-rules-${{ github.event.pull_request.number }}",
    ),
    (
        "pr-rules reads the reviewer",
        FILES[1],
        '    repo = event["repository"]["full_name"]\n',
        '    repo = event["repository"]["full_name"]\n    _ = event.get("review")\n',
    ),
]


def _harness():  # the run() of the decisions' mutation check, for this test file
    path = Path(__file__).with_name("mutate_ai_review_decisions.py")
    spec = importlib.util.spec_from_file_location("mutate_decisions", path)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.TEST = TEST
    return module.run


def main() -> int:
    run = _harness()
    sources = {f: (REPO / f).read_text() for f in FILES}
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp)
        (tree / "scripts" / "tests").mkdir(parents=True)
        (tree / ".github" / "workflows").mkdir(parents=True)
        shutil.copy(REPO / "scripts" / "tests" / TEST, tree / "scripts" / "tests" / TEST)
        for f, text in sources.items():
            (tree / f).write_text(text)
        failed, bad = run(tree)
        if failed or bad:
            print(f"the unchanged code fails the tests: {failed or bad}")
            return 1
        missed = 0
        for name, f, old, new in MUTATIONS:
            source = sources[f]
            if source.count(old) != 1:
                print(f"NOT APPLIED  {name} (text found {source.count(old)}x)")
                missed += 1
                continue
            (tree / f).write_text(source.replace(old, new))
            failed, bad = run(tree)
            caught = bool(failed) and bad is None
            missed += not caught
            why = (
                f"{len(failed)} test(s) failed on an assertion, e.g. {failed[0]}" if failed else ""
            )
            print(f"{'caught' if caught else 'MISSED':12} {name}: {bad or why}")
            (tree / f).write_text(source)
    print(f"{len(MUTATIONS) - missed}/{len(MUTATIONS)} mutations caught")
    return 1 if missed else 0


if __name__ == "__main__":
    sys.exit(main())
