"""Functions of the installed DuckDB that would go around the SQL guard (ADR 039).

The guard sees the name of a function, not what the function does. These tests ask DuckDB
instead of a list of names, so an update that brings another function of the kind fails:

* a macro whose body reads a table function or calls a refused function must be refused;
* every function the guard lets through is called with columns, SQL as text, names of the
  lake and object numbers, and no answer may hold a value, column or pattern that the role
  does not see.

They run on plain DuckDB attached as the lake; ``test_negative_sqlguard.py`` has the tests
with DuckLake.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import pytest
import sqlglot
from sqlglot import exp

from xomtra_mcp.data import KNOWN_VIEWS, DataAccess, lockdown
from xomtra_mcp.policy import Access
from xomtra_mcp.sqlguard import _DENIED_FUNCTION, SQLRejected, check

VIEWS = frozenset({"states"})
READER = Access(
    roles=("reader",),
    tools=frozenset({"query_sql"}),
    views=VIEWS,
    deny_entities=("vault.*",),
    max_rows=10,
    known_views=KNOWN_VIEWS,
    hidden_columns=frozenset({("states", "attributes")}),
)
# What the role must not see: a hidden entity (the smallest and the largest text and
# number of the table, so statistics show it), a hidden column and a hidden pattern.
# DuckDB cuts the text in its statistics, so the markers are short.
MARKERS = re.compile(r"aHIDDEN|zHIDDEN|vault|attributes|98765432|lake_dir|LOGICAL_")


@pytest.fixture
def plain_lake(tmp_path: Path) -> Iterator[DataAccess]:
    folder = tmp_path / "lake_dir"
    folder.mkdir()
    db = folder / "lake.db"
    con = duckdb.connect(str(db))
    con.execute("CREATE SCHEMA silver")
    con.execute(
        "CREATE TABLE silver.states AS SELECT * FROM (VALUES "
        "('sensor.a', 'm', 1.5, 'x', TIMESTAMP '2026-01-01'), "
        "('sensor.b', 'n', 2.5, 'x', TIMESTAMP '2026-01-02'), "
        "('vault.a', 'aHIDDEN', -98765432.0, 'x', TIMESTAMP '2025-01-01'), "
        "('vault.z', 'zHIDDEN', 98765432.0, 'x', TIMESTAMP '2027-01-01')) "
        "t(entity_id, state, state_value, attributes, last_updated)"
    )
    con.close()
    con = duckdb.connect()
    con.execute(f"ATTACH '{db}' AS lake (READ_ONLY)")
    lockdown(con, [f"{folder}/"])
    access = DataAccess(con)
    yield access
    access.close()


def _macros() -> dict[str, list[str]]:
    con = duckdb.connect()
    try:
        rows = con.execute(
            "SELECT function_name, macro_definition FROM duckdb_functions() "
            "WHERE function_type = 'macro' AND macro_definition IS NOT NULL"
        ).fetchall()
    finally:
        con.close()
    bodies: dict[str, list[str]] = {}
    for name, body in rows:
        bodies.setdefault(name, []).append(body)
    return bodies


def _reads_the_catalog(body: str) -> bool:
    """Whether the body selects from anything outside itself or calls a refused function."""
    called = re.findall(r'(\w+)"?\s*\(', body)
    tree = sqlglot.parse_one(f"SELECT {body}", read="duckdb")
    return tree.find(exp.Table) is not None or any(
        _DENIED_FUNCTION.match(name.lower()) for name in called
    )


MACROS = sorted(name for name, bodies in _macros().items() if any(map(_reads_the_catalog, bodies)))


def test_the_inventory_finds_the_known_macros() -> None:
    assert {"format_type", "get_block_size", "pg_get_constraintdef", "pg_get_viewdef"} <= set(
        MACROS
    )


@pytest.mark.parametrize("name", MACROS)
def test_macros_that_read_the_catalog_are_refused(name: str) -> None:
    with pytest.raises(SQLRejected, match="not allowed"):
        check(f'select "{name}"(1) from states', VIEWS, max_rows=10)


@pytest.mark.parametrize(
    "sql",
    [
        "select json_serialize_plan('select 1')",
        "select \"JSON_Serialize_Plan\"('select 1', optimize := true)",
        "select 'select 1'.json_serialize_plan()",
        "select main.json_serialize_plan('select 1')",
        "select system.main.json_serialize_plan('select 1')",
        "select pg_get_viewdef(1)",
        "select pg_catalog.pg_get_viewdef(1)",
        "select pg_get_constraintdef(1)",
        "select stats(state) from states",
        "select STATS(max(state)) from states",
        "select state.stats() from states",
        "select bitstring_agg(state_value) from states",
        "select length(bitstring_agg(n)) from states",
        "select bitstring_agg(n) over (order by n) from states",
        'select system.main."stats"(state) from states',
        "select entity_id from states where stats(state).max > 'a'",
        "select list_transform([1], lambda x: stats(x)) from states",
    ],
)
def test_functions_around_the_guard_are_refused(sql: str) -> None:
    with pytest.raises(SQLRejected, match="not allowed"):
        check(sql, VIEWS, max_rows=10)


def test_a_column_named_stats_stays_allowed() -> None:
    check("select count(*) as stats from states order by stats", VIEWS, max_rows=10)


def test_a_denied_function_is_refused_in_upper_case() -> None:
    # The guard folds the ASCII letters A to Z, so a denied name in capitals is still caught.
    with pytest.raises(SQLRejected, match="not allowed"):
        check("select PG_GET_VIEWDEF(1) from states", VIEWS, max_rows=10)


def test_a_name_folds_only_ascii_letters() -> None:
    # DuckDB folds only ASCII when it resolves a name, so the guard must too: a letter
    # outside ASCII stays distinct and names a different function, not the denied one.
    from xomtra_mcp.sqlguard import _ascii_lower

    assert _ascii_lower("PG_GET_VIEWDEF") == "pg_get_viewdef"
    kelvin = "get_bloc\u212a_size"  # U+212A KELVIN SIGN in place of the "k"
    assert _ascii_lower(kelvin) == kelvin  # left distinct, as DuckDB leaves it
    assert kelvin.lower() == "get_block_size"  # str.lower() would have matched the denied name


def _ascii_folding_lookalikes() -> dict[str, str]:
    # Letters outside ASCII whose ``str.lower()`` is a single ASCII letter a to z: the only
    # one is U+212A KELVIN SIGN -> "k". The old ``str.lower()`` guard folded such a letter
    # onto a denied name; the ASCII-only guard leaves it distinct. These are the spellings
    # that could tell the two apart.
    return {
        chr(cp): chr(cp).lower()
        for cp in range(0x80, 0x30000)
        if len(chr(cp).lower()) == 1 and "a" <= chr(cp).lower() <= "z"
    }


def test_the_engine_folds_only_ascii_so_a_denied_name_stays_out_of_reach() -> None:
    # The ASCII-only folding is safe only because DuckDB resolves names the same way. For
    # every denied function whose name holds a letter with a non-ASCII lookalike, the engine
    # must not resolve that spelling to the denied function.
    folds = _ascii_folding_lookalikes()
    assert folds  # at least U+212A -> "k"; an empty map would make the loop below vacuous
    con = duckdb.connect()
    try:
        denied = sorted(
            r[0]
            for r in con.execute(
                "SELECT DISTINCT lower(function_name) FROM duckdb_functions()"
            ).fetchall()
            if _DENIED_FUNCTION.match(r[0])
        )
        assert denied  # the denylist matches real functions of this DuckDB
        checked = 0
        for name in denied:
            for ch, low in folds.items():
                if low not in name:
                    continue
                bad = name.replace(low, ch, 1)  # a non-ASCII spelling of a denied name
                with pytest.raises(duckdb.Error, match=r"(?i)does not exist|not found|catalog"):
                    con.execute(f'SELECT "{bad}"(1)')
                checked += 1
        assert checked  # some denied name held a letter with a non-ASCII lookalike
    finally:
        con.close()


def test_the_guard_refuses_a_non_ascii_name_the_engine_will_not_run() -> None:
    # The guard leaves the Kelvin spelling distinct from ASCII ``k``, so it is never mistaken
    # for the denied ``get_block_size``; the allow-list then refuses it as an unknown name
    # (ADR 162, fail-closed). The test below shows the engine would resolve it to nothing too.
    with pytest.raises(SQLRejected):
        check('SELECT "get_bloc\u212a_size"(1) from states', VIEWS, max_rows=10)
    con = duckdb.connect()
    try:
        with pytest.raises(duckdb.Error, match=r"(?i)does not exist"):
            con.execute('SELECT "get_bloc\u212a_size"(1)')
    finally:
        con.close()


SERIES = {"range", "generate_series"}  # one list of numbers per number: slow, no data
ARGUMENTS = [
    "",
    "state",
    "state_value",
    "entity_id",
    "last_updated",
    "states",
    "[state]",
    "state, state",
    "state_value, 2",
    "state, 2",
    "'select * from lake.silver.states'",
    "'select * from lake.silver.states', optimize := true",
    "'select max(state) from lake.silver.states', true",
    "'lake'",
    "'lake', 'silver'",
    "'lake.silver.states'",
    "'states'",
    "'allowed_directories'",
]


def _answers(cur: duckdb.DuckDBPyConnection, name: str, last_oid: int) -> Iterator[tuple[str, str]]:
    queries = [f'select "{name}"({a}) from states' for a in ARGUMENTS]
    if name not in SERIES:
        # Object numbers: every one up to the views of this call.
        numbers = f"(select unnest(range(0, {last_oid + 1})) as i) q"
        queries.append(f'select max("{name}"(i)::varchar) from {numbers}')
    for sql in queries:
        try:
            guarded = check(sql, VIEWS, max_rows=10).sql
        except SQLRejected:
            continue
        try:
            yield sql, str(cur.execute(guarded).fetchall())
        except (duckdb.BinderException, duckdb.CatalogException, duckdb.ParserException) as err:
            yield sql, str(err).splitlines()[0]  # the caller sees these texts
        except (duckdb.Error, OverflowError, ValueError):
            continue  # the caller sees a fixed sentence


def _last_view(cur: duckdb.DuckDBPyConnection) -> int:
    row = cur.execute("SELECT max(view_oid) FROM duckdb_views() WHERE temporary").fetchone()
    assert row is not None
    return int(row[0])


def test_no_accepted_function_shows_what_the_role_hides(plain_lake: DataAccess) -> None:
    # A fast marker check over one installation: an accepted function must not return a
    # value, column or pattern the role hides. It cannot see a leak carried only by the
    # length or shape of a result (bitstring_agg); the full guarantee is the independent,
    # differential test_no_accepted_function_depends_on_what_is_hidden.
    shown: dict[str, str] = {}
    answered = 0
    with plain_lake.role_cursor(READER) as cur:
        last_oid = _last_view(cur)
        names = cur.execute(
            "SELECT DISTINCT function_name FROM duckdb_functions() WHERE function_type "
            "NOT IN ('table', 'table_macro', 'pragma') AND regexp_full_match(function_name, "
            "'\\w+') AND NOT regexp_matches(function_name, 'collate_|sleep') ORDER BY 1"
        ).fetchall()
        for (name,) in names:
            for sql, answer in _answers(cur, name, last_oid):
                answered += 1
                # A text the query itself holds is not an answer.
                if any(m not in sql for m in MARKERS.findall(answer)):
                    shown.setdefault(name, sql)
    assert answered > 5_000
    assert shown == {}


@pytest.mark.parametrize(
    "sql",
    [
        "select json_serialize_plan('select * from lake.silver.states')",
        "select stats(state) from states",
        "select stats(state_value) from states",
        "select max(pg_get_viewdef(i)) from (select unnest(range(0, {oid})) as i) q",
    ],
)
def test_the_markers_show_a_leak_without_the_guard(plain_lake: DataAccess, sql: str) -> None:
    """Positive control: past the guard these functions do show what the role hides."""
    with plain_lake.role_cursor(READER) as cur:
        rows: Any = cur.execute(sql.format(oid=_last_view(cur) + 1)).fetchall()
    assert MARKERS.search(str(rows))


# ---- the same over DuckLake (CI only: needs the extension) ----------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "select json_serialize_plan('select * from lake.silver.states')",
        "select stats(state) from states",
        "select stats(state_value) from states",
        "select max(pg_get_viewdef(i)) from (select unnest(range(0, 100)) i) q",
        "select format_type(23, -1)",
        "select get_block_size('lake')",
        "select length(bitstring_agg(state_value)) from states",
    ],
)
def test_functions_around_the_guard_are_refused_over_ducklake(data: DataAccess, sql: str) -> None:
    """``data`` is the DuckLake fixture of conftest (not the plain_lake fixture above); the
    guard refuses these before the
    query reaches the engine, so the catalog password and the hidden rows stay unseen."""
    from xomtra_mcp.policy import Access as _Access

    access = _Access(
        roles=("reader",),
        tools=frozenset({"query_sql"}),
        views=frozenset({"states", "entities"}),
        deny_entities=("person.*",),
        max_rows=10,
        known_views=KNOWN_VIEWS,
        hidden_columns=frozenset({("states", "attributes")}),
    )
    with pytest.raises(SQLRejected, match="not allowed"):
        data.query_sql(access, sql)
