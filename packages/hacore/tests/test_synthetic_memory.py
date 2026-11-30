"""The memory check of ADR 078 point 10 (hacore.synthetic.memory)."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest

from hacore import analysis_window
from hacore.synthetic import memory


def test_points_and_the_table() -> None:
    assert memory.parse_points("100x365, 1000x90") == [(100, 365), (1000, 90)]
    table = analysis_window.CORRELATION_PEAK_MIB
    assert len(memory.parse_points("all")) == sum(len(r) for r in table.values())
    # the household has a series more than asked: the row asked for counts
    assert memory.expected(100, 365) == table[100][365]
    assert memory.expected(5000, 30) is None  # above the table: nothing to check
    # the envelope: 700 x 120 is checked against the higher 700 x 90, as the choice is
    assert memory.expected(700, 120) == max(table[700][w] for w in (30, 60, 90, 120))
    for series, window in memory.DEFAULT_POINTS:
        assert memory.expected(series, window) is not None


def test_verdict() -> None:
    want = memory.expected(1000, 60)
    assert want is not None
    ok = {"requested": 1000, "window": 60, "peak_rss_mib": int(want * 1.1)}
    assert memory.verdict(ok) is None
    high = {**ok, "peak_rss_mib": int(want * 1.1) + 2}
    assert "more than 10% above the table" in str(memory.verdict(high))
    failed = {**ok, "peak_rss_mib": None}
    assert "measurement failed" in str(memory.verdict(failed))
    outside = {"requested": 5000, "window": 30, "peak_rss_mib": 1}
    assert "not in the table" in str(memory.verdict(outside))


def test_a_small_household_is_measured(tmp_path: Path) -> None:
    lake = tmp_path / "lake.duckdb"
    meta = memory.build_lake(lake, series=20, days=40)
    con = duckdb.connect(str(lake), read_only=True)
    stats = con.execute("SELECT count(*) FROM silver.statistics").fetchone()
    entities = con.execute("SELECT count(*) FROM silver.entities").fetchone()
    con.close()
    assert stats is not None
    assert stats[0] > 0
    assert entities == (meta["series"],)
    point = memory.measure_one(lake, meta, 30)
    assert point["series_used"] > 0
    assert point["peak_rss_mib"] > 0
    assert sorted(p.name for p in tmp_path.iterdir()) == ["lake.duckdb"]  # copy removed


def test_docs_table_follows_the_memory_table() -> None:
    """The table of docs/setup/mcp-tools.md is what choose() gives for 1 and 2 GiB."""
    import re

    docs = (Path(__file__).resolve().parents[3] / "docs/setup/mcp-tools.md").read_text()
    rows = re.findall(r"^\| (up to )?(\d+) \| ([^|]+) \| ([^|]+) \|$", docs, re.MULTILINE)
    assert len(rows) == 6
    for _, series, *cells in rows:
        for budget, cell in zip((1024, 2048), cells, strict=True):
            c = analysis_window.choose(
                int(series), analysis_window.Budget(budget, "manual", None), max_series=2000
            )
            text = f"{c.window_days} days"
            if c.max_series < int(series):
                text += f", {c.max_series} series"
            assert cell.strip() == text, (series, budget)
    # the one choice the re-measurement of 0.12.1 changed: 500 series at 1 GiB
    c = analysis_window.choose(500, analysis_window.Budget(1024, "manual", None), max_series=2000)
    assert c.window_days == 180


def test_main_measures_in_a_fresh_process_and_checks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The nightly path: --measure-one in a child, JSON back, exit code of --check."""
    monkeypatch.setattr(memory, "DAYS", 40)
    # the peak of this machine does not matter here (the nightly job checks it)
    monkeypatch.setattr(memory, "expected", lambda series, window: 1 << 20)
    assert memory.main(["--points", "20x30", "--repeat", "2", "--check"]) == 0
    point = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert point["requested"] == 20
    assert point["series_used"] > 0
    assert len(point["peaks_mib"]) == 2
    assert point["peak_rss_mib"] == max(point["peaks_mib"])
    assert point["table_mib"] == 1 << 20
    monkeypatch.setattr(memory, "expected", lambda series, window: 1)
    assert memory.main(["--points", "20x30", "--repeat", "1", "--check"]) == 1
    assert "more than 10% above the table" in capsys.readouterr().err
    assert memory.main(["--points", "20x30", "--repeat", "1"]) == 0  # report only


def test_a_failed_child_fails_the_check(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A measurement that does not finish (killed, error) is a failure, not a pass."""
    monkeypatch.setattr(memory, "DAYS", 40)
    monkeypatch.setattr(
        memory,
        "_measure",
        lambda lake, meta, series, window: {"series": series, "window": window, "error": "x"},
    )
    assert memory.main(["--points", "100x30", "--repeat", "1", "--check"]) == 1
    assert "the measurement failed" in capsys.readouterr().err


def test_peak_is_this_process_not_the_parent() -> None:
    """VmHWM of the child itself: ru_maxrss would keep the parent's peak."""
    import subprocess
    import sys

    big = b"x" * (300 << 20)  # the parent grows by 300 MiB (written, so resident)
    code = "from hacore.synthetic import memory; print(memory._peak_mib())"
    child = subprocess.run(  # noqa: S603 - this interpreter
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert int(child.stdout) < len(big) >> 20
