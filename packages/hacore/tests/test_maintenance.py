from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb

from hacore import bronze, maintenance
from hacore.history import StateRow, StatisticRow, iso_to_us

NOW = datetime(2026, 6, 1, tzinfo=UTC)


def at(days_ago: int) -> int:
    return iso_to_us((NOW - timedelta(days=days_ago)).isoformat())


def test_retention_and_maintenance(lake: duckdb.DuckDBPyConnection) -> None:
    states = [StateRow("sensor.a", str(d), None, at(d), at(d)) for d in (1, 100, 400, 800)]
    bronze.write_states(lake, states, source="t")
    bronze.write_statistics(
        lake,
        [StatisticRow("sensor.a", "hour", at(d)) for d in (10, 500, 2000)]
        + [StatisticRow("sensor.a", "5minute", at(d)) for d in (10, 500)],
        source="t",
    )
    result = maintenance.apply_retention(lake, now=NOW)  # defaults: 365 d, 365 d, 5 years
    # states 400 + 800 days, hourly 2000 days, 5-minute 500 days
    assert result.deleted == {"bronze.ha_states": 2, "bronze.ha_statistics": 2}
    left_stats = lake.execute(
        "SELECT period, count(*) FROM lake.bronze.ha_statistics GROUP BY ALL ORDER BY 1"
    ).fetchall()
    assert left_stats == [("5minute", 1), ("hour", 2)]
    maintenance.compact_and_expire(lake, timedelta(0))
    left = lake.execute("SELECT count(*) FROM lake.bronze.ha_states").fetchone()
    assert left == (2,)


META = "__ducklake_metadata_lake"


def _on_disk(root: Path) -> int:
    return sum(1 for p in root.rglob("*") if p.is_file())


def _in_use(lake: duckdb.DuckDBPyConnection) -> int:
    row = lake.execute(
        f"SELECT (SELECT count(*) FROM {META}.ducklake_data_file) "
        f"+ (SELECT count(*) FROM {META}.ducklake_delete_file)"
    ).fetchone()
    return int(row[0]) if row else 0


def _awaiting(lake: duckdb.DuckDBPyConnection) -> int:
    sql = f"SELECT count(*) FROM {META}.ducklake_files_scheduled_for_deletion"
    row = lake.execute(sql).fetchone()
    return int(row[0]) if row else 0


def test_replaced_files_are_deleted_at_the_next_run(
    lake: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    """Growth of the lake: files the hourly silver lookback replaces (delete and insert
    the last hours again) must leave the storage at the run after the snapshot expiry,
    not a whole snapshot retention later (the lake held them 14 days instead of 7)."""
    data = tmp_path / "data"
    lake.execute("CREATE SCHEMA lake.t; CREATE TABLE lake.t.silver (hour INT, v VARCHAR)")
    for hour in range(12):
        lake.execute(f"DELETE FROM lake.t.silver WHERE hour >= {hour - 3}")
        lake.execute(
            f"INSERT INTO lake.t.silver SELECT h, repeat('x', 100) FROM range({max(hour - 3, 0)}, "
            f"{hour + 1}) AS r(h), range(50)"
        )
    rows = lake.execute("SELECT count(*) FROM lake.t.silver").fetchone()
    assert rows == (12 * 50,)
    assert _on_disk(data) > _in_use_now(lake)  # replaced files stay: the churn

    # Night 1: the snapshots expire and their files are scheduled, not deleted yet.
    maintenance.compact_and_expire(lake, timedelta(0))
    scheduled = _awaiting(lake)
    assert scheduled > 0
    # Night 2, a day later: the run deletes them although the snapshot retention is 7 days.
    lake.execute(
        f"UPDATE {META}.ducklake_files_scheduled_for_deletion "
        "SET schedule_start = schedule_start - INTERVAL 1 DAY"
    )
    maintenance.compact_and_expire(lake, timedelta(days=7))
    assert _awaiting(lake) == 0
    assert _on_disk(data) == _in_use(lake)
    assert lake.execute("SELECT count(*) FROM lake.t.silver").fetchone() == rows


def _in_use_now(lake: duckdb.DuckDBPyConnection) -> int:
    row = lake.execute(
        f"SELECT (SELECT count(*) FROM {META}.ducklake_data_file WHERE end_snapshot IS NULL) "
        f"+ (SELECT count(*) FROM {META}.ducklake_delete_file WHERE end_snapshot IS NULL)"
    ).fetchone()
    return int(row[0]) if row else 0


def test_maintenance_keeps_current_data_and_young_snapshots(
    lake: duckdb.DuckDBPyConnection,
) -> None:
    """Negative case: with no grace at all, files of the current snapshot and of
    snapshots younger than the retention stay, so both stay readable."""
    lake.execute("CREATE SCHEMA lake.t; CREATE TABLE lake.t.silver (hour INT)")
    lake.execute("INSERT INTO lake.t.silver SELECT range FROM range(10)")
    row = lake.execute("SELECT max(snapshot_id) FROM ducklake_snapshots('lake')").fetchone()
    assert row is not None
    before = int(row[0])
    lake.execute("DELETE FROM lake.t.silver WHERE hour >= 5")
    lake.execute("INSERT INTO lake.t.silver SELECT range FROM range(5, 8)")

    maintenance.compact_and_expire(lake, timedelta(days=7), cleanup_grace=timedelta(0))
    maintenance.compact_and_expire(lake, timedelta(days=7), cleanup_grace=timedelta(0))

    assert lake.execute("SELECT count(*) FROM lake.t.silver").fetchone() == (8,)
    old = lake.execute(f"SELECT count(*) FROM lake.t.silver AT (VERSION => {before})").fetchone()
    assert old == (10,)
