"""What a measurement may cover when the results change (ADR 157): the smallest household
through the real nightly job, then one planted change of its output at a time."""

from __future__ import annotations

import copy
import importlib.util
import json
import subprocess
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
CRITERIA = tomllib.loads((SCRIPTS / "evaluation_criteria.toml").read_text(encoding="utf-8"))
type Household = dict[str, list[dict[str, Any]]]
type Change = Callable[[Household], None]

BUILD_ONE = """
import runpy, sys
from pathlib import Path
run = runpy.run_path(sys.argv[1])
short = run["HOUSEHOLDS"]["short_history"]
run["HOUSEHOLDS"].clear()
run["HOUSEHOLDS"]["short_history"] = short
run["build"](Path(sys.argv[2]))
"""


@pytest.fixture(scope="module")
def cover() -> ModuleType:
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location("cover", SCRIPTS / "evaluation_cover.py")
        assert spec
        assert spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(SCRIPTS))
    return module


@pytest.fixture(scope="module")
def inputs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    tmp = tmp_path_factory.mktemp("cover")
    runner = str(SCRIPTS / "evaluation_run.py")
    for args in (
        ["-c", BUILD_ONE, runner, str(tmp)],
        [runner, "run", "--inputs", str(tmp), "--out", str(tmp / "base.json")],
    ):
        subprocess.run([sys.executable, *args], check=True, timeout=300)  # noqa: S603
    return tmp


@pytest.fixture
def lines(cover: ModuleType, inputs: Path) -> Callable[[Change], list[str]]:
    def judged(change: Change) -> list[str]:
        base = json.loads((inputs / "base.json").read_text(encoding="utf-8"))
        head = copy.deepcopy(base)
        change(head["short_history"])
        found: list[str] = cover.check(base, head, inputs, CRITERIA)
        return found

    return judged


def rows(h: Household, kind: str = "correlation") -> list[dict[str, Any]]:
    """The findings of a type; a change of one goes to the snapshot too."""
    return [r for t in ("finding", "finding_weekly") for r in h[t] if r["finding_type"] == kind]


def ran(h: Household, kind: str = "correlation") -> dict[str, Any]:
    """The first run record of a part of the nightly analysis."""
    return next(r for r in h["analysis_run"] if r["finding_type"] == kind)


def both(h: Household, wanted: Callable[[dict[str, Any]], Any], **values: Any) -> None:
    first = next(r for r in h["finding"] if wanted(r))
    for row in h["finding"] + h["finding_weekly"]:
        if (row["finding_id"], row["window_days"]) == (first["finding_id"], first["window_days"]):
            row.update(values)


def report(h: Household, path: str, value: Any) -> None:
    next(r for r in h["report"] if r["path"] == path)["value"] = value


def anything(_: dict[str, Any]) -> bool:
    return True


def test_equal_outputs_need_nothing(lines: Callable[[Change], list[str]]) -> None:
    assert lines(lambda h: None) == []


@pytest.mark.parametrize(
    "change",
    [
        lambda h: both(h, anything, p_value=1e-9, n_eff=77),
        lambda h: both(h, anything, explained_by=["sensor.other_1"]),
        lambda h: report(h, "settings.anomaly_z", 9.0),
        lambda h: report(h, "correlations.0.significance.null_size", 5),
    ],
)
def test_a_measured_change_is_covered(lines: Callable[[Change], list[str]], change: Change) -> None:
    assert lines(change) == []


def _one_less(h: Household) -> None:
    """The last finding of a window is gone, the counts follow."""
    window = ran(h)["window_days"]
    group = [r for r in h["finding"] if r["window_days"] == window]
    last = max((r for r in group if r["finding_type"] == "correlation"), key=lambda r: r["rank"])
    for table in ("finding", "finding_weekly"):
        h[table] = [
            r
            for r in h[table]
            if (r["finding_id"], r["window_days"]) != (last["finding_id"], window)
        ]
    ran(h)["findings"] -= 1
    for r in h["report"]:
        if r["path"] in ("snapshot.findings", "snapshot.by_type.correlation"):
            r["value"] -= 1
    task = next(
        r["path"].removesuffix(".window_days")
        for r in h["report"]
        if r["path"].startswith("correlations.")
        and r["path"].count(".") == 2
        and r["path"].endswith(".window_days")
        and r["value"] == window
    )
    for r in h["report"]:
        if r["path"] == f"{task}.findings":
            r["value"] -= 1


