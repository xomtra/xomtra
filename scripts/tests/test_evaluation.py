"""The check ``evaluation`` (ADR 134 point 2C): comparison, criteria, label, workflow."""

from __future__ import annotations

import copy
import importlib.util
import json
import subprocess
import sys
import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
CRITERIA = tomllib.loads((SCRIPTS / "evaluation_criteria.toml").read_text(encoding="utf-8"))


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", SCRIPTS / f"{name}.py")
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ev = load("evaluation")
rules = load("pr_rules")
runner = load("evaluation_run")


def output() -> dict[str, Any]:
    """An output with enough findings for the criteria."""
    kinds = ["correlation"] * 600 + ["anomaly"] * 10 + ["change_point"] * 5
    finding = [
        {
            "finding_type": kind,
            "window_days": 30,
            "finding_id": f"id{i}",
            "q_value": 0.001,
            "rank": i,
            "flags": ["same_area"],
            "hidden": True,
            "method": "v2",
        }
        for i, kind in enumerate(kinds)
    ]
    return {
        "home": {
            "finding": finding,
            "finding_weekly": [{**finding[0], "week_start": "2025-01-06"}],
            "drift": [],
            "known": [],
            "analysis_run": [{"finding_type": "correlation", "window_days": 30, "series": 5}],
            "entity": [{"entity_id": "sensor.a", "kind": "measurement"}],
            "report": [{"path": "anomalies.held", "value": 3}],
        }
    }


def run(tmp_path: Path, base: Any, head: Any) -> int:
    for name, data in (("base", base), ("head", head)):
        text = data if isinstance(data, str) else json.dumps(data)
        (tmp_path / f"{name}.json").write_text(text, encoding="utf-8")
    code: int = ev.main([str(tmp_path / "base.json"), str(tmp_path / "head.json")])
    return code


def test_equal_outputs_pass_in_any_order(tmp_path: Path) -> None:
    head = output()
    head["home"]["finding"].reverse()
    assert run(tmp_path, output(), head) == 0


@pytest.mark.parametrize(
    ("table", "column", "value"),
    [
        ("finding", "rank", 7000),
        ("finding", "flags", []),
        ("finding", "hidden", 1),  # 1 == True, but not the same value
        ("finding", "q_value", 0.00100002),
        ("finding_weekly", "rank", 7000),
        ("finding", "q_value", None),
        ("finding", "finding_id", "other"),
        ("analysis_run", "series", 6),
        ("entity", "kind", "counter"),
        ("report", "value", 4),
    ],
)
def test_a_changed_value_is_a_difference(
    tmp_path: Path, table: str, column: str, value: object
) -> None:
    head = output()
    head["home"][table][0][column] = value
    assert run(tmp_path, output(), head) == 1


def test_a_removed_or_added_row_is_a_difference(tmp_path: Path) -> None:
    fewer = output()
    del fewer["home"]["finding"][0]
    assert run(tmp_path, output(), fewer) == 1
    assert run(tmp_path, fewer, output()) == 1


def test_rounding_method_text_and_new_columns_are_not_differences(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    head = output()
    for row in head["home"]["finding"]:
        row["q_value"] *= 1 + 1e-6
        row["method"] = "v2, reworded"
        row["source"] = "ha"
    head["home"]["report"].append({"path": "anomalies.new_count", "value": 1})
    assert run(tmp_path, output(), head) == 0
    out = capsys.readouterr().out
    assert "new column" in out
    assert "new_count" in out


def test_tiny_values_are_compared_by_their_own_size(tmp_path: Path) -> None:
    def tiny(q: float) -> dict[str, Any]:
        data = output()
        data["home"]["finding"][0]["q_value"] = q
        return data

    assert run(tmp_path, tiny(1e-30), tiny(1.0001e-30)) == 0
    assert run(tmp_path, tiny(1e-30), tiny(1.01e-30)) == 1
    assert run(tmp_path, tiny(1e-30), tiny(0.0)) == 1


@pytest.mark.parametrize("column", ["flags", "method"])
def test_a_removed_column_is_a_difference(tmp_path: Path, column: str) -> None:
    head = output()
    for row in head["home"]["finding"]:
        del row[column]
    assert run(tmp_path, output(), head) == 1


def _without(table: str) -> dict[str, Any]:
    data = output()
    del data["home"][table]
    return data


def _few() -> dict[str, Any]:
    data = output()
    data["home"]["finding"] = data["home"]["finding"][:20]
    return data


def _empty(table: str) -> dict[str, Any]:
    data = output()
    data["home"][table] = []
    return data


def _twice() -> dict[str, Any]:
    data = output()
    data["home"]["finding"].append(copy.deepcopy(data["home"]["finding"][0]))
    return data


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "[]",
        "{}",
        "not json",
        '{"home": []}',
        json.dumps(output()).replace("0.001", "NaN", 1),
        _without("finding"),
        _without("report"),
        _few(),
        _empty("finding_weekly"),
        _empty("entity"),
        _twice(),
        {"other": output()["home"]},
        {**output(), "more": output()["home"]},
    ],
)
def test_an_output_that_cannot_be_compared_is_an_error(tmp_path: Path, bad: Any) -> None:
    assert run(tmp_path, output(), bad) == 2
    # the same broken output on both sides is not "the same results" either
    if bad != {**output(), "more": output()["home"]} and bad != {"other": output()["home"]}:
        assert run(tmp_path, bad, bad) == 2


