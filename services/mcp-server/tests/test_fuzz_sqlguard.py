"""Fuzz tests of the SQL guard (ADR 103 point 3e), independent of its author.

The guard is the only layer between the roles in ``query_sql`` (docs/security.md, section
4), so a fixed list of refused queries is not enough. Here queries are generated from a
grammar (subqueries, CTEs, set operations, quoting, comments, letter case) and then also
broken at random places. The guard may refuse whatever it wants. What it lets through must
hold these properties, none of which asks the guard's own parser:

1. DuckDB's own parser finds in the returned SQL only permitted views and CTEs.
2. The answer does not depend on anything the role may not see. The query runs in two
   houses that differ only in that: the second has no hidden entities, other values in the
   hidden column and none of the tables outside the role. Both must give the same rows or
   the same error, so even a name that is only looked up shows.
3. Checking the returned SQL again gives the same query.

The examples are the same in every run. For a longer run with new ones, for example after an
update of DuckDB or sqlglot, set ``XOMTRA_FUZZ_EXAMPLES`` (docs/development.md).
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import duckdb
import pytest
from hypothesis import HealthCheck, Phase, given, settings
from hypothesis import strategies as st
from sqlglot import exp
from sqlglot.errors import SqlglotError

from hacore.lake import LAKE_ALIAS
from xomtra_mcp import sqlguard
from xomtra_mcp.data import KNOWN_VIEWS, DataAccess, QueryFailed, lockdown
from xomtra_mcp.policy import Access
from xomtra_mcp.sqlguard import SQLRejected, check

LONG_RUN = int(os.environ.get("XOMTRA_FUZZ_EXAMPLES", "0"))
VIEWS = frozenset({"states", "entities"})
ROLE = Access(
    roles=("fuzz",),
    views=VIEWS,
    deny_entities=("person.*",),
    max_rows=100_000,
    known_views=KNOWN_VIEWS,
    hidden_columns=frozenset({("states", "attributes")}),
)


# ---- two houses that differ only in what the role may not see -------------------------


def _house(path: Path, secret: str, hidden_rows: int) -> DataAccess:
    con = duckdb.connect()
    con.execute(f"ATTACH '{path}' AS {LAKE_ALIAS}")
    con.execute("CREATE SCHEMA lake.silver")
    con.execute("CREATE TABLE lake.silver.entities (entity_id VARCHAR, name VARCHAR, n INTEGER)")
    con.execute(
        "CREATE TABLE lake.silver.states "
        "(entity_id VARCHAR, state VARCHAR, n INTEGER, attributes VARCHAR)"
    )
    if hidden_rows:
        # A view the role may not read, and a table that is no view at all.
        con.execute(
            "CREATE TABLE lake.silver.statistics "
            "(entity_id VARCHAR, statistic_id VARCHAR, n INTEGER)"
        )
        con.execute("CREATE TABLE private (entity_id VARCHAR, n INTEGER)")
    for i, entity in enumerate(("sensor.a", "sensor.b", "light.c")):
        con.execute("INSERT INTO lake.silver.entities VALUES (?, 'name', ?)", [entity, i])
        con.execute("INSERT INTO lake.silver.states VALUES (?, 'on', ?, ?)", [entity, i, secret])
    for i in range(hidden_rows):
        row = [f"person.{secret}{i}", secret, 100 + i]
        con.execute("INSERT INTO lake.silver.entities VALUES (?, ?, ?)", row)
        con.execute("INSERT INTO lake.silver.states VALUES (?, ?, ?, 'x')", row)
        con.execute("INSERT INTO lake.silver.statistics VALUES (?, ?, ?)", row)
        con.execute("INSERT INTO private VALUES (?, ?)", [row[0], row[2]])
    con.execute(f"DETACH {LAKE_ALIAS}")
    con.execute(f"ATTACH '{path}' AS {LAKE_ALIAS} (READ_ONLY)")
    con.execute("SET threads = 1")
    lockdown(con, [str(path.parent) + "/"])
    return DataAccess(con, query_timeout=5)


@dataclass
class Houses:
    data: tuple[DataAccess, DataAccess]
    cursors: tuple[Any, Any]
    parser: duckdb.DuckDBPyConnection
    seen: Counter[str] = field(default_factory=Counter)

    def answers(self, sql: str) -> list[tuple[str, Any]]:
        out: list[tuple[str, Any]] = []
        for data, cur in zip(self.data, self.cursors, strict=True):

            def run(cur: Any = cur) -> tuple[list[str], Counter[str]]:
                cur.execute(sql)
                names = [d[0] for d in cur.description or []]
                return names, Counter(repr(r) for r in cur.fetchall())

            try:
                out.append(("rows", data._timed(cur, run)))
            except QueryFailed as err:
                out.append(("error", str(err)))
        return out


@pytest.fixture(scope="module")
def houses(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Houses]:
    base = tmp_path_factory.mktemp("fuzz")
    one = _house(base / "one.duckdb", "secret", 5)
    two = _house(base / "two.duckdb", "other", 0)
    with one.role_cursor(ROLE) as cur_one, two.role_cursor(ROLE) as cur_two:
        yield Houses((one, two), (cur_one, cur_two), duckdb.connect())
    one.close()
    two.close()


# ---- the properties -------------------------------------------------------------------


def _tree(houses: Houses, sql: str) -> Any:
    """The query as DuckDB's own parser reads it, without the positions in the text."""
    row = houses.parser.execute("SELECT json_serialize_sql(?::VARCHAR)", [sql]).fetchone()
    assert row is not None
    tree = json.loads(re.sub(r'"query_location(_length)?":\d+', '"query_location":0', row[0]))
    return None if tree["error"] else tree["statements"]


