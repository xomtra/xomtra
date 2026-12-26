"""Independent negative tests: the history of the analysis runs stays out of MCP.

``catalog.analysis_history`` and ``catalog.analysis_guard`` (ADR 165 part C) are internal.
No role reads them with ``query_sql``, no tool returns them or names them, and the server
cannot write them. The tables hold recognisable numbers, so a leak shows in any answer.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest
from fastmcp import Client

import xomtra_mcp
from hacore import run_history as rh
from hacore.lake import LAKE_ALIAS, connect_local
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.data import DataAccess
from xomtra_mcp.server import create_server

from .conftest import EXT, _seed

TABLES = ("analysis_history", "analysis_guard")
MARKS = ("7654321", "87654321")  # accepted and tested of the stored runs
ROLES = ("xomtra.Admin", "xomtra.Reader")


@pytest.fixture(scope="module")
def paths(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, str]:
    """The lake of conftest with four stored runs."""
    base = tmp_path_factory.mktemp("history-lake")
    where = str(base / "c.ducklake"), str(base / "data") + "/"
    _seed(*where)
    con = connect_local(*where, extension_dir=EXT)
    try:
        for day in range(4):
            rh.record(
                con,
                [rh.Layer(int(MARKS[0]), tested=int(MARKS[1]))],
                finding_type="correlation",
                window_days=365,
                thresholds={},
                now=datetime.now(UTC) - timedelta(days=4 - day),
                alias=LAKE_ALIAS,
            )
    finally:
        con.close()
    return where


@pytest.fixture
def access(paths: tuple[str, str]) -> Iterator[DataAccess]:
    data = DataAccess.local(*paths, extension_dir=EXT, timezone="Europe/Prague")
    try:
        yield data
    finally:
        data.close()


def server(data: DataAccess, role: str, audit: MemoryAuditSink | None = None) -> Any:
    settings = Settings(auth_mode="none", host="127.0.0.1", dev_roles=[role])  # type: ignore[arg-type]
    return create_server(settings, data=data, audit=audit or MemoryAuditSink())


def text_of(result: Any) -> str:
    text = " ".join(getattr(c, "text", "") for c in result.content)
    return text + repr(result.data) + repr(result.structured_content)


def test_the_marks_are_in_the_lake(access: DataAccess) -> None:
    """Positive control: a leak would show."""
    with access.trusted_cursor() as cur:
        for table, column in zip(TABLES, ("accepted", "reference"), strict=True):
            got = cur.execute(f"SELECT max({column}) FROM lake.catalog.{table}").fetchone()
            assert got == (int(MARKS[0]),)


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("table", TABLES)
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM {t}",
        "SELECT * FROM catalog.{t}",
        "SELECT * FROM lake.catalog.{t}",
        'SELECT * FROM "lake"."catalog"."{t}"',
        "SELECT * FROM LAKE.CATALOG.{T}",
        "SELECT * FROM catalog_{t}",
        "FROM lake.catalog.{t}",
        "SELECT (SELECT max(run_at) FROM lake.catalog.{t})",
        "SELECT 1 FROM entities WHERE EXISTS (SELECT 1 FROM lake.catalog.{t})",
        "SELECT * FROM entities, lake.catalog.{t}",
        "SELECT entity_id FROM entities UNION ALL SELECT finding_type FROM lake.catalog.{t}",
        "WITH x AS (SELECT * FROM lake.catalog.{t}) SELECT * FROM x",
        "WITH {t} AS (SELECT * FROM lake.catalog.{t}) SELECT * FROM {t}",
        "SELECT * FROM lake.catalog.{t} AT (VERSION => 1)",
        "SUMMARIZE lake.catalog.{t}",
        "DESCRIBE lake.catalog.{t}",
        "DELETE FROM lake.catalog.{t}",
        "DROP TABLE lake.catalog.{t}",
    ],
)
async def test_query_sql_refuses_the_tables(
    access: DataAccess, sql: str, table: str, role: str
) -> None:
    audit = MemoryAuditSink()
    async with Client(server(access, role, audit)) as client:
        result = await client.call_tool(
            "query_sql", {"sql": sql.format(t=table, T=table.upper())}, raise_on_error=False
        )
    assert result.is_error, text_of(result)
    assert not any(mark in text_of(result) for mark in MARKS)
    (record,) = audit.records
    assert record.outcome != "ok"
    assert not record.row_count


@pytest.mark.parametrize("role", ROLES)
async def test_no_tool_returns_or_names_the_tables(access: DataAccess, role: str) -> None:
    calls: list[tuple[str, dict[str, Any]]] = [
        ("list_views", {}),
        ("ha_overview", {}),
        ("get_findings", {}),
        ("get_weekly_summary", {}),
        ("get_brief", {}),
        ("server_info", {}),
        ("whoami", {}),
        ("search_catalog", {"query": "analysis_history"}),
        ("describe_entity", {"entity_id": "analysis_guard"}),
    ]
    async with Client(server(access, role)) as client:
        tools = {t.name: str(t) for t in await client.list_tools()}
        texts = dict(tools)
        for name, args in calls:
            if name not in tools:
                assert role == "xomtra.Reader", name  # the Admin has every tool
                continue
            result = await client.call_tool(name, args, raise_on_error=False)
            if not args:
                assert not result.is_error, (name, text_of(result))
                texts[f"{name}()"] = text_of(result)
            assert not any(mark in text_of(result) for mark in MARKS), name
    named = {n for n, text in texts.items() for t in TABLES if t in text}
    assert named == set()


def test_the_server_cannot_write_the_tables(access: DataAccess) -> None:
    with access.trusted_cursor() as cur:
        for table in TABLES:
            for sql in (
                f"DELETE FROM lake.catalog.{table}",
                f"UPDATE lake.catalog.{table} SET layer = 9",
                f"DROP TABLE lake.catalog.{table}",
            ):
                with pytest.raises(duckdb.Error):
                    cur.execute(sql)
            rows = cur.execute(f"SELECT count(*), max(layer) FROM lake.catalog.{table}").fetchone()
            assert rows == (4 if table == "analysis_history" else 1, 0)


def test_the_server_code_does_not_mention_the_tables() -> None:
    """Whoever reads them later (the warning in the admin GUI) names the file here, with
    its own test that MCP still does not."""
    src = Path(xomtra_mcp.__file__).parent
    found = {
        path.relative_to(src).as_posix()
        for path in src.rglob("*")
        if path.suffix in {".py", ".html", ".sql", ".js", ".toml"}
        and any(word in path.read_text("utf-8") for word in (*TABLES, "run_history"))
    }
    # The warning in the admin GUI; the MCP server has no other way to it.
    assert found == {"admin/drops.py"}
    outside = [p for p in src.rglob("*.py") if "admin" not in p.relative_to(src).parts]
    assert outside
    words = ("drop_ack", "acknowledged_drops", "admin.drops")
    assert not [p for p in outside if any(w in p.read_text("utf-8") for w in words)]
