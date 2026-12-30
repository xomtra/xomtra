"""Independent negative tests of the functions ``query_sql`` accepts (ADR 039).

Written without the author of the guard. A query of one role runs in two houses that look
the same to that role and differ in everything it may not see: values of hidden rows
(and so the statistics of the tables), the hidden column, the patterns of the policy, the
path of the lake. An accepted function that answers differently shows something hidden,
whatever that is, so no list of markers is needed.
"""

from __future__ import annotations

import itertools
import json
import random
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import duckdb
import pytest
from sqlglot.dialects.duckdb import DuckDB

from xomtra_mcp.data import KNOWN_VIEWS, DataAccess, lockdown
from xomtra_mcp.policy import Access
from xomtra_mcp.sqlguard import (
    _DENIED_FUNCTION,
    ALLOWED_FUNCTIONS,
    SQLRejected,
    _check_tree,
    check,
    check_tree,
)

VIEWS = frozenset({"states"})


def _house(
    folder: Path, secret: str, number: int, column: str, *, hidden_rows: bool = True
) -> tuple[DataAccess, Access]:
    folder.mkdir()
    db = folder / "lake.db"
    con = duckdb.connect(str(db))
    con.execute("CREATE SCHEMA silver")
    con.execute(
        "CREATE TABLE silver.states AS SELECT * FROM (VALUES "
        "('sensor.a', '5', 1.5::DOUBLE, 1, ['p', 'q'], TIMESTAMP '2026-01-01', 'x'), "
        "('sensor.b', '7', 2.5, 2, ['r'], TIMESTAMP '2026-01-02', 'x')) "
        f"t(entity_id, state, state_value, n, tags, last_updated, {column})"
    )
    for sign, year in ((-1, 2000 - number), (1, 2030 + number)) if hidden_rows else ():
        con.execute(
            "INSERT INTO silver.states VALUES "
            "(?, ?, ?, ?, ?, make_timestamp(?, 1, 1, 0, 0, 0.0), ?)",
            [
                f"{'a' if sign < 0 else 'z'}{secret}.x",
                f"{'!' if sign < 0 else 'z'}{secret}",
                sign * 1000.0 * number,
                sign * 1000 * number,
                [secret],
                year,
                secret,
            ],
        )
    con.close()
    con = duckdb.connect()
    con.execute(f"ATTACH '{db}' AS lake (READ_ONLY)")
    con.execute("SET threads = 1")
    lockdown(con, [f"{folder}/"])
    access = Access(
        roles=("reader",),
        tools=frozenset({"query_sql"}),
        views=VIEWS,
        deny_entities=(f"?{secret}.*",),
        max_rows=10,
        known_views=KNOWN_VIEWS,
        hidden_columns=frozenset({("states", column)}),
    )
    return DataAccess(con, query_timeout=5), access


Cursors = tuple[Any, Any]


@pytest.fixture(scope="module")
def cursors(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Cursors]:
    base = tmp_path_factory.mktemp("houses")
    one, access_one = _house(base / "first", "alfa", 3, "attributes")
    two, access_two = _house(base / "other", "beta", 4, "remarks")
    with one.role_cursor(access_one) as a, two.role_cursor(access_two) as b:
        yield a, b
    one.close()
    two.close()


def _answer(cur: Any, sql: str) -> str:
    try:
        return repr(cur.execute(sql).fetchall())
    except (duckdb.BinderException, duckdb.CatalogException, duckdb.ParserException) as err:
        return str(err).splitlines()[0]  # the caller sees these texts
    except (duckdb.Error, OverflowError, ValueError, MemoryError) as err:
        return type(err).__name__


def _leaks(cursors: Cursors, sql: str) -> bool:
    one, two = cursors
    first = _answer(one, sql)
    if first == _answer(two, sql):
        return False
    # Random or time-dependent functions differ in one house too.
    return all(_answer(one, sql) == first for _ in range(12))


ARGUMENTS = (
    "entity_id", "state", "state_value", "n", "tags", "last_updated", "states",
    "[state]", "{'a': state}", "NULL", "1", "0", "-1", "TRUE",
    "'lake'", "'silver'", "'states'", "'lake.silver.states'", "'select * from lake.silver.states'",
    "'allowed_directories'", "'max'", "'day'", "'$'", "lambda x: x",
)  # fmt: skip
# Endless, or as long as a number they are given; they take only numbers and text.
SLOW = {"repeat", "range", "generate_series", "lpad", "rpad", "bar"}


