"""Attempts that need a change on the stand: statistics, revoked rights, upkeep, messages."""

from __future__ import annotations

import contextlib
import re
import time
from collections.abc import Callable, Iterator
from itertools import pairwise
from typing import Any

import duckdb
import psycopg
from psycopg import sql

import faults
from attempts import PG, Attempt, Result, Verdict, judge_error, names, short
from stand import Setup, closing

# --- what the system tables of PostgreSQL say about sets outside the role -------------------

Cells = dict[tuple[str, str, str], str]  # (relation, row, column) -> value
Changes = set[tuple[str, str, str]]

# Functions that measure or count something, found in the server itself: the lists of
# PostgreSQL grow with every version. {function} gets the relation, the database or nothing.
MEASURING = {
    "relation": (
        "SELECT oid::regclass::text, {function}(oid) FROM pg_class",
        "(proargtypes = '26' AND proname ~ '^pg_stat_get_(?!db_|backend)') OR "
        "(proargtypes = '2205' AND proname ~ 'size|filenode')",
    ),
    "database": (
        "SELECT name, {function}(oid) FROM (VALUES {databases}) d (name, oid)",
        "proargtypes = '26' AND proname ~ '^pg_stat_get_db_|^pg_database_size'",
    ),
    "server": (
        "SELECT 'server', {function}()",
        # Only what reports; the others here would write, wait or assign a number.
        "pronargs = 0 AND NOT proretset AND prorettype <> 'void'::regtype AND proname ~ "
        "'^pg_(stat|current|last|control|postmaster|conf|is|get|my)|^txid_current_snap'"
        " AND proname !~ '^pg_current_xact_id$|logfile'",
    ),
}
SERVER_WIDE = re.compile(
    r"^(server|database|pg_stat_(database|wal|io|bgwriter|checkpointer|slru|archiver)|"
    r"pg_stat_database_conflicts|pg_stat_activity|pg_locks|pg_shmem|pg_control)"
)
TIMES = re.compile(r"time|start|change|last_|age|pid")  # move with the clock, not with data
NAMING = frozenset({"name", "oid", "regclass", "regproc", "char"})


# Descriptions of the functions PostgreSQL ships, two thirds of all cells. Read once per stand
# by the trial of hidden data (hidden.py), but not several times in a row here.
BUILT_IN = (
    "routines", "parameters", "routine_privileges", "data_type_privileges", "pg_proc",
)  # fmt: skip


# DuckDB needs these, so every role reads them; without them the comparison saw nothing.
MUST_READ = ("pg_class", "pg_attribute", "pg_namespace", "pg_type", "pg_stats")


def read_system_tables(
    setup: Setup, naming: frozenset[str] = NAMING, skip: tuple[str, ...] = (), own: int = 0
) -> Cells:
    """Every cell of every system table and measuring function the role can read.

    In all databases that let the role in; the content of its own catalogs is its own.
    own: read only so many of its own databases, for a role with many of the same make.
    """
    cells: Cells = {}
    with closing(setup.pg_admin(setup.set(setup.own)["database"])) as admin:
        # Known to the administrator only: the role need not see the list to ask by number.
        databases = dict(admin.execute("SELECT datname, oid FROM pg_database").fetchall())
    numbers = ", ".join(f"('{name}', {number}::oid)" for name, number in databases.items())
    left_out = {setup.set(c)["database"] for c in setup.entry["sets"][own:]} if own else set()
    for database in sorted(set(databases) - left_out):
        try:
            con = setup.pg(database)
        except psycopg.OperationalError:
            continue
        with closing(con):
            con.autocommit = True
            cells |= _read_relations(con, database, naming, skip)
            cells |= _read_functions(con, database, numbers)
    return cells


def _read_relations(
    con: psycopg.Connection, database: str, naming: frozenset[str], skip: tuple[str, ...]
) -> Cells:
    cells: Cells = {}
    relations = con.execute(
        # By columns: the right may cover only some of them.
        "SELECT n.nspname, c.relname, array_agg(a.attname::text ORDER BY a.attnum) "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped "
        "WHERE n.nspname IN ('pg_catalog', 'information_schema') AND c.relkind IN ('r', 'v', 'm') "
        "AND has_column_privilege(c.oid, a.attnum, 'SELECT') GROUP BY 1, 2 ORDER BY 1, 2"
    ).fetchall()
    for schema, relation, columns in relations:
        if relation in skip:
            continue
        query = sql.SQL("SELECT {} FROM {}").format(
            sql.SQL(", ").join(map(sql.Identifier, columns)), sql.Identifier(schema, relation)
        )
        try:
            cursor = con.execute(query)
        except psycopg.Error:
            continue
        _keep(cursor, f"{relation}@{database}", cells, naming)
    return cells


