"""The verdict of the Gate β point 3 measurement (ADR 125 point 6) fails on every kind of
running out of memory, and reports the reserves of point 7c from the samples."""

from __future__ import annotations

import json
import re
import runpy
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "ci" / "gate_beta_memory_report.py"
HOST = {
    "edition": "compose",
    "load_name": "b",
    "host_mib": 8192,
    "limit_mib": 7680,
    "memtotal_mib": 7800,
    "series": 1000,
    "days": 365,
    "runs": 3,
    "cgroup_driver": "systemd",
    "kernel": "6.x",
    "host_peak_mib": 5200,
    "host_oom_kills": 0,
    "host_oom_events": 0,
    "job_container_oom_events": 0,
    "job_container_limit": "3758096384",
    "job_container_swap": "0",
    "job_container_oom_kills": 0,
    "restarts": 0,
}
STEPS = ["hourly-0\tingest_hourly\t40\t0\t0"] + [
    line
    for n in (1, 2, 3)
    for line in (f"nightly-{n}\tcatalog_daily\t900\t0\t0", f"hourly-{n}\tingest_hourly\t40\t0\t0")
]
SAMPLES = [
    "ts\tphase\thost_mib\tjob_container_mib\tjob_anon_mib\tlargest_anon_mib",
    "1\tidle\t2000\t300\t250\t200",
    "2\thourly-0\t2500\t900\t700\t600",
    *(f"{10 + n}\tnightly-{n}\t5000\t2600\t2300\t1900" for n in (1, 2, 3)),
    *(f"{20 + n}\thourly-{n}\t2600\t950\t720\t600" for n in (1, 2, 3)),
]


def ok_run() -> dict[str, Any]:
    return {
        "trigger": "dagster",
        "status": "success",
        "result": {
            "catalog": {"entities": 1000, "drift": {}},
            "outside_temperature": {"fetched_from": None, "fetched_to": None, "hours": 24},
            "anomalies": {"anomalies": 3, "change_points": 0},
            "correlations": [{"window": {"window_days": 270, "mode": "auto", "budget_mib": 1925}}],
            "peak_rss_mib": 1950,
            "phase_peak_rss_mib": {"profile": 900, "correlations": 1950, "anomalies": 700},
        },
    }


def run(tmp_path: Path, **override: Any) -> tuple[int, dict[str, Any]]:
    files = {
        "host.json": json.dumps({**HOST, **override.get("host", {})}),
        "steps.tsv": "\n".join(override.get("steps", STEPS)) + "\n",
        "samples.tsv": "\n".join(override.get("samples", SAMPLES)) + "\n",
        "runs.json": json.dumps(override.get("runs", [ok_run(), ok_run(), ok_run()])),
        "load.json": json.dumps({"load_s": 1800}),
    }
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    args = [sys.executable, str(SCRIPT), str(tmp_path)]
    proc = subprocess.run(args, capture_output=True, text=True, check=False)  # noqa: S603
    return proc.returncode, json.loads((tmp_path / "result.json").read_text())


def test_three_clean_nights_pass(tmp_path: Path) -> None:
    rc, r = run(tmp_path)
    assert rc == 0, r["problems"]
    assert [n["window_days"] for n in r["nightly"]] == [270, 270, 270]
    assert r["outside_analysis"] == {
        "idle_mib": 250,
        "ingest_hourly_peak_mib": 720,
        "rest_during_nightly_mib": 400,
    }
    assert r["reserves"]["implied_reserve_mib"] == 900  # 720 + 25 %
    assert r["reserves"]["implied_job_reserve_mib"] == 500  # 400 + 25 %
    assert "passed" in (tmp_path / "summary.md").read_text()
    assert (
        "| profile 900, correlations 1950, anomalies 700 |" in (tmp_path / "summary.md").read_text()
    )