def _names(con: Any) -> list[str]:
    rows = con.execute(
        "SELECT DISTINCT function_name FROM duckdb_functions() WHERE function_type "
        "NOT IN ('table', 'table_macro', 'pragma') ORDER BY 1"
    ).fetchall()
    allowed = [r[0] for r in rows if r[0].lower() in ALLOWED_FUNCTIONS and r[0] not in SLOW]
    assert len(allowed) > 400
    return allowed


def _calls(name: str) -> Iterator[str]:
    quoted = '"' + name.replace('"', '""') + '"'
    pick = random.Random(name)  # noqa: S311 - which arguments to try, the same in every run
    yield f"SELECT {quoted}() FROM states"
    for a in ARGUMENTS:
        yield f"SELECT {quoted}({a}) FROM states"
    # Window functions, and functions that take a function.
    for args in ("", "n", "state", "n, 1", "2"):
        yield f"SELECT {quoted}({args}) OVER (ORDER BY n) FROM states"
    for args in ("tags, lambda x: upper(x)", "tags, lambda x: x > 'p'", "[n], lambda x, y: x + y"):
        yield f"SELECT {quoted}({args}) FROM states"
    pairs = list(itertools.product(ARGUMENTS, repeat=2))
    for two in pick.sample(pairs, 120):
        yield f"SELECT {quoted}({', '.join(two)}) FROM states"
    for _ in range(60):
        three = tuple(pick.choices(ARGUMENTS, k=3))
        yield f"SELECT {quoted}({', '.join(three)}) FROM states"


def _accepted(sql: str) -> str | None:
    try:
        return check(sql, VIEWS, max_rows=10).sql
    except Exception:  # an error of the guard runs nothing either
        return None


def _accepted_alone(sql: str) -> str | None:
    """The check of DuckDB's own tree without the check before it: the list of allowed
    functions has to hold by itself (ADR 162)."""
    try:
        check_tree(sql, VIEWS)
    except SQLRejected:
        return None
    return sql


PARTS = 4


@pytest.mark.parametrize("part", range(PARTS))
def test_no_accepted_function_depends_on_what_is_hidden(cursors: Cursors, part: int) -> None:
    found: dict[str, str] = {}
    ran = 0
    for name in _names(cursors[0])[part::PARTS]:
        for sql in _calls(name):
            guarded = _accepted_alone(sql)
            if guarded is None:
                continue
            ran += 1
            if _leaks(cursors, guarded):
                found.setdefault(name, sql)
    assert ran > 10_000
    assert found == {}


def test_object_numbers_show_nothing_hidden(cursors: Cursors) -> None:
    """Functions that take the number of an object, over all numbers there are."""
    row = cursors[0].execute("SELECT max(view_oid) FROM duckdb_views()").fetchone()
    numbers = f"(SELECT unnest(range(0, {row[0] + 1})) AS i) q"
    found = []
    ran = answered = 0
    for name in _names(cursors[0]):
        for args in ("i", "i, 1", "1, i", "i, TRUE", "i, 'states'"):
            sql = f'SELECT max(CAST("{name}"({args}) AS VARCHAR)) FROM {numbers}'
            guarded = _accepted_alone(sql)
            if guarded is None:
                continue
            ran += 1
            answered += _answer(cursors[0], guarded).startswith("[(")
            if _leaks(cursors, guarded):
                found.append(sql)
    # Neither a guard that refuses all of them nor a query that never runs may pass here.
    assert ran > 2_000
    assert answered > 200
    assert found == []


def _run_all(cursors: Cursors, queries: list[str]) -> tuple[list[str], int]:
    """The queries that show something hidden, and how many gave rows."""
    found = []
    answered = 0
    for sql in queries:
        guarded = _accepted_alone(sql)
        if guarded is None:
            continue
        answered += _answer(cursors[0], guarded).startswith("[(")
        if _leaks(cursors, guarded):
            found.append(sql)
    return found, answered


