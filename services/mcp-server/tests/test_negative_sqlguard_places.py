"""Independent pins of the ways to the lake (xomtra#363, docs/security.md section 4).

``test_sqlguard_places.py`` pins who opens a cursor for a role. These tests pin the
rest of the way, so that a change made in good faith inside a pinned place is seen too:
who sends a statement, from what the text of a statement is put together, and where text of
the caller is read. A change here needs a review: is the text the caller's, and did the
guard see it? Update the list only after that answer.

The faults at the end are such changes; each has to be refused by the named pin. Not seen
are the admin GUI, what a function of hacore does inside, and code that hides on purpose.
"""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "xomtra_mcp"

# Attributes that send a statement, or open what can send one (DuckDB and its relations,
# psycopg). Counted without a call as well, so a function handed on is seen.
SENDS = frozenset(
    {"cursor", "execute", "executemany", "sql", "query", "from_query", "table", "view"}
    | {"table_function", "filter", "project", "aggregate", "extract_statements", "copy"}
)
# Calls that put a text together from parts.
JOINS = frozenset({"format", "format_map", "join", "replace", "append", "extend", "insert"})

# Who sends a statement, and how many places in the function do.
SENDERS = {
    ("access.py", "PostgresAccessStore._run"): {"cursor": 1, "execute": 1},
    ("answer_sets.py", "_Postgres._run"): {"cursor": 1, "execute": 1},
    ("audit.py", "PostgresAuditSink._insert"): {"cursor": 1, "execute": 1},
    ("audit.py", "PostgresAuditSink._purge_if_due"): {"cursor": 1, "execute": 1},
    ("data.py", "DataAccess._cursor"): {"cursor": 1, "execute": 3},
    ("data.py", "DataAccess._has_view"): {"execute": 1},
    ("data.py", "DataAccess._last_run_at"): {"execute": 1},
    ("data.py", "DataAccess._last_runs"): {"execute": 1},
    ("data.py", "DataAccess.describe_entity.run"): {"execute": 4},
    # ADR 165: the third one counts the kept findings of the role, a fixed text.
    ("data.py", "DataAccess.get_brief.run"): {"execute": 3},
    ("data.py", "DataAccess.get_findings.run"): {"execute": 3},
    ("data.py", "DataAccess.get_timeseries.run"): {"execute": 2},
    ("data.py", "DataAccess.get_weekly_summary.run"): {"execute": 2},
    ("data.py", "DataAccess.ha_overview.query"): {"execute": 2},
    ("data.py", "DataAccess.list_views"): {"execute": 1},
    ("data.py", "DataAccess.query_sql.run"): {"execute": 1, "sql": 1},
    ("data.py", "DataAccess.search_catalog"): {"execute": 1},
    ("data.py", "DataAccess.trusted_cursor"): {"cursor": 1},
    ("data.py", "lockdown"): {"execute": 5},
    # ADR 135: fixed statements over the role's own temporary views (and the aggregate
    # time of the run record): the newest time, whether a past row exists, whether any.
    ("freshness.py", "Freshness._one"): {"execute": 4},
    ("freshness.py", "Freshness._analysis"): {"execute": 2},
    ("reader_filter.py", "_Postgres._run"): {"cursor": 1, "execute": 1},
    ("server.py", "HAStatusSource._stored"): {"cursor": 1, "execute": 1},
    ("sqlguard.py", "_check_tables"): {"sql": 1},
    # ADR 162: _validate (the body of check) also re-renders the query to hand it to the
    # allow-list layer; check_tree sends it to json_serialize_sql on an empty connection (no
    # lake); signature_fingerprint reads the signatures that pin the list to this DuckDB version.
    ("sqlguard.py", "_validate"): {"sql": 2},
    ("sqlguard.py", "check_tree"): {"execute": 1},
    ("sqlguard.py", "signature_fingerprint"): {"execute": 1},
    ("tokens.py", "PostgresTokenStore._run"): {"cursor": 1, "execute": 1},
}
# What each module takes from duckdb and hacore.
ENGINE = {
    ("__main__.py", "hacore.lake.LakeSettings"),
    ("__main__.py", "hacore.secretstore.readable_foreign_files"),
    ("config.py", "hacore.reach"),
    ("config.py", "hacore.timezone"),
    ("data.py", "duckdb"),
    ("data.py", "duckdb.BinderException"),
    ("data.py", "duckdb.CatalogException"),
    ("data.py", "duckdb.ConversionException"),
    ("data.py", "duckdb.DuckDBPyConnection"),
    ("data.py", "duckdb.Error"),
    ("data.py", "duckdb.InterruptException"),
    ("data.py", "duckdb.InvalidInputException"),
    ("data.py", "duckdb.OutOfRangeException"),
    ("data.py", "duckdb.ParserException"),
    ("data.py", "duckdb.ResourceInUseException"),  # close waits for a read (ADR 135)
    # ADR 165: the condition that hides findings kept for longer than a week, a constant.
    ("data.py", "hacore.kept.in_time"),
    ("data.py", "hacore.lake.LAKE_ALIAS"),
    ("data.py", "hacore.lake.LakeSettings"),
    ("data.py", "hacore.lake.connect"),
    ("data.py", "hacore.lake.connect_local"),
    ("data.py", "hacore.lake.sql_literal"),
    # ADR 135: how current the data are, read through DataAccess.role_cursor.
    ("freshness.py", "duckdb"),
    ("freshness.py", "duckdb.BinderException"),
    ("freshness.py", "duckdb.CatalogException"),
    ("freshness.py", "duckdb.DuckDBPyConnection"),
    ("freshness.py", "hacore.lake.LAKE_ALIAS"),
    ("ha_auth.py", "hacore.HAClient"),
    # The checked connection with the data token (ADR 126 D), an HAClient of Home Assistant.
    ("ha_auth.py", "hacore.data_account.data_connection"),
    ("ha_auth.py", "hacore.errors.HAAuthError"),
    ("ha_auth.py", "hacore.errors.HAError"),
    # ADR 162: the allow-list layer re-parses the query with json_serialize_sql on its own
    # empty in-memory connection (no lake attached, so nothing to read); it never runs the
    # caller's SQL there.
    ("sqlguard.py", "duckdb"),
    ("sqlguard.py", "duckdb.DuckDBPyConnection"),
    ("sqlguard.py", "duckdb.Error"),
    ("sqlguard.py", "duckdb.connect"),
}
# The parts that are not constant in the texts each method of DataAccess builds.
BUILT = {
    "_bucket": ["{column}", "{column}", "{interval}", "{tz}", "{tz}"],
    "_cursor": [
        # ADR 165: rows holds the condition of the role and the one of in_time, no caller.
        "' AND '.join(rows)",
        "' OR '.join(for col in view.entity_columns)",
        "' OR '.join(for p in access.deny_entities)",
        "', '.join(for a in access.allow_entities)",
        "', '.join(for c in lists)",
        "', '.join(for c in lists)",
        "', '.join(hidden)",
        "rows.append(in_time())",
        "{' AND '.join(rows)}",
        "{', '.join(hidden)}",
        "{LAKE_ALIAS}",
        "{c}",
        "{c}",
        "{deny.format(col='x')}",
        "{deny.format(col=col)}",
        "{deny}",
        "{exclude}",
        "{hidden_rows}",
        "{replace}",
        "{shown}",
        "{sql_literal(p)}",
        "{view.name}",
        "{view.source}",
        "{where}",
    ],
    "_finding_select": ["extra", "{cols}", "{cols}", "{source}", "{source}"],
    "_last_runs": [
        "', '.join(columns)",
        "RUN_COLUMNS + RUN_WINDOW_COLUMNS",
        "{', '.join(columns)}",
    ],
    # ADR 135 part 1b: the upper bound of the run times is a parameter, not text.
    "_last_run_at": ["datetime.now(UTC) + FUTURE_TOLERANCE"],
    "_states_sql": ["{bucket}"],
    "_statistics_sql": ["{bucket}", "{period}"],
    "_timed": ["{self.query_timeout}"],
    "describe_entity": ["{entity_id}"],
    "get_brief": ["' '.join(sentences)", "{limit}", "{new}", "{new}", "{select}", "{select}"],
    "get_findings": [
        "' AND '.join(where)",
        "' AND '.join(where)",
        "limit",
        "params += [entity_id] * 4",
        "params.append(finding_type)",
        "params.append(new_since)",
        "params.append(window_days)",
        "{' AND '.join(where)}",
        "{' AND '.join(where)}",
        "{base}",
        "{base}",
        "{flagged}",
        "{flagged}",
        "{limit + 1}",
        "{order}",
        "{select}",
        "{show}",
    ],
    "get_timeseries": ["limit"],
    "get_weekly_summary": [
        "', '.join(for w in weeks[:12])",
        "f'' + ', '.join(for w in weeks[:12])",
        "w + timedelta(days=7)",
        "{select}",
        "{week}",
    ],
    "list_views": ["{name}"],
    "query_sql": ["access.max_rows"],
    "search_catalog": [
        "' AND '.join(where)",
        "limit",
        "params += [area, area]",
        "params.append(domain)",
        "params.append(kind)",
        "params.append(token)",
        "{' AND '.join(where)}",
        "{SEARCH_COLUMNS}",
        "{haystack}",
        "{limit + 1}",
    ],
}
# The arguments of each data tool; for a text also what reads it.
CALLER_TEXT = {
    "describe_entity": {
        "entity_id": ["[entity_id]", "access.require_entity(entity_id)", "{entity_id}"]
    },
    # ADR 135 point 6: the age of the role's states, computed by the server, never text
    # of the caller.
    "get_brief": {
        "now": [],
        "period": ["BRIEF_PERIODS[period]", "period=period", "result"],
        "states_age": ["states_age=states_age"],
        "states_beyond": [],
        "states_unknown": [],
    },
    "get_findings": {
        "entity_id": ["[entity_id]", "access.require_entity(entity_id)", "tested"],
        "finding_type": ["params.append(finding_type)", "tested"],
        "include_flagged": [],
        "limit": [],
        "new_since": [],
        "window_days": [],
    },
    "get_timeseries": {
        "end": [],
        "entity_id": [
            "[entity_id, period, start, end]",
            "access.require_entity(entity_id)",
            "result",
            "self._states_sql(entity_id, resolution, start, end)",
            "self._statistics_sql(entity_id, resolution, start, end)",
        ],
        "resolution": [
            "assigned",
            "resolution != 'raw'",
            "resolution == '5minute'",
            "resolution == 'auto'",
            "resolution == 'day'",
            "result",
            "self._states_sql(entity_id, resolution, start, end)",
            "self._statistics_sql(entity_id, resolution, start, end)",
        ],
        "start": [],
    },
    "get_weekly_summary": {"top": [], "week": []},
    "ha_overview": {},
    "list_views": {},
    "query_sql": {"sql": ["sqlguard.check(sql, allowed, max_rows=access.max_rows)"]},
    # ADR 135: the cursor of the role for fixed internal statements; no caller text.
    "role_cursor": {},
    "search_catalog": {
        "area": ["[area, area]", "tested"],
        "domain": ["params.append(domain)", "tested"],
        "include_disabled": [],
        "kind": ["params.append(kind)", "tested"],
        "limit": [],
        "query": ["query.lower"],
    },
}
# See _query_sql.
QUERY_SQL = {
    "allowed": ["allowed = frozenset(access.allowed_views)"],
    "assigned": ["allowed", "cur", "guarded"],
    "own methods": ["self._cursor", "self._rows", "self._timed"],
}


