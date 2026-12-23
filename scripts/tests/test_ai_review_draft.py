"""A draft fails the check ``ai-review``; the job is never skipped (ADR 103).

GitHub counts a skipped job as a passed check. The first step therefore runs here as the
workflow has it, in bash, against a fake ``gh``.
"""

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).parents[2]
JOB: dict[str, Any] = yaml.safe_load((REPO / ".github/workflows/ai-review.yml").read_text())[
    "jobs"
]["ai-review"]
FIRST: dict[str, Any] = JOB["steps"][0]


def run_step(tmp_path: Path, answer: str, status: int = 0) -> subprocess.CompletedProcess[str]:
    """The first step, with a ``gh`` that gives this answer and exit status."""
    gh = tmp_path / "gh"
    gh.write_text(
        f"#!/bin/bash\nprintf '%s\\n' \"$*\" > '{tmp_path}/args'\n"
        f"printf '%s\\n' '{answer}'\nexit {status}\n"
    )
    gh.chmod(0o755)
    return subprocess.run(  # noqa: S603
        ["bash", "-e", "-c", FIRST["run"]],  # noqa: S607
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "PR_URL": "repos/o/r/pulls/7"},
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_job_is_never_skipped() -> None:
    assert "if" not in JOB
    assert "needs" not in JOB  # a job whose need fails is skipped too


def test_the_draft_step_comes_first_and_always_counts() -> None:
    assert "if" not in FIRST
    assert "continue-on-error" not in FIRST
    assert "secrets." not in str(FIRST)
    keyed = [i for i, s in enumerate(JOB["steps"]) if "ANTHROPIC_API_KEY" in str(s)]
    assert keyed
    assert min(keyed) > 0


def test_the_state_is_the_current_one_not_that_of_the_event() -> None:
    assert "event.pull_request.draft" not in str(JOB)
    assert FIRST["env"]["PR_URL"] == (
        "repos/${{ github.repository }}/pulls/${{ github.event.pull_request.number }}"
    )


def test_a_ready_pull_request_goes_on_to_the_review(tmp_path: Path) -> None:
    done = run_step(tmp_path, "false")
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "args").read_text().strip() == "api repos/o/r/pulls/7 --jq .draft"


@pytest.mark.parametrize(
    ("answer", "status"),
    [("true", 0), ("", 0), ("null", 0), ("False", 0), ("false\ntrue", 0), ("", 1), ("false", 1)],
)
def test_a_draft_or_an_unreadable_state_fails(tmp_path: Path, answer: str, status: int) -> None:
    done = run_step(tmp_path, answer, status)
    assert done.returncode == 1
    assert "::error::No review of a draft" in done.stdout