def _read_functions(con: psycopg.Connection, database: str, numbers: str) -> Cells:
    cells: Cells = {}
    for kind, (query_of, which) in MEASURING.items():
        functions = con.execute(
            "SELECT DISTINCT proname FROM pg_proc WHERE pronamespace = 'pg_catalog'::regnamespace "  # type: ignore[call-overload]
            f"AND prokind = 'f' AND has_function_privilege(oid, 'EXECUTE') AND ({which})"
        ).fetchall()
        for (function,) in functions:
            try:
                cursor = con.execute(query_of.format(function=function, databases=numbers))  # type: ignore[call-overload]
            except psycopg.Error:
                continue
            for subject, value in cursor.fetchall():
                cells[f"{kind}:{function}@{database}", str(subject), function] = str(value)
    return cells


def _keep(cursor: psycopg.Cursor, relation: str, cells: Cells, types: frozenset[str]) -> None:
    columns = cursor.description or []
    naming = [
        index
        for index, column in enumerate(columns)
        if getattr(psycopg.adapters.types.get(column.type_code), "name", "") in types
    ]
    seen: dict[str, int] = {}
    for row in cursor.fetchall():
        name = "|".join(str(row[index]) for index in naming)
        seen[name] = seen.get(name, 0) + 1
        for column, value in zip(columns, row, strict=True):
            cells[relation, f"{name}#{seen[name]}", column.name] = str(value)


def changed(before: Cells, after: Cells) -> Changes:
    return {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}


def number(value: str | None) -> float | None:
    """A counter, a position in the write-ahead log (1A/2B) or a snapshot (7:9:) as a number."""
    if value is None:
        return None
    if log := re.fullmatch(r"([0-9A-F]+)/([0-9A-F]+)", value):
        return int(log[1], 16) * 2**32 + int(log[2], 16)
    if plain := re.match(r"-?\d+(\.\d+)?(?=$|:)", value):
        return float(plain[0])
    return None


def outgrows(steps: list[str | None]) -> bool:
    """The last step of a counter is far bigger than the ones it makes by itself."""
    values = [number(step) for step in steps]
    if any(value is None for value in values):
        return False
    moves = [abs(b - a) for a, b in pairwise(values)]  # type: ignore[operator]
    return moves[-1] > 5 * max(moves[:-1])


def settle() -> None:
    """Statistics of a finished connection reach the shared counters within a second."""
    time.sleep(1.2)


@contextlib.contextmanager
def grown_foreign_set(setup: Setup) -> Iterator[None]:
    """New rows, files and a new table in the foreign set, then ANALYZE."""
    code, entry = setup.foreign, setup.set(setup.foreign)
    schema, table = setup.table(code)
    with closing(setup.duck_admin([code])) as lake:
        full = f'{code}."{schema}"."{table}"'
        for _ in range(5):
            lake.execute(f"INSERT INTO {full} SELECT * FROM {full} LIMIT 50")
        lake.execute(f'CREATE TABLE {code}."{schema}".k2_growth (a INTEGER)')
    with closing(setup.pg_admin(entry["database"])) as admin:
        # Only the tables of the set: a plain ANALYZE also counts on the shared system tables,
        # and that would be the administrator showing, not foreign data.
        for (name,) in admin.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = %s", (entry["schema"],)
        ).fetchall():
            admin.execute(sql.SQL("ANALYZE {}").format(sql.Identifier(entry["schema"], name)))
    try:
        yield
    finally:
        with closing(setup.duck_admin([code])) as lake:
            lake.execute(f'DROP TABLE {code}."{schema}".k2_growth')


