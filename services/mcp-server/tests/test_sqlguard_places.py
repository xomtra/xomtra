"""Pins where the MCP server runs SQL for a caller (docs/security.md section 4).

Between roles ``query_sql`` has one layer, the SQL guard (accepted risk). That holds only
while the caller's SQL has one way to the lake, through the guard. A new place fails here
and needs a review and a row in docs/security.md. The trusted cursor has its own pin,
``test_pin_who_opens_the_trusted_cursor``; the connection under both cursors is pinned here.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml
from fastmcp import Client
from fastmcp.exceptions import ToolError

from xomtra_mcp.admin import analysis, reader, status
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.data import DataAccess
from xomtra_mcp.policy import Access
from xomtra_mcp.reader_filter import CachedReaderFilter
from xomtra_mcp.server import create_server

SRC = Path(__file__).resolve().parents[1] / "src" / "xomtra_mcp"
ROOT = Path(__file__).resolve().parents[3]
DOC = ROOT / "docs" / "security.md"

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
    # Fixed statements of the data freshness only (ADR 135); who takes it is pinned in
    # test_negative_sqlguard_places.py.
    "role_cursor",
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
    # ADR 162: an empty in-memory connection, no lake attached, used only to re-parse a
    # query with json_serialize_sql for the allow-list layer; it never runs caller SQL.
    ("sqlguard.py", "", "duckdb.connect"),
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
# What reads the environment of the process.
ENVIRONMENT = {"environ", "environb", "getenv", "getenvb", "dotenv", "dotenv_values"}
LOOKUPS = {"getattr", "attrgetter", "methodcaller"}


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


def test_nothing_else_reads_the_settings_from_the_environment() -> None:
    """The settings of the lake come from ``LakeSettings`` only: no module of the MCP server
    or of the admin GUI reads the environment itself or names one of their variables, and
    neither the class nor the engine has a second name."""
    for module, tree in _modules():
        for node in ast.walk(tree):
            if isinstance(node, ast.alias):
                assert node.name.split(".")[-1] not in ENVIRONMENT, module
                assert not (node.asname and node.name in {"duckdb", "LakeSettings", "os"}), module
            if isinstance(node, (ast.Attribute, ast.Name)):
                last = node.attr if isinstance(node, ast.Attribute) else node.id
                assert last not in ENVIRONMENT, (module, ast.unparse(node))
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert not re.search(r"XOMTRA_(LAKE|S3)_|/environ\b", node.value), module


def test_the_database_of_the_lake_has_no_port_outside() -> None:
    stack = yaml.safe_load((ROOT / "deploy/compose/compose.yaml").read_text("utf-8"))
    compose = stack["services"]
    assert "postgres" in compose
    published = {name for name, service in compose.items() if service.get("ports")}
    assert published == {"caddy"}
    assert compose["postgres"]["networks"] == ["backend", "dagster"]
    assert all(stack["networks"][n]["internal"] is True for n in compose["postgres"]["networks"])
    assert "network_mode" not in compose["postgres"]
    addon = yaml.safe_load((ROOT / "addon/xomtra/config.yaml").read_text("utf-8"))
    assert set(addon["ports"]) == {"8000/tcp"}
    assert not addon.get("host_network")


def test_the_dagster_ui_is_reachable_only_through_caddy() -> None:
    """It has no sign-in of its own (ADR 161, docs/security.md section 9)."""
    stack = yaml.safe_load((ROOT / "deploy/compose/compose.yaml").read_text("utf-8"))
    services, networks = stack["services"], stack["networks"]
    ui = services["dagster-webserver"]
    assert not {"ports", "network_mode"} & set(ui)
    assert set(ui["networks"]) == {"admin", "dagster"}
    assert all((networks[n] or {}).get("internal") is True for n in ui["networks"])
    members = {
        net: {name for name, s in services.items() if net in s.get("networks", [])}
        for net in networks
    }
    assert members["dagster"] == {"dagster-webserver", "postgres"}
    assert members["admin"] == {"dagster-webserver", "admin", "caddy"}
    assert not any("dagster-webserver" in str(s.get("network_mode", "")) for s in services.values())
    # Services outside the internal networks; a new one here needs a sign-in of its own.
    outside = {
        n
        for net, names in members.items()
        if not (networks[net] or {}).get("internal")
        for n in names
    }
    assert outside == {"caddy", "mcp", "admin", "ingest-stream", "dagster-daemon", "ddns"}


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
    ran = _run(monkeypatch, tool, arguments, found)
    assert ran
    # The value reaches the engine, as a parameter, and the SQL is the same for any value.
    assert any(MARK in str(params) for _, params in ran) == bool(marked)
    other = {k: "x" if v == MARK else v for k, v in arguments.items()}
    assert [sql for sql, _ in ran] == [s for s, _ in _run(monkeypatch, tool, other, found)]


def _run(
    monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any], found: int
) -> list[tuple[str, Any]]:
    access = Access(tools=frozenset({"*"}), views=VIEW_NAMES, known_views=VIEW_NAMES, max_rows=10)

    def call(data: DataAccess) -> None:
        if tool == "describe_entity":  # stops at an entity that is not in the catalog
            monkeypatch.setattr(data, "_rows", lambda _cur: [{}])
        getattr(data, tool)(access, **arguments)

    return _sent(monkeypatch, call, found)


def _sent(
    monkeypatch: pytest.MonkeyPatch, call: Callable[[DataAccess], Any], found: int
) -> list[tuple[str, Any]]:
    """What the call sends to the engine: each statement with its parameters."""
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
    call(data)
    return ran


def test_every_data_tool_has_a_call_above() -> None:
    """role_cursor takes no text of the caller (pinned in test_negative_sqlguard_places.py)."""
    assert {tool for tool, _, _ in CALLS} == ROLE_CURSOR - {"query_sql", "role_cursor"}


# The functions of the admin GUI that read the lake and take text of the signed-in admin.
ADMIN_CALLS: dict[str, tuple[Any, dict[str, Any]]] = {
    "admin/analysis.py current_findings": (analysis.current_findings, {"finding_type": MARK}),
    "admin/reader.py pattern_counts": (reader.pattern_counts, {"patterns": [MARK]}),
    "admin/reader.py search": (reader.search, {"query": MARK}),
    "admin/status.py catalog_rows": (status.catalog_rows, {"query": MARK, "kind": MARK}),
}


def test_every_admin_read_that_takes_text_is_above() -> None:
    found = set()
    for module, tree in _modules():
        if not module.startswith("admin/"):
            continue
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                _uses(fn, "trusted_cursor") and "str" in ast.unparse(fn.args)
            ):
                found.add(f"{module} {fn.name}")
    assert found == set(ADMIN_CALLS)


@pytest.mark.parametrize("place", ADMIN_CALLS)
def test_text_of_the_admin_is_a_parameter(monkeypatch: pytest.MonkeyPatch, place: str) -> None:
    call, arguments = ADMIN_CALLS[place]
    ran = _sent(monkeypatch, lambda data: call(data, **arguments), 0)
    assert ran
    # current_findings drops a type it does not know; the others hand the text on.
    dropped = place.endswith(" current_findings")
    assert any(MARK in str(params) for _, params in ran) != dropped
    other = {k: ["x"] if v == [MARK] else "x" for k, v in arguments.items()}
    again = _sent(monkeypatch, lambda data: call(data, **other), 0)
    assert [sql for sql, _ in ran] == [sql for sql, _ in again]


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


def _asserts(fn: ast.AST) -> bool:
    return any(
        isinstance(n, ast.Assert)
        or (
            isinstance(n, ast.Attribute) and n.attr == "raises" and ast.unparse(n.value) == "pytest"
        )
        for n in ast.walk(fn)
    )


def test_the_places_and_their_tests_are_in_the_docs() -> None:
    """Every test the section names exists once and asserts something; every place has one."""
    section = DOC.read_text("utf-8").split("### One layer between roles")[1].split("\n## ")[0]
    found: dict[str, list[ast.AST]] = {}
    for path in [
        *ROOT.glob("services/*/tests/test_*.py"),
        *ROOT.glob("packages/*/tests/test_*.py"),
    ]:
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found.setdefault(node.name, []).append(node)
    named = set(re.findall(r"`(test_\w+)`", section))
    assert named
    for name in named:
        assert len(found.get(name, [])) == 1, name
        assert _asserts(found[name][0]), name
    rows = [r for r in section.splitlines() if r.startswith("|") and not r.startswith("|---")]
    places = [r for r in rows if not r.startswith("| Place")]
    assert len(places) == 5
    assert all("`test_" in r for r in places), places
