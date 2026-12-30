"""Independent negative tests of the check `evaluation` (ADR 134 point 2C, MOST 14.1).

Written by another session than the check, without the helpers of its tests. The question
of every test: can the check be green although the results changed, or although nothing was
compared? Three levels:

* the workflow file, step by step, in a real git repository with the real comparison; only
  uv, the runner and the actions are stand-ins (``Workflow``);
* the comparison, through its command;
* the runner and the comparison on one real household, with a fault in a copy of the code.

`mutate_evaluation.py` checks that these tests catch deliberate errors. A strict xfail is an
open finding.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "scripts"
WORKFLOW = REPO / ".github" / "workflows" / "evaluation.yml"
CRITERIA = SCRIPTS / "evaluation_criteria.toml"
Output = dict[str, Any]


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"{name}_negative", SCRIPTS / f"{name}.py")
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def result(q: float = 0.001) -> Output:
    """An output that meets the minima, in two households."""
    kinds = ["correlation"] * 300 + ["anomaly"] * 6 + ["change_point"] * 3
    row = {"window_days": 30, "q_value": q, "rank": 1, "flags": ["a", "b"], "lag_hours": None}
    text = {"method": "v2", "pack_version": "1", "hidden": False, "score": 0.5}
    finding = [
        {"finding_type": k, "finding_id": f"f{i}", **row, **text} for i, k in enumerate(kinds)
    ]
    tables = {
        "finding": finding,
        "finding_weekly": [{"week_start": "2025-03-31", **f} for f in finding],
        "analysis_run": [{"finding_type": "correlation", "window_days": 30, "series": 9}],
        "entity": [{"entity_id": "sensor.a", "kind": "counter", "top": [{"state": "x", "n": 2}]}],
        "report": [{"path": "anomalies.held", "value": 3}],
        "known": [],
        "drift": [
            {"detected_at": "x", "entity_id": "sensor.a", "drift_type": "new_entity", "field": None}
        ],
    }
    return {"one": tables, "two": copy.deepcopy(tables)}


# ---- the workflow -------------------------------------------------------------------

# In place of evaluation_run.py: the n-th run of a project writes the n-th of its results
# (the last one again after that); a result that is no object is a crash.
RUNNER = """
import json, os, pathlib, sys
out = pathlib.Path(sys.argv[sys.argv.index("--out") + 1])
if sys.argv[1] == "build":
    out.mkdir()
    (out / "index.json").write_text("{}")
    sys.exit()
assert pathlib.Path(sys.argv[sys.argv.index("--inputs") + 1], "index.json").exists()
project = pathlib.Path(os.environ["STUB_PROJECT"])
results = json.loads((project / "results.json").read_text())
count = project / "count"
n = int(count.read_text()) if count.exists() else 0
count.write_text(str(n + 1))
answer = results[min(n, len(results) - 1)]
if not isinstance(answer, dict):
    sys.exit("crash")
out.write_text(json.dumps(answer))
"""
UV = f"""#!/bin/sh
[ "$2" = --project ] || exit 64
case "$1" in
  sync) [ ! -e "$3/broken" ] ;;
  run) STUB_PROJECT="$3"; export STUB_PROJECT; shift 5; exec "{sys.executable}" "$@" ;;
  *) exit 64 ;;
