"""scripts/ci/retry.sh: the upgrade tests retry a pull, and stop after the last attempt."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

BASH = shutil.which("bash") or "bash"
HELPER = Path(__file__).resolve().parents[1] / "ci" / "retry.sh"


def _run(tmp_path: Path, fail_times: int, attempts: str = "") -> subprocess.CompletedProcess[str]:
    """A command that fails FAIL_TIMES times and then succeeds, under set -e like the scripts."""
    counter = tmp_path / "count"
    counter.write_text("0")
    script = f"""
set -euo pipefail
. "{HELPER}"
flaky() {{ c=$(( $(cat "{counter}") + 1 )); echo "$c" > "{counter}"; [ "$c" -gt {fail_times} ]; }}
retry flaky
echo after
"""
    env = {"PATH": "/usr/bin:/bin", "RETRY_DELAY": "0"}
    if attempts:
        env["RETRY_ATTEMPTS"] = attempts
    return subprocess.run(  # noqa: S603 - bash with this repository's helper
        [BASH, "-c", script], capture_output=True, text=True, env=env, check=False
    )


def test_succeeds_first_time_without_retry(tmp_path: Path) -> None:
    r = _run(tmp_path, fail_times=0)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "after"
    assert (tmp_path / "count").read_text().strip() == "1"
    assert "retry" not in r.stderr


def test_two_failures_then_success(tmp_path: Path) -> None:
    r = _run(tmp_path, fail_times=2)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "after"
    assert (tmp_path / "count").read_text().strip() == "3"
    assert r.stderr.count("retry ") == 2


def test_stops_the_script_after_three_failures(tmp_path: Path) -> None:
    r = _run(tmp_path, fail_times=99)
    assert r.returncode != 0
    assert "after" not in r.stdout  # set -e stops the upgrade test
    assert (tmp_path / "count").read_text().strip() == "3"
    assert "failed 3 times" in r.stderr


def test_attempts_can_be_set(tmp_path: Path) -> None:
    r = _run(tmp_path, fail_times=99, attempts="1")
    assert r.returncode != 0
    assert (tmp_path / "count").read_text().strip() == "1"
