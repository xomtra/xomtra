"""The comparison of the upgrade test (ADR 101) fails on every kind of loss."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "ci" / "upgrade_compare.py"
BEFORE: dict[str, Any] = {
    "rows": {"bronze.ha_states": 16, "catalog.finding": 1},
    "finding_ids": ["upgrade-sentinel"],
    "lake_version": 1,
}


def compare(
    tmp_path: Path, after: dict[str, Any], before: dict[str, Any] = BEFORE
) -> subprocess.CompletedProcess[str]:
    (tmp_path / "before.json").write_text(json.dumps(before))
    (tmp_path / "after.json").write_text(json.dumps(after))
    result = subprocess.run(  # noqa: S603 - this repository's script, fixed arguments
        [sys.executable, str(SCRIPT), "before.json", "after.json", "1"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert not result.stderr, result.stderr  # a crash is not a verdict
    return result


def test_an_upgrade_that_keeps_everything_passes(tmp_path: Path) -> None:
    after = {**BEFORE, "rows": {"bronze.ha_states": 17, "catalog.finding": 1}}
    result = compare(tmp_path, after)
    assert result.returncode == 0, result.stdout
    assert "::error::" not in result.stdout


@pytest.mark.parametrize(
    ("after", "before", "message"),
    [
        ({**BEFORE, "rows": {"bronze.ha_states": 15, "catalog.finding": 1}}, BEFORE, "16 rows"),
        ({**BEFORE, "finding_ids": []}, BEFORE, "findings lost"),
        ({**BEFORE, "lake_version": 0}, BEFORE, "expected 1"),
        (BEFORE, {**BEFORE, "finding_ids": []}, "sentinel finding"),
        (BEFORE, {**BEFORE, "rows": {"bronze.ha_states": 0}}, "wrote no states"),
    ],
)
def test_a_loss_fails(
    tmp_path: Path, after: dict[str, Any], before: dict[str, Any], message: str
) -> None:
    result = compare(tmp_path, after, before)
    assert result.returncode == 1
    assert "::error::" in result.stdout
    assert message in result.stdout
