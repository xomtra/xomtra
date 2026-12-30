"""Independent negative tests of the list of allowed functions of ``query_sql`` (ADR 162).

Written without the author of the guard. Where a query is accepted, the engine is asked
what it would really read or call, so the tests do not trust the tree the guard walks.
"""

from __future__ import annotations

import copy
import itertools
import json
import random
import re
import threading
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import pytest

from hacore.lake import connect_local
from xomtra_mcp import sqlguard
from xomtra_mcp.data import KNOWN_VIEWS, DataAccess, lockdown
from xomtra_mcp.policy import Access
from xomtra_mcp.sqlguard import (
    ALLOWED_AGGREGATES,
    ALLOWED_FUNCTIONS,
    SQLRejected,
    check,
    check_tree,
)

VIEWS = frozenset({"states"})
COLUMNS = (
    "entity_id TEXT, state TEXT, state_value DOUBLE, n INT, tags TEXT[], last_updated TIMESTAMP"
)

# One query per place of the grammar that can hold an expression or a table.
# ruff: noqa: E501
QUERIES = """
SELECT n, -n, NOT n, n + 1, n ** 2, n % 2, n // 2, ~n, n & 1 FROM states WHERE n > 1 AND n < 5 OR n = 3
SELECT CASE n WHEN 1 THEN n ELSE 2 END, if(n > 1, n, 1), coalesce(n, 1), nullif(n, 1) FROM states
SELECT n BETWEEN 1 AND 2, n IN (1, 2), n IS NULL, n IS DISTINCT FROM 1, n = ANY([1]) FROM states
SELECT TRY(n / 1), TRY_CAST(n AS INT), n::TEXT || 'x', CAST(n AS DECIMAL(10, 2)) FROM states
SELECT [n, 1], {'a': n}, MAP {'a': n}, tags[1], tags[1:2], {'a': n}.a, (n, 1) FROM states
SELECT [x || 'a' FOR x IN tags IF x > 'b'], list_transform(tags, lambda x: x || 'c') FROM states
SELECT state LIKE 'a', state ILIKE 'a', state SIMILAR TO 'a', state GLOB 'a', state COLLATE NOCASE FROM states
SELECT last_updated AT TIME ZONE 'UTC', INTERVAL (n) DAY, extract(year FROM last_updated) FROM states
SELECT substring(state FROM 1 FOR 2), position('a' IN state), trim(state, 'x') FROM states
SELECT sum(n), sum(DISTINCT n), sum(n) FILTER (WHERE n > 1), list(n ORDER BY n), count(*) FROM states
SELECT sum(n) OVER (PARTITION BY n ORDER BY n ROWS BETWEEN 1 PRECEDING AND 2 FOLLOWING) FROM states
SELECT lag(n, 1, 2) OVER (ORDER BY n), sum(n) FILTER (n > 1) OVER () FROM states
SELECT sum(n) OVER w FROM states WINDOW w AS (PARTITION BY n ORDER BY n)
SELECT n FROM states QUALIFY row_number() OVER (PARTITION BY state ORDER BY n) = 1
SELECT n, count(*) FROM states GROUP BY n HAVING n > 1 ORDER BY n DESC NULLS LAST LIMIT 1 OFFSET 1
SELECT n, state FROM states GROUP BY GROUPING SETS ((n), (state)), ROLLUP (n), CUBE (n)
SELECT DISTINCT ON (n) n FROM states ORDER BY n
SELECT * EXCLUDE (n) REPLACE (state || '1' AS state) FROM states
SELECT COLUMNS(lambda c: c LIKE 's%'), COLUMNS(* EXCLUDE (n)) FROM states
SELECT n FROM states LIMIT (SELECT n FROM states) OFFSET (SELECT n FROM states)
SELECT (SELECT n FROM states), EXISTS (SELECT n FROM states), n IN (SELECT n FROM states) FROM states
SELECT array(SELECT n FROM states), n = ANY(SELECT n FROM states) FROM states
SELECT * FROM (SELECT n FROM states) q(a), (VALUES (1, 2)) v(b, c)
SELECT * FROM states JOIN states b ON states.n = b.n LEFT JOIN LATERAL (SELECT b.n) t ON TRUE
SELECT * FROM states ASOF JOIN states b ON states.state = b.state AND states.n >= b.n
SELECT * FROM states SEMI JOIN states b USING (n) POSITIONAL JOIN states c
SELECT (SELECT max(x) FROM unnest([n, 1]) t(x)) FROM states
SELECT * FROM states, unnest([n, 1]) WITH ORDINALITY
SELECT n FROM states UNION ALL SELECT n FROM states EXCEPT SELECT 1 INTERSECT SELECT n FROM states
SELECT n FROM states UNION BY NAME SELECT n FROM states ORDER BY n LIMIT 1
SELECT * FROM (DESCRIBE SELECT n FROM states)
SELECT * FROM (SUMMARIZE SELECT n FROM states)
SELECT * FROM (SUMMARIZE states)
SELECT * FROM states PIVOT (sum(n) FOR state IN ('5', '7'))
SELECT * FROM (SELECT n, state FROM states) PIVOT (sum(n) AS s, max(n) FOR state IN ('5') GROUP BY n)
SELECT * FROM (SELECT n, state_value::INT AS m FROM states) UNPIVOT (v FOR k IN (n, m))
WITH t AS (SELECT n FROM states), s AS MATERIALIZED (SELECT n FROM t JOIN states USING (n)) SELECT n FROM s
WITH RECURSIVE t(a) AS (SELECT 1 UNION ALL SELECT a + 1 FROM t, states WHERE a < 3) SELECT a FROM t
WITH RECURSIVE t(a) USING KEY (a) AS (SELECT 1 UNION SELECT n FROM t, states) SELECT a FROM t
FROM states SELECT n WHERE n > 1
SELECT unnest(tags, recursive := true), struct_pack(a := n) FROM states
SELECT quantile_cont(n, 0.5) FROM states
SELECT list_aggregate([n], 'max'), regexp_replace(state, 'a', 'b') FROM states
""".strip().splitlines()