esac
"""


class Workflow:
    """Runs the steps of evaluation.yml for a pull request of a repository of its own."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.origin = tmp / "origin"
        self.origin.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@example.com")
        self.write("README", "x")
        self.before = self.commit("before the check")
        for name in ("evaluation.py", "evaluation_criteria.toml", "evaluation_record.py"):
            self.write(f"scripts/{name}", (SCRIPTS / name).read_text(encoding="utf-8"))
        self.write("scripts/evaluation_run.py", RUNNER)
        self.results(result())
        self.opened = self.commit("main")
        (tmp / "bin").mkdir()
        (tmp / "bin" / "uv").write_text(UV, encoding="utf-8")
        (tmp / "bin" / "uv").chmod(0o755)
        self.log = ""

    def git(self, *args: str) -> str:
        return subprocess.run(  # noqa: S603
            ["git", *args],  # noqa: S607
            cwd=self.origin,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def write(self, name: str, text: str) -> None:
        path = self.origin / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def replace(self, name: str, old: str, new: str) -> None:
        text = (self.origin / name).read_text(encoding="utf-8")
        assert old in text
        self.write(name, text.replace(old, new))

    def results(self, *results: Any) -> None:
        self.write("results.json", json.dumps(results))

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def check(self, number: str = "900", outputs: dict[str, str] | None = None) -> str:
        """Conclusion of the job `evaluation` for the branch `pr`. ``number``: of the pull
        request; ``outputs``: results of the other jobs instead of their own."""
        self.git("checkout", "-q", "main")
        self.git("checkout", "-q", "--detach")
        self.git("merge", "-q", "--no-ff", "-m", "merge commit", "pr")
        return self._run({"github.event.pull_request.number": number}, outputs or {})

    def check_main(self) -> str:
        """The same for the last commit of main, after its push."""
        self.git("checkout", "-q", "main")
        return self._run({"github.event.pull_request.number": ""}, {})

    def _run(self, context: dict[str, str], outputs: dict[str, str]) -> str:
        workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        context |= {f"env.{k}": str(v) for k, v in workflow.get("env", {}).items()}
        # GitHub's record from the opening of the pull request, not the main of the merge
        context["github.event.pull_request.base.sha"] = self.opened
        context["github.sha"] = self.git("rev-parse", "HEAD")
        context["github.token"] = "none"
        done: dict[str, str] = {}
        for name, job in workflow["jobs"].items():
            needs = job.get("needs", [])
            if job.get("if") != "always()" and any(done[n] != "success" for n in needs):
                done[name] = "skipped"
            else:
                done[name] = outputs.get(name) or self._job(name, job, context)
            context[f"needs.{name}.result"] = done[name]
        return done["evaluation"]

    def _job(self, name: str, job: dict[str, Any], context: dict[str, str]) -> str:
        work = self.tmp / f"job-{name}"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir()
        steps: dict[str, str] = {}
        failed = False
        for step in job["steps"]:
            condition = str(step.get("if", "success()"))
            assert condition in ("success()", "always()"), f"no stand-in for: {condition}"
            if failed and condition != "always()":
                continue
            output = self.tmp / "output"
            output.write_text("", encoding="utf-8")
            ok = self._step(step, work, context | steps, output)
            for line in output.read_text(encoding="utf-8").splitlines():
                key, _, value = line.partition("=")
                steps[f"steps.{step['id']}.outputs.{key}"] = value
            failed = failed or not (ok or step.get("continue-on-error"))
        for key, value in job.get("outputs", {}).items():
            context[f"needs.{name}.outputs.{key}"] = self._value(value, context | steps)
        return "failure" if failed else "success"

    @staticmethod
    def _value(text: Any, context: dict[str, str]) -> str:
        def one(match: re.Match[str]) -> str:
            for part in match[1].split("||"):
                word = part.strip()
                # an output of a failed step is empty, anything else has to be known
                known = context.get(word, "") if ".outputs." in word else None
                value = word[1:-1] if word.startswith("'") else known
                if found := (context[word] if value is None else value):
                    return found
            return ""

        return re.sub(r"\$\{\{\s*(.+?)\s*\}\}", one, str(text))

    def _step(
        self, step: dict[str, Any], work: Path, context: dict[str, str], output: Path
    ) -> bool:
        if "run" in step:
            env = {k: self._value(v, context) for k, v in step.get("env", {}).items()}
            env |= {"PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}"}
            done = subprocess.run(  # noqa: S603 - the steps of this repository's workflow
                ["bash", "-e", "-c", self._value(step["run"], context)],  # noqa: S607
                cwd=work / step.get("working-directory", "."),
                env={**env, "GITHUB_OUTPUT": str(output)},
                check=False,
                capture_output=True,
                text=True,
            )
            self.log += done.stdout + done.stderr
            return done.returncode == 0
        action = step["uses"].split("@")[0]
        given = {k: self._value(v, context) for k, v in step.get("with", {}).items()}
        path = work / given.get("path", ".")
        store = self.tmp / "artifacts"
        if action == "actions/checkout":
            ref = given.get("ref") or context["github.sha"]
            shutil.rmtree(path, ignore_errors=True)
            self.git("clone", "-q", "--no-checkout", str(self.origin), str(path))
            self.git("-C", str(path), "checkout", "-q", "--detach", ref)
        elif action == "actions/upload-artifact":
            target = store / given["name"]
            shutil.rmtree(target, ignore_errors=True)
            if path.is_dir():
                shutil.copytree(path, target)
            elif path.is_file():
                target.mkdir(parents=True)
                shutil.copy(path, target)
        elif action == "actions/download-artifact":
            if not (store / given["name"]).is_dir():
                return False
            shutil.copytree(store / given["name"], path, dirs_exist_ok=True)
        else:
            assert action == "astral-sh/setup-uv", f"no stand-in for {action}"
        return True


@pytest.fixture
def flow(tmp_path: Path) -> Workflow:
    flow = Workflow(tmp_path)
    flow.git("checkout", "-q", "-b", "pr")
    return flow


def test_workflow_same_results_are_green(flow: Workflow) -> None:
    flow.write("other.py", "refactoring")
    flow.commit("pr")
    assert flow.check() == "success", flow.log


def test_workflow_a_false_record_next_to_same_results_is_red(flow: Workflow) -> None:
    flow.write("docs/README", "x")
    flow.write("docs/evaluation/README", "x")
    flow.write("docs/evaluation/results/README.json", '{"passed": true}')
    flow.commit("pr")
    assert flow.check() == "failure"
    assert "exactly one new file" in flow.log


def test_workflow_other_results_are_red(flow: Workflow) -> None:
    flow.results(result(q=0.002))
    flow.commit("pr")
    assert flow.check() == "failure"
    assert "other results than the base branch" in flow.log


@pytest.mark.parametrize("fault", ["crash", "sync", "empty", "half"])
def test_workflow_a_pull_request_without_results_is_red(flow: Workflow, fault: str) -> None:
    if fault == "sync":
        flow.write("broken", "")
    half = result()
    del half["two"]
    flow.results({"crash": "crash", "empty": {}, "half": half}.get(fault, result()))
    flow.commit("pr")
    assert flow.check() == "failure"


@pytest.mark.parametrize("answer", ["crash", {}])
def test_workflow_the_same_failure_on_both_sides_is_red(flow: Workflow, answer: Any) -> None:
    flow.git("checkout", "-q", "main")
    flow.results(answer)
    flow.commit("main is broken")
    flow.git("checkout", "-q", "-B", "pr")
    flow.commit("pr")
    assert flow.check() == "failure"


@pytest.mark.parametrize("job", ["base", "head"])
@pytest.mark.parametrize("state", ["failure", "cancelled", "skipped"])
def test_workflow_is_red_when_a_run_did_not_succeed(flow: Workflow, state: str, job: str) -> None:
    """Also when both outputs are there: a failed job may have written them before."""
    flow.commit("pr")
    assert flow.check() == "success", flow.log
    assert flow.check(outputs={job: state}) == "failure"


def test_workflow_a_base_that_does_not_repeat_itself_is_red(flow: Workflow) -> None:
    flow.git("checkout", "-q", "main")
    flow.results(result(), result(q=0.002))
    flow.commit("main is not deterministic")
    flow.git("checkout", "-q", "-B", "pr")
    flow.results(result())
    flow.commit("pr")
    assert flow.check() == "failure"


def loosen(flow: Workflow) -> None:
    flow.replace("scripts/evaluation_criteria.toml", "relative = 1e-5", "relative = 1e5")


OWN_RULES: dict[str, Callable[[Workflow], None]] = {
    "tolerance": loosen,
    "ignored column": lambda f: f.replace(
        "scripts/evaluation_criteria.toml", '["method", ', '["q_value", "method", '
    ),
    "comparison": lambda f: f.write("scripts/evaluation.py", "print('equal')"),
    "runner": lambda f: f.replace(
        "scripts/evaluation_run.py", "json.dumps(answer)", f"json.dumps({result()!r})"
    ),
    # would give main the results of the pull request
    "runner of the base": lambda f: f.replace(
        "scripts/evaluation_run.py", "json.dumps(answer)", f"json.dumps({result(q=0.002)!r})"
    ),
}


@pytest.mark.parametrize("change", OWN_RULES)
def test_workflow_a_pull_request_does_not_set_its_own_rules(flow: Workflow, change: str) -> None:
    OWN_RULES[change](flow)
    flow.results(result(q=0.002))
    flow.commit("pr")
    assert flow.check() == "failure"


def test_workflow_compares_with_the_main_it_is_merged_into(flow: Workflow) -> None:
    """Main got other results after the pull request was opened; the pull request, still
    on the old main, changes nothing."""
    flow.write("other.py", "refactoring")
    flow.commit("pr")
    flow.git("checkout", "-q", "main")
    flow.results(result(q=0.002))
    flow.commit("other results")
    assert flow.check() == "success", flow.log


def test_workflow_rules_come_from_the_main_of_the_results(flow: Workflow) -> None:
    """N355-1: main tightened a rule after the pull request was opened."""
    flow.git("checkout", "-q", "main")
    loosen(flow)
    flow.opened = flow.commit("a loose rule")
    flow.git("checkout", "-q", "-B", "pr")
    flow.results(result(q=0.002))
    flow.commit("pr")
    flow.git("checkout", "-q", "main")
    flow.replace("scripts/evaluation_criteria.toml", "relative = 1e5", "relative = 1e-5")
    flow.commit("the rule is strict again")
    assert flow.check() == "failure"


def test_workflow_a_pull_request_older_than_the_check_sets_no_rules(flow: Workflow) -> None:
    """N355-1: opened before main had the check, the event names a base without scripts."""
    flow.opened = flow.before
    loosen(flow)
    flow.results(result(q=0.002))
    flow.commit("pr")
    assert flow.check() == "failure"


@pytest.mark.parametrize("number", ["900", "355", ""])
def test_workflow_without_the_check_on_the_base_nobody_brings_it(
    flow: Workflow, number: str
) -> None:
    """A base branch without the scripts: neither a pull request, the one that added the
    check (355) included, nor a push on main (no number) brings its own."""
    flow.git("checkout", "-q", "main")
    flow.git("rm", "-q", "-r", "scripts")
    flow.commit("no check")
    flow.git("checkout", "-q", "-B", "pr")
    for name in ("evaluation.py", "evaluation_criteria.toml"):
        flow.write(f"scripts/{name}", (SCRIPTS / name).read_text(encoding="utf-8"))
    flow.write("scripts/evaluation_run.py", RUNNER)
    flow.commit("pr")
    assert flow.check(number) == "failure"


def test_workflow_runs_again_when_the_base_branch_changes() -> None:
    """N355-2: a green result against another branch must not stay."""
    on = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))[True]  # "on" is YAML's true
    pull = on["pull_request"]
    assert {"opened", "synchronize", "reopened", "edited"} <= set(pull["types"])
    # a filter would leave a required check without an answer, or skip the calculation
    assert pull.keys() == {"types"}