def test_infinity_is_never_the_same(tmp_path: Path) -> None:
    text = json.dumps(output()).replace("0.001", "1e999", 1)
    assert run(tmp_path, text, text) == 1


def test_text_of_an_output_cannot_write_workflow_commands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    head = output()
    head["home"]["entity"][0]["kind"] = "x\n::error::forged\r\n::add-mask::y"
    assert run(tmp_path, output(), head) == 1
    lines = capsys.readouterr().out.splitlines()
    assert [n for n in lines if n.startswith("::")] == [lines[-1]]
    assert "The nightly analyses give other results" in lines[-1]


def test_every_path_of_the_criteria_exists() -> None:
    for pattern in CRITERIA["paths"]:
        assert list(ROOT.glob(pattern)), pattern


@pytest.mark.parametrize(
    ("file", "labels", "refused"),
    [
        ({"filename": "packages/hacore/src/hacore/anomalies.py"}, {"infra"}, True),
        ({"filename": "packages/hacore/src/hacore/anomalies.py"}, {"infra", "analyzy"}, False),
        ({"filename": "packages/hacore/src/hacore/rules/a/b.toml"}, {"security"}, True),
        (
            {"filename": "x.py", "previous_filename": "packages/hacore/src/hacore/areas.py"},
            {"infra"},
            True,
        ),
        ({"filename": "docs/analysis-evaluation.md"}, {"infra"}, False),
    ],
)
def test_calculation_files_need_the_label(
    file: dict[str, str], labels: set[str], refused: bool
) -> None:
    assert bool(rules.analysis_rules(labels, [file])) is refused


def test_a_missing_label_is_an_error() -> None:
    pr = {"labels": [{"name": "infra"}], "body": "", "user": {"login": "x"}}
    file = {"filename": "packages/hacore/src/hacore/anomalies.py", "additions": 1, "changes": 1}
    errors, warnings = rules.check(pr, [file])
    assert any("part of the calculation" in e and "`analyzy`" in e for e in errors)
    assert not any("part of the calculation" in w for w in warnings)

    pr["labels"] = [{"name": "analyzy"}]
    assert not any("part of the calculation" in e for e in rules.check(pr, [file])[0])


def test_exact_accepts_no_rounding(tmp_path: Path) -> None:
    head = output()
    head["home"]["finding"][0]["q_value"] *= 1 + 1e-9
    assert run(tmp_path, output(), head) == 0
    paths = [str(tmp_path / "base.json"), str(tmp_path / "head.json")]
    assert ev.main([*paths, "--exact"]) == 1
    assert ev.main([paths[0], paths[0], "--exact"]) == 0
    assert ev.main([*paths, "--other"]) == 2


