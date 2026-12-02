"""The verdict of a staging run (ADR 103 point 4) fails on every kind of misbehaviour."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "ci" / "staging_report.py"
SERVICES = [
    {"Service": "mcp", "State": "running", "Health": "healthy", "ExitCode": 0},
    {"Service": "migrate", "State": "exited", "Health": "", "ExitCode": 0},
    *(
        {"Service": name, "State": "running", "Health": "", "ExitCode": 0}
        for name in ("postgres", "seaweedfs", "admin", "ingest-stream", "dagster-daemon")
    ),
]
REPLAY = {"Service": "replay-ha", "State": "running", "Health": "", "ExitCode": 0}
LAKE = {"states": 50000, "entities": 40, "findings": {"correlation": 7, "anomaly": 2}}


def run(tmp_path: Path, **override: Any) -> tuple[int, dict[str, Any]]:
    files = {
        "jobs": "sync\t12\t0\nbackfill\t140\t0\ncorrelations\t30\t0\n",
        "samples": "".join(
            f"{lag}\txomtra-staging-{c}-1\t{300 + i}MiB / 7.7GiB\n"
            for i, lag in enumerate([700, 40, 35, 30, 45, 50, 38, 41])
            for c in ("dagster-daemon", "mcp")
        ),
        "lags": "700\n40\n35\n30\n45\n50\n38\n41\n",
        "restarts": "/xomtra-staging-mcp-1\t0\n/xomtra-staging-migrate-1\t0\n",
        # compose writes one array; staging.sh appends the replay HA as one object.
        "ps": json.dumps(SERVICES) + "\n" + json.dumps(REPLAY),
        "lake": json.dumps(LAKE),
        "startup": json.dumps({"startup_s": 80}),
        "logs": "mcp-1 | INFO started\n",
    }
    files.update(override)
    args = [sys.executable, str(SCRIPT), "--tag", "v0.14.0", "--lake-bytes", "1048576"]
    for name, text in files.items():
        (tmp_path / name).write_text(text)
        args += [f"--{name}", str(tmp_path / name)]
    args += ["--out", str(tmp_path)]
    rc = subprocess.run(args, capture_output=True, text=True, check=False).returncode  # noqa: S603
    return rc, json.loads((tmp_path / "staging.json").read_text())


def test_a_good_run_passes_with_the_report_metrics(tmp_path: Path) -> None:
    rc, m = run(tmp_path)
    assert rc == 0, m["problems"]
    assert m["memory_peak_mib"] == {"dagster-daemon": 307.0, "mcp": 307.0}
    assert m["ingest_lag_s"] == [700, 40, 35, 30, 45, 50, 38, 41]  # one per minute
    assert m["ingest_lag_s"][0] == 700  # catching up after the backfill is allowed
    assert [j["job"] for j in m["jobs"]] == ["sync", "backfill", "correlations"]
    assert "passed" in (tmp_path / "summary.md").read_text()


@pytest.mark.parametrize(
    ("override", "problem"),
    [
        ({"jobs": "sync\t12\t0\nanomalies\t3\t1\n"}, "job anomalies exited 1"),
        ({"lags": "40\n40\n40\n2000\n"}, "ingest lag"),
        ({"lags": "40\n-1\n40\n40\n"}, "could not be measured"),
        ({"lags": ""}, "could not be measured"),
        ({"restarts": "/xomtra-staging-mcp-1\t2\n"}, "service mcp restarted 2 times"),
        (
            {"ps": json.dumps([{**SERVICES[0], "State": "exited", "ExitCode": 0}])},
            "service mcp exited 0",
        ),
        ({"lake": json.dumps({**LAKE, "findings": {}})}, "no finding"),
        ({"ps": json.dumps(SERVICES)}, "service replay-ha is missing"),
        (
            {"ps": json.dumps([*SERVICES, {**REPLAY, "State": "exited", "ExitCode": 1}])},
            "service replay-ha exited 1",
        ),
        ({"restarts": "/xomtra-staging-replay-ha\t1\n"}, "service replay-ha restarted 1"),
        ({"logs": ""}, "no logs collected"),
        ({"logs": "Traceback (most recent call last):\n  boom\n"}, "tracebacks"),
        (
            {"ps": json.dumps([{**SERVICES[0], "Health": "unhealthy"}])},
            "service mcp is running unhealthy",
        ),
        ({"ps": json.dumps([{**SERVICES[0], "State": "restarting"}])}, "service mcp"),
        ({"ps": json.dumps([{**SERVICES[1], "ExitCode": 2}])}, "service migrate exited 2"),
        # staging.sh does not wait for the stream at startup (#248): its health counts here.
        (
            {"ps": json.dumps([*(x for x in SERVICES if x["Service"] != "ingest-stream"), REPLAY])},
            "service ingest-stream is missing",
        ),
        (
            {"ps": json.dumps([*SERVICES, {**SERVICES[5], "Health": "unhealthy"}, REPLAY])},
            "service ingest-stream is running unhealthy",
        ),
    ],
)
def test_a_bad_run_fails(tmp_path: Path, override: dict[str, str], problem: str) -> None:
    rc, m = run(tmp_path, **override)
    assert rc == 1
    assert any(problem in p for p in m["problems"]), m["problems"]
