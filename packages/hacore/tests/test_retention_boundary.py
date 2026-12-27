"""What retention may delete, to the row: a deleted history does not come back.

Every table retention owns (bronze, and each physical silver table SQLMesh made) holds
rows just before, at and just after the cutoff; every other table of the lake holds only
old rows. After retention exactly the rows before the cutoff are gone, nothing else, and
the housekeeping that follows changes no row. A table left out of the list, a moved
cutoff or a delete too many fails here.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import duckdb
import pytest

from hacore import bronze, maintenance
from hacore.history import PERIODS, Period, StateRow, StatisticRow, iso_to_us
from hacore.maintenance import Retention

NOW = datetime(2026, 6, 1, 3, 30, tzinfo=UTC)
TICK = timedelta(microseconds=1)
ANCIENT = NOW - timedelta(days=20 * 365)

# Written out, not read from the module: a changed default must change this test too.
DEFAULTS = Retention(
    states=timedelta(days=365),
    statistics={"5minute": timedelta(days=365), "hour": timedelta(days=1825)},
)
# All three differ, so a cutoff used for the wrong rows shows. States the longest in one
# and the shortest in the other, so it shows as a row too few as well as one too many.
SHORT_STATES = Retention(
    states=timedelta(days=30),
    statistics={"5minute": timedelta(days=60), "hour": timedelta(days=100)},
)
LONG_STATES = Retention(
    states=timedelta(days=100),
    statistics={"5minute": timedelta(days=60), "hour": timedelta(days=30)},
)

STATES_TABLES = (
    "bronze.ha_states",
    # Two fingerprints: a changed model leaves the old physical table until SQLMesh's
    # janitor drops it, and both hold the history.
    "sqlmesh__silver.silver__states__111",
    "sqlmesh__silver.silver__states__222",
)
STATISTICS_TABLES = (
    "bronze.ha_statistics",
    "sqlmesh__silver.silver__statistics__333",
    "sqlmesh__silver.silver__statistics__444",
)
# Not retention's: names close to its own, with the same columns and only old rows.
OTHER_TABLES = (
    "sqlmesh__silver.silver__statistics_meta__555",
    "sqlmesh__silver.silver__entities__666",
    "sqlmesh__gold.silver__states__777",
    "silver.silver__states__888",
    "analysis.ha_states",
    "catalog.ha_statistics",
)

Contents = dict[str, list[str]]


def _us(value: datetime) -> int:
    return iso_to_us(value.isoformat())


def _contents(con: duckdb.DuckDBPyConnection) -> Contents:
    """Every row with every column of every table in the lake (reads all the files)."""
    tables = con.execute(
        "SELECT schema_name || '.' || table_name FROM duckdb_tables() WHERE database_name = 'lake'"
    ).fetchall()
    return {
        name: sorted(repr(row) for row in con.execute(f"SELECT * FROM lake.{name}").fetchall())
        for (name,) in tables
    }


def _state(name: str, updated: datetime, changed: datetime | None = None) -> StateRow:
    return StateRow(name, "1", None, _us(changed or updated), _us(updated))


def _fill(con: duckdb.DuckDBPyConnection, r: Retention) -> None:
    """Rows named by what retention ``r`` must do with them: ``gone_*`` or ``kept_*``."""
    cut = NOW - r.states
    states = [
        _state("gone_ancient", ANCIENT),
        _state("gone_tick_before", cut - TICK),
        _state("kept_at_cutoff", cut),
        _state("kept_tick_after", cut + TICK),
        # Updated (attributes) inside the period, changed long before it: the age of a
        # row is its last_updated.
        _state("kept_unchanged_for_years", cut + TICK, changed=ANCIENT),
        _state("kept_new", NOW),
    ]
    statistics: list[StatisticRow] = []
    for period in PERIODS:
        cut = NOW - r.statistics[period]
        statistics += [
            StatisticRow(f"{name}_{period}", period, _us(at), mean=1.0)
            for name, at in (
                ("gone_ancient", ANCIENT),
                ("gone_tick_before", cut - TICK),
                ("kept_at_cutoff", cut),
                ("kept_tick_after", cut + TICK),
                ("kept_new", NOW),
            )
        ]
    bronze.write_states(con, states, source="t")
    bronze.write_statistics(con, statistics, source="t")
    bronze.write_registry(con, "areas", [{"area_id": "a", "name": "A"}], source="t")
    con.execute(f"UPDATE lake.bronze.ha_registry SET fetched_at = '{ANCIENT.isoformat()}'")
    con.execute(
        "INSERT INTO lake.bronze.ingest_gaps SELECT t, t + INTERVAL 1 HOUR, 1, t "
        f"FROM (SELECT '{ANCIENT.isoformat()}'::TIMESTAMPTZ AS t)"
    )

    for schema in ("sqlmesh__silver", "sqlmesh__gold", "silver", "analysis", "catalog"):
        con.execute(f"CREATE SCHEMA IF NOT EXISTS lake.{schema}")
    for name in STATES_TABLES[1:]:
        con.execute(f"CREATE TABLE lake.{name} AS SELECT * FROM lake.bronze.ha_states")
    for name in STATISTICS_TABLES[1:]:
        con.execute(f"CREATE TABLE lake.{name} AS SELECT * FROM lake.bronze.ha_statistics")
    for name in OTHER_TABLES:
        con.execute(
            f"CREATE TABLE lake.{name} AS SELECT 'hour' AS period, "
            f"'{ANCIENT.isoformat()}'::TIMESTAMPTZ AS last_updated, "
            f"'{ANCIENT.isoformat()}'::TIMESTAMPTZ AS period_start"
        )


def _expected(before: Contents) -> Contents:
    """The rows named ``kept_*`` of retention's tables and all rows of the others."""
    owned = STATES_TABLES + STATISTICS_TABLES
    return {
        name: [r for r in rows if name not in owned or "'gone_" not in r]
        for name, rows in before.items()
    }