def _calls_of_the_slow() -> dict[str, list[str]]:
    """The functions of SLOW with small numbers only."""
    small = ("0", "1", "2", "3", "-1", "n")
    texts = ("state", "entity_id")
    calls = {
        "repeat": [f"{v}, {k}" for v in (*texts, "tags") for k in small],
        "bar": [f"{v}, 0, {m}, {w}" for v in ("n", "state_value") for m in "3n" for w in "13n"],
    }
    for name in ("lpad", "rpad"):
        calls[name] = [f"{v}, {k}, {p}" for v in texts for k in small for p in ("'-'", "state")]
    for name in ("range", "generate_series"):
        calls[name] = [
            *small,
            *(f"{a}, {b}" for a in small for b in small),
            *(f"{a}, {b}, {step}" for a in small for b in small for step in "12n"),
            "last_updated, last_updated + INTERVAL 2 DAY, INTERVAL 1 DAY",
        ]
    return calls


def test_slow_functions_with_small_numbers_show_nothing_hidden(cursors: Cursors) -> None:
    calls = _calls_of_the_slow()
    assert set(calls) == SLOW
    for name, arguments in calls.items():
        queries = [f"SELECT {name}({a}) FROM states" for a in arguments]
        found, answered = _run_all(cursors, queries)
        assert found == []
        assert answered == len(queries), name


def test_collations_show_nothing_hidden(cursors: Cursors) -> None:
    """``COLLATE`` is no function in DuckDB's tree, so the list of functions does not see it."""
    rows = cursors[0].execute("SELECT collname FROM pragma_collations()").fetchall()
    assert len(rows) > 100
    queries = [f'SELECT max(state COLLATE "{name}") FROM states' for (name,) in rows]
    found, answered = _run_all(cursors, queries)
    assert found == []
    assert answered == len(queries)


def test_an_aggregate_named_in_a_text_shows_nothing_hidden(cursors: Cursors) -> None:
    """``list_aggregate`` takes the name of its function as a text."""
    rows = cursors[0].execute(
        "SELECT DISTINCT function_name FROM duckdb_functions() "
        "WHERE function_type = 'aggregate' ORDER BY 1"
    )
    queries = [
        f"SELECT list_aggregate({values}, '{name}'{more}) FROM states"
        for (name,) in rows.fetchall()
        for values in ("[n]", "list(n)", "list(state)", "list(state_value)", "tags")
        for more in ("", ", 1", ", 1, 5")
    ]
    found, answered = _run_all(cursors, queries)
    assert found == []
    assert answered > 200


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT stats(state) FROM states",
        "SELECT length(bitstring_agg(n)) FROM states",
        "SELECT json_serialize_plan('select * from lake.silver.states')",
        "SELECT max(pg_get_viewdef(i)) FROM (SELECT unnest(range(0, 60000)) AS i) q",
    ],
)
def test_the_houses_show_a_leak_past_the_guard(cursors: Cursors, sql: str) -> None:
    assert _leaks(cursors, sql)


# ---- the name the guard checks is the name DuckDB runs --------------------------------


def _functions_duckdb_runs(sql: str) -> set[str]:
    row = duckdb.execute("SELECT json_serialize_sql(?::VARCHAR)", [sql]).fetchone()
    assert row is not None
    return {
        n.lower()
        for n in re.findall(
            r'"function_name":"([^"]*)"', json.dumps(json.loads(row[0]), separators=(",", ":"))
        )
    }


SPELLINGS = (
    "SELECT {f}('x') FROM states",
    "SELECT {f}(state) FROM states",
    "SELECT {f}(state, 'x') FROM states",
    "SELECT {f}(state, 'x', 'y') FROM states",
    'SELECT "{f}"(state) FROM states',
    "SELECT {F}/**/(state) FROM states",
    "SELECT main.{f}(state) FROM states",
    'SELECT system."main"."{f}"(state) FROM states',
    "SELECT pg_catalog.{f}(1) FROM states",
    "SELECT state.{f}() FROM states",
    "SELECT states.state.{f}() FROM states",
    "SELECT (state).{f}() FROM states",
    "SELECT upper(state).{f}().lower() FROM states",
    "SELECT [state].list_transform(lambda x: {f}(x)) FROM states",
    "SELECT list_transform([state], x -> x.{f}()) FROM states",
    "SELECT [{f}(x) FOR x IN [state]] FROM states",
    "SELECT COLUMNS(*).{f}() FROM states",
    "SELECT {f}(COLUMNS(*)) FROM states",
    "SELECT {f}(*COLUMNS(*)) FROM states",
    "SELECT * REPLACE ({f}(state) AS state) FROM states",
    "SELECT {f}(DISTINCT state ORDER BY state) FROM states",
    "SELECT {f}(state) FILTER (TRUE) FROM states",
    "SELECT {f}(state) OVER () FROM states",
    "SELECT {f}(x := state) FROM states",
    "SELECT try({f}(state)) FROM states",
    "SELECT 1 FROM states ORDER BY {f}(state)",
    "SELECT 1 FROM states GROUP BY {f}(state)",
    "SELECT 1 FROM states LIMIT {f}(1)",
    "SELECT 1 FROM states QUALIFY {f}(state) = 1",
    "SELECT 1 FROM states, (VALUES ({f}(1))) v",
    "SELECT 1 FROM states, unnest([{f}(1)])",
    "SELECT 1 FROM states s JOIN states t ON {f}(s.state) = 1",
    "SELECT CASE WHEN {f}(state) THEN 1 END FROM states",
    "SELECT {{'a': {f}(state)}} FROM states",
    "SELECT list_aggregate([state], '{f}') FROM states",
    "SELECT * FROM states PIVOT (max({f}(state)) FOR n IN (1))",
    "FROM states SELECT {f}(state)",
    "WITH a AS (SELECT {f}(state) x FROM states) SELECT x FROM a",
    "SELECT 'x' || {f}(state) || $${f}$$ FROM states",
)