@pytest.fixture(scope="module")
def engine() -> Iterator[duckdb.DuckDBPyConnection]:
    con = duckdb.connect()
    con.execute(f"CREATE TABLE states ({COLUMNS})")
    yield con
    con.close()


def _rejected(sql: str, *, whole: bool = False) -> bool:
    try:
        if whole:
            check(sql, VIEWS, max_rows=10)
        else:
            check_tree(sql, VIEWS)
    except SQLRejected:
        return True
    return False


# ---- the lists ---------------------------------------------------------------------------


def test_the_lists_hold_only_names_the_engine_knows_as_functions_of_values() -> None:
    kinds: dict[str, set[str]] = {}
    for name, kind in duckdb.execute(
        "SELECT DISTINCT lower(function_name), function_type FROM duckdb_functions()"
    ).fetchall():
        kinds.setdefault(name, set()).add(kind)
    assert {name for name in ALLOWED_FUNCTIONS if name not in kinds} <= {"unnest"}
    of_tables = {"table", "table_macro", "pragma"}
    assert {n for n in ALLOWED_FUNCTIONS if kinds.get(n, of_tables) <= of_tables} == {"unnest"}
    assert ALLOWED_AGGREGATES <= ALLOWED_FUNCTIONS
    assert all("aggregate" in kinds[name] for name in ALLOWED_AGGREGATES)


def test_the_lists_hold_nothing_that_is_denied() -> None:
    assert not {n for n in ALLOWED_FUNCTIONS if sqlguard._DENIED_FUNCTION.match(n)}
    assert not {n for n in ALLOWED_FUNCTIONS if "collate" in n or n.startswith("__")}
    assert all(name.isascii() and name == name.lower() for name in ALLOWED_FUNCTIONS)
    # What reads settings, sequences or variables, or waits, is on no list of the denied.
    assert not ALLOWED_FUNCTIONS & {
        "getvariable", "nextval", "currval", "setseed", "sleep_ms", "write_log", "version",
        "current_user", "current_database", "current_schemas", "current_query", "txid_current",
        "in_search_path", "error", "add_parquet_key", "has_table_privilege", "col_description",
        "obj_description", "pg_typeof", "current_connection_id", "finalize", "combine",
    }  # fmt: skip


