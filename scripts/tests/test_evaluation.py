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
            "finding_weekly": [],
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


def test_a_removed_column_is_a_difference(tmp_path: Path) -> None:
    head = output()
    for row in head["home"]["finding"]:
        del row["flags"]
    assert run(tmp_path, output(), head) == 1


def _without(table: str) -> dict[str, Any]:
    data = output()
    del data["home"][table]
    return data


def _few() -> dict[str, Any]:
    data = output()
    data["home"]["finding"] = data["home"]["finding"][:20]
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


def test_workflow_decides_without_the_code_of_the_pull_request() -> None:
    text = (ROOT / ".github/workflows/evaluation.yml").read_text(encoding="utf-8")
    jobs = yaml.safe_load(text)["jobs"]
    job = jobs["evaluation"]
    assert (job["name"], job["needs"], job["if"]) == ("evaluation", ["outputs"], "always()")
    assert job["steps"][0]["env"] == {"RESULT": "${{ needs.outputs.result }}"}
    assert "uv" not in " ".join(s.get("run", "") for s in job["steps"])
    names = [s.get("name") or s.get("with", {}).get("name") for s in jobs["outputs"]["steps"]]
    assert names.index("evaluation-base") < names.index("The pull request on the same inputs")
    assert not any("secrets." in str(j) for j in jobs.values())


def test_the_runner_uses_the_nightly_job_and_repeats_itself(tmp_path: Path) -> None:
    """One small household through the real tasks, twice."""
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
    lines, notices = ev.compare(*outputs, {**CRITERIA, "minimum": {"finding": 10}})
    assert (lines, notices) == ([], [])


BUILD_ONE = """
import runpy, sys
from pathlib import Path
run = runpy.run_path(sys.argv[1])
short = run["HOUSEHOLDS"]["short_history"]
run["HOUSEHOLDS"].clear()
run["HOUSEHOLDS"]["short_history"] = short
run["build"](Path(sys.argv[2]))
"""
