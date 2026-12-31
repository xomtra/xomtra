"""Keeps the rows of a dataset in the lake: what was pulled, and its history.

``bronze.<source>__<dataset>`` holds every pull as it came, for a repeat after a fix.
``silver.<source>__<dataset>`` holds each row once: an event by its key in its last known
form, a row of a snapshot (inventory) with the time it was valid, a new line only when it
changed. Rows older than ``Keep`` (ADR 140) leave the tables and the files.

It stores columns of every class that is loaded, the unclassified ones too. Who may read
them is not decided here: nothing may give these tables to a reader directly.
"""
# SQL from names the contract has checked and literals quoted here; DuckDB binds no names.
# ruff: noqa: S608

import functools
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import duckdb

from hacore.bronze import with_conflict_retry
from hacore.lake import LAKE_ALIAS, sql_literal
from hacore.maintenance import compact_and_expire
from spike.common.contract import NAME, ContractError, Dataset, Row, Type

SQL_TYPES = {
    Type.INTEGER: "BIGINT",
    Type.NUMBER: "DOUBLE",
    Type.TEXT: "VARCHAR",
    Type.BOOLEAN: "BOOLEAN",
}
LAYERS = ("bronze", "silver")
PULLS = "_pulls"  # which pull was stored when; holds no value of a row and is not expired
STAGED = 10_000  # rows given to the engine at once
LOADED, FROM, TO = "_loaded_at", "_valid_from", "_valid_to"


class StoreError(Exception):
    """The rows were not stored. Names the dataset and the reason, never a value."""


@dataclass(frozen=True)
class Keep:
    bronze: timedelta = timedelta(days=30)
    silver: timedelta = timedelta(days=365)


@dataclass(frozen=True)
class Stored:
    """A dataset of one source. ``time`` is the column with the time of an event in
    seconds since 1970; without it the dataset is a snapshot of all that exists."""

    source: str
    dataset: Dataset
    time: str | None = None

    def __post_init__(self) -> None:
        for name in (self.source, self.dataset.name):
            if not NAME.fullmatch(name) or "__" in name:
                raise ContractError("a source or a dataset has an invalid name")
        if {c.name.lower() for c in self.dataset.columns} & {LOADED, FROM, TO}:
            raise ContractError(f"{self.dataset.name}: a column has a name of the store")
        if self.time is not None and not any(
            c.name == self.time and c.type is Type.INTEGER and c.required and c.loaded
            for c in self.dataset.columns
        ):
            raise ContractError(f"{self.dataset.name}: the time must be a required integer")

    @property
    def columns(self) -> dict[str, str]:
        return {c.name: SQL_TYPES[c.type] for c in self.dataset.columns if c.loaded}

    def table(self, layer: str, alias: str = LAKE_ALIAS) -> str:
        return f'{alias}.{layer}."{self.source}__{self.dataset.name}"'


@dataclass(frozen=True)
class Written:
    pulled: int
    new: int  # rows whose key was not in the current state
    changed: int
    gone: int  # only of a snapshot


def quoted(names: Sequence[str], prefix: str = "") -> str:
    return ", ".join(f'{prefix}"{name}"' for name in names)


def stamp(value: datetime) -> str:
    return f"{sql_literal(value.astimezone(UTC).isoformat())}::TIMESTAMPTZ"


def number(con: duckdb.DuckDBPyConnection, sql: str) -> int:
    row = con.execute(sql).fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def key_sql(stored: Stored, table: str = "") -> str:
    """The key as one value to compare: of more than one column, a row of them."""
    names = quoted(stored.dataset.keys, table)
    return names if len(stored.dataset.keys) == 1 else f"row({names})"


def ensure(con: duckdb.DuckDBPyConnection, stored: Stored, alias: str = LAKE_ALIAS) -> None:
    """Create the tables, add new columns. Any other difference is for a person: data of a
    column that must not be kept any more would stay in the old files."""
    con.execute(f"CREATE SCHEMA IF NOT EXISTS {alias}.bronze")
    con.execute(
        f"CREATE TABLE IF NOT EXISTS {alias}.bronze.{PULLS} "
        f"(source VARCHAR, dataset VARCHAR, {LOADED} TIMESTAMPTZ, pulled BIGINT)"
    )
    for layer in LAYERS:
        own = {LOADED: "TIMESTAMP WITH TIME ZONE"}
        if layer == "silver" and stored.time is None:
            own |= dict.fromkeys((FROM, TO), "TIMESTAMP WITH TIME ZONE")
        wanted = stored.columns | own
        con.execute(f"CREATE SCHEMA IF NOT EXISTS {alias}.{layer}")
        table = stored.table(layer, alias)
        con.execute(
            f"CREATE TABLE IF NOT EXISTS {table} "
            f"({', '.join(f'"{name}" {kind}' for name, kind in wanted.items())})"
        )
        there = {r[0]: r[1] for r in con.execute(f"DESCRIBE {table}").fetchall()}
        wrong = sorted(n for n, kind in there.items() if wanted.get(n) != kind)
        if wrong:
            raise StoreError(
                f"{stored.dataset.name}: stored columns do not fit the contract: {', '.join(wrong)}"
            )
        for name in wanted.keys() - there.keys():
            con.execute(f'ALTER TABLE {table} ADD COLUMN "{name}" {wanted[name]}')