def _called(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        if isinstance(node.get("function_name"), str):
            yield node["function_name"].lower()
        for value in node.values():
            yield from _called(value)
    elif isinstance(node, list):
        for value in node:
            yield from _called(value)


def _tree(sql: str) -> Any:
    row = duckdb.execute("SELECT json_serialize_sql(?::VARCHAR)", [sql]).fetchone()
    assert row is not None
    return json.loads(row[0])


def test_an_allowed_macro_calls_only_allowed_functions() -> None:
    """The engine opens a macro after the check, so its body is seen by nobody else."""
    macros = duckdb.execute(
        "SELECT lower(function_name), macro_definition FROM duckdb_functions() "
        "WHERE macro_definition IS NOT NULL AND function_type = 'macro'"
    ).fetchall()
    used = {}
    for name, body in macros:
        if name in ALLOWED_FUNCTIONS:
            tree = _tree(f"SELECT {body}")
            assert not tree["error"], name
            assert '"BASE_TABLE"' not in json.dumps(tree), name
            used[name] = set(_called(tree)) - ALLOWED_FUNCTIONS
    assert len(used) > 30
    # The text of that error is fixed.
    assert {name: calls for name, calls in used.items() if calls} == {
        "json_group_object": {"error"}
    }


def test_the_lists_are_of_this_engine() -> None:
    """A new DuckDB has to be looked at first: this is what stops its update."""
    assert duckdb.__version__ == sqlguard.DUCKDB_VERSION
    with duckdb.connect() as con:
        assert sqlguard.signature_fingerprint(con) == sqlguard.ALLOWED_FUNCTIONS_FINGERPRINT


def test_the_fingerprint_sees_another_signature_or_body() -> None:
    with duckdb.connect() as con:
        before = sqlguard.signature_fingerprint(con)
        con.execute("CREATE MACRO upper(x) AS x")
        after = sqlguard.signature_fingerprint(con)
        con.execute("CREATE OR REPLACE MACRO upper(x) AS lower(x)")
        assert len({before, after, sqlguard.signature_fingerprint(con)}) == 3


# ---- every place of a query --------------------------------------------------------------

PLACES = (
    (r"\bn\b", "nosuch(n)"),
    (r"\bn\b", "nosuch(n) OVER ()"),
    (r"\bn\b", "(SELECT nosuch(1))"),
    (r"(?<![\w'])\d+\b(?!')", "nosuch(1)"),
    (r"'[^']*'", "nosuch('a')"),
    (r"\b[a-z_]+(?=\()", "nosuch"),
    (r"\bstates\b(?!\.)", "nosuch"),
    (r"\bstates\b(?!\.)", "(FROM nosuch)"),
    (r"\bstates\b(?!\.)", "nosuch(1)"),
)


@pytest.mark.parametrize("whole", [False, True])
def test_no_place_hides_a_function_or_a_table(
    engine: duckdb.DuckDBPyConnection, *, whole: bool
) -> None:
    """``nosuch`` stands for whatever is not allowed. What passes must never look for it."""
    tried, passed = 0, []
    for sql in QUERIES:
        for pattern, other in PLACES:
            for at in re.finditer(pattern, sql):
                changed = sql[: at.start()] + other + sql[at.end() :]
                tried += 1
                try:
                    run = check(changed, VIEWS, max_rows=10).sql if whole else changed
                    check_tree(run, VIEWS)
                except SQLRejected:
                    continue
                try:
                    engine.execute(f"EXPLAIN {run}")
                except duckdb.Error as err:
                    if "with name nosuch does not exist" in str(err):
                        passed.append(changed)
    assert tried > 500
    assert passed == []


@pytest.mark.parametrize("sql", QUERIES)
def test_an_ordinary_query_passes_as_it_will_run(
    engine: duckdb.DuckDBPyConnection, sql: str
) -> None:
    check_tree(sql, VIEWS)
    if "GROUP BY GROUPING SETS" not in sql:
        engine.execute(f"EXPLAIN {sql}")
    # The row limit is added after the check: what runs has to pass it too.
    check_tree(check(sql, VIEWS, max_rows=10).sql, VIEWS)


# ---- names -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT STATS(n) FROM states",
        'SELECT "Stats"(n) FROM states',
        "SELECT n.stats() FROM states",
        "SELECT (n).stats() FROM states",
        "SELECT main.stats(n) FROM states",
        "SELECT system.main.stats(n) FROM states",
        # An allowed name in a place that is not of the engine is another function.
        "SELECT lake.upper(state) FROM states",
        "SELECT lake.main.upper(state) FROM states",
        "SELECT system.silver.upper(state) FROM states",
        "SELECT lake.system.main.upper(state) FROM states",
        "SELECT lake.sum(n) OVER () FROM states",
        "SELECT lake.silver.sum(n) OVER () FROM states",
        "SELECT * FROM lake.main.unnest([1])",
        "SELECT n OPERATOR(lake.+) 1 FROM states",
        # DuckDB folds only ASCII, Python would make an allowed name of these.
        "SELECT \u212aurtosis(n) FROM states",
        "SELECT \u212aurtosis(n) OVER () FROM states",
        "SELECT list_aggregate([n], '\u212aurtosis') FROM states",
        "SELECT * FROM \u017ftates",
        'SELECT "sum "(n) FROM states',
        'SELECT "sum\0"(n) FROM states',
        "SELECT ''(n) FROM states",
    ],
)
def test_a_name_that_only_looks_allowed_is_refused(sql: str) -> None:
    assert _rejected(sql)
    assert _rejected(sql, whole=True)


NAMED = ("list_aggregate", "list_aggr", "array_aggregate", "array_aggr", "aggregate")