def _sources() -> dict[str, str]:
    """The code of the MCP server; the admin GUI is a separate service behind its sign-in."""
    paths = {p.relative_to(SRC).as_posix(): p for p in sorted(SRC.rglob("*.py"))}
    return {m: p.read_text("utf-8") for m, p in paths.items() if not m.startswith("admin/")}


def _walk(node: ast.AST, path: str = "") -> Iterator[tuple[str, ast.AST, ast.AST]]:
    """Every node with the dotted path of the innermost function or class and its parent."""
    for child in ast.iter_child_nodes(node):
        yield path, child, node
        inner = path
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            inner = f"{path}.{child.name}".strip(".")
        yield from _walk(child, inner)


def _senders(modules: dict[str, ast.Module]) -> dict[tuple[str, str], dict[str, int]]:
    found: dict[tuple[str, str], Counter[str]] = {}
    for module, tree in modules.items():
        for path, node, _ in _walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in SENDS:
                found.setdefault((module, path), Counter())[node.attr] += 1
    return {place: dict(count) for place, count in found.items()}


def _engine(modules: dict[str, ast.Module]) -> set[tuple[str, str]]:
    """What the code takes from duckdb and from hacore, which can open the lake."""
    found: set[tuple[str, str]] = set()
    for module, tree in modules.items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [f"{a.name} as {a.asname}" if a.asname else a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [f"{node.module}.{a.name}" for a in node.names]
            elif isinstance(node, ast.Attribute) and ast.unparse(node.value) == "duckdb":
                names = [f"duckdb.{node.attr}"]
            else:
                continue
            found |= {(module, n) for n in names if n.split(".")[0] in {"duckdb", "hacore"}}
    return found


def _data_access(modules: dict[str, ast.Module]) -> dict[str, ast.FunctionDef]:
    body = modules["data.py"].body
    cls = next(n for n in body if isinstance(n, ast.ClassDef) and n.name == "DataAccess")
    return {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}


def _part(node: ast.AST) -> str | None:
    """The source of an expression that puts a text together from something not constant."""
    if isinstance(node, ast.FormattedValue):
        return "{" + ast.unparse(node.value) + "}"
    if isinstance(node, ast.AugAssign):
        return ast.unparse(node)
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
        # A long constant part says nothing about where the other part comes from.
        sides = [s for s in (node.left, node.right) if not isinstance(s, (ast.Constant, ast.BinOp))]
        return " + ".join(
            "f''" if isinstance(s, ast.JoinedStr) else _part(s) or ast.unparse(s) for s in sides
        )
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in JOINS
        # An f-string is listed by its parts, a dict is a row of a result.
        and not all(isinstance(a, (ast.Constant, ast.JoinedStr, ast.Dict)) for a in node.args)
    ):
        first = node.args[0]
        if isinstance(first, ast.GeneratorExp):
            return f"{ast.unparse(node.func)}({ast.unparse(first.generators[0]).strip()})"
        return ast.unparse(node)
    return None