def stage(con: duckdb.DuckDBPyConnection, stored: Stored, rows: Sequence[Row]) -> None:
    """The rows as the temporary table ``_pull``. They go there in memory: a file would stay,
    as plain text, when the process is killed before it can delete it."""
    columns = stored.columns
    shape = sql_literal(json.dumps([columns]))
    table = ", ".join(f'"{name}" {kind}' for name, kind in columns.items())
    con.execute(f"CREATE OR REPLACE TEMP TABLE _pull ({table})")
    try:
        for first in range(0, len(rows), STAGED):
            # Only the columns that are loaded; strict wants each of them, also without a value.
            part = [
                {name: row.get(name) for name in columns} for row in rows[first : first + STAGED]
            ]
            con.execute(
                "INSERT INTO _pull BY NAME SELECT unnest(r) FROM "
                f"(SELECT unnest(from_json_strict(?::JSON, {shape})) AS r)",
                [json.dumps(part, allow_nan=False)],
            )
    except (duckdb.Error, ValueError, TypeError):
        # The text of these errors quotes the row.
        con.execute("DROP TABLE IF EXISTS _pull")
        raise StoreError(f"{stored.dataset.name}: the rows cannot be stored") from None


def write(
    con: duckdb.DuckDBPyConnection,
    stored: Stored,
    rows: Sequence[Row],
    loaded_at: datetime,
    alias: str = LAKE_ALIAS,
    *,
    keep: Keep | None = None,
) -> Written:
    """Store one complete pull, checked by the contract before. All of it or nothing.

    An event older than ``keep.silver`` at ``loaded_at`` stays out of silver, or the daily
    deletion and a source that still gives it would take turns for ever.

    ``loaded_at`` names the pull: the same one again changes nothing, an older one is
    refused, it would overwrite what is newer."""
    name = stored.dataset.name
    if loaded_at.tzinfo is None:
        raise StoreError(f"{name}: the time of the pull has no zone")
    ensure(con, stored, alias)
    stage(con, stored, rows)
    try:
        some = " AND ".join(f'"{name}" IS NOT NULL' for name in stored.dataset.keys)
        different = f"count(DISTINCT {key_sql(stored)}) FILTER (WHERE {some})"
        if number(con, f"SELECT count(*) - {different} FROM _pull"):
            raise StoreError(f"{name}: a key is missing or there twice")
        once = functools.partial(commit, con, stored, loaded_at, alias, keep or Keep())
        return with_conflict_retry(once)
    finally:
        con.execute("DROP TABLE IF EXISTS _pull")


def commit(
    con: duckdb.DuckDBPyConnection, stored: Stored, loaded_at: datetime, alias: str, keep: Keep
) -> Written:
    con.execute("BEGIN")
    try:
        written = merge(con, stored, loaded_at, alias, keep)
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    return written