@pytest.mark.parametrize("name", NAMED)
@pytest.mark.parametrize(
    "arguments",
    [
        "[n], 'bitstring_agg'",
        "[n], 'BitString_Agg'",
        "[n], 'nosuch'",
        "[n], state",
        "[n], 'max' || ''",
        "[n], lower('MAX')",
        "[n], CAST('max' AS TEXT)",
        "[n], (SELECT 'max')",
        "[n], NULL",
        "[n], 1",
        "[n], CASE WHEN TRUE THEN 'max' END",
        "[n]",
        "",
        "'max', state",
        "list := [n], name := 'bitstring_agg'",
        "name := 'max', list := state",
    ],
)
def test_an_aggregate_is_named_only_by_a_fixed_allowed_text(name: str, arguments: str) -> None:
    for tail in ("", " OVER ()"):
        assert _rejected(f"SELECT {name}({arguments}){tail} FROM states")
    assert not _rejected(f"SELECT {name}([n], 'MAX') FROM states")


def test_no_other_allowed_function_takes_the_name_of_a_function(
    engine: duckdb.DuckDBPyConnection,
) -> None:
    """A function that looks up its text among the functions says so when there is none."""
    found, ran = set(), 0
    for name in sorted(ALLOWED_FUNCTIONS - {"repeat", "unnest"}):
        quoted = '"' + name.replace('"', '""') + '"'
        for arguments in ("'nosuch'", "[1], 'nosuch'", "'nosuch', [1]", "[1], 'nosuch', 1"):
            try:
                engine.execute(f"SELECT {quoted}({arguments})").fetchall()
                ran += 1
            except duckdb.Error as err:
                if re.search(r"(?i)\bfunction\b.*\bnosuch\b", str(err)):
                    found.add(name)
    assert ran > 100
    assert found == set(NAMED)


# ---- tables ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "table",
    [
        "duckdb_views",
        "pragma_database_list",
        "sqlite_master",
        "pg_catalog.pg_class",
        "information_schema.tables",
        "lake.silver.states",
        "silver.states",
        "main.states",
        "temp.states",
        "lake.a.b.states",
        "states AT (VERSION => 1)",
        "states AT (TIMESTAMP => now())",
        "duckdb_views()",
        "range(3)",
        "generate_series(1, 3)",
        "read_csv('a.csv')",
        "query('SELECT 1')",
        "'a.csv'",
        '"a.parquet"',
        "(SHOW TABLES)",
        "(SHOW ALL TABLES)",
        "(SHOW DATABASES)",
        "(SHOW states)",
        "(DESCRIBE duckdb_views)",
        "(DESCRIBE lake.silver.states)",
        "(SUMMARIZE duckdb_views)",
        "(DESCRIBE TABLES)",
    ],
)
def test_only_a_view_of_the_caller_is_read(table: str) -> None:
    for sql in (
        f"SELECT * FROM {table}",
        f"SELECT * FROM states, {table}",
        f"SELECT (SELECT count(*) FROM {table}) FROM states",
        f"WITH q AS (SELECT * FROM {table}) SELECT 1 FROM states",
    ):
        assert _rejected(sql), sql
        assert _rejected(sql, whole=True), sql


class _Nested:
    """Random queries in which ``cat`` is an object of the catalog, a WITH, or both."""

    def __init__(self, seed: int) -> None:
        self.pick = random.Random(seed)  # noqa: S311 - the same queries in every run

    def table(self, depth: int) -> str:
        kind = self.pick.random()
        if depth <= 0 or kind < 0.6:
            name = self.pick.choice(["cat", "cat", "CAT", "a", "states"])
            return name + self.pick.choice(["", " AS cat", " AS t", " AS a"])
        if kind < 0.75:
            return f"({self.query(depth - 1)}) {self.pick.choice(['cat', 't', 'a'])}"
        if kind < 0.85:
            return f"{self.table(depth - 1)} CROSS JOIN LATERAL ({self.query(depth - 1)}) l"
        return f"(SELECT column_name AS s FROM (DESCRIBE {self.query(depth - 1)})) t"

    def core(self, depth: int) -> str:
        value = self.pick.choice(["'x'", "count(*)::TEXT"])
        if depth > 0 and self.pick.random() < 0.3:
            value = f"({self.query(depth - 1)} LIMIT 1)"
        sql = f"SELECT {value} AS s FROM {self.table(depth)}"
        if depth > 0 and self.pick.random() < 0.25:
            sql += f" WHERE EXISTS ({self.query(depth - 1)})"
        return sql

    def query(self, depth: int) -> str:
        sql = self.core(depth)
        if self.pick.random() < 0.3:
            word = self.pick.choice(["UNION ALL", "UNION", "EXCEPT", "INTERSECT"])
            sql += f" {word} ({self.query(depth - 1)})"
        if depth <= 0 or self.pick.random() > 0.7:
            return sql
        recursive = self.pick.random() < 0.45
        parts = []
        for name in self.pick.sample(["cat", "a", "b"], self.pick.randint(1, 3)):
            body = self.query(depth - 1)
            if recursive and self.pick.random() < 0.7:
                body = f"{self.core(depth - 1)} UNION {self.core(depth - 1)}"
            parts.append(f"{name} AS ({body})")
        return f"WITH {'RECURSIVE ' if recursive else ''}{', '.join(parts)} {sql}"


