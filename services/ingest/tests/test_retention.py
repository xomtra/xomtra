"""The daily retention job on the tables SQLMesh really creates.

``hacore`` finds the physical silver tables by the start of their names, which SQLMesh
chooses. The tests here build the real models, so a new naming or a renamed model fails
instead of leaving the silver history out of retention, and run the job with the
periods from the settings, so a swapped or shifted period shows as a wrong row.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from hacore import bronze, maintenance
from hacore.history import Period, StateRow, StatisticRow, iso_to_us
from hacore.lake import connect_local, install_extensions
from xomtra_ingest import analysis_store, tasks, transform
from xomtra_ingest.settings import IngestSettings

EXT = os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR") or None
HOUR = timedelta(hours=1)

Contents = dict[str, list[str]]


def _us(value: datetime) -> int:
    return iso_to_us(value.isoformat())


def _contents(con: duckdb.DuckDBPyConnection) -> Contents:
    """Every row with every column of every table in the lake."""
    tables = con.execute(
        "SELECT schema_name || '.' || table_name FROM duckdb_tables() WHERE database_name = 'lake'"
    ).fetchall()
    return {
        name: sorted(repr(row) for row in con.execute(f"SELECT * FROM lake.{name}").fetchall())
        for (name,) in tables
    }


def _ids(con: duckdb.DuckDBPyConnection, table: str, column: str) -> set[str]:
    return {r[0] for r in con.execute(f"SELECT {column} FROM lake.{table}").fetchall()}


@pytest.fixture
def lake_files(tmp_path: Path) -> tuple[str, str]:
    install_extensions(EXT)
    return str(tmp_path / "c.ducklake"), str(tmp_path / "data") + "/"


def test_retention_reaches_the_silver_tables_of_sqlmesh(
    lake_files: tuple[str, str], tmp_path: Path
) -> None:
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    keep = 5 * HOUR
    cut = now - keep
    con = connect_local(*lake_files, extension_dir=EXT)
    bronze.ensure_schema(con)
    times = {"sensor.before": cut - HOUR, "sensor.at": cut, "sensor.after": cut + HOUR}
    states = [StateRow(n, "1", None, _us(t), _us(t)) for n, t in times.items()]
    bronze.write_states(con, states, source="t")
    statistics = [StatisticRow(n, "hour", _us(t), mean=1.0) for n, t in times.items()]
    bronze.write_statistics(con, statistics, source="t")
    bronze.write_registry(con, "statistics_meta", [{"statistic_id": "sensor.before"}], source="t")
    bronze.write_registry(con, "entities", [{"id": "e", "entity_id": "sensor.before"}], source="t")
    con.close()
    transform.apply_and_run(transform.local_config(*lake_files, str(tmp_path / "s.db"), EXT))

    con = connect_local(*lake_files, extension_dir=EXT)
    try:
        every = set(times)
        views = (("silver.states", "entity_id"), ("silver.statistics", "statistic_id"))
        for view, column in views:
            assert _ids(con, view, column) == every, view
        before = _contents(con)
        retention = maintenance.Retention(states=keep, statistics={"5minute": keep, "hour": keep})
        result = maintenance.apply_retention(con, retention, now=now)

        # Each history once in bronze and once in silver, one row too old in each.
        assert len(result.deleted) == 4, result.deleted
        assert set(result.deleted.values()) == {1}, result.deleted
        for view, column in views:
            assert _ids(con, view, column) == every - {"sensor.before"}, view
        after = _contents(con)
        assert {n for n in before if after[n] != before[n]} == set(result.deleted)
    finally:
        con.close()


def test_the_job_keeps_each_history_for_its_own_period(
    lake_files: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``tasks.retention`` with three different periods, an hour on both sides of each."""
    con = connect_local(*lake_files, extension_dir=EXT)

    @contextmanager
    def open_lake() -> Iterator[duckdb.DuckDBPyConnection]:
        yield con

    monkeypatch.setattr(tasks, "open_lake", open_lake)
    # Nothing stored in the admin GUI (there is no Postgres here).
    monkeypatch.setattr(analysis_store, "with_overrides", lambda s: s)
    settings = IngestSettings(
        states_retention_days=30,
        statistics_5min_retention_days=60,
        statistics_hour_retention_days=100,
    )
    try:
        bronze.ensure_schema(con)
        now = datetime.now(UTC)
        for days, kind in ((30, "states"), (60, "5minute"), (100, "hour")):
            cut = now - timedelta(days=days)
            for name, at in (("gone", cut - HOUR), ("kept", cut + HOUR)):
                if kind == "states":
                    row = StateRow(f"sensor.{name}", "1", None, _us(at), _us(at))
                    bronze.write_states(con, [row], source="t")
                else:
                    period: Period = "5minute" if kind == "5minute" else "hour"
                    stat = StatisticRow(f"sensor.{name}_{kind}", period, _us(at), mean=1.0)
                    bronze.write_statistics(con, [stat], source="t")

        out = tasks.retention(settings)

        assert out["deleted"] == {"bronze.ha_states": 1, "bronze.ha_statistics": 2}
        assert _ids(con, "bronze.ha_states", "entity_id") == {"sensor.kept"}
        assert _ids(con, "bronze.ha_statistics", "statistic_id") == {
            "sensor.kept_5minute",
            "sensor.kept_hour",
        }
    finally:
        con.close()


def test_the_maintenance_job_passes_the_snapshot_retention(
    lake_files: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The snapshots, the only way back after a wrong delete, stay for the days set and
    no longer."""
    con = connect_local(*lake_files, extension_dir=EXT)

    @contextmanager
    def open_lake() -> Iterator[duckdb.DuckDBPyConnection]:
        yield con

    monkeypatch.setattr(tasks, "open_lake", open_lake)
    snapshot = "__ducklake_metadata_lake.ducklake_snapshot"

    def versions() -> list[int]:
        rows = con.execute(f"SELECT snapshot_id FROM {snapshot} ORDER BY 1").fetchall()
        return [int(r[0]) for r in rows]

    try:
        con.execute("CREATE SCHEMA lake.t; CREATE TABLE lake.t.x AS SELECT 1 AS n")
        outside = versions()[-1]
        con.execute("INSERT INTO lake.t.x VALUES (2)")
        inside = versions()[-1]
        con.execute("DELETE FROM lake.t.x")
        live = versions()[-1]
        # An hour on both sides of the 3 days.
        con.execute(
            f"UPDATE {snapshot} SET snapshot_time = snapshot_time - "
            f"CASE WHEN snapshot_id <= {outside} THEN INTERVAL 73 HOUR ELSE INTERVAL 71 HOUR END"
        )
        tasks.lake_maintenance(IngestSettings(snapshot_retention_days=3))
        left = versions()
        assert outside not in left
        assert {inside, live} <= set(left)
        old = con.execute(f"SELECT n FROM lake.t.x AT (VERSION => {inside}) ORDER BY n").fetchall()
        assert old == [(1,), (2,)]
    finally:
        con.close()