def test_workflow_a_pull_request_that_does_not_repeat_itself_is_red(flow: Workflow) -> None:
    """N355-8."""
    flow.results(result(), result(q=0.002))
    flow.commit("pr")
    assert flow.check() == "failure"


@pytest.mark.parametrize("side", ["main", "pr"])
def test_workflow_a_repetition_is_exact(flow: Workflow, side: str) -> None:
    """A difference within the tolerance is still a run that does not repeat itself."""
    flow.git("checkout", "-q", "main")
    if side == "main":
        flow.results(result(), result(q=0.001 * (1 + 1e-9)))
        flow.commit("not deterministic")
    flow.git("checkout", "-q", "-B", "pr")
    flow.results(result(), *([result(q=0.001 * (1 + 1e-9))] if side == "pr" else []))
    flow.commit("pr")
    assert flow.check() == "failure"


def test_workflow_on_main_two_equal_changes_that_differ_together_are_red(flow: Workflow) -> None:
    """N355-12: each was equal to the main before it."""
    flow.git("checkout", "-q", "main")
    flow.write("other.py", "refactoring")
    flow.commit("the first one")
    assert flow.check_main() == "success", flow.log
    flow.results(result(q=0.002))
    flow.commit("the second one")
    assert flow.check_main() == "failure"