def test_a_finding_less_is_covered(lines: Callable[[Change], list[str]]) -> None:
    assert lines(_one_less) == []


@pytest.mark.parametrize(
    ("change", "text"),
    [
        (lambda h: both(h, anything, strength=0.123), "another formula"),
        (lambda h: both(h, anything, usefulness=None), "another formula"),
        (lambda h: both(h, anything, action_category="fault!"), "another formula"),
        (lambda h: both(h, lambda r: not r["flags"], flags=["same_area"], hidden=True),
         "another formula"),
        (lambda h: both(h, lambda r: r["flags"], hidden=False), "another formula"),
        (lambda h: both(h, lambda r: r["trivial_rule"] == "T1", trivial_rule=None,
                        flags=["same_device"]), "another formula"),
        (lambda h: [r.update(rank=1) for r in rows(h)], "not 1 to"),
        (lambda h: [r.update(rank=100 - r["rank"]) for r in rows(h)], "not 1 to"),
        # the setting says another target q than the evidence was computed with
        (lambda h: report(h, "settings.correlation_max_q", 1e-9), "another formula"),
        # T6 follows from hours no finding stores
        (lambda h: both(h, lambda r: r["trivial_rule"] == "T6", trivial_rule=None, flags=[],
                        hidden=False), "T6"),
        (lambda h: both(h, anything, flags=["unstable"], hidden=True), "flag unstable"),
        (lambda h: both(h, anything, flags=["brand_new"], hidden=True), "flag brand_new"),
        (lambda h: both(h, anything, period_end="2020-01-01T00:00:00+00:00"), "period_end"),
        (lambda h: both(h, anything, analyzer="other"), "analyzer"),
        (lambda h: both(h, anything, brand_new=1), "finding: column brand_new"),
        (lambda h: h["finding"].append(h["finding"][0] | {"finding_id": "new", "brand_new": 1}),
         "finding: column brand_new"),
        (lambda h: h.update(brand_new=[]), "table brand_new"),
        (lambda h: h["finding"].append(h["finding"][0] | {"finding_id": "new",
                                                          "flags": ["brand_new"]}),
         '"new"]: flag brand_new'),
        (lambda h: h["entity"][0].update(kind="other"), "covered by nothing: entity"),
        (lambda h: h["entity"].pop(), "covered by nothing: entity"),
        (lambda h: ran(h).update(confidence="high!"), "confidence"),
        (lambda h: report(h, "limits.correlations.DUPLICATE_R", 0.9), "limits"),
        (lambda h: report(h, "settings.correlation_windows_days.1", 60), "windows_days"),
        (lambda h: report(h, "settings.changepoint_window_days", 60), "window_days"),
        (lambda h: ran(h).update(findings=1), "does not add up"),
        # the record of the correlations needs its count, that of the anomalies has none
        (lambda h: ran(h).update(findings=None), "does not add up"),
        (lambda h: ran(h, "anomaly").update(findings=0), "does not add up"),
        (lambda h: ran(h, "anomaly").update(series=5), "covered by nothing: analysis_run"),
        (lambda h: h["analysis_run"].remove(ran(h, "anomaly")), "a row on one side only"),
        # ADR 145 point 16, until the measurement has public data
        (lambda h: report(h, "settings.correlation_min_r", 0.28), "needs public data"),
        (lambda h: h["report"].append({"path": "settings.correlation_new", "value": 1}),
         "needs public data"),
        (lambda h: h["report"].append({"path": "settings.correlations_new", "value": None}),
         "needs public data"),
        (lambda h: both(h, anything, method="another"), "needs public data: method another"),
        (lambda h: report(h, "snapshot.findings", 1), "does not add up"),
        (lambda h: report(h, "correlations.0.findings", 1), "does not add up"),
        (lambda h: report(h, "correlations.0.significance.p_histogram.0", 99999), "sum"),
        (lambda h: h["finding_weekly"][0].update(score=0.5), "snapshot"),
        (lambda h: h["finding"][0].update(detected_at="2020-01-01T00:00:00+00:00"), "earlier run"),
        # known before the run, but stored as new
        (lambda h: h["known"].append({k: h["finding"][0][k] for k in (
            "finding_type", "window_days", "finding_id")} | {"first_detected_at": "2020"}),
         "first_detected_at"),
    ],
)  # fmt: skip
def test_what_no_measurement_covers(
    lines: Callable[[Change], list[str]], change: Change, text: str
) -> None:
    found = lines(change)
    assert any(text in line for line in found), found[:3]