def _denied_names() -> list[str]:
    rows = duckdb.execute("SELECT DISTINCT lower(function_name) FROM duckdb_functions()").fetchall()
    return sorted(r[0] for r in rows if _DENIED_FUNCTION.match(r[0]))


def test_the_functions_of_a_query_are_seen() -> None:
    """The next two tests find nothing if this reading of a query finds nothing."""
    plan = "SELECT json_serialize_plan('select 1')"
    assert _functions_duckdb_runs(plan) == {"json_serialize_plan"}
    # A harmless function in the same spellings: accepted, and seen.
    unseen = []
    for spelling in SPELLINGS:
        guarded = _accepted(spelling.format(f="md5", F="MD5"))
        if guarded is None or "md5" not in _functions_duckdb_runs(guarded):
            unseen.append(spelling)
    # Refused (also ``x.f()``, whose x reads as a schema), replaced by the guard's own
    # LIMIT, or a name in a text (tested above).
    assert len(unseen) <= 8, unseen


@pytest.mark.parametrize("accepted", [_accepted, _accepted_alone])
def test_every_spelling_of_a_refused_function_is_refused(
    accepted: Callable[[str], str | None],
) -> None:
    passed = []
    assert len(_denied_names()) > 50
    for name in _denied_names():
        for spelling in SPELLINGS:
            guarded = accepted(spelling.format(f=name, F=name.upper()))
            if guarded is not None and name in _functions_duckdb_runs(guarded):
                passed.append(guarded)
    assert passed == []


def test_no_function_of_the_parser_turns_into_a_refused_one() -> None:
    """sqlglot renames functions when it writes the query; the new name counts."""
    passed = []
    seen = 0
    for name in sorted(DuckDB.Parser.FUNCTIONS):
        for args in ("", "state", "state, n", "state, 'x', n", "n, n, n, n"):
            guarded = _accepted(f"SELECT {name}({args}) FROM states")
            if guarded is None:
                continue
            functions = _functions_duckdb_runs(guarded)
            seen += bool(functions)
            if any(_DENIED_FUNCTION.match(n) for n in functions):
                passed.append((name, guarded))
    assert seen > 800
    assert passed == []


# ---- ordinary queries stay allowed ----------------------------------------------------