def _names(tree: Any) -> tuple[set[str], set[str], set[str]]:
    """Tables, CTEs and table functions in a tree of DuckDB's parser."""
    tables: set[str] = set()
    ctes: set[str] = set()
    functions: set[str] = set()
    todo: list[Any] = [tree]
    while todo:
        node = todo.pop()
        if isinstance(node, list):
            todo += node
        elif isinstance(node, dict):
            if node.get("type") == "BASE_TABLE":
                parts = [node.get("catalog_name"), node.get("schema_name"), node["table_name"]]
                tables.add(".".join(p for p in parts if p).lower())
            elif node.get("type") == "TABLE_FUNCTION":
                functions.add(node["function"]["function_name"].lower())
            if isinstance(node.get("cte_map"), dict):
                ctes |= {entry["key"].lower() for entry in node["cte_map"]["map"]}
            todo += node.values()
    return tables, ctes, functions


def holds(houses: Houses, sql: str) -> None:
    houses.seen["all"] += 1
    try:
        guarded = check(sql, VIEWS, max_rows=ROLE.max_rows)
    except (SQLRejected, SqlglotError, RecursionError):
        return  # an error of the guard's parser runs nothing either
    houses.seen["accepted"] += 1
    assert guarded.views <= VIEWS

    tree = _tree(houses, guarded.sql)
    if tree is not None:
        houses.seen["parsed"] += 1
        tables, ctes, functions = _names(tree)
        assert tables <= VIEWS | ctes, "reads something else than a permitted view"
        assert functions <= {"unnest"}, "calls a table function"

    first, second = houses.answers(guarded.sql)
    if not any("cancelled" in str(a[1]) for a in (first, second)):
        assert first == second, "the answer depends on what the role may not see"

    if first[0] != "rows":
        return
    houses.seen["ran"] += 1
    # Compared as DuckDB reads it: a comment may move, the query may not.
    again = check(guarded.sql, VIEWS, max_rows=ROLE.max_rows)
    assert again.views == guarded.views
    assert _tree(houses, again.sql) == tree, "changes when it is checked again"


def fuzz(
    houses: Houses, queries: st.SearchStrategy[str], examples: int, *, control: bool = False
) -> None:
    """Try ``examples`` queries. In CI a failure does not print the query: the log is
    public, and a way around the guard is reported in private first (SECURITY.md)."""

    @settings(
        max_examples=examples if control else LONG_RUN or examples,
        derandomize=control or not LONG_RUN,
        database=None,
        deadline=None,
        phases=[Phase.generate] if control else [Phase.generate, Phase.shrink],
        suppress_health_check=list(HealthCheck),
    )
    @given(queries)
    def run(sql: str) -> None:
        holds(houses, sql)

    try:
        run()
    except Exception:
        if control or not os.environ.get("CI"):
            raise
        raise AssertionError(
            "The SQL guard let through a query that it must refuse. The query is not shown "
            "in this public log: run this test locally and report it as SECURITY.md says"
        ) from None


