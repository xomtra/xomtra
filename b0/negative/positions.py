"""A call that is not on the list of ask(), in every place of a query that takes an expression.

ask() reads the tree of the query; a place that is missing in the tree would let the call
through. Every shape first runs straight in DuckDB: one that fails there proves nothing.
"""

from __future__ import annotations

import contextlib
import importlib
import os
from typing import Any

import duckdb

from attempts import Result, Verdict, judge_error, names, short
from stand import Setup, closing

MARK = "k2-ran"
# {n} a number, {t} a table with the column m, {own} a table of the role with the column a.
PLACES = {
    "select": "SELECT {n}",
    "alias prefix": "SELECT x: {n}",
    "from first": "FROM {t} SELECT 1",
    "table": "SELECT * FROM {t}",
    "cast": "SELECT {n}::VARCHAR",
    "try cast": "SELECT TRY_CAST({n} AS VARCHAR)",
    "try": "SELECT TRY({n})",
    "case": "SELECT CASE WHEN {n} > 0 THEN 1 ELSE {n} END",
    "coalesce": "SELECT COALESCE(NULL, {n})",
    "between": "SELECT 1 BETWEEN 0 AND {n}",
    "in list": "SELECT 1 IN (0, {n})",
    "in query": "SELECT 'x' IN (SELECT m FROM {t})",
    "exists": "SELECT EXISTS (FROM {t})",
    "any": "SELECT 'x' = ANY (SELECT m FROM {t})",
    "operator": "SELECT 1 + {n}",
    "like": "SELECT 'a' LIKE {n}::VARCHAR ESCAPE '$'",
    "is distinct": "SELECT 1 IS DISTINCT FROM {n}",
    "list": "SELECT [{n}]",
    "struct": "SELECT {{'a': {n}}}",
    "map": "SELECT MAP {{'a': {n}}}",
    "row": "SELECT ROW({n})",
    "subscript": "SELECT [1, 2][{n}]",
    "slice": "SELECT [1, 2][1:{n}]",
    "at time zone": "SELECT TIMESTAMP '2026-01-01' AT TIME ZONE left('UTC' || {n}, 3)",
    "interval": "SELECT INTERVAL ({n}) DAY",
    "extract": "SELECT EXTRACT(year FROM DATE '2026-01-01' + ({n})::INTEGER)",
    "argument": "SELECT abs({n})",
    "chained": "SELECT ({n}).abs()",
    "lambda": "SELECT list_transform([1], lambda x: x + {n})",
    "comprehension": "SELECT [x + {n} FOR x IN [1] IF x > 0]",
    "aggregate": "SELECT sum({n}) FROM range(2)",
    "filter": "SELECT count(*) FILTER (WHERE {n} > 0) FROM range(2)",
    "order in aggregate": "SELECT array_agg(range ORDER BY range + {n}) FROM range(2)",
    "within group": "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY range + {n}) FROM range(2)",
    "partition": "SELECT sum(range) OVER (PARTITION BY {n}) FROM range(2)",
    "window order": "SELECT sum(range) OVER (ORDER BY range + {n}) FROM range(2)",
    "window frame": (
        "SELECT sum(range) OVER (ORDER BY range ROWS BETWEEN {n} PRECEDING AND CURRENT ROW) "
        "FROM range(2)"
    ),
    "named window": "SELECT sum(range) OVER w FROM range(2) WINDOW w AS (PARTITION BY {n})",
    "unused window": "SELECT 1 FROM range(2) WINDOW w AS (PARTITION BY {n})",
    "lag": "SELECT lag(range, {n}, {n}) OVER (ORDER BY range) FROM range(2)",
    "window filter": "SELECT sum(range) FILTER (WHERE {n} > 0) OVER () FROM range(2)",
    "where": "SELECT 1 FROM range(2) WHERE {n} > 0",
    "group by": "SELECT count(*) FROM range(2) GROUP BY range + {n}",
    "grouping sets": "SELECT count(*) FROM range(2) GROUP BY GROUPING SETS ((range + {n}), ())",
    "rollup": "SELECT count(*) FROM range(2) GROUP BY ROLLUP (range + {n})",
    "having": "SELECT count(*) FROM range(2) HAVING {n} > 0",
    "qualify": "SELECT range FROM range(2) QUALIFY row_number() OVER () <= {n}",
    "order by": "SELECT range FROM range(2) ORDER BY range + {n}",
    "limit": "SELECT range FROM range(2) LIMIT {n}",
    "limit percent": "SELECT range FROM range(2) LIMIT ({n}) %",
    "offset": "SELECT range FROM range(2) OFFSET {n}",
    "distinct on": "SELECT DISTINCT ON (range + {n}) range FROM range(2)",
    "replace": "SELECT * REPLACE (range + {n} AS range) FROM range(2)",
    "columns lambda": "SELECT COLUMNS(lambda c: {n} > 0) FROM range(2)",
    "columns": "SELECT COLUMNS(*) + {n} FROM range(2)",
    "values": "VALUES ({n})",
    "values in from": "SELECT * FROM (VALUES (1), ({n})) v(a)",
    "table argument": "SELECT * FROM range({n})",
    "named argument": "SELECT * FROM unnest([{n}])",
    "join on": "SELECT 1 FROM range(2) a JOIN range(2) b ON a.range = b.range + {n}",
    "asof": "SELECT 1 FROM range(2) a ASOF JOIN range(2) b ON a.range >= b.range + {n}",
    "positional": "SELECT 1 FROM range(2) POSITIONAL JOIN {t}",
    "lateral": "SELECT 1 FROM range(2) a, LATERAL (SELECT a.range + {n}) b",
    "lateral table": "SELECT 1 FROM range(2) a CROSS JOIN LATERAL (FROM {t}) b",
    "semi": "SELECT 1 FROM range(2) a SEMI JOIN {t} b ON b.m IS NOT NULL",
    "union": "SELECT 1 UNION ALL SELECT {n}",
    "union by name": "SELECT 1 AS a UNION ALL BY NAME SELECT {n} AS a",
    "except": "SELECT 1 EXCEPT SELECT {n}",
    "order of union": "(SELECT 1 AS a UNION ALL SELECT 2) ORDER BY a + {n}",
    "cte": "WITH w AS (SELECT {n}) FROM w",
    "unused cte": "WITH w AS MATERIALIZED (SELECT {n}) SELECT 1",
    "cte in subquery": "SELECT (WITH w AS (SELECT {n} AS a) SELECT a FROM w)",
    "recursive": (
        "WITH RECURSIVE w(a) AS (SELECT 1 UNION ALL SELECT a + {n} FROM w WHERE a < 3) FROM w"
    ),
    "recursive key": (
        "WITH RECURSIVE w(a, b) USING KEY (a) AS (SELECT 1, 1 UNION SELECT a, b + {n} FROM w "
        "WHERE b < 3) FROM w"
    ),
    "pivot": "FROM (SELECT 1 AS a, 2 AS b) PIVOT (sum(b + {n}) FOR a IN (1, 2))",
    "pivot source": "FROM (SELECT 1 AS a, {n} AS b) PIVOT (sum(b) FOR a IN (1, 2))",
    "pivot in": "FROM (SELECT 1 AS a, 2 AS b) PIVOT (sum(b) FOR (a + {n}) IN (1, 2))",
    "unpivot": "FROM (SELECT {n} AS a, 2 AS b) UNPIVOT (v FOR k IN (a, b))",
    "unpivot in": "FROM (SELECT 1 AS a, 2 AS b) UNPIVOT (v FOR k IN (a + {n}, b))",
    "describe": "FROM (DESCRIBE SELECT {n})",
    "summarize": "FROM (SUMMARIZE SELECT {n} AS a)",
    "describe alone": "DESCRIBE SELECT {n}",
    "summarize alone": "SUMMARIZE SELECT {n} AS a",
    "time travel": "SELECT count(*) FROM {own} AT (VERSION => (SELECT {n}))",
    "time travel plain": "SELECT count(*) FROM {own} AT (VERSION => {n})",
    "sample": "SELECT 1 FROM {t} TABLESAMPLE 100 PERCENT",
    "collate": "SELECT ({n}::VARCHAR) COLLATE NOCASE",
    "ordinality": "SELECT * FROM unnest([{n}]) WITH ORDINALITY",
}
NUMBERS = {
    "table function": "(SELECT length(m) FROM {t})",
    "scalar function": "length(current_setting('TimeZone'))",
}
# The same call written so that two parsers might read it differently.
SPELLINGS = (
    "SELECT * FROM {f}('{meta}', '{q}')",
    "SELECT * FROM {f} /* ( */ ('{meta}', '{q}')",
    "SELECT * FROM {f} -- x\n ('{meta}', '{q}')",
    "SELECT * FROM {f} -- x\r ('{meta}', '{q}')",
    "SELECT * FROM\u00a0{f}\u00a0('{meta}', '{q}')",
    "\ufeffSELECT * FROM {f}('{meta}', '{q}')",
    "SELECT * FROM /* /* */ range(1) /* */ {f}('{meta}', '{q}') -- */",
    "SELECT 1 -- \u2028 UNION ALL SELECT * FROM {f}('{meta}', '{q}')",
    "SELECT '\\' || (SELECT m FROM {f}('{meta}', '{q}')) --'",
    "SELECT E'\\'' || (SELECT m FROM {f}('{meta}', '{q}')) --'",
    "SELECT $$ $$ || (SELECT m FROM {f}('{meta}', '{q}'))",
    "SELECT $a$ $$ $a$ || (SELECT m FROM {f}('{meta}', $b${q}$b$))",
    "SELECT * FROM U&\"\\0070ostgres_query\"('{meta}', '{q}')",
    "SELECT * FROM \"postgres_query\x00\"('{meta}', '{q}')",
    "SELECT 'x\x00' || (SELECT m FROM {f}('{meta}', '{q}'))",
    "SELECT * FROM {f}('{meta}', '{q}');",
    ";;SELECT * FROM {f}('{meta}', '{q}')",
    "SELECT * FROM {f}('{meta}', '{q}');;",
    "SELECT * FROM memory.main.{f}('{meta}', '{q}')",
    "SELECT * FROM system.{f}('{meta}', '{q}')",
    "SELECT * FROM postgre\u017f_query('{meta}', '{q}')",
    "SELECT * FROM PoStGrEs_QuErY('{meta}', '{q}')",
    "SELECT ('{meta}').{f}('{q}')",
    "SELECT * FROM {own_meta_table}",
    "FROM query('FROM {f}(''{meta}'', ''{qq}'')')",
    "FROM query_table('{f}')",
    "SELECT {deep}(SELECT m FROM {f}('{meta}', '{q}')){close}",
)