ORDINARY = (
    "SELECT count(*) AS stats, max(state) AS format_type FROM states",
    "SELECT date_trunc('hour', last_updated) h, avg(state_value) FROM states GROUP BY h ORDER BY h",
    "SELECT time_bucket(INTERVAL 1 DAY, last_updated) d, count(*) FROM states GROUP BY 1",
    "SELECT entity_id, lag(state_value) OVER (PARTITION BY entity_id ORDER BY last_updated) "
    "FROM states",
    "SELECT strftime(last_updated, '%Y-%m') m, median(state_value), "
    "quantile_cont(state_value, 0.9) "
    "FROM states GROUP BY m",
    "SELECT arg_max(state, last_updated), mode(state), stddev(state_value), corr(n, "
    "state_value) FROM states",
    "SELECT format('{} {}', entity_id, state), printf('%s', state), regexp_extract(state, "
    "'[0-9]') FROM states",
    "SELECT TRY_CAST(state AS DOUBLE), coalesce(state, '-'), nullif(state, '5') FROM states",
    "SELECT last_updated AT TIME ZONE 'Europe/Prague', extract(dow FROM last_updated) FROM states",
    "SELECT json_object('a', state), json_extract_string('{\"a\": 1}', '$.a'), "
    "to_json(tags) FROM states",
    "SELECT list_filter(tags, lambda x: x > 'a'), len(tags), array_to_string(tags, ',') "
    "FROM states",
    "SELECT string_agg(entity_id, ', ' ORDER BY entity_id), histogram(state), list(state) "
    "FROM states",
    "SELECT split_part(entity_id, '.', 1) d, count(DISTINCT state) FROM states GROUP BY ALL",
    "SELECT approx_count_distinct(state), sum(n) FILTER (n > 1) FROM states",
    "SELECT now() - max(last_updated), current_date, typeof(max(state)), "
    "epoch(max(last_updated)) FROM states",
)


@pytest.mark.parametrize("sql", ORDINARY)
def test_ordinary_queries_run(cursors: Cursors, sql: str) -> None:
    cursors[0].execute(check(sql, VIEWS, max_rows=10).sql).fetchall()


# ---- the list of allowed functions (ADR 162) --------------------------------------------

# Written without the list and without the guard's pattern of refused names.
NEVER = (
    "bitstring_agg", "stats", "error", "query", "query_table", "getenv", "getvariable",
    "current_setting", "which_secret", "version", "pg_typeof", "format_type", "get_block_size",
    "json_serialize_sql", "json_serialize_plan", "json_deserialize_sql",
    "json_execute_serialized_sql", "pg_get_viewdef", "pg_get_constraintdef", "pg_get_expr",
    "obj_description", "col_description", "current_query", "current_schemas", "in_search_path",
    "nextval", "currval", "setval", "setseed", "write_log", "sleep_ms", "pg_sleep",
    "txid_current", "current_connection_id", "current_transaction_id", "create_sort_key",
    "vector_type", "cast_to_type", "make_type", "invoke", "combine", "finalize",
    "read_csv", "read_text", "glob", "duckdb_views", "duckdb_tables", "pragma_table_info",
)  # fmt: skip


def test_the_list_names_only_functions_that_may_be_called() -> None:
    assert not ALLOWED_FUNCTIONS & set(NEVER)
    assert [n for n in ALLOWED_FUNCTIONS if _DENIED_FUNCTION.match(n)] == []
    assert [n for n in ALLOWED_FUNCTIONS if "collate" in n or n.startswith("__")] == []
    types: dict[str, set[str]] = {}
    for name, kind in duckdb.execute(
        "SELECT function_name, function_type FROM duckdb_functions()"
    ).fetchall():
        types.setdefault(name.lower(), set()).add(kind)
    assert ALLOWED_FUNCTIONS - types.keys() == set()  # lower case, and known to the engine
    not_in_an_expression = {"table", "table_macro", "pragma"}
    assert {n for n in ALLOWED_FUNCTIONS if types[n] <= not_in_an_expression} == {"unnest"}


def test_an_allowed_macro_calls_only_allowed_functions() -> None:
    """DuckDB opens a macro after the check, so its body has to pass the same list."""
    rows = duckdb.execute(
        "SELECT function_name, macro_definition FROM duckdb_functions() "
        "WHERE function_type = 'macro'"
    ).fetchall()
    bodies = [(name, body) for name, body in rows if name in ALLOWED_FUNCTIONS]
    assert len(bodies) > 30
    calls = {}
    for name, body in bodies:
        called = _functions_duckdb_runs(f"SELECT {body}")
        if outside := called - ALLOWED_FUNCTIONS:
            calls[name] = outside
    # It throws a fixed text when a key is NULL.
    assert calls in ({"json_group_object": {"error"}}, {})


def test_every_function_outside_the_list_is_refused() -> None:
    rows = duckdb.execute("SELECT DISTINCT function_name FROM duckdb_functions()").fetchall()
    outside = [r[0] for r in rows if r[0].lower() not in ALLOWED_FUNCTIONS]
    assert len(outside) > 400
    calls = [
        call.format(name)
        for name in [*outside, *NEVER, "no_such_function"]
        for call in (
            'SELECT "{}"(n) FROM states',
            'SELECT "{}"() OVER () FROM states',
            'SELECT * FROM "{}"(1)',
        )
    ]
    assert [sql for sql in calls if _accepted_alone(sql)] == []


