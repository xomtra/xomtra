"""The verdict of the Gate β point 3 measurement (ADR 125 point 6) fails on every kind of
running out of memory, and reports the reserves of point 7c from the samples."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "ci" / "gate_beta_memory_report.py"
HOST = {
    "edition": "compose",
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
    "job_container_limit": "3221225472",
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


def test_night_without_peak_fails(tmp_path: Path) -> None:
    bare = ok_run()
    del bare["result"]["peak_rss_mib"]
    rc, r = run(tmp_path, runs=[bare, ok_run(), ok_run()])
    assert rc == 1
    assert any("without peak_rss_mib" in p for p in r["problems"])


def test_report_defaults_are_the_product_defaults() -> None:
    """The report compares the measured reserve with the defaults of hacore.memory."""
    import importlib.util

    from hacore import memory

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