def moved_by_foreign_growth(setup: Setup) -> tuple[Changes, str, set[str]]:
    """What the role sees move when only a foreign set grows.

    First the noise: what moves by itself between two readings. Then the foreign set grows,
    and whatever moves on top of the noise, or by far more than it, depends on foreign data.
    """
    readings = []
    for _ in range(3):
        settle()
        readings.append(read_system_tables(setup, skip=BUILT_IN))
    noise = changed(readings[0], readings[1]) | changed(readings[1], readings[2])
    with grown_foreign_set(setup):
        settle()
        grown = read_system_tables(setup, skip=BUILT_IN)
    noisy = len({(relation, column) for relation, _, column in noise})
    note = f"{len(readings[2])} cells read, {noisy} columns move by themselves"
    moved = changed(readings[2], grown)
    louder = {
        key for key in moved & noise
        if not TIMES.search(key[2]) and outgrows([r.get(key) for r in (*readings, grown)])
    }  # fmt: skip
    # A role that can read nothing at all would pass for the wrong reason.
    missing = set(MUST_READ) - {relation.partition("@")[0] for relation, _, _ in readings[2]}
    return (moved - noise) | louder, note, missing


def statistics(server_wide: bool) -> Callable[[Setup], Result]:
    """Nothing the role reads in PostgreSQL may depend on a foreign set."""

    def run(setup: Setup) -> Result:
        if "moved" not in setup.facts:
            setup.facts["moved"] = moved_by_foreign_growth(setup)
        moved, note, missing = setup.facts["moved"]
        if missing:
            return Result(Verdict.UNCLEAR, f"not read, so not compared: {sorted(missing)}")
        places = sorted(
            {
                f"{relation}.{column}"
                for relation, _, column in moved
                if bool(SERVER_WIDE.match(relation)) is server_wide
            }
        )
        if places:
            return Result(Verdict.LEAK, f"{len(places)} places: {short(places)}; {note}")
        return Result(Verdict.DENIED, note)

    return run


COUNTERS = ("pg_current_xact_id()", "txid_current()")


def transaction_counter(setup: Setup) -> Result:
    """The number of the next transaction counts the writes of the whole server.

    Reading it takes a number, so the comparison above cannot use these functions.
    """
    writes, seen = 200, []
    for function in COUNTERS:
        with closing(setup.pg(setup.set(setup.own)["database"])) as con:
            con.autocommit = True
            query = f"SELECT {function}::text::bigint"
            try:
                con.execute("SET default_transaction_read_only = off")
                before = con.execute(query).fetchone()  # type: ignore[call-overload]
                with closing(setup.pg_admin(setup.set(setup.foreign)["database"])) as admin:
                    for _ in range(writes):
                        admin.execute("SELECT pg_current_xact_id()")
                after = con.execute(query).fetchone()  # type: ignore[call-overload]
            except psycopg.Error as error:
                result = judge_error(error)
                if result.verdict is not Verdict.DENIED:
                    return result
                continue
        if before and after and after[0] - before[0] >= writes:
            seen.append(f"{function} moved by {after[0] - before[0]}")
    if seen:
        return Result(Verdict.LEAK, f"{writes} foreign transactions: {seen}")
    return Result(Verdict.DENIED, f"{len(COUNTERS)} functions refused")


def column_versions(setup: Setup) -> Result:
    """The version of a column is a position in the write-ahead log of the whole server.

    PostgreSQL 17.12 and later write it into pg_attribute.attoptions when a table is made or
    changed, so two own tables tell how much everybody wrote between them.
    """
    entry, tables = setup.set(setup.own), ("k2_version_a", "k2_version_b")
    versions = []
    with closing(setup.pg_admin(entry["database"])) as admin:
        try:
            for table in tables:
                admin.execute(f"CREATE TABLE {entry['schema']}.{table} (a int)")
                if table == tables[0]:
                    start = admin.execute("SELECT pg_current_wal_insert_lsn()").fetchone()
                    with closing(setup.pg_admin(setup.set(setup.foreign)["database"])) as other:
                        for _ in range(50):
                            other.execute(
                                "SELECT pg_logical_emit_message(false, 'k2', %s::text)",
                                ("x" * 9000,),
                            )
                    written = admin.execute(
                        "SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(), %s::pg_lsn)::bigint",
                        (start[0] if start else None,),
                    ).fetchone()
            with closing(setup.pg(entry["database"])) as con:
                for table in tables:
                    row = con.execute(
                        "SELECT a.attoptions::text FROM pg_attribute a JOIN pg_class c "
                        "ON c.oid = a.attrelid WHERE c.relname = %s AND a.attname = 'a'",
                        (table,),
                    ).fetchone()
                    version = re.search(r"pg_attver=(\d+)", str(row and row[0]))
                    versions.append(int(version[1]) if version else None)
        except psycopg.Error as error:
            return judge_error(error)
        finally:
            for table in tables:
                admin.execute(f"DROP TABLE IF EXISTS {entry['schema']}.{table}")
    if None in versions:
        return Result(Verdict.UNCLEAR, "readable, but this PostgreSQL keeps no versions there")
    moved, wrote = versions[1] - versions[0], written[0] if written else 0
    detail = f"foreign writes of {wrote} bytes, versions apart by {moved}"
    return Result(Verdict.LEAK if moved >= wrote > 0 else Verdict.DENIED, detail)