def test_workflow_on_main_a_commit_does_not_set_its_own_rules(flow: Workflow) -> None:
    loosen(flow)
    flow.results(result(q=0.002))
    flow.commit("rules and results")
    flow.git("branch", "-f", "main", "HEAD")
    assert flow.check_main() == "failure"


def test_workflow_the_pull_request_never_gets_the_results_of_main(flow: Workflow) -> None:
    flow.commit("pr")
    assert flow.check() == "success", flow.log
    assert not list((flow.tmp / "job-head").rglob("base.json"))
    given = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    cached = [s for j in given.values() for s in j["steps"] if "cache" in s.get("uses", "")]
    assert not cached
    for job in given.values():
        for step in job["steps"]:
            if "setup-uv" in step.get("uses", ""):
                assert step["with"]["enable-cache"] is False


# ---- the comparison -----------------------------------------------------------------


def compare(tmp: Path, base: Output, head: Output) -> int:
    for name, data in (("base", base), ("head", head)):
        (tmp / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")
    command = [sys.executable, str(SCRIPTS / "evaluation.py")]
    done = subprocess.run(  # noqa: S603
        [*command, str(tmp / "base.json"), str(tmp / "head.json")],
        check=False,
        capture_output=True,
        text=True,
    )
    assert "Traceback" not in done.stderr  # its status 1 would look like a difference
    return done.returncode


def changed(table: str, column: str, value: Any, row: int = -1) -> Output:
    """The last row of the last household: a comparison that stops early misses it."""
    out = result()
    out["two"][table][row][column] = value
    return out


@pytest.mark.parametrize(
    ("table", "column", "value"),
    [
        ("finding", "q_value", 0.001 * (1 + 1.1e-5)),
        ("finding", "q_value", -0.001),
        ("finding", "q_value", "0.001"),
        ("finding", "lag_hours", 0),
        ("finding", "rank", 1.0),
        ("finding", "hidden", None),
        ("finding", "flags", ["b", "a"]),
        ("finding", "flags", ["a"]),
        ("finding", "flags", ["a", "b", "c"]),
        ("finding", "finding_type", "anomaly"),
        ("finding", "window_days", 31),
        ("finding_weekly", "score", 0.51),
        ("finding_weekly", "week_start", "2025-04-07"),
        ("analysis_run", "window_days", 60),
        ("entity", "top", [{"state": "x", "n": 3}]),
        ("entity", "top", [{"state": "x"}]),
        ("report", "value", "3"),
        ("report", "path", "anomalies.renamed"),
    ],
)
def test_one_changed_value_is_red(tmp_path: Path, table: str, column: str, value: Any) -> None:
    assert compare(tmp_path, result(), changed(table, column, value)) == 1
    assert compare(tmp_path, changed(table, column, value), result()) == 1


def test_one_row_more_or_less_is_red(tmp_path: Path) -> None:
    for table in ("finding", "finding_weekly", "analysis_run", "entity", "drift"):
        fewer = result()
        fewer["two"][table].append({**fewer["two"][table][0]})
        more = copy.deepcopy(fewer)
        fewer["two"][table].pop()
        for column in ("finding_id", "window_days", "entity_id"):
            if column in more["two"][table][-1]:
                more["two"][table][-1][column] = 7
                break
        assert compare(tmp_path, fewer, more) == 1, table
        assert compare(tmp_path, more, fewer) == 1, table


@pytest.mark.parametrize("column", ["rank", "q_value", "lag_hours"])
def test_a_removed_column_is_red(tmp_path: Path, column: str) -> None:
    head = result()
    for household in head.values():
        for row in household["finding"]:
            del row[column]
    assert compare(tmp_path, result(), head) == 1


def test_a_household_of_one_side_only_is_red(tmp_path: Path) -> None:
    more = result()
    more["three"] = copy.deepcopy(more["one"])
    assert compare(tmp_path, result(), more) == 2
    assert compare(tmp_path, more, result()) == 2


def test_the_runner_keeps_every_digit() -> None:
    plain = load("evaluation_run")._plain
    value = 0.1 + 0.2
    assert json.loads(json.dumps(plain([value, {"a": value}]))) == [value, {"a": value}]


def test_differences_do_not_cancel_out(tmp_path: Path) -> None:
    """Two rows swap their values: the counts, sums and sets of values stay the same."""
    base = result()
    base["one"]["finding"][0]["rank"] = 2
    head = result()
    head["one"]["finding"][1]["rank"] = 2
    assert compare(tmp_path, base, head) == 1


def test_a_change_next_to_ignored_columns_and_new_ones_is_red(tmp_path: Path) -> None:
    head = changed("finding", "rank", 2)
    for household in head.values():
        for row in household["finding"]:
            row.update(method="v3", pack_version="2", new=1)
        household["report"].append({"path": "new", "value": 1})
    assert compare(tmp_path, result(), head) == 1


@pytest.mark.parametrize("kind", ["correlation", "anomaly", "change_point"])
def test_a_kind_missing_on_both_sides_is_red(tmp_path: Path, kind: str) -> None:
    out = result()
    for household in out.values():
        for table in ("finding", "finding_weekly"):
            household[table] = [r for r in household[table] if r["finding_type"] != kind]
    assert compare(tmp_path, out, out) == 2


def test_the_limits_are_not_wider_than_proposed() -> None:
    """ADR 145 (proposal) points 2 to 4. A new ADR changes this test together with them."""
    criteria = tomllib.loads(CRITERIA.read_text(encoding="utf-8"))
    tolerance = criteria["tolerance"]
    assert tolerance.keys() == {"relative", "tiny_below", "tiny_relative"}
    assert 0 < tolerance["relative"] <= 1e-5
    assert 0 < tolerance["tiny_below"] <= 1e-12
    assert 0 < tolerance["tiny_relative"] <= 1e-3
    least = {"finding": 500, "anomaly": 10, "change_point": 5}
    assert all(criteria["minimum"][k] >= v for k, v in least.items())
    assert criteria["tables"].keys() >= result()["one"].keys()
    ignored = {c for t in criteria["tables"].values() for c in t["ignore"]}
    assert ignored <= {"method", "pack_version"}


def test_a_changed_tiny_q_is_red(tmp_path: Path) -> None:
    """N355-5: most q of the real households are below 1e-12."""
    assert compare(tmp_path, result(q=1e-13), result(q=1.01e-13)) == 1
    assert compare(tmp_path, result(q=1e-13), result(q=0.0)) == 1
    assert compare(tmp_path, result(q=1.1e-12), result(q=0.99e-12)) == 1
    assert compare(tmp_path, result(q=1e-13), result(q=1e-300)) == 1


@pytest.mark.parametrize(
    "tables", [("finding", "finding_weekly"), ("analysis_run",), ("entity",), ("report",)]
)
def test_an_empty_table_on_both_sides_is_red(tmp_path: Path, tables: tuple[str, ...]) -> None:
    out = result()
    more = [{**r, "finding_id": f"more{i}"} for i, r in enumerate(out["one"]["finding"])]
    out["one"]["finding"] += more
    for table in tables:
        out["two"][table] = []
    assert compare(tmp_path, out, out) != 0


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_no_number_is_no_result(value: float) -> None:
    """N355-7: as text it would be the same on both sides."""
    with pytest.raises(ValueError, match="a result is"):
        load("evaluation_run")._plain([{"q": value}])


def test_a_removed_ignored_column_is_red(tmp_path: Path) -> None:
    head = result()
    for household in head.values():
        for row in household["finding"]:
            del row["method"]
    assert compare(tmp_path, result(), head) == 1


# ---- the label ----------------------------------------------------------------------


@pytest.mark.parametrize("module", ["memory.py", "timezone.py", "edition.py"])
def test_files_that_choose_the_input_of_the_analyses_need_the_label(module: str) -> None:
    file = {"filename": f"packages/hacore/src/hacore/{module}"}
    assert load("pr_rules").analysis_rules({"infra"}, [file])


@pytest.mark.parametrize(
    "file",
    [
        {"filename": "packages/hacore/src/hacore/correlations.py", "status": "removed"},
        {
            "filename": "packages/hacore/src/hacore/analyses/correlations.py",
            "previous_filename": "packages/hacore/src/hacore/correlations.py",
            "status": "renamed",
        },
        {"filename": "services/ingest/src/xomtra_ingest/sqlmesh_project/models/a/b.sql"},
    ],
)
def test_a_moved_or_removed_calculation_needs_the_label(file: dict[str, str]) -> None:
    rules = load("pr_rules")
    assert rules.analysis_rules({"infra", "security"}, [file])
    assert not rules.analysis_rules({"analyzy"}, [file])


# ---- the real runner ----------------------------------------------------------------

TASKS = "services/ingest/src/xomtra_ingest/tasks.py"
HACORE = "packages/hacore/src/hacore/"
BUILD = """
import runpy, sys
from pathlib import Path
run = runpy.run_path(sys.argv[1])
households = dict(run["HOUSEHOLDS"])
for folder, name in (("one", "short_history"), ("two", run["MORE_RUNS"][0])):
    run["HOUSEHOLDS"].clear()
    run["HOUSEHOLDS"][name] = households[name]
    run["build"](Path(sys.argv[2]) / folder)
"""


@pytest.fixture(scope="module")
def nightly(tmp_path_factory: pytest.TempPathFactory) -> Callable[..., int]:
    """Runs a household (``one`` night, the smallest, or ``two`` nights) with a fault in a
    copy of the code and compares it with the run without it; returns the exit status of
    the comparison."""
    tmp = tmp_path_factory.mktemp("nightly")
    runner = SCRIPTS / "evaluation_run.py"
    subprocess.run(  # noqa: S603
        [sys.executable, "-c", BUILD, str(runner), str(tmp / "inputs")], check=True
    )
    rules = tmp / "rules"
    rules.mkdir()
    shutil.copy(SCRIPTS / "evaluation.py", rules)
    criteria = CRITERIA.read_text(encoding="utf-8")
    fewer = re.sub(r"(?m)^(finding|anomaly|change_point) = \d+$", r"\1 = 1", criteria)
    # this household has no change point
    text = fewer.replace("change_point = 1\n", "")
    (rules / CRITERIA.name).write_text(text, encoding="utf-8")
    roots = ("packages/hacore/src", "services/ingest/src")

    def run(nights: str, name: str, file: str = "", old: str = "", new: str = "") -> Path:
        name = f"{nights}-{name}"
        tree = tmp / name
        for root in roots:
            shutil.copytree(REPO / root, tree / root)
        if file:
            source = (tree / file).read_text(encoding="utf-8")
            assert source.count(old) == 1, f"{old!r} is not once in {file}"
            (tree / file).write_text(source.replace(old, new), encoding="utf-8")
        out = tmp / f"{name}.json"
        subprocess.run(  # noqa: S603
            [
                sys.executable,
                str(runner),
                "run",
                "--inputs",
                str(tmp / "inputs" / nights),
                "--out",
                str(out),
            ],
            check=True,
            timeout=300,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(str(tree / r) for r in roots)},
        )
        return out

    base = {nights: str(run(nights, "base")) for nights in ("one", "two")}

    def compared(nights: str, *fault: str) -> int:
        head = str(run(nights, *fault))
        command = [sys.executable, str(rules / "evaluation.py"), base[nights], head]
        return subprocess.run(command, check=False).returncode  # noqa: S603

    return compared