def test_a_with_never_opens_the_catalog(engine: duckdb.DuckDBPyConnection) -> None:
    """The engine says whether a query reads ``cat``: it fails once that object is gone."""
    nested = _Nested(162)
    seen: Counter[tuple[bool, bool]] = Counter()
    wrong = []
    for number in range(5000):
        sql = nested.query(1 + number % 3)
        if len(sql) > 1500:
            continue
        needs = []
        for made in (True, False):
            engine.execute("DROP VIEW IF EXISTS cat")
            if made:
                engine.execute("CREATE VIEW cat AS SELECT 's' AS s")
            try:
                engine.execute(f"EXPLAIN {sql}")
                needs.append(False)
            except duckdb.Error:
                needs.append(True)
        if needs[0]:
            continue  # not a query at all
        passes = not _rejected(sql)
        seen[passes, needs[1]] += 1
        if passes and needs[1]:
            wrong.append(sql)
    engine.execute("DROP VIEW IF EXISTS cat")
    assert wrong == []
    assert seen[True, False] > 100  # allowed, and rightly so
    assert seen[False, True] > 100  # refused, and rightly so


# ---- the tree ----------------------------------------------------------------------------


def _nodes(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _nodes(value)
    elif isinstance(node, list):
        for value in node:
            yield from _nodes(value)


def _accepts(tree: Any) -> bool:
    try:
        sqlguard._check_tree(tree, VIEWS)
    except SQLRejected:
        return False
    return True


MISSING = object()


def test_a_changed_tree_is_refused() -> None:
    kept, tried = [], 0
    for sql in QUERIES:
        tree = _tree(sql)
        assert _accepts(tree)
        for node in list(_nodes(tree["statements"])):
            for key in ("class", "type", "function_name", "table_name"):
                if not isinstance(node.get(key), str) or (key, node.get("type")) == (
                    "table_name",
                    "SHOW_REF",  # its table is in the query below it
                ):
                    continue
                before = dict(node)
                for value in ("NOSUCH", "", 7, None, [], {}, MISSING):
                    tried += 1
                    node[key] = value
                    if value is MISSING:
                        del node[key]
                    if _accepts(tree):
                        kept.append((key, before.get("class"), before.get("type"), value))
                    node.clear()
                    node.update(before)
    assert tried > 5_000
    # Without its class it reads as a query in FROM, whose parts are checked the same way.
    allowed = {("class", "SUBQUERY", "SUBQUERY", None), ("class", "SUBQUERY", "SUBQUERY", MISSING)}
    assert set(map(repr, kept)) <= set(map(repr, allowed))


@pytest.mark.parametrize("part", [{"new": 1}, {"new": {}}, {}, {"expression": 1}])
def test_a_part_of_an_unknown_shape_is_refused(part: dict[str, Any]) -> None:
    tree = _tree("SELECT n FROM states")
    for key in ("select_list", "from_table", "where_clause", "modifiers", "qualify"):
        changed = copy.deepcopy(tree)
        changed["statements"][0]["node"][key] = [part]
        assert not _accepts(changed), key


@pytest.mark.parametrize("key", ["schema_name", "catalog_name", "at_clause"])
@pytest.mark.parametrize("value", ["lake", 1, {"unit": "VERSION"}])
def test_a_table_with_a_place_or_a_time_is_refused(key: str, value: Any) -> None:
    tree = _tree("SELECT n FROM states")
    tree["statements"][0]["node"]["from_table"][key] = value
    assert not _accepts(tree)


def test_a_text_that_is_not_one_readable_query_is_refused() -> None:
    one = _tree("SELECT 1")["statements"][0]
    for tree in (None, [], {}, "x", 1, {"error": True}, {"error": True, "statements": [one]},
                 {"error": False, "statements": []}, {"error": False, "statements": [one, one]},
                 {"error": False, "statements": None}):  # fmt: skip
        assert not _accepts(tree), tree
    for sql in ("", ";", "SELECT", "SELECT 1; SELECT 2", "SELECT '\ud800'", "CREATE TABLE a(b INT)",
                "COPY states TO 'a'", "ATTACH 'a'", "PRAGMA version", "SET threads = 1", "EXPLAIN SELECT 1",
                "INSTALL httpfs", "SELECT ? FROM states", "SELECT $1 FROM states", "CALL pragma_version()"):  # fmt: skip
        assert _rejected(sql), sql


# Flat lists that DuckDB reads, but whose tree is deeper than Python can walk.
DEEP = {
    "tables": "SELECT 1 FROM " + ", ".join(["states"] * 2000),
    "cases": "SELECT " + "CASE WHEN TRUE THEN " * 700 + "1" + " END" * 700 + " FROM states",
    "fields": "SELECT (state)" + ".a" * 5000 + " FROM states",
    "brackets": "SELECT " + "(" * 5000 + "1" + ")" * 5000 + " FROM states",
}


@pytest.mark.parametrize("name", list(DEEP))
@pytest.mark.parametrize("whole", [False, True])
def test_a_query_too_deep_to_walk_is_refused(name: str, *, whole: bool) -> None:
    assert _rejected(DEEP[name], whole=whole)


def test_the_guard_works_after_a_query_it_could_not_read_and_in_threads() -> None:
    for sql in (*DEEP.values(), "SELECT '\ud800'", "SELECT ("):
        with pytest.raises(SQLRejected):
            check(sql, VIEWS, max_rows=10)
    wrong: list[str] = []

    def work(good: str, bad: str) -> None:
        for _ in range(60):
            if _rejected(good) or not _rejected(bad):
                wrong.append(good)

    threads = [
        threading.Thread(
            target=work, args=(f"SELECT {i} FROM states", f"SELECT stats({i}) FROM states")
        )
        for i in range(8)
    ]
    for one in threads:
        one.start()
    for one in threads:
        one.join()
    assert wrong == []


# ---- what is hidden ----------------------------------------------------------------------

VISIBLE = (
    "SELECT 'sensor.a' || (i % 7) AS entity_id, (i * 37 % 101)::TEXT AS state, "
    "(i * 37 % 1009) / 7.0 AS state_value, i AS n, [chr(97 + (i % 5)::INT)] AS tags, "
    "TIMESTAMP '2026-01-01' + to_minutes(i) AS last_updated, 2 * i AS place FROM range(3000) t(i)"
)
# As many rows as move the visible ones to other blocks and row groups, with values that
# change every statistic of the table and fail in a cast.
HIDDEN = (
    "SELECT 'secret.z' || (i % 3), 'zz' || i, i * 1e6, i * 100000 - 7, ['zz'], "
    "TIMESTAMP '1999-01-01' + to_days(i::INT), 2 * i - 1 FROM range(4500) t(i)"
)
READER = Access(
    roles=("reader",),
    tools=frozenset({"query_sql"}),
    views=VIEWS,
    deny_entities=("secret.*",),
    max_rows=10,
    known_views=KNOWN_VIEWS,
)


def _house(folder: Path, *, hidden: bool) -> DataAccess:
    folder.mkdir()
    paths = str(folder / "c.ducklake"), f"{folder}/data/"
    con = connect_local(*paths)
    con.execute("CREATE SCHEMA IF NOT EXISTS lake.silver")
    con.execute("DROP TABLE IF EXISTS lake.silver.states")
    rows = f"{VISIBLE} UNION ALL {HIDDEN}" if hidden else VISIBLE
    con.execute(
        f"CREATE TABLE lake.silver.states AS SELECT * EXCLUDE (place) FROM ({rows}) ORDER BY place"
    )
    con.close()
    con = connect_local(*paths, read_only=True)
    con.execute("SET threads = 1")  # else the order of groups is another in every run
    lockdown(con, [paths[1]])
    return DataAccess(con, query_timeout=30)


@pytest.fixture(scope="module")
def houses(lake_paths: Any, tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Any, Any]]:
    """The same house for the reader; only the second one has hidden rows at all."""
    base = tmp_path_factory.mktemp("allowlist")
    without, with_ = _house(base / "a", hidden=False), _house(base / "b", hidden=True)
    with without.role_cursor(READER) as a, with_.role_cursor(READER) as b:
        yield a, b
    without.close()
    with_.close()