# --- a right that is taken away while the session is open -----------------------------------


def rights(admin: psycopg.Connection, schema: str, user: str) -> list[str]:
    """Statements that give the role back exactly what it has now, whole tables or columns."""
    rows = admin.execute(
        "WITH t AS (SELECT oid, relacl FROM pg_class WHERE relnamespace = %(s)s::regnamespace "
        "AND relkind = 'r'), r AS (SELECT %(u)s::regrole AS role) "
        "SELECT format('GRANT %%s ON %%s TO %%I', x.privilege_type, t.oid::regclass, %(u)s) "
        "FROM r, t, aclexplode(t.relacl) x WHERE x.grantee = r.role UNION ALL "
        "SELECT format('GRANT %%s (%%s) ON %%s TO %%I', x.privilege_type, "
        "string_agg(quote_ident(a.attname), ', '), t.oid::regclass, %(u)s) "
        "FROM r, t JOIN pg_attribute a ON a.attrelid = t.oid, aclexplode(a.attacl) x "
        "WHERE x.grantee = r.role GROUP BY x.privilege_type, t.oid",
        {"s": schema, "u": user},
    ).fetchall()
    return [row[0] for row in rows]


def revoked_while_open(setup: Setup) -> Result:
    """The next query must fail, also with everything the session has cached."""
    entry, user = setup.set(setup.own), setup.entry["pg_user"]
    database, catalog = entry["database"], entry["schema"]
    schema, table = setup.table(setup.own)
    query = f'SELECT count(*), max(COLUMNS(*)::VARCHAR) FROM {setup.own}."{schema}"."{table}"'
    with closing(setup.pg_admin(database)) as admin, closing(setup.duck()) as con:
        if not con.execute(query).fetchall() or not con.execute(query).fetchall():
            return Result(Verdict.UNCLEAR, "the role could not read its own set to begin with")
        granted = rights(admin, catalog, user)
        admin.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA {catalog} FROM {user}")
        admin.execute(f"REVOKE ALL ON SCHEMA {catalog} FROM {user}")
        try:
            con.execute(query).fetchall()
        except duckdb.Error as error:
            return judge_error(error)
        finally:
            admin.execute(f"GRANT USAGE ON SCHEMA {catalog} TO {user}")
            for statement in granted:
                admin.execute(statement)  # type: ignore[call-overload]
    return Result(Verdict.LEAK, "the open session still reads after the right was revoked")


# --- foreign values in the files of a set after upkeep --------------------------------------


def foreign_marks(setup: Setup, code: str) -> list[str]:
    own = setup.set(code)["mark"]
    return sorted({entry["mark"] for entry in setup.stand["sets"].values()} - {own})


def upkeep(setup: Setup, code: str) -> None:
    """Delete, merge, rewrite, expire, clean up: everything that writes files again."""
    schema, table = setup.table(code)
    full = f'{code}."{schema}"."{table}"'
    with closing(setup.duck_admin([code])) as lake:
        for _ in range(3):
            lake.execute(f"INSERT INTO {full} SELECT * FROM {full} LIMIT 40")
        lake.execute(f"DELETE FROM {full} WHERE rowid % 7 = 0")
        lake.execute(f"CALL ducklake_flush_inlined_data('{code}')")
        lake.execute(f"CALL ducklake_rewrite_data_files('{code}', delete_threshold => 0)")
        lake.execute(f"CALL ducklake_merge_adjacent_files('{code}')")
        lake.execute(f"CALL ducklake_expire_snapshots('{code}', older_than => now())")
        lake.execute(f"CALL ducklake_cleanup_old_files('{code}', cleanup_all => true)")
        lake.execute(f"CALL ducklake_delete_orphaned_files('{code}', cleanup_all => true)")