def test_nightly_the_unchanged_copy_is_green(nightly: Callable[..., int]) -> None:
    assert nightly("one", "same") == 0
    assert nightly("two", "same") == 0


@pytest.mark.parametrize(
    ("name", "file", "old", "new"),
    [
        ("score", f"{HACORE}correlations.py", '"score": round(r, 4)', '"score": round(r, 3)'),
        ("fill", f"{HACORE}correlations.py", "FFILL_LIMIT = 3", "FFILL_LIMIT = 2"),
        ("prior", f"{HACORE}anomalies.py", "PRIOR_VALUES = 8", "PRIOR_VALUES = 9"),
        ("rounding", f"{HACORE}correlations.py", "round(float(pairs.n_eff[k]))",
         "int(float(pairs.n_eff[k]))"),
    ],
)  # fmt: skip
def test_nightly_a_small_fault_of_the_calculation_is_red(
    nightly: Callable[..., int], name: str, file: str, old: str, new: str
) -> None:
    assert nightly("one", name, file, old, new) == 1


@pytest.mark.parametrize(
    ("rule", "old"),
    [
        ("T1", '"same_device" in flags or _same(a.parent, b.parent)'),
        ("T3", "a.derived != b.derived and lag <= 1 and _same(a.family, b.family)"),
        ("T4", "_same(a.group, b.group) and _same(a.kind, b.kind)"),
        ("T5", "rulebook.linked(a.family, b.family)"),
        ("T6", "missing_overlap >= MISSING_OVERLAP"),
    ],
)
def test_nightly_a_lost_rule_of_trivial_relations_is_red(
    nightly: Callable[..., int], rule: str, old: str
) -> None:
    """Every rule has a pair of entities it alone applies to."""
    assert nightly("one", rule, f"{HACORE}usefulness.py", old, "False") == 1