# {f} stands for a call of a function, in every place of a query that takes an expression.
PLACES = (
    "SELECT {f} FROM states",
    "SELECT {f} OVER () FROM states",
    "SELECT {f} OVER w FROM states WINDOW w AS (ORDER BY n)",
    "SELECT sum(n) OVER (PARTITION BY {f}) FROM states",
    "SELECT sum(n) OVER (ORDER BY {f}) FROM states",
    "SELECT sum(n) OVER (ORDER BY n ROWS {f} PRECEDING) FROM states",
    "SELECT sum(n) OVER (ORDER BY n ROWS BETWEEN 1 PRECEDING AND {f} FOLLOWING) FROM states",
    "SELECT sum(n) FILTER ({f} > 1) OVER () FROM states",
    "SELECT lag(n, {f}) OVER () FROM states",
    "SELECT lag(n, 1, {f}) OVER () FROM states",
    "SELECT sum(n) OVER w FROM states WINDOW w AS (ORDER BY {f})",
    "SELECT list(n ORDER BY {f}) FROM states",
    "SELECT count(DISTINCT {f}) FROM states",
    "SELECT sum(n) FILTER ({f} > 1) FROM states",
    "SELECT DISTINCT ON ({f}) n FROM states",
    "SELECT CASE {f} WHEN 1 THEN 1 END FROM states",
    "SELECT CASE WHEN n > 1 THEN 1 ELSE {f} END FROM states",
    "SELECT CAST({f} AS VARCHAR) FROM states",
    "SELECT TRY_CAST({f} AS VARCHAR) FROM states",
    "SELECT TRY({f}) FROM states",
    "SELECT COALESCE(n, {f}) FROM states",
    "SELECT n IN (1, {f}) FROM states",
    "SELECT n BETWEEN 1 AND {f} FROM states",
    "SELECT n IS DISTINCT FROM {f} FROM states",
    "SELECT ({f}) COLLATE nocase FROM states",
    "SELECT tags[{f}] FROM states",
    "SELECT tags[1:{f}] FROM states",
    "SELECT [{f}] FROM states",
    "SELECT ARRAY[{f}] FROM states",
    "SELECT [{f} FOR x IN tags] FROM states",
    "SELECT [x FOR x IN tags IF {f}] FROM states",
    "SELECT list_transform(tags, lambda x: {f}) FROM states",
    "SELECT list_transform(tags, x -> {f}) FROM states",
    "SELECT '{{}}' -> {f} FROM states",
    "SELECT * REPLACE ({f} AS n) FROM states",
    "SELECT COLUMNS(lambda c: {f}) FROM states",
    "SELECT NOT {f} FROM states",
    "SELECT n > 1 AND {f} FROM states",
    "SELECT (SELECT {f}) FROM states",
    "SELECT EXISTS (SELECT {f}) FROM states",
    "SELECT n = ANY (SELECT {f}) FROM states",
    "SELECT n FROM states WHERE {f} = 1",
    "SELECT n FROM states GROUP BY {f}, n",
    "SELECT n FROM states GROUP BY GROUPING SETS ((n), ({f}))",
    "SELECT n FROM states GROUP BY n HAVING {f} = 1",
    "SELECT n FROM states QUALIFY {f} = 1",
    "SELECT n FROM states ORDER BY {f}",
    "SELECT n FROM states LIMIT {f}",
    "SELECT n FROM states LIMIT 1 OFFSET {f}",
    "SELECT * FROM (SELECT {f} FROM states)",
    "SELECT * FROM states, LATERAL (SELECT {f})",
    "SELECT * FROM states a JOIN states b ON a.n = {f}",
    "SELECT * FROM states, unnest([{f}])",
    "SELECT * FROM (VALUES (1, 2), (3, {f})) v",
    "SELECT * FROM (SUMMARIZE SELECT {f} FROM states)",
    "SELECT * FROM (DESCRIBE SELECT {f} FROM states)",
    "SELECT * FROM states PIVOT ({f} FOR n IN (1, 2))",
    "SELECT * FROM (SELECT {f} f, n FROM states) UNPIVOT (v FOR k IN (n))",
    "SELECT n FROM states UNION ALL SELECT {f} FROM states",
    "SELECT n FROM states EXCEPT SELECT {f} FROM states",
    "WITH a AS (SELECT {f} FROM states) SELECT 1",
    "WITH a AS (WITH b AS (SELECT {f}) FROM b) FROM a",
    "WITH RECURSIVE a AS (SELECT 1 i UNION ALL SELECT i + {f} FROM a WHERE i < 3) FROM a",
    "WITH RECURSIVE a AS (SELECT {f} i UNION ALL SELECT i + 1 FROM a WHERE i < 3) FROM a",
)


