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
    assert lake_schema.migrate(empty_lake, LAKE_ALIAS, version="t") == ["0001_baseline"]
    assert lake_schema.current_version(empty_lake, LAKE_ALIAS) == lake_schema.LATEST
    found = tables(empty_lake)
    for table in (
        "bronze.ha_states",
        "bronze.ext_outside_temperature",
        "catalog.entity",
        "catalog.finding",
        "catalog.finding_weekly",
        "meta.xomtra_schema",
    ):
        assert table in found, (table, found)
    assert lake_schema.migrate(empty_lake, LAKE_ALIAS, version="t") == []


def test_lake_from_before_the_versioned_schema(lake: duckdb.DuckDBPyConnection) -> None:
    """0.11 lakes have the tables (the writers create them) but no version."""
    assert lake_schema.current_version(lake, LAKE_ALIAS) == 0
    assert lake_schema.migrate(lake, LAKE_ALIAS, version="t") == ["0001_baseline"]
    assert lake_schema.current_version(lake, LAKE_ALIAS) == 1


def test_newer_lake_is_refused(empty_lake: duckdb.DuckDBPyConnection) -> None:
    two = (*lake_schema.STEPS, lake_schema.Step(2, "later", lambda con, alias: None))
    assert lake_schema.migrate(empty_lake, LAKE_ALIAS, two, version="t")[-1] == "0002_later"
    with pytest.raises(mig.SchemaTooNewError, match=r"schema version 2.*only up to 1"):
        lake_schema.migrate(empty_lake, LAKE_ALIAS, version="t")


def test_failed_step_rolls_back(empty_lake: duckdb.DuckDBPyConnection) -> None:
    def bad(con: duckdb.DuckDBPyConnection, alias: str) -> None:
        con.execute(f"CREATE TABLE {alias}.meta.half (x INTEGER)")
        con.execute("SELECT error('boom')")

    steps = (*lake_schema.STEPS, lake_schema.Step(2, "bad", bad))
    with pytest.raises(mig.MigrationError, match=r"0002_bad failed.*stays at schema version 1"):
        lake_schema.migrate(empty_lake, LAKE_ALIAS, steps, version="t")
    assert "meta.half" not in tables(empty_lake)
    assert lake_schema.current_version(empty_lake, LAKE_ALIAS) == 1


def test_steps_must_be_contiguous(empty_lake: duckdb.DuckDBPyConnection) -> None:
    gap = (*lake_schema.STEPS, lake_schema.Step(3, "gap", lambda con, alias: None))
    with pytest.raises(mig.MigrationError, match="0002 expected"):
        lake_schema.migrate(empty_lake, LAKE_ALIAS, gap)


def test_wiped_lake_is_migrated_again(empty_lake: duckdb.DuckDBPyConnection) -> None:
    lake_schema.migrate(empty_lake, LAKE_ALIAS, version="t")
    wipe(empty_lake)
    assert lake_schema.current_version(empty_lake, LAKE_ALIAS) == 0
    assert lake_schema.migrate(empty_lake, LAKE_ALIAS, version="t") == ["0001_baseline"]
    assert "bronze.ha_states" in tables(empty_lake)