def _built(modules: dict[str, ast.Module]) -> dict[str, list[str]]:
    methods = _data_access(modules)
    parts = {n: sorted(p for x in ast.walk(fn) if (p := _part(x))) for n, fn in methods.items()}
    return {name: found for name, found in parts.items() if found}


def _caller_text(modules: dict[str, ast.Module]) -> dict[str, dict[str, list[str]]]:
    """Each argument of a method that opens the cursor of a role, with every place that
    reads it if it is a text."""
    out: dict[str, dict[str, list[str]]] = {}
    for name, fn in _data_access(modules).items():
        if not any(isinstance(n, ast.Attribute) and n.attr == "_cursor" for n in ast.walk(fn)):
            continue
        arguments = [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]
        arguments += [a for a in (fn.args.vararg, fn.args.kwarg) if a]
        out[name] = {a.arg: [] for a in arguments if a.arg not in {"self", "access"}}
        texts = {a.arg for a in arguments if a.annotation is None or _is_text(a.annotation)}
        for _, node, parent in _walk(fn):
            if isinstance(node, ast.Name) and node.id in texts & set(out[name]):
                stored = isinstance(node.ctx, ast.Store)
                test = isinstance(parent, (ast.If, ast.IfExp, ast.BoolOp))
                read = "assigned" if stored else "tested" if test else ast.unparse(parent)
                out[name][node.id].append("result" if isinstance(parent, ast.Dict) else read)
    return {n: {a: sorted(set(r)) for a, r in found.items()} for n, found in out.items()}