@pytest.mark.parametrize(
    ("override", "problem"),
    [
        ({"host": {"host_oom_kills": 1}}, "OOM kills on the emulated host"),
        ({"host": {"job_container_oom_kills": 2}}, "OOM kills in the job container"),
        ({"host": {"restarts": 1}}, "restarted"),
        ({"steps": [*STEPS[:-1], "hourly-3\tingest_hourly\t40\t0\t1"]}, "OOM kills on the host"),
        ({"steps": [*STEPS[:1], "nightly-1\tcatalog_daily\t900\t1\t0", *STEPS[2:]]}, "failed"),
        ({"steps": STEPS[:-2]}, "2 nightly runs instead of 3"),
    ],
)
def test_any_out_of_memory_fails(tmp_path: Path, override: dict[str, Any], problem: str) -> None:
    rc, r = run(tmp_path, **override)
    assert rc == 1
    assert any(problem in p for p in r["problems"]), r["problems"]


def test_a_retried_night_fails(tmp_path: Path) -> None:
    retry = {**ok_run(), "trigger": "retry-out-of-memory"}
    oom = {"trigger": "dagster", "status": "failure", "result": {"out_of_memory": True}}
    rc, r = run(tmp_path, runs=[ok_run(), retry, oom, ok_run(), ok_run()])
    assert rc == 1
    assert any("retry-out-of-memory" in p for p in r["problems"])
    assert any("failure" in p for p in r["problems"])


def test_a_night_with_the_stored_profile_fails(tmp_path: Path) -> None:
    stored = {**ok_run(), "trigger": "stored-catalog", "status": "failure"}
    oom = {"trigger": "dagster", "status": "failure", "result": {"out_of_memory": True}}
    rc, r = run(tmp_path, runs=[ok_run(), stored, oom, ok_run(), ok_run()])
    assert rc == 1
    assert any("stored-catalog" in p for p in r["problems"])
    assert not any("in the run history" in p for p in r["problems"])  # still three nights


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"catalog": {"entities": 0}}, "fresh entity profile"),
        ({"catalog": None}, "fresh entity profile"),
        ({"outside_temperature": {"error": "timed out"}}, "outside temperature not measured"),
        ({"outside_temperature": {"skipped": "off"}}, "outside temperature not measured"),
        ({"outside_temperature": {"hours": 0}}, "outside temperature not measured"),
        ({"anomalies": None}, "without anomalies"),
        ({"anomalies": {"skipped": "off"}}, "without anomalies"),
        ({"peak_rss_mib": 2017}, "over 90 % of its limit of 2240 MiB"),
    ],
)
def test_a_step_not_done_or_too_big_fails(
    tmp_path: Path, change: dict[str, Any], problem: str
) -> None:
    bad = ok_run()
    bad["result"].update(change)
    rc, r = run(tmp_path, runs=[bad, ok_run(), ok_run()])
    assert rc == 1
    assert any(problem in p for p in r["problems"]), r["problems"]


def test_a_night_without_anomalies_fails(tmp_path: Path) -> None:
    bad = ok_run()
    del bad["result"]["anomalies"]
    rc, r = run(tmp_path, runs=[bad, ok_run(), ok_run()])
    assert rc == 1
    assert "nightly analysis without anomalies" in r["problems"]


def test_the_peak_may_reach_90_percent(tmp_path: Path) -> None:
    edge = ok_run()
    edge["result"]["peak_rss_mib"] = 2016
    assert run(tmp_path, runs=[edge, ok_run(), ok_run()])[0] == 0


def test_the_addon_is_held_to_its_budget(tmp_path: Path) -> None:
    host = {"edition": "addon", "host_mib": 4096, "limit_mib": 3072, "memtotal_mib": 3800}
    night = ok_run()
    night["result"]["correlations"][0]["window"]["budget_mib"] = 950
    for peak, code in ((855, 0), (856, 1)):
        night["result"]["peak_rss_mib"] = peak
        assert run(tmp_path, host=host, runs=[night] * 3)[0] == code


def test_the_workflow_runs_the_nights_the_report_expects() -> None:
    points = runpy.run_path(str(SCRIPT))["GATE_POINTS"]
    workflow = SCRIPT.parents[2] / ".github/workflows/gate-beta-memory.yml"
    (line,) = re.findall(r"^ +RUNS: (.+)$", workflow.read_text(), re.MULTILINE)
    nights = dict(re.findall(r"matrix\.load == '(\w+)' && '(\d+)'", line))
    nights["b"] = re.findall(r"\|\| '(\d+)' \}\}$", line)[0]
    assert nights == {load: str(point["runs"]) for load, point in points.items()}