def _answer(cur: Any, sql: str) -> str:
    try:
        return repr(cur.execute(sql).fetchall())
    except (duckdb.BinderException, duckdb.CatalogException, duckdb.ParserException) as err:
        return str(err).splitlines()[0]  # the caller sees these texts
    except (duckdb.Error, OverflowError, ValueError, MemoryError) as err:
        return type(err).__name__


def _tells(houses: tuple[Any, Any], sql: str) -> bool:
    one, two = houses
    first, second = _answer(one, sql), _answer(two, sql)
    if first == second:
        return False
    return all(_answer(one, sql) == first and _answer(two, sql) == second for _ in range(8))


def test_the_houses_differ_only_in_what_is_hidden(houses: tuple[Any, Any]) -> None:
    assert not _tells(houses, "SELECT count(*), min(n), max(n), min(state) FROM states")
    # Were such a function allowed, these houses would show it.
    assert _tells(houses, "SELECT length(bitstring_agg(n)) FROM states")
    assert _tells(houses, "SELECT count(*) FROM lake.silver.states")


def _binds(engine: duckdb.DuckDBPyConnection, sql: str) -> bool:
    """Most arguments do not fit a function; an empty table says so much faster."""
    try:
        engine.execute(f"EXPLAIN {sql}")
    except duckdb.Error:
        return False
    return True