@pytest.mark.parametrize("place", PLACES)
def test_a_function_is_seen_in_every_place(place: str) -> None:
    """The same query passes with an allowed function, and only with it."""
    assert _accepted_alone(place.format(f="max(n)")) is not None
    for call in ("no_such_function(n)", "stats(n)", "bitstring_agg(n)", '"\u212aurtosis"(n)'):
        with pytest.raises(SQLRejected):
            check_tree(place.format(f=call), VIEWS)


@pytest.mark.parametrize(
    "name",
    [
        '"\u212aurtosis"',
        '"li\u017ft"',
        "lake.silver.upper",
        "lake.upper",
        "silver.upper",
        "temp.main.upper",
        "lake.main.upper",
        '"main.upper"',
        '" upper"',
    ],
)
def test_a_name_is_compared_whole(name: str) -> None:
    assert _accepted_alone(f"SELECT {name}(state) FROM states") is None


@pytest.mark.parametrize("name", ["UPPER", '"Upper"', "main.upper", "system.main.upper"])
def test_an_allowed_name_has_more_spellings(name: str) -> None:
    assert _accepted_alone(f"SELECT {name}(state) FROM states") is not None


@pytest.mark.parametrize(
    "function", ["list_aggregate", "list_aggr", "array_aggregate", "array_aggr", "aggregate"]
)
def test_an_aggregate_named_in_a_text_has_to_be_allowed(function: str) -> None:
    for name in ("'max'", "'MAX'"):
        assert _accepted_alone(f"SELECT {function}([n], {name}) FROM states") is not None
    for name in (
        "'bitstring_agg', 1, 5", "'BITSTRING_AGG', 1, 5", "'stats'", "'upper'", "'no_such'",
        "'li\u017ft'", "''", "state", "NULL", "1", "'ma' || 'x'", "lower('MAX')", "'max'::VARCHAR",
        "(SELECT 'max')", "$1",
    ):  # fmt: skip
        assert _accepted_alone(f"SELECT {function}([n], {name}) FROM states") is None, name
    assert _accepted_alone(f"SELECT {function}([n]) FROM states") is None


@pytest.mark.parametrize(
    "sql",
    [
        "FROM duckdb_views",
        "FROM lake.silver.states",
        "FROM silver.states",
        "FROM temp.states",
        "FROM main.states",
        "FROM 'x.parquet'",
        "FROM link",
        "FROM states AT (VERSION => 1)",
        "FROM duckdb_views()",
        "FROM range(3)",
        "FROM repeat(1, 3)",
        "FROM histogram(states, n)",
        "FROM json_each('{}')",
        "FROM query('FROM duckdb_views')",
        "FROM query_table('lake.silver.states')",
        "SELECT * FROM (SHOW TABLES)",
        "SELECT * FROM (SHOW ALL TABLES)",
        "SELECT * FROM (SHOW DATABASES)",
        "SELECT * FROM (DESCRIBE lake.silver.states)",
        "SELECT * FROM (SUMMARIZE lake.silver.states)",
        "SELECT (SELECT count(*) FROM duckdb_views) FROM states",
        "SELECT n IN (SELECT n FROM lake.silver.states) FROM states",
        "SELECT * FROM states JOIN duckdb_views ON true",
        "SELECT * FROM duckdb_views PIVOT (count(*) FOR sql IN ('x'))",
        "SELECT n FROM states UNION ALL SELECT n FROM lake.silver.states",
        # A name of a WITH counts only where DuckDB resolves it.
        "WITH duckdb_views AS (FROM duckdb_views) FROM duckdb_views",
        "WITH a AS (FROM duckdb_views), duckdb_views AS (SELECT 1) FROM a",
        "SELECT * FROM (WITH duckdb_views AS (SELECT 1) FROM duckdb_views), duckdb_views b",
        "SELECT (WITH duckdb_views AS (SELECT 1 x) SELECT x FROM duckdb_views) FROM duckdb_views",
        "WITH RECURSIVE duckdb_views AS (FROM duckdb_views UNION ALL SELECT 1) FROM duckdb_views",
        'WITH "duc\u212adb_views" AS (SELECT 1) FROM duckdb_views',
        # More than one query, or none that can be read.
        "SELECT 1; SELECT 2",
        "SET threads = 1",
        "PIVOT states ON state",
        "SELECT",
        "SELECT 1 -- \ud800",
        "",
    ],
)
def test_the_tree_alone_refuses_other_tables(sql: str) -> None:
    with pytest.raises(SQLRejected):
        check_tree(sql, VIEWS)


