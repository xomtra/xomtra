"""Independent negative tests of ``query_sql`` (ADR 039, ADR 104 point 3).

Written from the documented behaviour (docs/security.md section 4, HLD chapter 10), not
from the implementation: exactly one SELECT over the caller's views, no functions that
read files or the network, run SQL from a string or expose configuration and secrets,
a row limit; behind it a DuckDB connection with external access disabled and the
configuration locked; and the Reader never sees hidden entities.

The engine tests use plain DuckDB with ``lockdown`` and run anywhere; the tests on the
``data`` fixture need the DuckLake extension (CI).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import duckdb
import pytest
import sqlglot
from fastmcp import Client
from sqlglot import exp

from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.data import DataAccess, lockdown
from xomtra_mcp.server import create_server
from xomtra_mcp.sqlguard import _DENIED_FUNCTION, SQLRejected, check

VIEWS = frozenset({"states", "entities"})
MAX = 10

# ---- layer 1: the guard ---------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        # more than one statement, also hidden behind comments and odd separators
        "select 1 from states; drop table states",
        "select 1 from states;\n;select 2 from states",
        "select 1 from states /* ok */ ; attach 'x.db' as x",
        # not a query
        "values (1)",
        "pivot states on entity_id",
        "unpivot states on entity_id into name k value v",
        "describe states",
        "show tables",
        "explain select * from states",
        "install httpfs",
        "load httpfs",
        "checkpoint",
        "detach lake",
        "use lake",
        "export database 'x'",
        "create temp view states as select 1",
        "create or replace secret s (type s3)",
        "update states set state = 'x'",
        "with x as (delete from states returning *) select * from x",
        "reset lock_configuration",
        # files, network and the lake by path or schema
        "select * from 'x.parquet'",
        "select * from '/etc/passwd'",
        "select * from 's3://bucket/x.parquet'",
        "select * from read_text('/etc/hostname')",
        "select * from states, read_csv('x.csv')",
        "select * from states where entity_id in (select * from read_csv('x.csv'))",
        "select (select content from read_text('/etc/hostname'))",
        "select read_blob('/etc/hostname')",
        "select '/etc/hostname'.read_text()",
        "select * from lake.silver.states",
        "select * from silver.states",
        "select * from temp.states",
        "select * from memory.main.states",
        'select * from "lake"."silver"."states"',
        "select * from information_schema.tables",
        "select * from pg_catalog.pg_tables",
        "select * from states s, s.attributes",
        # views the role may not read, in every position of a query
        "select * from statistics",
        "select * from states union all select * from statistics",
        "select * from states where exists (from statistics)",
        "select * from states join lateral (select * from statistics) on true",
        "select (from statistics limit 1)",
        "from (from statistics)",
        "select * from duckdb_tables",
        "select * from sqlite_master",
        # table functions (they read files, settings, secrets or the catalog)
        "select * from duckdb_settings()",
        "select * from duckdb_secrets()",
        "select * from duckdb_databases()",
        "select * from duckdb_extensions()",
        "select * from glob('/*')",
        "select * from range(10)",
        "select * from query('select 1')",
        "select * from query_table('states')",
        "select * from \"query\"('select 1')",
        "select * from ducklake_snapshots('lake')",
        "select * from parquet_metadata('x')",
        # scalar functions that read the environment, settings or secrets, or run SQL
        "select getenv('HOME')",
        "select GETENV('HOME')",
        "select \"getenv\"('HOME')",
        "select main.getenv('HOME')",
        "select system.main.getenv('HOME')",
        "select list_transform([1], x -> getenv('HOME'))",
        "select try(getenv('HOME'))",
        "select current_setting('s3_secret_access_key')",
        "select current_setting('allowed_directories')",
        "select which_secret('s3://x', 's3')",
        "select duckdb_secret_value('xomtra_s3')",
        "select json_serialize_sql('select 1')",
        "select json_execute_serialized_sql(json_serialize_sql('select 1'))",
        "select from_substrait(''::blob)",
        "select enable_logging()",
        # too long, unparsable
        "select 1 from states where entity_id = '" + "a" * 20_000 + "'",
        "select from where",
        "",
        "   ",
        "-- only a comment",
    ],
)
def test_guard_refuses(sql: str) -> None:
    with pytest.raises(SQLRejected):
        check(sql, VIEWS, max_rows=MAX)


ACCEPTED = [
    "select * from states",
    "select * from states limit 100000",
    "select * from states limit (select 100000)",
    "select * from states limit '100000'",
    "select * from states limit 1e9",
    "select * from states limit null",
    "select * from states limit all",
    "select * from states limit 50 percent",
    "select * from states union all select * from states limit 100000",
    "(select * from states limit 100000) union all (select * from states limit 100000)",
    "with t as (select * from states limit 100000) select * from t",
    "select * from states qualify row_number() over () < 100000",
    "select 1 from states -- ; drop table states",
    "select 1 from states /* ; drop table states */",
    # A line comment that holds "*/" is re-rendered as a block comment: it must not
    # close early and let the rest run as SQL.
    "select 1 from states -- */ ; drop table states ; /*",
    "select 1 from states -- x */ union all select 42 --",
    "select 1 from states -- */ limit 100000 --",
]


def _outer_limit(sql: str) -> int:
    root = sqlglot.parse_one(sql, read="duckdb")
    limit = root.args.get("limit")
    assert isinstance(limit, exp.Limit), sql
    value = limit.args.get("expression")
    assert isinstance(value, exp.Literal), sql
    assert value.is_int, sql
    return int(value.this)


@pytest.mark.parametrize("sql", ACCEPTED)
def test_every_accepted_query_has_the_row_limit(sql: str) -> None:
    """Whatever LIMIT the caller writes, the outermost one is at most max_rows + 1."""
    guarded = check(sql, VIEWS, max_rows=MAX).sql
    assert _outer_limit(guarded) <= MAX + 1
    # The rendered query is what runs: one statement for DuckDB itself (an oracle
    # independent of the guard's parser), and one SELECT whatever the comments held.
    assert len(duckdb.extract_statements(guarded)) == 1
    statements = [s for s in sqlglot.parse(guarded, read="duckdb") if s is not None]
    assert len(statements) == 1
    assert not list(statements[0].find_all(exp.DDL, exp.DML, exp.Command))
    assert "42" not in [n.sql() for n in statements[0].find_all(exp.Literal)]
    # Checking the rendered query again changes nothing (no difference between the
    # parser of the guard and what it renders).
    assert check(guarded, VIEWS, max_rows=MAX).sql == guarded


# ---- the guard against the functions of the installed DuckDB (N7 of the review) -------

# Scalar functions whose names look risky but which were reviewed: they read nothing
# outside the query and change nothing that matters. A new DuckDB version (Renovate)
# that brings a function with a risky name fails the test until it is classified here
# or denied in sqlguard.
REVIEWED_SCALAR = {
    "__internal_json_copy_to_geojson",  # formatting helper of COPY, no I/O
    "__internal_json_copy_to_json",
    "current_catalog",
    "current_connection_id",
    "current_database",
    "current_date",
    "current_localtime",
    "current_localtimestamp",
    "current_query",  # the caller's own (re-rendered) query
    "current_query_id",
    "current_role",
    "current_schema",
    "current_schemas",
    "current_transaction_id",
    "current_user",
    "formatReadableDecimalSize",
    "formatReadableSize",
    "get_current_time",
    "get_current_timestamp",
    "getvariable",  # variables can only be set by SET VARIABLE, which is refused
    "has_database_privilege",
    "in_search_path",
    "json_copy_strftime_if_date",
    "json_copy_strftime_if_timestamp",
    "json_extract_path",
    "json_extract_path_text",
    "log",
    "log10",
    "log2",
    "parse_dirname",  # string functions on a path, no file access
    "parse_dirpath",
    "parse_duckdb_log_message",
    "parse_filename",
    "parse_path",
    "path_join",
    "pg_conf_load_time",
    "pg_conversion_is_visible",
    "pg_is_other_temp_schema",
    "pg_my_temp_schema",
    "pg_ts_config_is_visible",
    "pg_ts_template_is_visible",
    "session_user",
    "st_astext",
    "user",
    "uuid_extract_version",
    "version",
    # Writes to DuckDB's own in-memory log, which is off by default and which the
    # locked configuration cannot switch on; no data leaves the process.
    "write_log",
}
RISKY_NAME = re.compile(
    r"read|file|glob|getenv|env|setting|secret|sql|query|metadata|extension|http|s3|"
    r"pragma|scan|attach|copy|export|import|variable|config|checkpoint|load|install|"
    r"database|catalog|path|dir|log|profil|memory|temp|version|platform|current_|user|"
    r"cache|blob|text|plan|stats|pg_get|block",
    re.IGNORECASE,
)


def _functions(con: duckdb.DuckDBPyConnection) -> list[tuple[str, str]]:
    return con.execute(
        "SELECT DISTINCT function_name, function_type FROM duckdb_functions()"
    ).fetchall()


def _unreviewed(con: duckdb.DuckDBPyConnection) -> list[str]:
    return sorted(
        {
            name
            for name, kind in _functions(con)
            if kind in ("scalar", "aggregate", "macro")
            and RISKY_NAME.search(name)
            and not _DENIED_FUNCTION.match(name.lower())
            and name not in REVIEWED_SCALAR
        }
    )


def test_core_functions_with_risky_names_are_denied_or_reviewed() -> None:
    con = duckdb.connect()
    try:
        assert _unreviewed(con) == []
    finally:
        con.close()


def test_lake_connection_functions_are_denied_or_reviewed(data: DataAccess) -> None:
    """The same with the extensions the MCP server loads (DuckLake and its deps)."""
    with data.trusted_cursor() as cur:
        assert _unreviewed(cur) == []


def test_functions_counted_as_denied_are_refused() -> None:
    """The inventory above counts a name as handled when the guard's own deny list
    matches it; here every such function of the installed DuckDB is called through
    check() and must be refused, so the list is not its own oracle."""
    con = duckdb.connect()
    try:
        denied = sorted(
            {
                n
                for n, kind in _functions(con)
                if kind != "table" and _DENIED_FUNCTION.match(n.lower())
            }
        )
    finally:
        con.close()
    assert len(denied) > 10
    passed = []
    for name in denied:
        try:
            check(f'select "{name}"(1) from states', VIEWS, max_rows=MAX)
        except SQLRejected:
            continue
        passed.append(name)
    assert passed == []


def test_every_table_function_is_refused_in_from() -> None:
    con = duckdb.connect()
    try:
        names = sorted({n for n, kind in _functions(con) if kind == "table"})
    finally:
        con.close()
    assert len(names) > 50
    passed = []
    for name in names:
        try:
            check(f'select * from "{name}"()', VIEWS, max_rows=MAX)
        except SQLRejected:
            continue
        passed.append(name)
    assert passed == []


# ---- layer 2: the engine, should the guard ever let something through ---------------


LOCKDOWN_REFUSAL = r"Permission Error|disabled|configuration has been locked"


def test_lockdown_refusals_are_real_controls(tmp_path: Path) -> None:
    """Positive control: without the lockdown the same kind of statement works."""
    (tmp_path / "x.csv").write_text("a\n1\n")
    con = duckdb.connect()
    try:
        assert con.execute(f"SELECT * FROM read_csv('{tmp_path}/x.csv')").fetchall() == [(1,)]
        con.execute("SET memory_limit = '1GB'")
        con.execute(f"COPY (SELECT 1) TO '{tmp_path}/out.csv'")
        assert (tmp_path / "out.csv").exists()
    finally:
        con.close()


@pytest.fixture
def locked(tmp_path: Path) -> Any:
    allowed = tmp_path / "lake"
    allowed.mkdir()
    con = duckdb.connect()
    con.execute("CREATE TABLE base (entity_id VARCHAR)")
    lockdown(con, [str(allowed) + "/"])
    try:
        yield con, tmp_path
    finally:
        con.close()


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM read_csv('{outside}/x.csv')",
        "SELECT * FROM read_text('/etc/hostname')",
        "SELECT * FROM '{outside}/x.csv'",
        "SELECT * FROM 'https://example.org/x.csv'",
        "COPY base TO '{outside}/out.csv'",
        "EXPORT DATABASE '{outside}/export'",
        "ATTACH '{outside}/other.db' AS other",
        "INSTALL httpfs",
        "LOAD httpfs",
        "SET enable_external_access = true",
        "SET lock_configuration = false",
        "RESET lock_configuration",
        "SET allowed_directories = ['/']",
        "SET python_enable_replacements = true",
        "SET memory_limit = '100GB'",
        "PRAGMA enable_profiling",
        "CREATE SECRET s (TYPE s3, KEY_ID 'a', SECRET 'b')",
    ],
)
def test_locked_engine_refuses(locked: Any, sql: str) -> None:
    con, outside = locked
    (outside / "x.csv").write_text("a\n1\n")
    # Refused by the lockdown, not by a typo or a missing function.
    with pytest.raises(duckdb.Error, match=LOCKDOWN_REFUSAL):
        con.execute(sql.format(outside=outside))
    assert not (outside / "out.csv").exists()
    assert not (outside / "export").exists()


def test_lake_is_attached_read_only(data: DataAccess) -> None:
    with data.trusted_cursor() as cur:
        before = cur.execute("SELECT count(*) FROM lake.silver.states").fetchone()
        for sql in (
            "INSERT INTO lake.silver.states (entity_id) VALUES ('sensor.x')",
            "DELETE FROM lake.silver.states",
            "DROP TABLE lake.silver.states",
            "CREATE TABLE lake.silver.x (a INT)",
        ):
            with pytest.raises(duckdb.Error):
                cur.execute(sql)
        # Nothing was written: the same rows as before, and the table is still there.
        assert cur.execute("SELECT count(*) FROM lake.silver.states").fetchone() == before
        assert before is not None
        assert before[0] > 0


# ---- layer 3: the views of the role, through the tool ---------------------------------


def reader(data: DataAccess, audit: MemoryAuditSink) -> Any:
    settings = Settings(auth_mode="none", host="127.0.0.1", dev_roles=["xomtra.Reader"])  # type: ignore[arg-type]
    return create_server(settings, data=data, audit=audit)


async def query(srv: Any, sql: str) -> Any:
    async with Client(srv) as client:
        return await client.call_tool("query_sql", {"sql": sql}, raise_on_error=False)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM states WHERE entity_id LIKE 'person.%'",
        "SELECT * FROM states WHERE upper(entity_id) LIKE 'PERSON.%'",
        "SELECT * FROM states WHERE domain = 'person' OR 1 = 1",
        "SELECT * FROM entities WHERE entity_id GLOB 'device_tracker.*'",
        "SELECT * FROM entities WHERE entity_id = 'person.jana' UNION ALL "
        "SELECT * FROM entities WHERE domain IN ('person', 'device_tracker')",
        "WITH s AS (SELECT * FROM states) SELECT * FROM s WHERE entity_id LIKE 'person%'",
        "SELECT * FROM catalog_finding",
        "SELECT * FROM catalog_finding_weekly",
    ],
)
async def test_reader_never_reads_hidden_entities(data: DataAccess, sql: str) -> None:
    audit = MemoryAuditSink()
    result = await query(reader(data, audit), sql)
    # Both channels of the answer: the text and the structured rows.
    text = " ".join(getattr(c, "text", "") for c in result.content)
    text += repr(result.data) + repr(result.structured_content)
    assert not result.is_error, text
    assert "person.jana" not in text
    assert "device_tracker.phone" not in text
    assert len(audit.records) == 1


async def test_hidden_entities_exist_for_the_admin(data: DataAccess) -> None:
    """Positive control of the test above: the fixture has the hidden entities, the
    Admin sees them, and the Reader gets the visible rows of the same query."""
    settings = Settings(auth_mode="none", host="127.0.0.1", dev_roles=["xomtra.Admin"])  # type: ignore[arg-type]
    admin = create_server(settings, data=data, audit=MemoryAuditSink())
    sql = "SELECT DISTINCT entity_id FROM entities ORDER BY 1"
    seen = (await query(admin, sql)).data
    assert {"person.jana", "device_tracker.phone"} <= {r["entity_id"] for r in seen["rows"]}
    visible = (await query(reader(data, MemoryAuditSink()), sql)).data
    ids = {r["entity_id"] for r in visible["rows"]}
    assert "sensor.temp" in ids
    assert not ids & {"person.jana", "device_tracker.phone"}


async def test_refused_queries_are_audited(data: DataAccess) -> None:
    audit = MemoryAuditSink()
    srv = reader(data, audit)
    # The fixture's entities (person.jana, ...) are the shared test data of conftest.py.
    for sql in ("SELECT getenv('HOME')", "SELECT * FROM lake.silver.states", "DROP TABLE x"):
        result = await query(srv, sql)
        assert result.is_error
    assert [r.tool for r in audit.records] == ["query_sql"] * 3
    # Each refusal is recorded with its reason and no rows.
    assert all(r.outcome != "ok" and r.error and not r.row_count for r in audit.records)
