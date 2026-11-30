"""The memory check of ADR 078 point 10 (hacore.synthetic.memory)."""

from __future__ import annotations

from pathlib import Path

import duckdb

from hacore import analysis_window
from hacore.synthetic import memory


def test_points_and_the_table() -> None:
    assert memory.parse_points("100x365, 1000x90") == [(100, 365), (1000, 90)]
    table = analysis_window.CORRELATION_PEAK_MIB
    assert len(memory.parse_points("all")) == sum(len(r) for r in table.values())
    # the household has a series more than asked: the row asked for counts
    assert memory.expected(100, 365) == table[100][365]
    assert memory.expected(5000, 30) is None  # above the table: nothing to check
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
    assert memory.verdict({"requested": 5000, "window": 30, "peak_rss_mib": 9999}) is None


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