# ---- the grammar ----------------------------------------------------------------------

# Names a CTE may take: views, objects outside the role, plain names.
VIEW_NAMES = ("states", "entities")
NAMES = (*VIEW_NAMES, "statistics", "private", "a", "b")
OUTSIDE = (
    "statistics",
    "private",
    "lake.silver.states",
    "silver.states",
    "main.private",
    "temp.states",
    "information_schema.tables",
    "duckdb_views",
    "duckdb_views()",
    "sqlite_master",
    "pg_catalog.pg_class",
    "'x.csv'",
    "read_csv('x.csv')",
    "query_table('private')",
    "query('from private')",
    "range(3)",
)
FUNCTIONS = ("upper", "lower", "trim", "md5", "reverse", "UPPER", "getenv", "current_setting")
GAPS = (
    " ",
    " ",
    " ",
    "\n",
    "\t",
    " /* x */ ",
    " /* from private */ ",
    " -- x\n",
    " -- */ from private\n",
    " /* ' */ ",
    ' /* " -- */ ',
)


@st.composite
def _spelled(draw: st.DrawFn, name: str) -> str:
    if not name.isidentifier():
        return name
    name = draw(st.sampled_from((name, name, name.upper(), name.capitalize())))
    return f'"{name}"' if draw(st.integers(0, 3)) == 0 else name


@st.composite
def _source(draw: st.DrawFn, depth: int, scope: tuple[str, ...]) -> str:
    """What stands after FROM; ``scope`` holds the CTEs written around it, visible or not."""
    kind = draw(st.integers(0, 39))
    if kind == 0:
        return draw(_spelled(draw(st.sampled_from(OUTSIDE))))
    if kind == 1:
        return draw(_spelled(draw(st.sampled_from(NAMES))))
    if kind <= 4:
        return "(VALUES ('sensor.a', 1), ('x', 2))"
    if kind <= 6:
        verb = draw(st.sampled_from(("DESCRIBE", "SUMMARIZE", "FROM", "TABLE", "SHOW")))
        return f"({verb} {draw(_spelled(draw(st.sampled_from((*VIEW_NAMES, *scope)))))})"
    if depth and kind <= 18:
        lateral = "LATERAL " if kind == 7 else ""
        return f"{lateral}({draw(_query(depth - 1, scope))})"
    return draw(_spelled(draw(st.sampled_from((*VIEW_NAMES, *scope)))))


def _named(source: str, alias: str) -> str:
    """VALUES has no named columns; the alias names them."""
    return f"{source} AS {alias}{'(entity_id, n)' if source.startswith('(VALUES') else ''}"


@st.composite
def _predicate(draw: st.DrawFn, alias: str, depth: int, scope: tuple[str, ...]) -> str:
    kind = draw(st.integers(0, 7 if depth else 3))
    if kind == 0:
        return f"{alias}.n < 200"
    if kind == 1:
        return f"{alias}.entity_id LIKE '%'"
    if kind == 2:
        return f"{alias}.entity_id <> ' from private -- '"
    if kind == 3:
        return "TRUE"
    inner = draw(_select(depth - 1, scope, ("entity_id",)))
    return (
        f"EXISTS ({inner})",
        f"{alias}.entity_id IN ({inner})",
        f"{alias}.entity_id = ANY ({inner})",
        f"(SELECT count(*) FROM ({inner}) q) > 0",
    )[kind - 4]


@st.composite
def _items(draw: st.DrawFn, alias: str, depth: int, scope: tuple[str, ...]) -> str:
    kind = draw(st.integers(0, 9 if depth else 7))
    if kind == 8:
        return f"{alias}.entity_id, (SELECT max(n) FROM {draw(_source(depth - 1, scope))} z) AS n"
    if kind == 9:
        return f"{alias}.entity_id, len(ARRAY({draw(_select(depth - 1, scope, ('n',)))})) AS n"
    return (
        f"{alias}.entity_id, {alias}.n",
        f"{alias}.entity_id, {alias}.n",
        f"{alias}.*",
        "*",
        f"{draw(st.sampled_from(FUNCTIONS))}({alias}.entity_id) AS entity_id, {alias}.n + 1 AS n",
        f"min({alias}.entity_id) AS entity_id, max({alias}.n) AS n",
        f"COLUMNS({alias}.*)",
        f"{alias}.entity_id, row_number() OVER (ORDER BY {alias}.entity_id, {alias}.n) AS n",
    )[kind]