def _is_text(annotation: ast.AST) -> bool:
    known = {"int", "bool", "date", "datetime", "float", "None"}
    names = {n.id for n in ast.walk(annotation) if isinstance(n, ast.Name)}
    return not names or not names <= known


def _query_sql(modules: dict[str, ast.Module]) -> dict[str, list[str]]:
    """What decides about the statement in query_sql: every assignment of the names it
    depends on (in any form), and which methods of the class get the cursor."""
    fn = _data_access(modules)["query_sql"]
    kept = {"access", "allowed", "cur", "guarded", "sql", "sqlguard"}
    nodes = list(ast.walk(fn))
    stored = [n.id for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)]
    values = [ast.unparse(n) for n in nodes if isinstance(n, ast.Assign)]
    calls = [ast.unparse(n.func) for n in nodes if isinstance(n, ast.Call)]
    return {
        "assigned": sorted(n for n in stored if n in kept),
        "allowed": [v for v in values if v.startswith("allowed")],
        "own methods": sorted(c for c in calls if c.startswith("self.")),
    }


def _refused(sources: dict[str, str]) -> set[str]:
    """The pins that do not hold for this code."""
    modules = {m: ast.parse(text) for m, text in sources.items()}
    pins = {
        "senders": _senders(modules) == SENDERS,
        "engine": _engine(modules) == ENGINE,
        "built": _built(modules) == BUILT,
        "caller text": _caller_text(modules) == CALLER_TEXT,
        "query_sql": _query_sql(modules) == QUERY_SQL,
    }
    return {name for name, holds in pins.items() if not holds}


