"""Pins where the MCP server runs SQL for a caller (docs/security.md section 4).

Between roles ``query_sql`` has one layer, the SQL guard (accepted risk). That holds only
while the caller's SQL has one way to the lake, through the guard. A new place fails here
and needs a review and a row in docs/security.md. The trusted cursor has its own pin,
``test_pin_who_opens_the_trusted_cursor``; the connection under both cursors is pinned here.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.data import DataAccess
from xomtra_mcp.policy import Access
from xomtra_mcp.reader_filter import CachedReaderFilter
from xomtra_mcp.server import create_server

SRC = Path(__file__).resolve().parents[1] / "src" / "xomtra_mcp"
DOC = Path(__file__).resolve().parents[3] / "docs" / "security.md"

# Every method that opens the cursor with the policy views of a role.
ROLE_CURSOR = {
    "describe_entity",
    "get_brief",
    "get_findings",
    "get_timeseries",
    "get_weekly_summary",
    "ha_overview",
    "list_views",
    "query_sql",
    "search_catalog",
}
# Who imports the guard, and what.
GUARD_IMPORTS = {"data.py": {"sqlguard"}, "guard.py": {"SQLRejected"}}
# Who touches the connection to the lake under the cursors of DataAccess.
CONNECTION = {
    ("data.py", "__init__"),
    ("data.py", "close"),
    ("data.py", "trusted_cursor"),
    ("data.py", "_cursor"),
}
# Who opens a connection to the lake. The two of the admin GUI run fixed SQL behind the
# admin sign-in and are not reachable through MCP.
OPENERS = {
    ("data.py", "from_settings", "connect"),
    ("data.py", "local", "connect_local"),
    ("admin/app.py", "_wipe_lake", "lake.connect"),
    ("admin/app.py", "_lake_fingerprint", "lake.connect"),
    ("admin/news.py", "connector", "connect"),  # its own function, opens Postgres
}
# Who reads the settings of the connection, with its password.
SETTINGS = {
    ("__main__.py", "build_data"),
    ("admin/__main__.py", "_data"),
    ("admin/app.py", "_wipe_lake"),
    ("admin/app.py", "_lake_fingerprint"),
}
# Who hands a caller's SQL to DataAccess.query_sql, and how (the role comes from `run`).
QUERY_SQL = {("server.py", "query_sql", "await run(data.query_sql, sql)")}
# Names that may not be reached through getattr or attrgetter.
BY_NAME = {"_con", "_cursor", "trusted_cursor", "query_sql", "connect", "connect_local"}
OPEN = {"connect", "connect_local"}
# The same name for the settings database (Postgres), not the lake.
POSTGRES = {"psycopg2.connect"}
LOOKUPS = {"getattr", "attrgetter", "methodcaller"}
TESTS = (
    "test_guard_refuses",
    "test_reader_never_reaches_the_lake_tables",
    "test_reader_answers_never_name_a_hidden_entity",
    "test_pin_who_opens_the_trusted_cursor",
    "test_pin_analysis_run_reads_of_mcp_code",
    "test_the_connection_to_the_lake_is_pinned",
    "test_who_reads_the_settings_and_calls_query_sql_is_pinned",
    "test_core_functions_with_risky_names_are_denied_or_reviewed",
    "test_lake_connection_functions_are_denied_or_reviewed",
    "test_every_table_function_is_refused_in_from",
    "test_locked_engine_refuses",
    "test_lake_is_attached_read_only",
    "test_values_of_the_caller_are_parameters",
    "test_a_role_without_query_sql_is_refused",
)


def _modules() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted(SRC.rglob("*.py")):
        yield path.relative_to(SRC).as_posix(), ast.parse(path.read_text("utf-8"))


def _guard_imports(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            whole = (node.module or "").endswith("sqlguard")
            names |= {a.name for a in node.names if whole or a.name == "sqlguard"}
        elif isinstance(node, ast.Import):
            names |= {a.name for a in node.names if a.name.endswith("sqlguard")}
    return names


def _uses(node: ast.AST, attribute: str) -> int:
    return sum(isinstance(n, ast.Attribute) and n.attr == attribute for n in ast.walk(node))


def _methods() -> dict[str, ast.FunctionDef]:
    tree = dict(_modules())["data.py"]
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "DataAccess")
    return {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}


def test_the_places_that_run_sql_for_a_caller_are_pinned() -> None:
    modules = dict(_modules())
    assert {m: names for m, t in modules.items() if (names := _guard_imports(t))} == GUARD_IMPORTS
    methods = _methods()
    assert {name for name, fn in methods.items() if _uses(fn, "_cursor")} == ROLE_CURSOR
    # Nothing outside those methods opens the cursor of a role.
    total = sum(_uses(tree, "_cursor") for tree in modules.values())
    assert total == sum(_uses(methods[name], "_cursor") for name in ROLE_CURSOR)


def test_query_sql_runs_only_what_the_guard_returned() -> None:
    fn = _methods()["query_sql"]
    calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]
    executed = [
        ast.unparse(n)
        for n in calls
        if isinstance(n.func, ast.Attribute) and n.func.attr.startswith("execute")
    ]
    assert executed == ["cur.execute(guarded.sql)"]
    assigned = [
        ast.unparse(n.value)
        for n in ast.walk(fn)
        if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "guarded"
    ]
    assert assigned == ["sqlguard.check(sql, allowed, max_rows=access.max_rows)"]
    # The caller's text goes to the guard and nowhere else.
    read = [n for n in ast.walk(fn) if isinstance(n, ast.Name) and n.id == "sql"]
    assert len(read) == 1


def _in_function(node: ast.AST, name: str = "") -> Iterator[tuple[str, ast.AST]]:
    """Every node with the innermost function around it ("" outside of any)."""
    for child in ast.iter_child_nodes(node):
        yield name, child
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield from _in_function(child, child.name)
        else:
            yield from _in_function(child, name)


def test_the_connection_to_the_lake_is_pinned() -> None:
    """Also a use without a call. A name put together at run time is not seen: this test
    catches a new place added in good faith, the review has to catch a hidden one."""
    touching: set[tuple[str, str]] = set()
    opening: set[tuple[str, str, str]] = set()
    for module, tree in _modules():
        for name, node in _in_function(tree):
            if isinstance(node, ast.alias):
                # Another name for the function would hide its calls from this test.
                assert not (node.asname and node.name in OPEN), module
            if isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-1] in LOOKUPS:
                named = {a.value for a in node.args if isinstance(a, ast.Constant)}
                assert not named & BY_NAME, (module, name)
            if not isinstance(node, (ast.Attribute, ast.Name)):
                continue
            last = node.attr if isinstance(node, ast.Attribute) else node.id
            if last == "_con":
                touching.add((module, name))
            if last in OPEN and ast.unparse(node) not in POSTGRES:
                opening.add((module, name, ast.unparse(node)))
    assert touching == CONNECTION
    assert opening == OPENERS


def test_who_reads_the_settings_and_calls_query_sql_is_pinned() -> None:
    settings: set[tuple[str, str]] = set()
    asked: set[tuple[str, str, str]] = set()
    uses = 0
    for module, tree in _modules():
        for name, node in _in_function(tree):
            if ast.unparse(node).endswith("LakeSettings.from_env") and isinstance(
                node, ast.Attribute
            ):
                settings.add((module, name))
            if isinstance(node, ast.Attribute) and node.attr == "query_sql":
                uses += 1
            if isinstance(node, ast.Await) and "data.query_sql" in ast.unparse(node):
                asked.add((module, name, ast.unparse(node)))
    assert settings == SETTINGS
    assert asked == QUERY_SQL
    assert uses == len(QUERY_SQL)


MARK = "caller'value"
WHEN = datetime(2026, 1, 1, tzinfo=UTC)
VIEW_NAMES = frozenset(
    {"catalog_entity", "catalog_finding", "catalog_finding_weekly", "states", "statistics"}
)
# Every way a data tool takes text of the caller. The other arguments are numbers, times or
# one of a fixed list. query_sql takes the whole query and goes through the guard.
CALLS: list[tuple[str, dict[str, Any], int]] = [
    ("search_catalog", {"query": MARK, "domain": MARK, "area": MARK, "kind": MARK}, 1),
    ("describe_entity", {"entity_id": MARK}, 1),
    *(
        ("get_timeseries", {"entity_id": MARK, "start": WHEN, "end": WHEN.replace(day=2), **r}, 1)
        for r in ({"resolution": "raw"}, {"resolution": "5minute"}, {"resolution": "day"})
    ),
    ("get_findings", {"finding_type": MARK, "entity_id": MARK}, 1),
    ("get_weekly_summary", {"week": date(2026, 1, 1)}, 0),
    ("get_brief", {"period": "day"}, 0),
    ("ha_overview", {}, 0),
    ("list_views", {}, 0),
]


@pytest.mark.parametrize("found", [0, 1])
@pytest.mark.parametrize(("tool", "arguments", "marked"), CALLS)
def test_values_of_the_caller_are_parameters(
    monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any], marked: int, found: int
) -> None:
    ran: list[tuple[str, Any]] = []

    class Cursor(MagicMock):
        description = ()

        def execute(self, sql: str, params: Any = None) -> Cursor:
            ran.append((sql, params))
            return self

        def fetchone(self) -> tuple[int, ...]:
            return (1,) if "duckdb_views" in ran[-1][0] else (found, found, found)

        def fetchall(self) -> list[Any]:
            return []

    data = DataAccess(MagicMock())

    @contextmanager
    def cursor(*_: Any) -> Iterator[Cursor]:
        yield Cursor()

    monkeypatch.setattr(data, "_cursor", cursor)
    monkeypatch.setattr(data, "trusted_cursor", cursor)
    if tool == "describe_entity":  # stops at an entity that is not in the catalog
        monkeypatch.setattr(data, "_rows", lambda _cur: [{}])
    access = Access(tools=frozenset({"*"}), views=VIEW_NAMES, known_views=VIEW_NAMES, max_rows=10)
    getattr(data, tool)(access, **arguments)
    assert ran
    assert not [sql for sql, _ in ran if "caller" in sql]
    # The value did reach the engine, as a parameter.
    assert any(MARK in str(params) for _, params in ran) == bool(marked)


def test_every_data_tool_has_a_call_above() -> None:
    assert {tool for tool, _, _ in CALLS} == ROLE_CURSOR - {"query_sql"}


async def test_a_role_without_query_sql_is_refused(tmp_path: Path) -> None:
    """The way to take the accepted risk away: the guard and the lake are never reached."""
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "roles:\n  household.NoSql:\n    tools: [search_catalog]\n    views: ['*']\n"
        "    max_rows: 10\n",
        "utf-8",
    )
    data, audit = MagicMock(spec=DataAccess), MemoryAuditSink()
    settings = Settings(
        auth_mode="none", host="127.0.0.1", dev_roles=["household.NoSql"], policy_file=policy
    )
    srv = create_server(settings, data=data, audit=audit, reader_filter=CachedReaderFilter(dict))
    async with Client(srv) as client:
        assert "query_sql" not in {t.name for t in await client.list_tools()}
        with pytest.raises(ToolError, match="Access denied"):
            await client.call_tool("query_sql", {"sql": "SELECT 1"})
    data.query_sql.assert_not_called()
    assert [(r.tool, r.decision) for r in audit.records] == [("query_sql", "denied")]


def test_the_places_and_their_tests_are_in_the_docs() -> None:
    doc = DOC.read_text("utf-8")
    tests = "\n".join(p.read_text("utf-8") for p in Path(__file__).parent.glob("test_*.py"))
    for name in (*TESTS, "test_the_places_that_run_sql_for_a_caller_are_pinned"):
        assert f"`{name}`" in doc, name
        assert f"def {name}(" in tests, name