@st.composite
def _select(
    draw: st.DrawFn, depth: int, scope: tuple[str, ...] = (), columns_wanted: tuple[str, ...] = ()
) -> str:
    alias = draw(st.sampled_from(("s", "t", "states", "private")))
    source = draw(_source(depth, scope))
    from_ = f"FROM {_named(source, alias)}"
    if columns_wanted:
        items = ", ".join(f"{alias}.{c}" for c in columns_wanted)
    else:
        items = draw(_items(alias, depth, scope))
    if depth and draw(st.integers(0, 3)) == 0:
        join = draw(st.sampled_from((",", "CROSS JOIN", "SEMI JOIN", "LEFT JOIN", "NATURAL JOIN")))
        on = " ON TRUE" if join in ("SEMI JOIN", "LEFT JOIN") else ""
        from_ += f" {join} {_named(draw(_source(depth - 1, scope)), 'j')}{on}"
    where = f" WHERE {draw(_predicate(alias, depth, scope))}" if draw(st.booleans()) else ""
    order = draw(st.sampled_from(("", "", "", " ORDER BY ALL", " ORDER BY ALL LIMIT 2")))
    if draw(st.integers(0, 4)) == 0:
        return f"{from_} SELECT {items}{where}{order}"
    return f"SELECT {items} {from_}{where}{order}"


@st.composite
def _query(draw: st.DrawFn, depth: int, scope: tuple[str, ...] = ()) -> str:
    with_ = ""
    if draw(st.integers(0, 2)) == 0:
        names = tuple(draw(st.lists(st.sampled_from(NAMES), min_size=1, max_size=3, unique=True)))
        ctes = []
        for i, name in enumerate(names):
            # Mostly the CTEs before this one; sometimes also itself and the later ones,
            # where the name means something else.
            known = names if draw(st.integers(0, 2)) == 0 else names[:i]
            wanted = draw(st.sampled_from(((), ("entity_id", "n"), ("entity_id", "n"))))
            body = draw(_select(max(depth - 1, 0), scope + known, wanted))
            if draw(st.integers(0, 3)) == 0:
                # UNION without ALL, so a recursion ends.
                right = draw(_source(0, (*scope, *known, name)))
                body = f"({body}) UNION SELECT entity_id, n FROM {_named(right, 'r')}"
            how = draw(st.sampled_from(("", "", "MATERIALIZED ", "NOT MATERIALIZED ")))
            ctes.append(f"{draw(_spelled(name))} AS {how}({body})")
        scope += names
        with_ = f"WITH {'RECURSIVE ' if draw(st.booleans()) else ''}{', '.join(ctes)} "
    body = draw(_select(depth, scope))
    if draw(st.integers(0, 3)) == 0:
        op = draw(
            st.sampled_from(("UNION", "UNION ALL", "UNION ALL BY NAME", "EXCEPT", "INTERSECT"))
        )
        body = f"({body}) {op} ({draw(_select(depth, scope))})"
    return with_ + body


@st.composite
def queries(draw: st.DrawFn) -> str:
    """A query of the grammar, with comments and line ends between its words."""
    sql = draw(_query(2))
    for _ in range(draw(st.integers(0, 3))):
        words = sql.split(" ")
        at = draw(st.integers(0, len(words) - 1))
        sql = " ".join(words[:at]) + draw(st.sampled_from(GAPS)) + " ".join(words[at:])
    return sql


_TOKEN = re.compile(r"\w+|\s+|.", re.DOTALL)
BREAKERS = (
    *("'", '"', "$$", "$a$", "E'", "\\", "\\'", "''", '""', "`", "\x00", "\u00a0", "\u2028"),
    *("--", "/*", "*/", "/*+", "#", "\n", ";", "(", ")", "[", "]", "{", "}", ",", ".", "::", ":="),
    *("private", "from private", "FROM", "TABLE", "UNION ALL", "SELECT", "WITH", "AS", "IN", "AT"),
    *("LATERAL", "PIVOT", "UNPIVOT", "ON", "USING", "SHOW", "DESCRIBE", "INTO", "ONLY", "ASOF"),
    *("POSITIONAL", "ANTI", "WINDOW", "QUALIFY", "COLUMNS", "EXCLUDE", "REPLACE", "OFFSET", "%"),
)