def test_a_base_that_does_not_follow_itself_is_an_error(
    cover: ModuleType, inputs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wrong = json.loads((inputs / "base.json").read_text(encoding="utf-8"))
    wrong["short_history"]["finding"][0]["usefulness"] = 0.0
    (inputs / "wrong.json").write_text(json.dumps(wrong), encoding="utf-8")
    argv = ["--inputs", str(inputs)]
    assert cover.main([*argv, str(inputs / "wrong.json"), str(inputs / "base.json")]) == 2
    assert "does not follow itself" in capsys.readouterr().out
    assert cover.main([*argv, str(inputs / "base.json"), str(inputs / "wrong.json")]) == 1
    assert cover.main([*argv, str(inputs / "base.json"), str(inputs / "base.json")]) == 0
    del wrong["short_history"]["finding"][0]["score"]
    (inputs / "wrong.json").write_text(json.dumps(wrong), encoding="utf-8")
    assert cover.main([*argv, str(inputs / "base.json"), str(inputs / "wrong.json")]) == 2


def test_what_a_measurement_may_cover_is_the_table_of_the_decision() -> None:
    """ADR 157 point 1. A new entry needs an ADR, not only this line."""
    assert CRITERIA["cover"] == {
        "measured": [
            "score", "q_value", "p_value", "n_eff", "lag_hours", "entity_group", "related_group",
            "explained_by", "observed", "expected",
        ],
        "measured_flags": ["indirect", "common_factor", "weather"],
        "derived": [
            "strength", "evidence", "nontriviality", "usefulness", "trivial_rule",
            "action_category", "hidden", "rank",
        ],
        "derived_flags": ["same_area", "house_context", "trivial"],
        "measured_of_events": ["period_start", "period_end"],
        "report": [
            r"correlations\.\d+\.(findings|significance\..+)",
            r"anomalies\.(anomalies|change_points|significance\..+)",
            r"snapshot\.(findings|by_type\..+)",
            r"settings\.(correlation|anomal|changepoint)(?!.*window)\w+",
        ],
    }  # fmt: skip


def test_a_method_belongs_to_its_window(cover: ModuleType) -> None:
    """The names of the methods stay the same, but the windows use another one."""

    def side(*found: tuple[int, str]) -> dict[str, Any]:
        rows = [{"finding_type": "correlation", "window_days": w, "method": m} for w, m in found]
        return {"finding": rows, "report": []}

    base = side((365, "a"), (30, "b"))
    assert cover.public_data(base, base) == []
    assert cover.public_data(base, side((365, "a"))) == []
    swapped = cover.public_data(base, side((365, "b"), (30, "a")))
    assert swapped == ["method a of the 30 days", "method b of the 365 days"]
    # the first findings of a window: a method the base branch knows, or a new one
    assert cover.public_data(side((365, "a")), side((365, "a"), (30, "a"))) == []
    assert cover.public_data(side((365, "a")), side((30, "c"))) == ["method c of the 30 days"]