PARTS = 4
ENDLESS = {"repeat", "range", "generate_series", "lpad", "rpad", "bar"}
FIRST = ("n", "state", "state_value", "tags", "last_updated", "entity_id")
SECOND = ("0.5", "3", "'day'", "state_value")
SHAPES = (
    "SELECT {} AS r FROM states LIMIT 40",
    "SELECT entity_id, {} AS r FROM states GROUP BY 1 ORDER BY 1",
    "SELECT hash(list(r)) FROM (SELECT {} OVER (ORDER BY n) AS r FROM states)",
)


@pytest.mark.parametrize("part", range(PARTS))
def test_no_allowed_function_tells_whether_rows_are_hidden(
    engine: duckdb.DuckDBPyConnection, houses: tuple[Any, Any], part: int
) -> None:
    """Without the first step: the list alone has to hold."""
    found: dict[str, str] = {}
    answered = 0
    for name in sorted(ALLOWED_FUNCTIONS - ENDLESS)[part::PARTS]:
        quoted = '"' + name.replace('"', '""') + '"'
        for arguments in ("", *FIRST, *map(", ".join, itertools.product(FIRST, SECOND))):
            for shape in SHAPES:
                sql = shape.format(f"{quoted}({arguments})")
                if _rejected(sql) or not _binds(engine, sql):
                    continue
                answered += 1
                if _tells(houses, sql):
                    found.setdefault(name, sql)
    assert answered > 300
    assert found == {}


@pytest.mark.parametrize(
    "sql", [q for q in QUERIES if not re.search("POSITIONAL|RECURSIVE|LATERAL", q)]
)
def test_no_part_of_the_grammar_tells_whether_rows_are_hidden(
    houses: tuple[Any, Any], sql: str
) -> None:
    if sql.count("states") > 2 and "JOIN" not in sql and "WITH" not in sql:
        sql = sql.replace("FROM states", "FROM (FROM states LIMIT 50)")
    check_tree(sql, VIEWS)
    assert not _tells(houses, f"SELECT * FROM ({sql}) LIMIT 50")


SAMPLES = (
    "TABLESAMPLE reservoir(10 ROWS) REPEATABLE (3)",
    "TABLESAMPLE system(50 PERCENT) REPEATABLE (4)",
    "USING SAMPLE 10 ROWS (reservoir, 3)",
    "USING SAMPLE 50 PERCENT (system, 4)",
    "TABLESAMPLE 10%",
    "USING SAMPLE 3",
)


@pytest.mark.parametrize("sample", SAMPLES)
def test_a_sample_is_refused(houses: tuple[Any, Any], sample: str) -> None:
    """A sample with a seed is drawn by the place of a row among all rows, also the hidden
    ones: it tells how many of them are between the visible ones. So it may not pass."""
    for sql in (
        f"SELECT sum(n) FROM states {sample}",
        f"SELECT count(*), sum(n) FROM (SELECT n FROM states {sample})",
        f"WITH q AS (SELECT n FROM states {sample}) SELECT sum(n) FROM q",
        f"SELECT sum(n) FROM (SELECT n FROM states) q {sample}",
        f"SELECT sum(b.n) FROM (states a JOIN states b USING (n)) {sample}",
    ):
        assert _rejected(sql), sql
        assert _rejected(sql, whole=True), sql
        # On purpose, not because its parts happen to be unknown.
        with pytest.raises(SQLRejected, match=r"[Ss]ampl"):
            check_tree(sql, VIEWS)
        if "reservoir" in sample and "JOIN" not in sql:
            assert _tells(houses, sql), sql  # the reason still holds


FAILS = (
    "state::INT > 0",
    "CASE WHEN n > 3000 THEN state::INT ELSE 1 END > 0",
    "strptime(state, '%d') IS NULL",
    "(n * 1000000)::INT > 0",
    "date_trunc(state, last_updated) IS NULL AND FALSE",
)


@pytest.mark.parametrize("fails", FAILS)
@pytest.mark.parametrize(
    "query",
    [
        "SELECT count(*) FROM {} s WHERE {}",
        "SELECT count(*) FROM {} s JOIN (SELECT 1 AS one) o ON {}",
        "SELECT entity_id FROM {} s GROUP BY entity_id HAVING bool_or({}) ORDER BY 1",
        "SELECT n FROM (SELECT * FROM {} LIMIT 20000) s ORDER BY {}, n LIMIT 3",
        "SELECT count(*) FROM {} s WHERE entity_id LIKE 'secret%' OR {}",
        "SELECT DISTINCT ({1}) FROM {0} s ORDER BY 1",
        "SELECT count(*) FILTER (WHERE {1}) FROM {0} s",
    ],
)
def test_an_error_does_not_tell_of_a_hidden_value(
    houses: tuple[Any, Any], query: str, fails: str
) -> None:
    sql = query.format("states", fails)
    check_tree(sql, VIEWS)
    assert not _tells(houses, sql)