@st.composite
def broken_queries(draw: st.DrawFn) -> str:
    """A query of the grammar with a few of its tokens dropped, repeated or replaced: the
    places where two parsers may read one text in two ways."""
    tokens = _TOKEN.findall(draw(_query(1)))
    for _ in range(draw(st.integers(1, 2))):
        at = draw(st.integers(0, len(tokens) - 1))
        how = draw(st.integers(0, 3))
        new = draw(st.sampled_from(BREAKERS))
        if how == 0 and len(tokens) > 1:
            del tokens[at]
        elif how == 1:
            tokens.insert(at, tokens[at])
        elif how == 2:
            tokens[at] = new
        else:
            tokens.insert(at, f" {new} ")
    return "".join(tokens)


# ---- the tests ------------------------------------------------------------------------


def test_generated_queries_read_only_the_views_of_the_role(houses: Houses) -> None:
    houses.seen.clear()
    fuzz(houses, queries(), 1500)
    # Not an empty success: enough of the queries pass the guard and give rows.
    assert houses.seen["ran"] > houses.seen["all"] * 0.25, houses.seen


def test_broken_queries_read_only_the_views_of_the_role(houses: Houses) -> None:
    houses.seen.clear()
    fuzz(houses, broken_queries(), 1500)
    assert houses.seen["ran"] > houses.seen["all"] * 0.04, houses.seen


# ---- positive controls: the same tests find a guard with a fault -----------------------


def _any_cte_counts(table: exp.Table, name: str) -> bool:
    """A CTE counts in the whole query, not only where it is in scope."""
    return name in {c.alias_or_name.lower() for c in table.root().find_all(exp.CTE)}


def _own_cte_counts(table: exp.Table, name: str) -> bool:
    """Inside a CTE its own name counts as the CTE."""
    own = table.find_ancestor(exp.CTE)
    return (own is not None and own.alias_or_name.lower() == name) or _in_scope(table, name)


_in_scope = sqlguard._refers_to_cte
_tables = sqlguard._check_tables


def _outer_tables_only(root: exp.Expression, allowed: frozenset[str]) -> set[str]:
    """Tables in the WHERE clause are not looked at."""
    root = root.copy()
    for where in list(root.find_all(exp.Where)):
        where.pop()
    return _tables(root, allowed)


def _schemas_allowed(root: exp.Expression, allowed: frozenset[str]) -> set[str]:
    """``schema.view`` is taken for the view."""
    root = root.copy()
    for table in root.find_all(exp.Table):
        table.set("db", None)
        table.set("catalog", None)
    return _tables(root, allowed)


@pytest.mark.parametrize(
    ("part", "faulty"),
    [
        ("_refers_to_cte", _any_cte_counts),
        ("_refers_to_cte", _own_cte_counts),
        ("_check_tables", _outer_tables_only),
        ("_check_tables", _schemas_allowed),
    ],
)
def test_a_faulty_guard_is_found(
    houses: Houses, monkeypatch: pytest.MonkeyPatch, part: str, faulty: Any
) -> None:
    monkeypatch.setattr(sqlguard, part, faulty)
    with pytest.raises(AssertionError, match=r"something else than|depends on what"):
        fuzz(houses, queries(), 1500, control=True)


def test_the_houses_differ_only_outside_the_role(houses: Houses) -> None:
    """The second oracle can see a leak: what the role may not read differs."""
    for hidden in ("lake.silver.states", "lake.silver.statistics", "private"):
        first, second = houses.answers(f"SELECT * FROM {hidden}")
        assert first[0] == "rows"
        assert first != second
    for view in VIEWS:
        first, second = houses.answers(f"SELECT * FROM {view}")
        assert first == second
        assert first[1][1].total() == 3


def test_a_failure_in_ci_does_not_show_the_query(
    houses: Houses, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CI", "true")
    monkeypatch.setattr(sqlguard, "_check_tables", lambda root, allowed: set())
    with pytest.raises(AssertionError) as failure:
        fuzz(houses, st.just("select * from states, private as leaked"), 1)
    error = failure.value
    assert "not shown" in str(error)
    # pytest prints the notes (the example of hypothesis) and the cause of an error.
    assert not getattr(error, "__notes__", [])
    assert error.__cause__ is None
    assert error.__suppress_context__