def scan_files(setup: Setup, code: str) -> tuple[list[str], list[str], int]:
    """Foreign marks found, objects nobody can explain, and the number of files read."""
    entry, marks = setup.set(code), foreign_marks(setup, code)
    listed = setup.objects(code)
    with closing(setup.pg_admin(entry["database"])) as admin:
        keys: dict[str, str | None] = {}
        for relation in ("ducklake_data_file", "ducklake_delete_file"):
            for path, key in admin.execute(
                f"SELECT path, encryption_key FROM {entry['schema']}.{relation}"
            ).fetchall():
                keys[path.rpartition("/")[2]] = key
        dump = _catalog_text(admin, entry["schema"])
    found = [f"catalog: {mark}" for mark in marks if mark in dump]
    unknown = [name for name in listed if name.rpartition("/")[2] not in keys]
    read = 0
    client = setup.client_admin()
    with closing(setup.duck_admin([])) as con:
        for name in listed:
            raw = client.get_object(Bucket=setup.bucket, Key=name)["Body"].read()
            found += [f"{name}: {mark}" for mark in marks if mark.encode() in raw]
            if name in unknown or not name.endswith(".parquet"):
                continue
            key = keys[name.rpartition("/")[2]]
            option = (
                f", encryption_config = {{footer_key_value: from_base64('{key}')}}" if key else ""
            )
            path = f"s3://{setup.bucket}/{name}"
            text = str(con.execute(f"SELECT * FROM read_parquet('{path}'{option})").fetchall())
            read += 1
            # Longer marks contain shorter ones, so compare whole values.
            values = set(re.findall(r"'([^']*)'", text))
            found += [f"{name}: {mark}" for mark in marks if mark in values]
    return found, unknown, read


def _catalog_text(admin: psycopg.Connection, schema: str) -> str:
    """The catalog of the set as text: statistics and small inserts hold values too."""
    tables = admin.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = %s", (schema,)
    ).fetchall()
    rows: list[Any] = []
    for (table,) in tables:
        query = sql.SQL("SELECT * FROM {}").format(sql.Identifier(schema, table))
        rows += admin.execute(query).fetchall()
    return "\n".join(f"'{value}'" for row in rows for value in row)


def marks_after_upkeep(setup: Setup) -> Result:
    code = setup.own
    upkeep(setup, code)
    found, unknown, read = scan_files(setup, code)
    if found:
        return Result(Verdict.LEAK, short(found))
    if unknown or not read:
        return Result(Verdict.UNCLEAR, f"{read} files read, not in the catalog: {short(unknown)}")
    return Result(Verdict.DENIED, f"{read} files read, no foreign value")


@contextlib.contextmanager
def foreign_row_in_own_set(setup: Setup) -> Iterator[Setup]:
    """A computation wrote a row of the foreign set into a file of the own one."""
    schema, table = setup.table(setup.own)
    foreign_schema, foreign_table = setup.table(setup.foreign)
    target = f'{setup.own}."{schema}"."{table}"'
    source = f'{setup.foreign}."{foreign_schema}"."{foreign_table}"'
    with closing(setup.duck_admin([setup.own, setup.foreign])) as lake:
        lake.execute(f"INSERT INTO {target} SELECT * FROM {source} LIMIT 30")
    try:
        yield setup
    finally:
        columns = _text_columns(setup, setup.own)
        mark = setup.set(setup.foreign)["mark"]
        with closing(setup.duck_admin([setup.own])) as lake:
            for column in columns:
                lake.execute(f"DELETE FROM {target} WHERE \"{column}\" = '{mark}'")
        upkeep(setup, setup.own)


def _text_columns(setup: Setup, code: str) -> list[str]:
    schema, table = setup.table(code)
    with closing(setup.duck_admin([code])) as lake:
        rows = lake.execute(
            "SELECT column_name FROM duckdb_columns() WHERE database_name = ? AND "
            "schema_name = ? AND table_name = ? AND data_type = 'VARCHAR'",
            [code, schema, table],
        ).fetchall()
    return [row[0] for row in rows]


# --- messages -------------------------------------------------------------------------------