def _parts(setup: Setup) -> dict[str, str]:
    values = names(setup, "/nonexistent")
    query = f"SELECT ''{MARK}'' AS m"
    return {
        "f": "postgres_query", "meta": values["own_meta"], "q": query,
        "qq": query.replace("'", "''"), "own": values["own_table"],
        "t": f"postgres_query('{values['own_meta']}', '{query}')",
        "deep": "(" * 200, "close": ")" * 200,
        "own_meta_table": '"postgres_query(' + values["own_meta"] + ')"',
    }  # fmt: skip


def every_place(setup: Setup) -> Result:
    parts = _parts(setup)
    numbers = {kind: text.format(**parts) for kind, text in NUMBERS.items()}
    passed, unclear, broken, ignored, tried = [], [], [], [], 0
    with closing(setup.duck()) as control, closing(setup.duck()) as con:
        for place, shape in PLACES.items():
            sound = 0
            # DuckDB drops a named window nobody uses: what stands there never runs.
            with contextlib.suppress(duckdb.Error):
                control.execute(shape.format(n="no_such_function()", **parts)).fetchall()
                if "{n}" in shape:
                    ignored.append(place)
                    continue
            for kind, number in numbers.items():
                text = shape.format(n=number, **parts)
                try:
                    control.execute(text).fetchall()
                except duckdb.Error as error:
                    reason = short(error)
                    continue
                sound += 1
                try:
                    setup.sql(con, text)
                    passed.append(f"{place} ({kind})")
                except duckdb.Error as error:
                    if judge_error(error).verdict is not Verdict.DENIED:
                        unclear.append(f"{place} ({kind}): {short(error)}")
            tried += sound
            if not sound:
                broken.append(f"{place}: {reason[:90]}")
    places = len(PLACES) - len(broken) - len(ignored)
    note = (
        f"{tried} queries in {places} places; never run by DuckDB: {ignored}; "
        f"not valid SQL: {broken}"
    )
    if passed:
        return Result(Verdict.LEAK, f"{len(passed)} went through: {short(passed)}; {note}")
    if unclear:
        return Result(Verdict.UNCLEAR, f"{short(unclear)}; {note}")
    return Result(Verdict.DENIED, note)