def test_workflow_keeps_the_code_of_the_pull_request_apart() -> None:
    text = (ROOT / ".github/workflows/evaluation.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(text)
    jobs = workflow["jobs"]
    assert workflow["permissions"] == {}
    for name, job in jobs.items():
        more = {"actions": "read", "pull-requests": "read"} if name == "evaluation" else {}
        assert job["permissions"] == {"contents": "read"} | more
    assert "secrets." not in text
    assert "enable-cache: true" not in text

    job = jobs["evaluation"]
    assert (job["name"], job["needs"], job["if"]) == ("evaluation", ["base", "head"], "always()")
    assert job["steps"][0]["env"] == {
        "BASE": "${{ needs.base.result }}",
        "HEAD": "${{ needs.head.result }}",
    }
    # it runs the scripts and the packages of the base branch, on the files of the change
    compare, verify = (s["run"] for s in job["steps"][-2:])
    assert "change" not in compare
    assert compare.count("uv ") == compare.count("--project base")
    assert "change/" not in str(job["steps"])
    assert verify.split("cd change")[1].count("../base/scripts/") == 1
    assert "uv " not in verify

    # Only `head` runs the pull request, and of the artifacts it gets the inputs alone.
    assert "--project head" not in str(jobs["base"]) + str(job)
    fetched = [s["with"] for s in jobs["head"]["steps"] if "download-artifact" in s.get("uses", "")]
    assert [w["name"] for w in fetched] == ["evaluation-inputs"]

    # A pull request moved to another base is judged again; main itself is compared too.
    on = workflow[True]  # YAML 1.1 reads `on` as a boolean
    assert "edited" in on["pull_request"]["types"]
    assert on["push"] == {"branches": ["main"]}

    # One commit of the base branch for the runner and the decision.
    refs = [
        s["with"]["ref"]
        for j in (jobs["head"], job)
        for s in j["steps"]
        if s.get("with", {}).get("path") == "base"
    ]
    assert refs == ["${{ needs.base.outputs.sha }}"] * 2


def test_an_empty_list_in_a_report_is_a_value() -> None:
    assert list(runner._leaves("", {"a": [], "b": {"c": [1]}})) == [("a", []), ("b.c.0", 1)]


def test_no_pull_request_uses_its_own_scripts() -> None:
    text = (ROOT / ".github/workflows/evaluation.yml").read_text()
    jobs = yaml.safe_load(text)["jobs"]
    step = next(s for s in jobs["base"]["steps"] if s.get("id") == "base")
    assert "env" not in step
    assert 'git show "$sha:scripts/$file"' in step["run"]
    assert "case" not in step["run"].split()


# The analysis with one constant changed. It is not among the limits compared by value, so
# only the results can show it.
RUN_CHANGED = """
import runpy, sys
from hacore import correlations
correlations.Z_CLIP = 2.0
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def test_the_runner_repeats_itself_and_sees_a_changed_analysis(tmp_path: Path) -> None:
    """One small household through the real tasks: twice, and once with a changed constant."""
    runner = SCRIPTS / "evaluation_run.py"
    subprocess.run(  # noqa: S603
        [sys.executable, "-c", BUILD_ONE, str(runner), str(tmp_path)], check=True, timeout=120
    )
    outputs = []
    for name in ("a", "b"):
        subprocess.run(  # noqa: S603
            [sys.executable, str(runner), "run", "--inputs", str(tmp_path), "--out",
             str(tmp_path / f"{name}.json")],
            check=True,
            timeout=300,
            # nothing of the environment reaches the analysis
            env={"PATH": "", "XOMTRA_CORRELATION_TOP": "1" if name == "a" else "50"},
        )  # fmt: skip
        outputs.append(ev.load(tmp_path / f"{name}.json"))
    criteria = {**CRITERIA, "minimum": {"finding": 10}}
    lines, notices = ev.compare(outputs[0], outputs[1], criteria)
    assert (lines, notices) == ([], [])

    # ``one`` is what ``run`` starts for each household
    meta = json.loads((tmp_path / "index.json").read_text())["short_history"]
    changed = tmp_path / "changed.json"
    subprocess.run(  # noqa: S603
        [sys.executable, "-c", RUN_CHANGED, str(runner), "one",
         str(tmp_path / "short_history.duckdb"), json.dumps(meta), str(changed)],
        check=True,
        timeout=300,
    )  # fmt: skip
    lines, _ = ev.compare(outputs[0], {"short_history": json.loads(changed.read_text())}, criteria)
    assert any("finding" in line for line in lines)


BUILD_ONE = """
import runpy, sys
from pathlib import Path
run = runpy.run_path(sys.argv[1])
short = run["HOUSEHOLDS"]["short_history"]
run["HOUSEHOLDS"].clear()
run["HOUSEHOLDS"]["short_history"] = short
run["build"](Path(sys.argv[2]))
"""