def merge(
    con: duckdb.DuckDBPyConnection, stored: Stored, loaded_at: datetime, alias: str, keep: Keep
) -> Written:
    bronze, silver = stored.table("bronze", alias), stored.table("silver", alias)
    pulls = f"{alias}.bronze.{PULLS}"
    names, key, at = list(stored.columns), key_sql(stored), stamp(loaded_at)
    one = quoted(stored.dataset.keys[:1])  # no key is ever NULL, so one column tells
    pulled = number(con, "SELECT count(*) FROM _pull")
    # Not from the rows: the newest pull can be empty, or its rows expired.
    dataset = f"{sql_literal(stored.source)}, {sql_literal(stored.dataset.name)}"
    last = f"(SELECT max({LOADED}) FROM {pulls} WHERE (source, dataset) = ({dataset}))"
    if number(con, f"SELECT count(*) WHERE {last} > {at}"):
        raise StoreError(f"{stored.dataset.name}: a newer pull is already stored")
    if number(con, f"SELECT count(*) WHERE {last} = {at}"):
        mine = f"FROM {bronze} WHERE {LOADED} = {at}"
        other = f"SELECT {quoted(names)} FROM _pull EXCEPT SELECT {quoted(names)} {mine}"
        if number(con, f"SELECT count(*) {mine}") != pulled or number(
            con, f"SELECT count(*) FROM ({other})"
        ):
            # Or the same one after its rows expired: nothing is left to compare.
            raise StoreError(f"{stored.dataset.name}: another pull with this time is stored")
        return Written(pulled, 0, 0, 0)

    snapshot = stored.time is None
    current = f"{silver} WHERE {TO} IS NULL" if snapshot else silver
    if snapshot and not pulled and number(con, f"SELECT count(*) FROM {current}"):
        # A source that lost its rights or its data looks the same as one with nothing.
        raise StoreError(f"{stored.dataset.name}: an empty snapshot would end every row")

    con.execute(f"INSERT INTO {pulls} VALUES ({dataset}, {at}, {pulled})")
    con.execute(
        f"INSERT INTO {bronze} ({quoted(names)}, {LOADED}) "
        f"SELECT {quoted(names)}, {at} FROM _pull ORDER BY {key}"
    )
    # Keys that need a new line, whether the store knows them already, and whether the row is
    # young enough to stay. An event that turns out to be too old takes its known line with it.
    old = int((loaded_at - keep.silver).timestamp())
    young = f'p."{stored.time}" >= {old}' if stored.time else "TRUE"
    con.execute(
        "CREATE OR REPLACE TEMP TABLE _diff AS "
        f"SELECT {key_sql(stored, 'p.')} AS key, c.{one} IS NOT NULL AS known, {young} AS young "
        f"FROM _pull p LEFT JOIN (SELECT * FROM {current}) c "
        f"ON {key_sql(stored, 'p.')} = {key_sql(stored, 'c.')} "
        f"WHERE c.{one} IS NULL "
        f"OR row({quoted(names, 'p.')}) IS DISTINCT FROM row({quoted(names, 'c.')})"
    )
    changed = number(con, "SELECT count(*) FROM _diff WHERE known")
    new = number(con, "SELECT count(*) FROM _diff WHERE NOT known AND young")
    gone = 0
    known = f"{key} IN (SELECT key FROM _diff WHERE known)"
    if snapshot:
        missing = f"{key} NOT IN (SELECT {key} FROM _pull)"
        gone = number(con, f"SELECT count(*) FROM {current} AND {missing}")
        con.execute(
            f"UPDATE {silver} SET {TO} = {at} WHERE {TO} IS NULL AND ({known} OR {missing})"
        )
    elif changed:
        con.execute(f"DELETE FROM {silver} WHERE {known}")
    own, values = (f"{LOADED}, {FROM}", f"{at}, {at}") if snapshot else (LOADED, at)
    con.execute(
        f"INSERT INTO {silver} ({quoted(names)}, {own}) SELECT {quoted(names)}, {values} "
        f"FROM _pull WHERE {key} IN (SELECT key FROM _diff WHERE young) "
        f"ORDER BY {f'"{stored.time}", ' if stored.time else ''}{key}"
    )
    con.execute("DROP TABLE _diff")
    return Written(pulled, new, changed, gone)


def expire(
    con: duckdb.DuckDBPyConnection,
    datasets: Sequence[Stored],
    now: datetime,
    *,
    keep: Keep | None = None,
    snapshots: timedelta = timedelta(days=1),
    grace: timedelta = timedelta(hours=12),
    alias: str = LAKE_ALIAS,
) -> dict[str, int]:
    """Delete what is too old; returns the deleted rows by table. The files follow after
    ``snapshots`` and ``grace``, so a daily run is late by two days at most.

    It goes by the tables that are there: one whose contract has changed or is gone must
    not stay, nor keep the others from being cleaned. ``datasets`` say the time of events. A
    table that is not of this store has no age: an error names it after the rest is deleted."""
    keep = keep or Keep()
    times = {s.table("silver", alias): s.time for s in datasets}
    old = now - keep.silver
    deleted: dict[str, int] = {}
    ageless: list[str] = []
    for layer, name in con.execute(
        "SELECT schema_name, table_name FROM duckdb_tables() WHERE database_name = ? "
        "AND schema_name IN ('bronze', 'silver') AND table_name <> ? ORDER BY ALL",
        [alias, PULLS],
    ).fetchall():
        table = f'{alias}.{layer}."{name}"'
        there = {row[0]: row[1] for row in con.execute(f"DESCRIBE {table}").fetchall()}
        if there.get(LOADED) != "TIMESTAMP WITH TIME ZONE":
            ageless.append(f"{layer}.{name}")
            continue
        if layer == "bronze":
            where = f"{LOADED} < {stamp(now - keep.bronze)}"
        elif TO in there:
            # What is current stays, unless nobody has pulled it for that long.
            source, _, dataset = name.partition("__")
            last = (
                f"SELECT max({LOADED}) FROM {alias}.bronze.{PULLS} WHERE (source, dataset) = "
                f"({sql_literal(source)}, {sql_literal(dataset)})"
            )
            where = f"{TO} < {stamp(old)} OR coalesce(({last}), {LOADED}) < {stamp(old)}"
        else:
            # An event with a wrong time in the future still goes, by the time it was loaded.
            where = f"{LOADED} < {stamp(old)}"
            if (time := times.get(table)) in there:
                where += f' OR "{time}" < {int(old.timestamp())}'
        delete = functools.partial(number, con, f"DELETE FROM {table} WHERE {where}")
        deleted[f"{layer}.{name}"] = with_conflict_retry(delete)
    # The core rewrites a file only when most of it is deleted; here every deleted row goes.
    con.execute(f"CALL ducklake_rewrite_data_files({sql_literal(alias)}, delete_threshold => 0)")
    compact_and_expire(con, snapshots, cleanup_grace=grace, alias=alias)
    if ageless:
        raise StoreError(f"not deleted, without a time in {LOADED}: {', '.join(ageless)}")
    return deleted