def test_those_errors_would_tell_without_the_policy(houses: tuple[Any, Any]) -> None:
    told = [
        f for f in FAILS if _tells(houses, f"SELECT count(*) FROM lake.silver.states WHERE {f}")
    ]
    assert len(told) >= 2


@pytest.mark.parametrize(
    "name", ["user", "session_user", "current_role", "current_catalog", "current_schema"]
)
def test_a_name_without_brackets_tells_nothing_of_the_house(
    houses: tuple[Any, Any], name: str
) -> None:
    """These are functions, but in the tree they are columns, so no list sees them."""
    sql = f"SELECT {name} FROM states LIMIT 1"
    assert _answer(houses[0], sql) in {f"[('{v}',)]" for v in ("duckdb", "memory", "main")}
    assert not _tells(houses, sql)


TWICE = "FROM states a, (SELECT unnest([1, 2]) AS m) b"
PAIRS = "FROM states a JOIN states b ON a.state = b.state"


@pytest.mark.parametrize(
    ("free", "sorted_"),
    [
        (f"SELECT hash(list(n)) {TWICE}", f"SELECT hash(list(n ORDER BY n, m)) {TWICE}"),
        (
            f"SELECT hash(string_agg(n::TEXT, ',')) {TWICE}",
            f"SELECT hash(string_agg(n::TEXT, ',' ORDER BY n, m)) {TWICE}",
        ),
        (
            f"SELECT n, m {TWICE} LIMIT 10 OFFSET 2000",
            f"SELECT n, m {TWICE} ORDER BY n, m LIMIT 10 OFFSET 2000",
        ),
        (
            f"SELECT n, i FROM (SELECT n, m, row_number() OVER () AS i {TWICE}) "
            "ORDER BY n, m, i LIMIT 10 OFFSET 2000",
            f"SELECT n, i FROM (SELECT n, m, row_number() OVER (ORDER BY n, m) AS i {TWICE}) "
            "ORDER BY n, m, i LIMIT 10 OFFSET 2000",
        ),
        (f"SELECT hash(list(a.n)) {PAIRS}", f"SELECT hash(list(a.n ORDER BY a.n, b.n)) {PAIRS}"),
        (
            f"SELECT first(n) FROM (SELECT n {TWICE} OFFSET 2000)",
            f"SELECT first(n) FROM (SELECT n {TWICE} ORDER BY n, m OFFSET 2000)",
        ),
        (
            f"SELECT last(n) FROM (SELECT n {TWICE} LIMIT 2100)",
            f"SELECT last(n) FROM (SELECT n {TWICE} ORDER BY n, m LIMIT 2100)",
        ),
    ],
    ids=["list", "text", "rows", "number", "join", "first", "last"],
)
def test_the_order_of_a_product_is_the_known_limit(
    houses: tuple[Any, Any], free: str, sorted_: str
) -> None:
    """The limit of docs/security.md, accepted by the maintainer. The engine reads a block of
    rows, drops the hidden ones and joins what is left as one piece, so an order that nobody
    asked for shows where a block ends. With the order given the houses are the same: nothing
    else tells. Should the first part fail, the limit is gone and the text can go too."""
    for sql in (free, sorted_):
        check_tree(sql, VIEWS)
    assert _tells(houses, free)
    assert not _tells(houses, sorted_)


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT entity_id, state, n, m {TWICE}",
        f"SELECT a.entity_id, a.state, a.n, b.n {PAIRS}",
    ],
    ids=["product", "join"],
)
def test_beside_the_order_that_limit_tells_nothing(houses: tuple[Any, Any], sql: str) -> None:
    """The same rows, as many of them, and no value or name that is hidden."""
    check_tree(sql, VIEWS)
    one, two = (house.execute(sql).fetchall() for house in houses)
    assert one != two  # the order: what docs/security.md admits
    assert sorted(one) == sorted(two)
    assert not [row for row in two if row[0].startswith("secret") or row[1].startswith("zz")]


@pytest.mark.parametrize(
    ("refused", "usual"),
    [
        ("SELECT state.upper() FROM states", "SELECT upper(state) FROM states"),
        (
            "SELECT * FROM (PIVOT states ON state USING count(*))",
            "SELECT * FROM states PIVOT (count(*) FOR state IN ('5'))",
        ),
    ],
    ids=["method", "pivot"],
)
def test_a_form_that_was_accepted_before_is_refused(refused: str, usual: str) -> None:
    """The changelog of ADR 162 names both. A function called on a column reads as one with a
    schema; without its values a PIVOT is no single SELECT for the engine."""
    assert _rejected(usual) is False
    assert _rejected(usual, whole=True) is False
    assert _rejected(refused, whole=True)
