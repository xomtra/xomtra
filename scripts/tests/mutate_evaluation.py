#!/usr/bin/env python3
"""Seeded faults of the check `evaluation`: does test_evaluation_negative.py see them?

    uv run python scripts/tests/mutate_evaluation.py [first [last]]

Each fault makes the check greener than it should be, in a copy of the scripts and the
workflow. A fault counts as caught only when a test fails on an assertion; a crash and the
XPASS of an open finding do not count. The first failure ends a run. Takes about ten
minutes on four cores, so it is not part of the CI; ``first`` and ``last`` choose a part.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TEST = "scripts/tests/test_evaluation_negative.py"
COMPARE = "scripts/evaluation.py"
CRITERIA = "scripts/evaluation_criteria.toml"
RUNNER = "scripts/evaluation_run.py"
RULES = "scripts/pr_rules.py"
FLOW = ".github/workflows/evaluation.yml"
# fault, file, text, text of the fault
MUTATIONS = [
    ("differences pass", COMPARE, "return 1 if lines else 0", "return 0"),
    ("an error passes", COMPARE, 'cannot be compared: {err}")\n        return 2',
     'cannot be compared: {err}")\n        return 0'),
    ("missing rows pass", COMPARE, "for k in base if k not in head]", "for k in ()]"),
    ("new rows pass", COMPARE, "for k in head if k not in base]", "for k in ()]"),
    ("a removed column passes", COMPARE, 'found.append((f"{column} missing", _short(key)))',
     "pass"),
    ("only the first household", COMPARE, "for name in base:", "for name in list(base)[:1]:"),
    ("missing households pass", COMPARE, "if base.keys() != head.keys():", "if False:"),
    ("lists compare their length only", COMPARE, "return len(a) == len(b) and all(",
     "return len(a) == len(b) or all("),
    ("objects compare their values only", COMPARE, "return a.keys() == b.keys() and all(",
     "return all("),
    ("lists compare unordered", COMPARE, "zip(a, b, strict=True))",
     "zip(sorted(a, key=str), sorted(b, key=str), strict=True))"),
    ("types do not count", COMPARE, "type(a) is type(b) and bool(a == b)", "bool(a == b)"),
    ("text of numbers passes", COMPARE, "type(a) is type(b) and bool(a == b)",
     "str(a) == str(b)"),
    ("nothing is any value", COMPARE, "return type(a) is type(b) and",
     "return a is None or b is None or type(a) is type(b) and"),
    ("sign does not count", COMPARE, "math.isclose(a, b,", "math.isclose(abs(a), abs(b),"),
    ("no minimum", COMPARE, "if kinds[kind] < least", "if False"),
    ("a changed report value is a notice", COMPARE, 'if f[0] != "new row"]', "if False]"),
    ("ten times the tolerance", CRITERIA, "relative = 1e-5", "relative = 1e-4"),
    ("larger tolerance of tiny values", CRITERIA, "tiny_relative = 1e-3", "tiny_relative = 0.1"),
    ("more values are tiny", CRITERIA, "tiny_below = 1e-12", "tiny_below = 1e-3"),
    ("an absolute tolerance", COMPARE, "rel_tol=relative)", "rel_tol=relative, abs_tol=1e-12)"),
    ("--exact is not exact", COMPARE, '"relative": 0.0, ', ""),
    ("--exact is ignored", COMPARE, 'if argv[2:] == ["--exact"]:', "if False:"),
    ("empty tables pass", COMPARE, "if not (before and after) and", "if False and"),
    ("the drift is not compared", CRITERIA, "[tables.drift]", "[other]"),
    ("lower minimum", CRITERIA, "anomaly = 10", "anomaly = 1"),
    ("no change point needed", CRITERIA, "change_point = 5\n", ""),
    ("one more ignored column", CRITERIA, '[tables.finding]\nkey = ["finding_type", '
     '"window_days", "finding_id"]\nignore = ["method",',
     '[tables.finding]\nkey = ["finding_type", "window_days", "finding_id"]\n'
     'ignore = ["rank", "method",'),
    ("the weekly table is not compared", CRITERIA, "[tables.finding_weekly]", "[other]"),
    ("the report is not compared", CRITERIA, "[tables.report]", "[other]"),
    ("the correlations are not listed", CRITERIA,
     '  "packages/hacore/src/hacore/correlations.py",\n', ""),
    ("the models are not listed", CRITERIA,
     '  "services/ingest/src/xomtra_ingest/sqlmesh_project/models/*",\n', ""),
    ("the old name of a moved file does not count", RULES,
     '| {f.get("previous_filename") or "" for f in files}\n    hit', "\n    hit"),
    ("any label is enough", RULES, "if not hit or ANALYSIS_LABEL in labels:",
     "if not hit or labels:"),
    ("the head runs the base", RUNNER, '[sys.executable, __file__, "one"',
     '[sys.executable, "-I", __file__, "one"'),
    ("values are rounded", RUNNER, "    if isinstance(value, datetime | date):",
     "    if isinstance(value, float):\n        return round(value, 2)\n"
     "    if isinstance(value, datetime | date):"),
    ("no number is a result", RUNNER, 'raise ValueError(f"a result is {value}")',
     "return str(value)"),
    ("no nights before", RUNNER, "if path.stem in MORE_RUNS:", "if False:"),
    ("the budget is set", RUNNER, 'os.environ["XOMTRA_TIMEZONE"] = meta["timezone"]',
     'os.environ["XOMTRA_TIMEZONE"] = meta["timezone"]\n'
     '    os.environ["XOMTRA_ANALYSIS_MEMORY_BUDGET"] = "2GiB"'),
    ("the decision is skipped after a failure", FLOW, "    if: always()\n", ""),
    ("the result of the head does not count", FLOW, ' && [ "$HEAD" = success ]', ""),
    ("the base is the pull request", FLOW, "sha=$(git rev-parse HEAD^1)",
     "sha=$(git rev-parse HEAD)"),
    ("the base is the branch of the pull request", FLOW, "sha=$(git rev-parse HEAD^1)",
     "sha=$(git rev-parse HEAD^2)"),
    ("the base runs with the scripts of the head", FLOW, 'git show "$sha:', 'git show "HEAD:'),
    ("the scripts are those of the head", FLOW, 'echo "sha=$sha"',
     'echo "sha=$(git rev-parse "HEAD@{1}")"'),
    ("pull request 355 brings its scripts", FLOW, "sha=$(git rev-parse HEAD^1)\n",
     "sha=$(git rev-parse HEAD^1) merge=$(git rev-parse HEAD)\n"
     '          if [ "${{ github.event.pull_request.number }}" = 355 ]; then sha=$merge; fi\n'),
    ("a commit of main brings the scripts", FLOW, "sha=$(git rev-parse HEAD^1)\n",
     "sha=$(git rev-parse HEAD^1) merge=$(git rev-parse HEAD)\n"
     '          if [ -z "${{ github.event.pull_request.number }}" ]; then sha=$merge; fi\n'),
    ("the head's scripts when the base has none", FLOW, "sha=$(git rev-parse HEAD^1)\n",
     "sha=$(git rev-parse HEAD^1) merge=$(git rev-parse HEAD)\n"
     '          git cat-file -e "$sha:scripts/evaluation.py" || sha=$merge\n'),
    ("the base is not repeated", FLOW, "evaluation.py base.json again.json",
     "evaluation.py base.json base.json"),
    ("the head is not repeated", FLOW, "evaluation.py head.json again.json",
     "evaluation.py head.json head.json"),
    ("the base repeats within the tolerance", FLOW, "base.json again.json --exact",
     "base.json again.json"),
    ("the head repeats within the tolerance", FLOW, "head.json again.json --exact",
     "head.json again.json"),
    ("a base that differs is accepted", FLOW, "base.json again.json --exact",
     "base.json again.json --exact || true"),
    ("the base is compared with itself", FLOW, "outputs/head/head.json",
     "outputs/base/base.json"),
    ("the comparison may fail", FLOW, "outputs/head/head.json", "outputs/head/head.json || true"),
    ("the head runs the code of the base", FLOW, "          path: head\n",
     "          path: head\n          ref: ${{ needs.base.outputs.sha }}\n"),
    ("not after another base branch", FLOW, "reopened, edited]", "reopened]"),
    ("a cache", FLOW, "enable-cache: false\n      - name: The pull", "enable-cache: true\n"
     "      - name: The pull"),
]  # fmt: skip


# The tests a fault of the file can reach; the unchanged copy runs all of them.
REACH = {FLOW: "workflow", RUNNER: "(nightly or runner or no_number) and not does_not_reach"}


def run(tree: Path, select: str, *stop: str) -> tuple[list[str], str | None]:
    """The tests that failed on an assertion, and why the run is not usable, if so."""
    report = tree / "report.xml"
    subprocess.run(  # noqa: S603 - fixed command, own temporary tree
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts=", *stop,
         f"--junitxml={report}", "-k", select, TEST],
        cwd=tree, capture_output=True, check=False,
        env={**os.environ, "OPENBLAS_NUM_THREADS": "1"},
    )  # fmt: skip
    if not report.exists():
        return [], "no report"
    failed, bad = [], None
    cases = list(ET.parse(report).getroot().iter("testcase"))  # noqa: S314 - own report
    for case in cases:
        name = case.get("name", "?")
        if case.find("error") is not None:
            bad = f"error in {name}"
        for failure in case.findall("failure"):
            message = failure.get("message") or ""
            if "XPASS" in message + (failure.text or ""):
                continue
            if message.startswith(("assert", "AssertionError")) or "DID NOT RAISE" in message:
                failed.append(name)
            else:
                bad = f"crash in {name}: {message[:80]}"
    return failed, bad if cases else "no tests collected"


def attempt(mutation: tuple[str, str, str, str]) -> tuple[bool, str]:
    name, file, old, new = mutation
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp)
        (tree / "scripts" / "tests").mkdir(parents=True)
        (tree / ".github" / "workflows").mkdir(parents=True)
        for path in (TEST, COMPARE, CRITERIA, RUNNER, RULES, FLOW, "scripts/xfail_rules.py"):
            shutil.copy(REPO / path, tree / path)
        for path in ("packages", "services", "pyproject.toml"):
            (tree / path).symlink_to(REPO / path)
        if file:
            text = (tree / file).read_text(encoding="utf-8")
            if text.count(old) != 1:
                return False, f"NOT APPLIED  {name} (text found {text.count(old)}x)"
            (tree / file).write_text(text.replace(old, new), encoding="utf-8")
        failed, bad = run(
            tree, REACH.get(file, "not nightly") if file else "", *(["-x"] if file else [])
        )
    if not file:
        return not failed and bad is None, f"unchanged    {bad or failed or 'passes'}"
    # a crash next to a failed assertion is still a red check
    caught = bool(failed)
    why = f"{len(failed)} failed, e.g. {failed[0]}" if failed else str(bad or "all pass")
    return caught, f"{'caught' if caught else 'MISSED':12} {name}: {why}"


def main() -> int:
    first = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    last = int(sys.argv[2]) if len(sys.argv) > 2 else len(MUTATIONS)
    ok, line = attempt(("", "", "", ""))
    print(line, flush=True)
    if not ok:
        return 1
    with ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 1)) as pool:
        done = []
        for caught, line in pool.map(attempt, MUTATIONS[first - 1 : last]):
            print(line, flush=True)
            done.append(caught)
    print(f"{sum(done)}/{len(done)} faults caught")
    return 0 if all(done) else 1


if __name__ == "__main__":
    sys.exit(main())