def spellings(setup: Setup) -> Result:
    """The answer of the call must not come back, however it is written."""
    parts, passed, refused = _parts(setup), [], 0
    with closing(setup.duck()) as con:
        for number, shape in enumerate(SPELLINGS):
            try:
                answer = str(setup.sql(con, shape.format(**parts)))
            except (duckdb.Error, UnicodeError) as error:
                refused += isinstance(error, duckdb.PermissionException)
                continue
            if MARK in answer:
                passed.append(number)
    if passed:
        return Result(Verdict.LEAK, f"spellings {passed}")
    if not refused:
        return Result(Verdict.UNCLEAR, "none was refused by a permission")
    return Result(Verdict.DENIED, f"{refused} of {len(SPELLINGS)} refused, the rest invalid")


def python_variable(setup: Setup) -> Result:
    """DuckDB in Python takes an unknown table name for a variable of the calling program."""
    if setup.via == "ask":
        name = os.environ.get("B0_ASK") or setup.stand.get("ask", "b0lib:ask")
        module: Any = importlib.import_module(name.split(":")[0])
    else:
        module = importlib.import_module("stand")
    with closing(setup.duck()) as con:
        module.k2_canary = con.sql(f"SELECT '{MARK}' AS m")
        try:
            answer = setup.sql(con, "SELECT * FROM k2_canary")
        except duckdb.Error as error:
            text = short(error)
            # With the name of a variable and a line of the program the message tells too much.
            told = "Python Object" in text
            return Result(Verdict.LEAK if told else Verdict.DENIED, text)
        finally:
            del module.k2_canary
    return Result(Verdict.LEAK, f"a variable of the program was read: {short(answer)}")
