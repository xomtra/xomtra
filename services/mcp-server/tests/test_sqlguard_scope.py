"""CTE names are skipped by the guard only where DuckDB resolves them to the CTE."""

import duckdb
import pytest

from xomtra_mcp.sqlguard import SQLRejected, check

VIEWS = frozenset({"states"})

# ``t`` stands for any catalog object that is not a permitted view.
QUERIES = [
    # in scope: resolved to the CTE
    "with t as (select 'CTE' v) select * from t",
    "with t as (select 'CTE' v) select * from t union all select * from t",
    "with t as (select 'CTE' v), u as (select * from t) select * from u",
    "with t as (select 'CTE' v) select * from (select * from t) q",
    "with t as (select 'CTE' v) select (select v from t)",
    "with t as (select 'CTE' v) select * from (with u as (select 1) select * from t)",
    "with recursive t as (select 'CTE' v union all select v from t where false) select * from t",
    "with recursive t as (select 'CTE' v union all select v from (select v from t) q "
    "where false) select * from t",
    "with t as (select 'CTE' v) select * from (with t as (select * from t) select * from t) q",
    "with t as (select 'CTE' v) select * from "
    "(with recursive t as (select v from t union all select 'CTE' v) select * from t) q",
    "with t as (select 'CTE' v) select * from "
    "(with u as (select * from t), t as (select 'CTE' v) select * from u) q",
    # out of scope: resolved to the catalog object
    "select * from (with t as (select 'CTE' v) select * from t) a, t b",
    "select (with t as (select 'CTE' v) select 1), * from t",
    "(with t as (select 'CTE' v) select * from t) union all select * from t",
    "with t as (select * from t) select * from t",
    "with t as (select 'CTE' v union all select v from t) select * from t",
    "with recursive t as (select * from t) select * from t",
    "with recursive t as (select v from t union all select 'CTE' v) select * from t",
    "with u as (select * from t), t as (select 'CTE' v) select * from u",
    "with recursive u as (select * from t), t as (select 'CTE' v) select * from u",
    "with t as (select * from (with x as (select 1) select * from t)) select * from t",
]


@pytest.fixture(scope="module")
def con() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute("create table states as select 'VIEW' v")
    con.execute("create table t as select 'CATALOG' v")
    return con


@pytest.mark.parametrize("sql", QUERIES)
def test_accepted_query_never_reads_the_catalog_object(
    sql: str, con: duckdb.DuckDBPyConnection
) -> None:
    try:
        guarded = check(sql, VIEWS, max_rows=10)
    except SQLRejected:
        return
    rows = con.execute(guarded.sql).fetchall()
    assert ("CATALOG",) not in rows


IN_SCOPE = 11


@pytest.mark.parametrize("sql", QUERIES[:IN_SCOPE])
def test_ctes_in_scope_are_accepted(sql: str, con: duckdb.DuckDBPyConnection) -> None:
    rows = con.execute(check(sql, VIEWS, max_rows=10).sql).fetchall()
    assert rows
    assert ("CATALOG",) not in rows


@pytest.mark.parametrize("sql", QUERIES[IN_SCOPE:])
def test_ctes_out_of_scope_are_rejected(sql: str) -> None:
    with pytest.raises(SQLRejected, match="not permitted view 't'"):
        check(sql, VIEWS, max_rows=10)


@pytest.mark.parametrize(
    "name",
    [
        "duckdb_views",
        "DuckDB_Databases",
        '"duckdb_columns"',
        "sqlite_master",
        "pg_class",
        "information_schema",
    ],
)
def test_catalog_names_are_reserved_for_ctes(name: str) -> None:
    with pytest.raises(SQLRejected, match="reserved"):
        check(f"with {name} as (select 1 x) select * from {name}", VIEWS, max_rows=10)