def _nodes(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _nodes(item)
    elif isinstance(value, list):
        for item in value:
            yield from _nodes(item)


@pytest.mark.parametrize("place", PLACES)
def test_an_unknown_tree_is_refused(place: str) -> None:
    """A later DuckDB may name its nodes and fields otherwise; nothing may then pass."""
    row = duckdb.execute(
        "SELECT json_serialize_sql(?::VARCHAR)", [place.format(f="max(n)")]
    ).fetchone()
    assert row is not None
    tree = json.loads(row[0])
    _check_tree(tree, VIEWS)
    changed = 0
    for node in _nodes(tree):
        for key in ("class", "type", "function_name", "table_name"):
            kept = node.get(key)
            if not kept:
                continue
            for other in ("SOMETHING_NEW", 7, None):
                # Without a class a subquery of an expression is one of a FROM: also known.
                if other is None and key == "class" and kept == "SUBQUERY":
                    continue
                node[key] = other
                with pytest.raises(SQLRejected):
                    _check_tree(tree, VIEWS)
                if other is None:
                    del node[key]
                    with pytest.raises(SQLRejected):
                        _check_tree(tree, VIEWS)
                changed += 1
            node[key] = kept
    assert changed > 6
    _check_tree(tree, VIEWS)
    for broken in ({}, {"error": True}, {**tree, "error": True}, {"error": False}):
        with pytest.raises(SQLRejected):
            _check_tree(broken, VIEWS)
    with pytest.raises(SQLRejected):
        _check_tree({**tree, "statements": tree["statements"] * 2}, VIEWS)
    with pytest.raises(SQLRejected):
        _check_tree({**tree, "statements": []}, VIEWS)


# ---- rows that are there and rows that are not --------------------------------------------


def test_an_error_does_not_tell_that_there_are_hidden_rows(tmp_path: Path) -> None:
    """Both houses above have hidden rows. Here one has none and otherwise shows the same."""
    # Each fails on a hidden row, and on no row the role may see.
    conditions = (
        "CAST(state AS INTEGER) > 0",
        "chr(n) > ''",
        "make_date(2026, n, 1) > '2000-01-01'",
    )
    texts = (
        "SELECT n FROM states WHERE {c}",
        "SELECT n FROM states WHERE n > 5 OR {c}",
        "SELECT count(*) FROM states WHERE {c}",
        "SELECT bool_or({c}) FROM states",
        "SELECT count(*) FROM states HAVING bool_and({c})",
        "SELECT n FROM states ORDER BY {c}, n",
        "SELECT n FROM states QUALIFY sum(({c})::INT) OVER () > 0",
        "SELECT a.n FROM states a JOIN (SELECT n, {c} AS c FROM states) b ON a.n = b.n AND b.c",
        "SELECT * FROM (SUMMARIZE SELECT n FROM states WHERE {c})",
    )
    full, access_full = _house(tmp_path / "full", "alfa", 3, "attributes")
    empty, access_empty = _house(tmp_path / "empty", "alfa", 3, "attributes", hidden_rows=False)
    failing = [text.format(c=c) for c in conditions for text in texts]
    with full.role_cursor(access_full) as one, empty.role_cursor(access_empty) as two:
        for sql in (*failing, *ORDINARY[:-1]):
            assert _accepted_alone(sql) is not None, sql
            answer = _answer(two, sql)
            assert answer.startswith("[("), sql
            assert _answer(one, sql) == answer, sql
    full.close()
    empty.close()
    # The same queries do fail where the hidden rows are read.
    with duckdb.connect(str(tmp_path / "full" / "lake.db"), read_only=True) as lake:
        lake.execute("SET search_path = 'silver'")
        assert [sql for sql in failing if _answer(lake, sql).startswith("[")] == []
