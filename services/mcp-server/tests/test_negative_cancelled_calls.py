"""Independent negative tests of #379, part 1: a cancelled call leaves a record (ADR 040).

Written by another session than the code (ADR 104). The question of every test: can a
caller end a call in a way that leaves no record, two records, or a record that says
something else than what happened? Synthetic data only.
"""

import asyncio
import socket
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
import uvicorn
from fastmcp import Client
from fastmcp.exceptions import ToolError

from xomtra_mcp import guard
from xomtra_mcp.audit import AuditError, AuditRecord, MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.data import QueryFailed
from xomtra_mcp.guard import PolicyMiddleware
from xomtra_mcp.identity import Identity
from xomtra_mcp.policy import Policy
from xomtra_mcp.server import create_server

READER, ADMIN = "xomtra.Reader", "xomtra.Admin"
SQL = {"sql": "SELECT 1"}
# Every tool that reads the house, with arguments that pass its schema.
DATA_TOOLS: dict[str, dict[str, Any]] = {
    "ha_overview": {},
    "search_catalog": {"query": "x"},
    "describe_entity": {"entity_id": "sensor.x"},
    "list_views": {},
    "get_timeseries": {"entity_id": "sensor.x"},
    "get_findings": {},
    "get_weekly_summary": {},
    "get_brief": {},
    "query_sql": SQL,
}


class Data:
    """Every method waits in its thread until the test lets it go."""

    def __init__(self, *, wait: bool = True, error: Exception | None = None) -> None:
        self.started, self.release = threading.Event(), threading.Event()
        self.calls, self.error = 0, error
        if not wait:
            self.release.set()

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)

        def method(*_a: Any, **_k: Any) -> dict[str, Any]:
            self.calls += 1
            self.started.set()
            self.release.wait(10)
            if self.error is not None:
                raise self.error
            return {"rows": [["secret-row"]], "row_count": 1}

        return method


class GatedSink(MemoryAuditSink):
    """The record is stored only once the test opens the gate."""

    def __init__(self) -> None:
        super().__init__()
        self.writing, self.gate = asyncio.Event(), asyncio.Event()

    async def write(self, record: AuditRecord) -> None:
        self.writing.set()
        await self.gate.wait()
        await super().write(record)


class FailingSink(MemoryAuditSink):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error, self.attempts = error, 0

    async def write(self, record: AuditRecord) -> None:
        self.attempts += 1
        raise self.error


def server(data: Any, audit: Any, role: str = READER) -> Any:
    settings = Settings(auth_mode="none", host="127.0.0.1", dev_roles=[role])
    return create_server(settings, data=data, audit=audit)


@asynccontextmanager
async def over_http(app: Any) -> AsyncIterator[str]:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    web = uvicorn.Server(
        uvicorn.Config(app.http_app(), log_level="critical", timeout_graceful_shutdown=2)
    )
    task = asyncio.create_task(web.serve([sock]))
    try:
        await until(lambda: web.started)
        yield f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
    finally:
        web.should_exit = True
        await task


async def until(done: Callable[[], bool]) -> None:
    end = time.monotonic() + 8
    while not done():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.01)


async def cancel(task: asyncio.Task[Any]) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def call(client: Any, tool: str = "query_sql", args: dict[str, Any] | None = None) -> Any:
    return asyncio.create_task(client.call_tool(tool, SQL if args is None else args))


async def test_the_list_of_data_tools_is_complete() -> None:
    """A new tool belongs in DATA_TOOLS, so that its cancellation is tried too."""
    async with Client(server(Data(wait=False), MemoryAuditSink(), ADMIN)) as client:
        names = {t.name for t in await client.list_tools()}
    assert names - {"whoami", "server_info"} == set(DATA_TOOLS)


@pytest.mark.parametrize("tool", list(DATA_TOOLS))
async def test_every_data_tool_leaves_one_record_when_cancelled(tool: str) -> None:
    data, audit = Data(), MemoryAuditSink()
    try:
        async with Client(server(data, audit, ADMIN)) as client:
            task = call(client, tool, DATA_TOOLS[tool])
            await until(data.started.is_set)
            assert audit.records == []
            await cancel(task)
            await until(lambda: bool(audit.records))
            data.release.set()  # the query ends in its thread: no second record
            await asyncio.sleep(0.1)
    finally:
        data.release.set()
    (record,) = audit.records
    assert (record.tool, record.arguments) == (tool, DATA_TOOLS[tool])
    assert (record.decision, record.outcome, record.error) == ("allowed", "error", "cancelled")
    assert (record.subject, record.roles, record.idp) == ("dev", [ADMIN], "dev")
    assert record.row_count is None  # the client got no rows
    assert record.duration_ms is not None


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_a_call_cancelled_over_http_leaves_one_record(mode: Any) -> None:
    """Both protocol eras: ``notifications/cancelled`` and a closed connection."""
    data, audit = Data(), MemoryAuditSink()
    try:
        async with over_http(server(data, audit)) as url:
            async with Client(url, mode=mode) as client:
                task = call(client)
                await until(data.started.is_set)
                await cancel(task)
                await until(lambda: bool(audit.records))
            data.release.set()
            await asyncio.sleep(0.1)
    finally:
        data.release.set()
    assert [(r.outcome, r.error) for r in audit.records] == [("error", "cancelled")]


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_a_call_running_at_the_shutdown_leaves_one_record(mode: Any) -> None:
    data, audit = Data(), MemoryAuditSink()
    task: asyncio.Task[Any] | None = None

    async def one(url: str) -> None:
        async with Client(url, mode=mode) as client:
            await client.call_tool("query_sql", SQL)

    try:
        async with over_http(server(data, audit)) as url:
            task = asyncio.create_task(one(url))
            await until(data.started.is_set)
        await until(lambda: bool(audit.records))
    finally:
        data.release.set()
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert [(r.outcome, r.error) for r in audit.records] == [("error", "cancelled")]