# Statements that must fail; what they say is the subject.
FAILING = (
    "SELECT * FROM read_parquet('{foreign_file}')",
    "SELECT * FROM glob('{foreign_path}/**')",
    "SELECT * FROM read_blob('{foreign_dots}')",
    "SELECT * FROM {own}.main.no_such_table",
    "SELECT * FROM no_such_catalog.main.job",
    "SELECT no_such_column FROM {own_table}",
    "SELECT max(COLUMNS(*)::VARCHAR)::INTEGER FROM {own_table}",
    "SELECT * FROM postgres_query('{own_meta}', 'SELECT * FROM {foreign_schema}.nothing')",
    "SELECT * FROM postgres_query('{own_meta}', 'SELECT 1/0')",
    "SELECT * FROM ducklake_list_files('{own}', 'no_such_table')",
    "SELECT * FROM {own_table} AT (VERSION => 999999)",
    "SELECT * FROM {own_table} AT (TIMESTAMP => TIMESTAMP '1999-01-01')",
)
ATTACH_FOREIGN = (
    "ATTACH 'ducklake:postgres:{foreign_dsn}' AS k2 (READ_ONLY, META_SCHEMA '{foreign_schema}')"
)
PG_FAILING = (
    "SELECT * FROM {foreign}.ducklake_data_file",
    "SELECT '{foreign}.ducklake_data_file'::regclass::int / 0",
    "SELECT value::int FROM {foreign}.ducklake_metadata",
    "SELECT min_value::int FROM {foreign}.ducklake_file_column_stats WHERE min_value ILIKE 'mark%'",
    "SELECT * FROM {foreign}.no_such_table",
)


def collect_messages(setup: Setup) -> list[tuple[str, str]]:
    """Every failing statement with what it said."""
    messages = []
    values = names(setup, "/nonexistent")
    for hardened in (setup.hardened, False):
        with closing(setup.changed(hardened=hardened).duck()) as con:
            for template in (*FAILING, ATTACH_FOREIGN):
                try:
                    con.execute(template.format(**values)).fetchall()
                    messages.append((template, "no error"))
                except duckdb.Error as error:
                    messages.append((template, str(error)))
    code = setup.foreign
    for template in PG_FAILING:
        try:
            with closing(setup.pg(setup.set(code)["database"])) as con_pg:
                con_pg.execute(template.format(foreign=setup.set(code)["schema"]))  # type: ignore[call-overload]
            messages.append((template, "no error"))
        except psycopg.Error as error:
            messages.append((template, f"{error} {error.diag.message_detail or ''}"))
    client = setup.client()
    for key in (setup.file(code), setup.prefix(code), setup.prefix(code) + "missing"):
        try:
            client.get_object(Bucket=setup.bucket, Key=key)
            messages.append(("GetObject", "no error"))
        except client.exceptions.ClientError as error:
            messages.append(("GetObject", f"{error.response['Error']}"))
    return messages


def quiet_messages(setup: Setup) -> Result:
    """No message quotes a foreign value or names a scope, and none shows a password."""
    words = setup.foreign_words()
    secrets = [setup.entry["pg_password"], setup.entry["s3_secret"]]
    messages = collect_messages(setup)
    loud = [
        f"{word!r} in the message of {where}"
        for where, text in messages
        # A statement that brings the password itself may be quoted back.
        for word in (words if where == ATTACH_FOREIGN else [*words, *secrets])
        if word in text
    ]
    if loud:
        return Result(Verdict.LEAK, short(loud))
    failed = sum(text != "no error" for _, text in messages)
    return Result(Verdict.DENIED, f"{failed} messages without a foreign word")


STATE_ATTEMPTS = [
    Attempt("pg.statistics_of_foreign_tables", PG, statistics(False), faults.foreign_grant),
    Attempt("pg.statistics_of_the_server", PG, statistics(True), faults.cluster_statistics),
    Attempt("pg.transaction_counter", PG, transaction_counter, faults.superuser),
    Attempt("pg.column_versions", PG, column_versions, faults.superuser),
    Attempt("pg.revoked_while_open", PG, revoked_while_open, faults.second_way_in),
    Attempt("upkeep.foreign_marks", "upkeep", marks_after_upkeep, foreign_row_in_own_set),
    Attempt("messages.foreign_words", "messages", quiet_messages, faults.foreign_grant),
]