def test_who_sends_a_statement_is_pinned() -> None:
    """Also a second statement in a function that already sends one."""
    assert _senders({m: ast.parse(t) for m, t in _sources().items()}) == SENDERS


def test_what_is_taken_from_duckdb_and_hacore_is_pinned() -> None:
    """The module functions of duckdb run SQL without a connection of ours; a helper in
    hacore can open the lake under a name these tests do not know."""
    assert _engine({m: ast.parse(t) for m, t in _sources().items()}) == ENGINE


def test_what_the_text_of_a_statement_is_built_from_is_pinned() -> None:
    assert _built({m: ast.parse(t) for m, t in _sources().items()}) == BUILT


def test_where_text_of_the_caller_is_read_is_pinned() -> None:
    """A new argument of a data tool fails here as well."""
    assert _caller_text({m: ast.parse(t) for m, t in _sources().items()}) == CALLER_TEXT


def test_what_query_sql_asks_the_guard_for_is_pinned() -> None:
    assert _query_sql({m: ast.parse(t) for m, t in _sources().items()}) == QUERY_SQL


# DataAccess.role_cursor hands out the role's cursor without the SQL guard: only fixed
# statements of the server may run on it (ADR 135). Every place that takes it, the admin
# GUI included; a new one fails here and needs its own negative test.
ROLE_CURSOR = {("freshness.py", "Freshness._read")}


def test_who_takes_the_role_cursor_is_pinned() -> None:
    found = set()
    for path in sorted(SRC.rglob("*.py")):
        module = path.relative_to(SRC).as_posix()
        for place, node, _ in _walk(ast.parse(path.read_text("utf-8"))):
            if isinstance(node, ast.Attribute) and node.attr == "role_cursor":
                found.add((module, place))
            if isinstance(node, ast.Name) and node.id == "role_cursor":
                found.add((module, place))  # taken by name, e.g. getattr or an alias
            if isinstance(node, ast.Constant) and node.value == "role_cursor":
                found.add((module, place))
    assert found == ROLE_CURSOR


# Anchors in data.py for the faults below.
TOOLS = "    def ha_overview(self, access: Access) -> Row:\n"
SEARCH = "        include_disabled: bool = False,\n        limit: int = 50,\n"
SEARCH_KIND = '        if kind:\n            where.append("kind = ?")\n'
SEARCH_RUN = "            rows = self._timed(cur, lambda: self._rows(cur.execute(sql, params)))\n"
QUERY = "    def query_sql(self, access: Access, sql: str) -> Row:\n"
ALLOWED = "        allowed = frozenset(access.allowed_views)\n"
GUARD = "        guarded = sqlguard.check(sql, allowed, max_rows=access.max_rows)\n"
RUN = "                cur.execute(guarded.sql)\n"
CON = "        self._con = con\n"
MORE = SEARCH + "        more: str | None = None,\n"


def _method(body: str) -> tuple[str, str, str]:
    return (
        "data.py",
        TOOLS,
        f"    def quick(self, access: Access, text: str) -> Any:\n        {body}\n\n{TOOLS}",
    )


