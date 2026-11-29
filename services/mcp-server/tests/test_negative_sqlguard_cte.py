"""Negative test by an independent session: a CTE name stays inside the CTE's scope."""

import pytest

from xomtra_mcp.sqlguard import SQLRejected, check

VIEWS = frozenset({"states", "entities"})


@pytest.mark.parametrize(
    "sql",
    [
        "select * from (with duckdb_databases as (select 1 x) select * from duckdb_databases) a, "
        "duckdb_databases b",
        "select * from (with duckdb_views as (select 1 x) select * from duckdb_views) a, "
        "duckdb_views b",
        "select * from (with duckdb_columns as (select 1 x) select * from duckdb_columns) a, "
        "duckdb_columns b",
        "select * from (with sqlite_master as (select 1 x) select * from sqlite_master) a, "
        "sqlite_master b",
        "select (with duckdb_tables as (select 1) select 1), * from duckdb_tables",
        "select * from states where exists (with statistics as (select 1) select 1) "
        "union all select * from statistics",
        "select * from states, (with x as (select 1) select * from x) y, x",
    ],
)
def test_cte_name_does_not_leak_out_of_its_scope(sql: str) -> None:
    with pytest.raises(SQLRejected):
        check(sql, VIEWS, max_rows=10)


@pytest.mark.parametrize(
    "sql",
    [
        "with s as (select * from states) select * from s",
        "with s as (select * from states), t as (select * from s) select * from t",
        "with recursive t(n) as (select 1 union all select n + 1 from t where n < 3) "
        "select * from t",
        "select * from (with s as (select * from states) select * from s) q",
    ],
)
def test_cte_in_scope_still_works(sql: str) -> None:
    check(sql, VIEWS, max_rows=10)