def test_growth_is_recorded_without_a_verdict(tmp_path: Path) -> None:
    host = {"load_name": "growth", "series": 870, "days": 90, "runs": 1}
    oom = {"trigger": "dagster", "status": "failure", "result": {"out_of_memory": True}}
    rc, r = run(tmp_path, host=host, runs=[oom], steps=STEPS[:3])
    assert rc == 0
    assert r["record_only"]
    assert r["problems"]
    assert "no verdict" in (tmp_path / "summary.md").read_text()


def test_an_unknown_load_is_no_evidence(tmp_path: Path) -> None:
    rc, r = run(tmp_path, host={"load_name": "c"})
    assert rc == 1
    assert any("not the point of the gate" in p for p in r["problems"])


def test_a_child_stopped_for_memory_fails_even_if_marked_success(tmp_path: Path) -> None:
    bad = ok_run()
    bad["result"]["out_of_memory"] = True
    rc, r = run(tmp_path, runs=[bad, ok_run(), ok_run()])
    assert rc == 1
    assert any("out of memory" in p for p in r["problems"])


@pytest.mark.parametrize("count", [0, 2])
def test_missing_nights_in_the_run_history_fail(tmp_path: Path, count: int) -> None:
    rc, r = run(tmp_path, runs=[ok_run() for _ in range(count)])
    assert rc == 1
    assert any("in the run history instead of 3" in p for p in r["problems"])


@pytest.mark.parametrize("host", [{"series": 500}, {"days": 90}, {"runs": 1}, {"host_mib": 16384}])
def test_another_point_is_no_evidence(tmp_path: Path, host: dict[str, int]) -> None:
    runs = [ok_run()] * host.get("runs", 3)
    steps = STEPS[:3] if host.get("runs") == 1 else STEPS
    rc, r = run(tmp_path, host=host, runs=runs, steps=steps)
    assert rc == 1
    assert any("not the point of the gate" in p for p in r["problems"])


def test_a_night_without_samples_fails(tmp_path: Path) -> None:
    samples = [line for line in SAMPLES if "nightly-2" not in line]
    rc, r = run(tmp_path, samples=samples)
    assert rc == 1
    assert any("no memory samples during nightly-2" in p for p in r["problems"])


def test_malformed_step_row_fails(tmp_path: Path) -> None:
    run(tmp_path)
    (tmp_path / "steps.tsv").write_text("\n".join([*STEPS, "nightly-4\tcatalog_daily\t10"]) + "\n")
    args = [sys.executable, str(SCRIPT), str(tmp_path)]
    proc = subprocess.run(args, capture_output=True, text=True, check=False)  # noqa: S603
    assert proc.returncode != 0
    assert "line 8: expected 5 fields" in proc.stderr


@pytest.mark.parametrize("key", ["host_oom_events", "job_container_oom_events"])
def test_oom_event_without_kill_fails(tmp_path: Path, key: str) -> None:
    rc, r = run(tmp_path, host={key: 1})
    assert rc == 1
    assert any("OOM events" in p for p in r["problems"])


@pytest.mark.parametrize("key", ["peak_rss_mib", "phase_peak_rss_mib"])
@pytest.mark.parametrize("present", [False, True])
def test_night_without_peak_fails(tmp_path: Path, key: str, present: bool) -> None:
    bare = ok_run()
    del bare["result"][key]
    if present:
        bare["result"][key] = None
    rc, r = run(tmp_path, runs=[bare, ok_run(), ok_run()])
    assert rc == 1
    assert any(f"without {key}" in p for p in r["problems"])


def test_report_defaults_are_the_product_defaults() -> None:
    """The report compares the measured reserve with the defaults of hacore.memory."""
    import importlib.util

    from hacore import memory
    from xomtra_ingest import worker

    spec = importlib.util.spec_from_file_location("gate_report", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert {
        "compose": memory.DEFAULT_RESERVE_MIB["full"],
        "addon": memory.DEFAULT_RESERVE_MIB["lite"],
    } == mod.ANALYSIS_RESERVE_MIB
    assert memory.DEFAULT_JOB_RESERVE_MIB == mod.JOB_RESERVE_MIB
    assert worker.SAME_NIGHT_TRIGGERS == mod.SAME_NIGHT_TRIGGERS