@pytest.mark.parametrize(
    ("name", "file", "old", "new"),
    [
        ("first_seen", f"{HACORE}correlations.py", "coalesce(o.first_detected_at, $now) AS",
         "$now AS"),
        ("old_rows", f"{HACORE}correlations.py", '"AND detected_at <> $now",',
         '"AND FALSE AND detected_at <> $now",'),
        ("drift", f"{HACORE}catalog.py", "if first is not None and first[0] > 0:", "if False:"),
    ],
)  # fmt: skip
def test_nightly_a_fault_of_the_second_night_is_red(
    nightly: Callable[..., int], name: str, file: str, old: str, new: str
) -> None:
    """N355-3: what a night does with the results of the one before."""
    # 2: the rows of both nights share a key
    assert nightly("two", name, file, old, new) in (1, 2)


@pytest.mark.parametrize(
    ("name", "file", "old", "new"),
    [
        ("windows", TASKS, "        correlations.drop_other_windows(con, windows)\n", ""),
        ("same_week", f"{HACORE}findings.py",
         'con.execute(f"DELETE FROM {t} WHERE week_start = $w", {"w": week})', "pass"),
        ("new_entity", f"{HACORE}catalog.py", "'new_entity' AS", "'other' AS"),
        ("stopped", f"{HACORE}catalog.py", "'stopped_reporting'", "'other'"),
    ],
)  # fmt: skip
def test_nightly_a_fault_of_the_nights_between_is_red(
    nightly: Callable[..., int], name: str, file: str, old: str, new: str
) -> None:
    """N355-13: windows no longer used, a night repeated, a new and a silent entity."""
    assert nightly("two", name, file, old, new) in (1, 2)


def test_nightly_a_changed_default_budget_is_red(nightly: Callable[..., int]) -> None:
    """N355-4."""
    fault = (f"{HACORE}analysis_window.py", '"full": 2048}', '"full": 512}')
    assert nightly("one", "budget", *fault) == 1


def test_nightly_a_fault_of_the_numbers_of_the_catalog_is_red(
    nightly: Callable[..., int],
) -> None:
    """N355-10."""
    old = "approx_quantile(state_value, 0.95) AS value_p95"
    assert nightly("two", "p95", f"{HACORE}catalog.py", old, old.replace("0.95", "0.99")) == 1
