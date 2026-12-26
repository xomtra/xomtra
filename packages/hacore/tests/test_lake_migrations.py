"""Versioned schema of the lake (ADR 101)."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import duckdb
import pytest

from hacore import migrations as mig
from hacore.lake import LAKE_ALIAS, connect_local, install_extensions, wipe
from hacore.migrations import lake as lake_schema


@pytest.fixture
def empty_lake(tmp_path: Path) -> Iterator[duckdb.DuckDBPyConnection]:
    ext_dir = os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR") or None
    install_extensions(ext_dir)
    con = connect_local(
        str(tmp_path / "catalog.ducklake"), str(tmp_path / "data") + "/", extension_dir=ext_dir
    )
    try:
        yield con
    finally:
        con.close()


def tables(con: duckdb.DuckDBPyConnection) -> set[str]:
    return {
        f"{s}.{t}"
        for s, t in con.execute(
            "SELECT schema_name, table_name FROM duckdb_tables() WHERE database_name = ?",
            [LAKE_ALIAS],
        ).fetchall()
    }


def test_new_lake_gets_the_baseline_once(empty_lake: duckdb.DuckDBPyConnection) -> None:
    assert lake_schema.migrate(empty_lake, LAKE_ALIAS, version="t") == [
        "0001_baseline",
        "0002_result_time_zone",
        "0003_analysis_history",
        "0004_stale_findings",
    ]
    assert lake_schema.current_version(empty_lake, LAKE_ALIAS) == lake_schema.LATEST
    found = tables(empty_lake)
    for table in (
        "bronze.ha_states",
        "bronze.ext_outside_temperature",
        "catalog.entity",
        "catalog.finding",
        "catalog.finding_weekly",
        "catalog.analysis_history",
        "catalog.analysis_guard",
        "meta.xomtra_schema",
    ):
        assert table in found, (table, found)
    assert lake_schema.migrate(empty_lake, LAKE_ALIAS, version="t") == []


def test_lake_from_before_the_versioned_schema(lake: duckdb.DuckDBPyConnection) -> None:
    """0.11 lakes have the tables (the writers create them) but no version."""
    assert lake_schema.current_version(lake, LAKE_ALIAS) == 0
    assert lake_schema.migrate(lake, LAKE_ALIAS, version="t") == [
        "0001_baseline",
        "0002_result_time_zone",
        "0003_analysis_history",
        "0004_stale_findings",
    ]
    assert lake_schema.current_version(lake, LAKE_ALIAS) == 4


def test_newer_lake_is_refused(empty_lake: duckdb.DuckDBPyConnection) -> None:
    later = lake_schema.LATEST + 1
    newer = (*lake_schema.STEPS, lake_schema.Step(later, "later", lambda con, alias: None))
    assert lake_schema.migrate(empty_lake, LAKE_ALIAS, newer, version="t")[-1].endswith("_later")
    with pytest.raises(
        mig.SchemaTooNewError, match=rf"schema version {later}.*only up to {later - 1}"
    ):
        lake_schema.migrate(empty_lake, LAKE_ALIAS, version="t")


def test_failed_step_rolls_back(empty_lake: duckdb.DuckDBPyConnection) -> None:
    def bad(con: duckdb.DuckDBPyConnection, alias: str) -> None:
        con.execute(f"CREATE TABLE {alias}.meta.half (x INTEGER)")
        con.execute("SELECT error('boom')")

    latest = lake_schema.LATEST
    steps = (*lake_schema.STEPS, lake_schema.Step(latest + 1, "bad", bad))
    with pytest.raises(
        mig.MigrationError, match=rf"{latest + 1:04d}_bad failed.*stays at schema version {latest}"
    ):
        lake_schema.migrate(empty_lake, LAKE_ALIAS, steps, version="t")
    assert "meta.half" not in tables(empty_lake)
    assert lake_schema.current_version(empty_lake, LAKE_ALIAS) == latest


def test_steps_must_be_contiguous(empty_lake: duckdb.DuckDBPyConnection) -> None:
    latest = lake_schema.LATEST
    gap = (*lake_schema.STEPS, lake_schema.Step(latest + 2, "gap", lambda con, alias: None))
    with pytest.raises(mig.MigrationError, match=f"{latest + 1:04d} expected"):
        lake_schema.migrate(empty_lake, LAKE_ALIAS, gap)


def test_wiped_lake_is_migrated_again(empty_lake: duckdb.DuckDBPyConnection) -> None:
    lake_schema.migrate(empty_lake, LAKE_ALIAS, version="t")
    wipe(empty_lake)
    assert lake_schema.current_version(empty_lake, LAKE_ALIAS) == 0
    assert lake_schema.migrate(empty_lake, LAKE_ALIAS, version="t") == [
        "0001_baseline",
        "0002_result_time_zone",
        "0003_analysis_history",
        "0004_stale_findings",
    ]
    assert "bronze.ha_states" in tables(empty_lake)


def test_results_of_an_older_lake_get_the_time_zone(
    empty_lake: duckdb.DuckDBPyConnection,
) -> None:
    """0002 (ADR 108 point 6): the result tables of a lake at version 1 get the column,
    the existing rows keep it empty."""
    con, a = empty_lake, LAKE_ALIAS
    con.execute(f"CREATE SCHEMA {a}.catalog")
    con.execute(f"CREATE TABLE {a}.catalog.finding (finding_id VARCHAR)")
    con.execute(f"CREATE TABLE {a}.catalog.finding_weekly (week_start DATE)")
    con.execute(f"CREATE TABLE {a}.catalog.analysis_run (finding_type VARCHAR)")
    con.execute(f"INSERT INTO {a}.catalog.finding VALUES ('old')")
    noop = (lake_schema.Step(1, "baseline", lambda con, alias: None),)
    lake_schema.migrate(con, a, noop, version="t")  # a lake of 0.14 without the column
    assert lake_schema.migrate(con, a, version="t") == [
        "0002_result_time_zone",
        "0003_analysis_history",
        "0004_stale_findings",
    ]
    for table in ("finding", "finding_weekly", "analysis_run"):
        cols = [
            r[0]
            for r in con.execute(
                "SELECT column_name FROM duckdb_columns() WHERE database_name = ? "
                "AND schema_name = 'catalog' AND table_name = ?",
                [a, table],
            ).fetchall()
        ]
        assert "time_zone" in cols, (table, cols)
        assert ({"stale", "last_confirmed_at"} <= set(cols)) == (table != "analysis_run")
    assert con.execute(f"SELECT finding_id, time_zone FROM {a}.catalog.finding").fetchall() == [
        ("old", None)
    ]
