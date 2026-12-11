"""The 24 h canary gate of promote.yml and its logged shortening (ADR 103, ADR 130).

The gate is cut out of the workflow's own script and run in bash, so these tests fail
when the workflow's copy loses the age check, the length of the reason or the rule that
the reason never reaches a workflow command.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "promote.yml"
BEGIN = "# canary gate (ADR 130)"
END = "# end of the canary gate"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _gate() -> str:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = data["jobs"]["promote"]["steps"]
    script = next(s["run"] for s in steps if BEGIN in s.get("run", ""))
    return script[script.index(BEGIN) : script.index(END)]


def _run(tmp_path: Path, age: int, reason: str) -> tuple[int, str, str]:
    summary = tmp_path / "summary.md"
    summary.write_text("", encoding="utf-8")
    env = {
        "PATH": "/usr/bin:/bin",
        "TAG": "v9.9.9",
        "CANARY_HOURS": "24",
        "CANARY_OVERRIDE": reason,
        "GITHUB_ACTOR": "maintainer",
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    script = f"set -euo pipefail\nage={age}\n{_gate()}\necho GATE-PASSED\n"
    bash = shutil.which("bash")
    assert bash
    # The script is the workflow's own step, read from the repository.
    done = subprocess.run(  # noqa: S603
        [bash, "-c", script], env=env, capture_output=True, text=True, check=False
    )
    return done.returncode, done.stdout, summary.read_text(encoding="utf-8")


def test_the_workflow_reads_the_reason_from_env_not_from_the_script() -> None:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    job = data["jobs"]["promote"]
    assert job["env"]["CANARY_OVERRIDE"] == "${{ inputs.canary_override }}"
    assert job["env"]["CANARY_HOURS"] == "24"
    assert "inputs.canary_override" not in _gate()


@pytest.mark.parametrize("reason", ["", "   \n\t  ", "123456789", "  12345678  "])
def test_a_young_release_without_a_reason_is_refused(tmp_path: Path, reason: str) -> None:
    code, out, summary = _run(tmp_path, 3, reason)
    assert code == 1
    assert "GATE-PASSED" not in out
    assert "::error::v9.9.9 was published 3 h ago" in out
    assert summary == ""


def test_a_young_release_with_a_reason_is_promoted_and_logged(tmp_path: Path) -> None:
    code, out, summary = _run(tmp_path, 0, "canary on rc.1 since yesterday")
    assert code == 0
    assert "GATE-PASSED" in out
    assert "::warning::canary shortened to 0 h of 24 h" in out
    assert "Reason: canary on rc.1 since yesterday" in out
    assert "by `maintainer`" in summary
    assert "canary on rc.1 since yesterday" in summary


def test_an_old_release_needs_no_reason_and_logs_nothing(tmp_path: Path) -> None:
    code, out, summary = _run(tmp_path, 24, "")
    assert code == 0
    assert "GATE-PASSED" in out
    assert "::warning::" not in out
    assert summary == ""


def test_the_reason_never_reaches_a_workflow_command(tmp_path: Path) -> None:
    reason = "long enough %0A::error::forged\n::add-mask::x $(id) `id`"
    code, out, summary = _run(tmp_path, 1, reason)
    assert code == 0
    commands = [line for line in out.splitlines() if line.startswith("::")]
    warning = "::warning::canary shortened to 1 h of 24 h; the reason is in the job summary"
    assert commands == [warning]
    # Printed literally, on one line, without running the substitutions.
    assert "%0A::error::forged ::add-mask::x $(id) `id`" in out
    assert "uid=" not in out
    assert "%0A::error::forged" in summary