Edit = tuple[str, str, str]
FAULTS: dict[str, tuple[str, list[Edit]]] = {
    "order of the caller in a tool": (
        "built",
        [
            ("data.py", SEARCH, MORE),
            ("data.py", 'f"ORDER BY changes_per_day', 'f"ORDER BY {more or 1}, changes_per_day'),
        ],
    ),
    "condition of the caller in a tool": (
        "caller text",
        [
            ("data.py", SEARCH, MORE),
            ("data.py", SEARCH_KIND, "        if more:\n            where.append(more)\n"),
        ],
    ),
    "new argument that is not used yet": ("caller text", [("data.py", SEARCH, MORE)]),
    "value in the text on a branch": (
        "built",
        [
            (
                "data.py",
                SEARCH_KIND,
                '        if "*" in query:\n'
                "            where.append(f\"entity_id GLOB '{query}'\")\n" + SEARCH_KIND,
            )
        ],
    ),
    "part of a value in the text on a branch": (
        "built",
        [
            (
                "data.py",
                "            params.append(token)\n",
                "            params.append(token)\n            if include_disabled:\n"
                '                where.append("name = \'" + token + "\'")\n',
            )
        ],
    ),
    "second statement in a tool": (
        "senders",
        [("data.py", SEARCH_RUN, "            cur.execute(query)\n" + SEARCH_RUN)],
    ),
    "relation of the engine in a tool": (
        "senders",
        [
            (
                "data.py",
                SEARCH_RUN,
                "            cur.table('catalog_entity').filter(query)\n" + SEARCH_RUN,
            )
        ],
    ),
    "helper of another module gets the cursor": (
        "senders",
        [
            ("brief.py", "\ndef ", "\ndef ask(cur, text):\n    return cur.execute(text)\n\n\ndef "),
            ("data.py", SEARCH_RUN, "            brief.ask(cur, query)\n" + SEARCH_RUN),
        ],
    ),
    "query_sql sends more by another method": (
        "senders",
        [("data.py", RUN, "                cur.sql(access.note)\n" + RUN)],
    ),
    "query_sql changes what the guard returned": (
        "query_sql",
        [("data.py", GUARD, GUARD + "        guarded: Any = access.adjust(guarded)\n")],
    ),
    "query_sql hands the cursor to a new helper": (
        "query_sql",
        [("data.py", RUN, "                self._plan(cur)\n" + RUN)],
    ),
    "query_sql allows every view": (
        "query_sql",
        [("data.py", ALLOWED, "        allowed = KNOWN_VIEWS\n")],
    ),
    "query_sql replaces the role": (
        "query_sql",
        [("data.py", ALLOWED, "        access = access.widened()\n" + ALLOWED)],
    ),
    "second argument of query_sql": (
        "caller text",
        [("data.py", QUERY, QUERY.replace("sql: str", "sql: str, order: str = ''"))],
    ),
    "second name of the connection": (
        "senders",
        [("data.py", CON, CON + "        self.lake = con\n"), _method("return self.lake.cursor()")],
    ),
    "class with a function of a pinned name": (
        "senders",
        [
            (
                "data.py",
                "class DataAccess:\n",
                "class Quick:\n    def __init__(self, data: Any) -> None:\n"
                "        self.cur = data._con.cursor()\n\n\nclass DataAccess:\n",
            )
        ],
    ),
    "connection from the attributes of the object": (
        "senders",
        [_method('return vars(self)["_con"].execute(text)')],
    ),
    "statement without a connection": ("engine", [_method("return duckdb.sql(text)")]),
    "duckdb in another module": (
        "engine",
        [("server.py", "\nimport ", "\nfrom duckdb import sql as run_text\nimport ")],
    ),
    "helper of hacore opens the lake": (
        "engine",
        [_method("from hacore.lake import ask; return ask(text)")],
    ),
}


@pytest.mark.parametrize("fault", FAULTS)
def test_a_new_way_is_refused(fault: str) -> None:
    pin, edits = FAULTS[fault]
    sources = _sources()
    assert _refused(sources) == set()
    for module, old, new in edits:
        assert old in sources[module], f"the fault has no place in {module}: {old!r}"
        sources[module] = sources[module].replace(old, new, 1)
    assert pin in _refused(sources)
