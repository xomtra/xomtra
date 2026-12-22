"""The parts of the test suite in CI: no test is lost, and the checks still guard `main`."""

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
JOBS: dict[str, Any] = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text("utf-8"))[
    "jobs"
]
SUITE = "import pytest\n\n\n@pytest.mark.parametrize('n', range({n}))\ndef test_it(n):\n    pass\n"


@pytest.fixture
def suite(tmp_path: Path) -> Path:
    """Five files with 1 to 5 tests and the conftest of the repository."""
    (tmp_path / "conftest.py").write_text((ROOT / "conftest.py").read_text("utf-8"), "utf-8")
    for n in range(1, 6):
        (tmp_path / f"test_{n}.py").write_text(SUITE.format(n=n), "utf-8")
    return tmp_path


def collect(suite: Path, *args: str) -> tuple[int, list[str], str]:
    run = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *args],
        cwd=suite,
        capture_output=True,
        text=True,
        check=False,
    )
    tests = [line for line in run.stdout.splitlines() if "::" in line]
    return run.returncode, tests, run.stdout + run.stderr


@pytest.mark.parametrize("total", [1, 2, 4, 5])
def test_the_parts_are_the_whole_suite_without_overlap(suite: Path, total: int) -> None:
    _, whole, _ = collect(suite)
    assert len(whole) == 15
    parts = [collect(suite, "--shard", f"{index}/{total}") for index in range(total)]
    assert [code for code, _, _ in parts] == [0] * total
    assert sorted(test for _, tests, _ in parts for test in tests) == sorted(whole)


def test_the_slow_files_exist(pytestconfig: pytest.Config) -> None:
    """A renamed file would only unbalance the parts; its line goes along."""
    conftest = pytestconfig.pluginmanager.get_plugin(str(ROOT / "conftest.py"))
    assert [file for file in conftest.SLOW_FILES if not (ROOT / file).is_file()] == []


def test_a_part_without_tests_fails(suite: Path) -> None:
    code, tests, _ = collect(suite, "--shard", "5/6")
    assert (code, tests) == (pytest.ExitCode.NO_TESTS_COLLECTED, [])


@pytest.mark.parametrize("value", ["4/4", "0/0", "1", "", "-1/4", "a/b", "1/4x"])
def test_a_wrong_part_is_refused(suite: Path, value: str) -> None:
    code, _, out = collect(suite, f"--shard={value}")
    assert code == pytest.ExitCode.USAGE_ERROR
    assert "want <index from 0>/<total>" in out


def test_ci_divides_by_the_size_of_the_matrix() -> None:
    job = JOBS["pytest"]
    assert "if" not in job
    assert "continue-on-error" not in job
    steps = [step for step in job["steps"] if "--shard" in step.get("run", "")]
    assert len(steps) == 1
    assert steps[0]["env"]["SHARD"] == "${{ strategy.job-index }}/${{ strategy.job-total }}"
    # The whole command and no other key: a filter, a path, `|| true`, a step `if` or
    # `continue-on-error` would end a part green without its tests.
    assert steps[0]["run"] == 'uv run pytest --cov --cov-report=term-missing --shard "$SHARD"'
    assert set(steps[0]) == {"run", "env"}


@pytest.mark.parametrize(
    ("result", "passes"),
    [("success", True), ("failure", False), ("cancelled", False), ("skipped", False), ("", False)],
)
def test_the_required_check_passes_only_with_every_part(result: str, passes: bool) -> None:
    job = JOBS["test"]
    assert (job["name"], job["needs"], job["if"]) == ("test", ["pytest"], "always()")
    (step,) = job["steps"]
    assert "continue-on-error" not in job
    assert set(step) == {"name", "env", "run"}
    assert step["env"] == {"RESULT": "${{ needs.pytest.result }}"}
    run = subprocess.run(  # noqa: S603
        ["/bin/bash", "-e", "-c", step["run"]], env={"RESULT": result}, check=False
    )
    assert (run.returncode == 0) is passes


def test_publishing_waits_for_every_other_job() -> None:
    """The images of `main` are what a release promotes: nothing red may be published."""
    publish = JOBS["publish"]
    # `test` stands for the parts of the suite.
    assert set(publish["needs"]) == set(JOBS) - {"publish", "pytest"}
    # Without a status function in `if:`, a job runs only when all its needs passed.
    assert publish["if"] == "github.event_name == 'push'"


def test_this_file_runs_outside_the_parts_too() -> None:
    assert {"run": "uv run pytest scripts/tests/test_ci_test_shards.py"} in JOBS["lint"]["steps"]
