"""Pins where the MCP server runs SQL for a caller (docs/security.md section 4).

Between roles ``query_sql`` has one layer, the SQL guard (accepted risk). That holds only
while the caller's SQL has one way to the lake, through the guard. A new place fails here
and needs a review and a row in docs/security.md.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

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
TESTS = (
    "test_guard_refuses",
    "test_reader_never_reaches_the_lake_tables",
    "test_reader_answers_never_name_a_hidden_entity",
    "test_pin_who_opens_the_trusted_cursor",
    "test_pin_analysis_run_reads_of_mcp_code",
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


def test_the_places_and_their_tests_are_in_the_docs() -> None:
    doc = DOC.read_text("utf-8")
    tests = "\n".join(p.read_text("utf-8") for p in Path(__file__).parent.glob("test_*.py"))
    for name in (*TESTS, "test_the_places_that_run_sql_for_a_caller_are_pinned"):
        assert f"`{name}`" in doc, name
        assert f"def {name}(" in tests, name