@pytest.mark.parametrize(
    "retention", [DEFAULTS, SHORT_STATES, LONG_STATES], ids=["defaults", "short", "long"]
)
def test_retention_deletes_exactly_the_rows_before_the_cutoff(
    lake: duckdb.DuckDBPyConnection, retention: Retention
) -> None:
    _fill(lake, retention)
    before = _contents(lake)
    # The test itself: every table is there with rows, so a missing one cannot pass.
    assert set(before) >= {*STATES_TABLES, *STATISTICS_TABLES, *OTHER_TABLES}
    assert all(before.values()), [name for name, rows in before.items() if not rows]

    # The defaults go in the way the caller without settings gets them.
    given = None if retention is DEFAULTS else retention
    result = maintenance.apply_retention(lake, given, now=NOW)

    after = _contents(lake)
    assert after == _expected(before)
    # The numbers of the log and of the job's result are the rows really gone.
    assert result.deleted == {
        name: len(before[name]) - len(after[name]) for name in STATES_TABLES + STATISTICS_TABLES
    }
    assert result.cutoffs == {
        "states": NOW - retention.states,
        **{f"statistics_{p}": NOW - retention.statistics[p] for p in PERIODS},
    }


def test_housekeeping_after_retention_changes_no_row(lake: duckdb.DuckDBPyConnection) -> None:
    """Merge, rewrite, expiry and clean-up over retention's delete files, two nights and
    with nothing held back: every table still reads the same rows."""
    _fill(lake, SHORT_STATES)
    expected = _expected(_contents(lake))
    for _ in range(2):
        maintenance.apply_retention(lake, SHORT_STATES, now=NOW)
        maintenance.compact_and_expire(lake, timedelta(0), cleanup_grace=timedelta(0))
        assert _contents(lake) == expected


def test_longer_retention_deletes_nothing(lake: duckdb.DuckDBPyConnection) -> None:
    """Periods longer than the whole history: no table loses a row."""
    _fill(lake, SHORT_STATES)
    before = _contents(lake)
    ages: dict[Period, timedelta] = {p: timedelta(days=30 * 365) for p in PERIODS}
    longer = Retention(states=timedelta(days=30 * 365), statistics=ages)
    result = maintenance.apply_retention(lake, longer, now=NOW)
    assert set(result.deleted.values()) == {0}
    assert _contents(lake) == before