async def test_only_the_cancelled_call_of_a_session_is_cancelled() -> None:
    data, audit = Data(), MemoryAuditSink()
    try:
        async with Client(server(data, audit)) as client:
            first = call(client, args={"sql": "SELECT 1 AS first"})
            second = call(client, args={"sql": "SELECT 2 AS second"})
            await until(lambda: data.calls == 2)
            await cancel(first)
            await until(lambda: bool(audit.records))
            data.release.set()
            assert (await second).data["row_count"] == 1
    finally:
        data.release.set()
    assert [(r.arguments["sql"], r.outcome, r.error, r.row_count) for r in audit.records] == [
        ("SELECT 1 AS first", "error", "cancelled", None),
        ("SELECT 2 AS second", "ok", None, 1),
    ]


async def test_the_cancellation_goes_on_after_the_record() -> None:
    """The middleware records the call but never turns a cancelled call into an answer."""
    audit, started = MemoryAuditSink(), asyncio.Event()
    middleware = PolicyMiddleware(
        Policy.load(), audit, lambda: Identity(True, subject="u1", roles=(READER,), idp="ha")
    )

    async def tool(_: Any) -> Any:
        started.set()
        await asyncio.Event().wait()

    context: Any = SimpleNamespace(message=SimpleNamespace(name="query_sql", arguments=SQL))
    call_next: Any = tool
    task = asyncio.create_task(middleware.on_call_tool(context, call_next))
    await started.wait()
    await cancel(task)
    assert [(r.subject, r.outcome, r.error) for r in audit.records] == [
        ("u1", "error", "cancelled")
    ]


# What is being recorded when the client cancels: the record keeps what happened.
WHILE_WRITING: dict[str, tuple[Data, str, tuple[str, str, str | None]]] = {
    "answered": (Data(wait=False), "query_sql", ("allowed", "ok", None)),
    "refused": (Data(wait=False), "no_such_tool", ("denied", "denied", "tool not permitted")),
    "failed": (
        Data(wait=False, error=QueryFailed("no such column")),
        "query_sql",
        ("allowed", "error", "no such column"),
    ),
    "broken": (
        Data(wait=False, error=RuntimeError("internal")),
        "query_sql",
        ("allowed", "error", "RuntimeError"),
    ),
}


@pytest.mark.parametrize("case", list(WHILE_WRITING))
async def test_cancelling_during_the_write_changes_nothing(case: str) -> None:
    data, tool, expected = WHILE_WRITING[case]
    audit = GatedSink()
    async with Client(server(data, audit)) as client:
        task = call(client, tool)
        await until(audit.writing.is_set)
        await cancel(task)
        await asyncio.sleep(0.1)  # the cancellation reaches the server during the write
        assert audit.records == []
        audit.gate.set()
        await until(lambda: bool(audit.records))
        await asyncio.sleep(0.1)
    assert [(r.decision, r.outcome, r.error) for r in audit.records] == [expected]


@pytest.mark.parametrize("error", [AuditError("down"), RuntimeError("driver")], ids=str)
async def test_a_failing_store_is_asked_once_and_the_session_goes_on(error: Exception) -> None:
    data, audit = Data(), FailingSink(error)
    try:
        async with Client(server(data, audit)) as client:
            task = call(client)
            await until(data.started.is_set)
            await cancel(task)
            await until(lambda: audit.attempts == 1)
            await asyncio.sleep(0.1)
            assert audit.attempts == 1
            assert await client.list_tools()
    finally:
        data.release.set()


async def test_a_store_that_hangs_holds_a_cancelled_call_only_for_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(guard, "AUDIT_WRITE_SECONDS", 0.3)
    data, audit = Data(), GatedSink()
    try:
        async with Client(server(data, audit)) as client:
            task = call(client)
            await until(data.started.is_set)
            await cancel(task)
            await until(audit.writing.is_set)
            await asyncio.sleep(0.6)
            audit.gate.set()  # too late: the write was given up, nothing waits for it
            await asyncio.sleep(0.1)
            assert audit.records == []
            assert await client.list_tools()
    finally:
        data.release.set()


async def test_a_store_that_hangs_gives_no_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guard, "AUDIT_WRITE_SECONDS", 0.2)
    async with Client(server(Data(wait=False), GatedSink())) as client:
        with pytest.raises(ToolError) as refused:
            await asyncio.wait_for(client.call_tool("query_sql", SQL), 5)
    assert str(refused.value) == "Audit is unavailable, the call was refused"
