"""A cancelled call leaves an audit record like any other (ADR 040)."""

import asyncio
import json
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from xomtra_mcp import guard
from xomtra_mcp.audit import (
    AuditError,
    AuditRecord,
    MemoryAuditSink,
    PostgresAuditSink,
    storable_json,
    storable_text,
)
from xomtra_mcp.config import Settings
from xomtra_mcp.server import create_server


class SlowData:
    """``query_sql`` answers only once the test allows it."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def query_sql(self, *_a: Any, **_k: Any) -> dict[str, Any]:
        self.started.set()
        self.release.wait(10)
        return {"rows": [], "row_count": 0}

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *_a, **_k: {}


class SlowSink(MemoryAuditSink):
    def __init__(self) -> None:
        super().__init__()
        self.writing = asyncio.Event()

    async def write(self, record: AuditRecord) -> None:
        self.writing.set()
        await asyncio.sleep(0.2)
        await super().write(record)


class BrokenSink(MemoryAuditSink):
    attempts = 0

    async def write(self, record: AuditRecord) -> None:
        self.attempts += 1
        raise AuditError("down")


class HangingSink(MemoryAuditSink):
    async def write(self, record: AuditRecord) -> None:
        await asyncio.Event().wait()


def server(data: Any, audit: Any) -> Any:
    settings = Settings(auth_mode="none", host="127.0.0.1", dev_roles=["xomtra.Reader"])  # type: ignore[arg-type]
    return create_server(settings, data=data, audit=audit)


async def until(done: Callable[[], bool]) -> None:
    end = time.monotonic() + 5
    while not done():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.01)


async def cancel(task: asyncio.Task[Any]) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_call_cancelled_while_the_query_runs_is_audited() -> None:
    data, audit = SlowData(), MemoryAuditSink()
    try:
        async with Client(server(data, audit)) as client:
            task = asyncio.create_task(client.call_tool("query_sql", {"sql": "SELECT 1"}))
            await until(data.started.is_set)
            await cancel(task)
            await until(lambda: bool(audit.records))
    finally:
        data.release.set()
    (record,) = audit.records
    assert (record.tool, record.decision, record.outcome) == ("query_sql", "allowed", "error")
    assert record.error == "cancelled"
    assert record.arguments == {"sql": "SELECT 1"}
    assert record.duration_ms is not None


async def test_a_call_cancelled_during_the_access_check_is_audited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data, audit, checking = SlowData(), MemoryAuditSink(), asyncio.Event()

    async def access(_self: Any) -> Any:
        checking.set()
        await asyncio.Event().wait()

    async with Client(server(data, audit)) as client:
        monkeypatch.setattr(guard.PolicyMiddleware, "_access", access)
        task = asyncio.create_task(client.call_tool("query_sql", {"sql": "SELECT 1"}))
        await until(checking.is_set)
        await cancel(task)
        await until(lambda: bool(audit.records))
    (record,) = audit.records
    assert (record.tool, record.decision, record.outcome) == ("query_sql", "denied", "error")
    assert record.error == "cancelled before the access check"
    assert (record.subject, record.idp, record.roles) == ("dev", "dev", ["xomtra.Reader"])
    assert record.arguments == {"sql": "SELECT 1"}
    assert not data.started.is_set()


async def test_a_call_whose_access_check_fails_is_audited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data, audit = SlowData(), MemoryAuditSink()

    async def access(_self: Any) -> Any:
        raise RuntimeError("detail that stays out of the audit")

    async with Client(server(data, audit)) as client:
        monkeypatch.setattr(guard.PolicyMiddleware, "_access", access)
        with pytest.raises(Exception):  # noqa: B017, PT011 - any refusal
            await client.call_tool("query_sql", {"sql": "SELECT 1"})
    (record,) = audit.records
    assert (record.decision, record.outcome, record.error) == ("denied", "error", "RuntimeError")
    assert record.subject == "dev"
    assert not data.started.is_set()


async def test_a_call_cancelled_while_the_record_is_written_is_audited_once() -> None:
    data, audit = SlowData(), SlowSink()
    data.release.set()
    async with Client(server(data, audit)) as client:
        task = asyncio.create_task(client.call_tool("query_sql", {"sql": "SELECT 1"}))
        await until(audit.writing.is_set)
        await cancel(task)
        await until(lambda: bool(audit.records))
        await asyncio.sleep(0.3)
    assert [r.outcome for r in audit.records] == ["ok"]


async def test_a_cancelled_call_with_the_audit_down_keeps_the_session() -> None:
    data, audit = SlowData(), BrokenSink()
    try:
        async with Client(server(data, audit)) as client:
            task = asyncio.create_task(client.call_tool("query_sql", {"sql": "SELECT 1"}))
            await until(data.started.is_set)
            await cancel(task)
            await until(lambda: audit.attempts == 1)
            assert await client.list_tools()
    finally:
        data.release.set()


async def test_no_error_of_the_store_replaces_the_cancellation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Odd(MemoryAuditSink):
        async def write(self, record: AuditRecord) -> None:
            raise RuntimeError("driver")

    call = guard._AuditedCall(Odd(), AuditRecord("query_sql", "allowed", "ok", {}))
    await call.finish_cancelled("cancelled")
    assert "A cancelled call was not stored in the audit" in caplog.text


async def test_an_audit_that_hangs_refuses_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guard, "AUDIT_WRITE_SECONDS", 0.2)
    data = SlowData()
    data.release.set()
    async with Client(server(data, HangingSink())) as client:
        with pytest.raises(ToolError, match="Audit is unavailable"):
            await asyncio.wait_for(client.call_tool("query_sql", {"sql": "SELECT 1"}), 5)


async def test_a_cancelled_call_with_the_audit_database_down_is_in_the_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The JSON line is written before the database is asked, so the record is not lost."""
    data, audit = SlowData(), PostgresAuditSink("host=127.0.0.1 port=1 dbname=none")
    caplog.set_level(logging.INFO, logger="xomtra.audit")

    def lines() -> list[dict[str, Any]]:
        found = [r.getMessage() for r in caplog.records if r.name == "xomtra.audit"]
        return [json.loads(m) for m in found if m.startswith("{")]

    try:
        async with Client(server(data, audit)) as client:
            task = asyncio.create_task(client.call_tool("query_sql", {"sql": "SELECT 1"}))
            await until(data.started.is_set)
            await cancel(task)
            await until(lambda: bool(lines()))
    finally:
        data.release.set()
    (line,) = lines()
    assert (line["tool"], line["outcome"], line["error"]) == ("query_sql", "error", "cancelled")
    assert line["arguments"] == {"sql": "SELECT 1"}


@pytest.mark.parametrize(
    ("value", "stored"),
    [
        ({"a": "x\0y", "\ud800": 1}, {"a": "x\ufffdy", "\ufffd": 1}),
        ({"a": ["\U0001f600", "\\u0000", "\\ud800"]}, None),
        (
            {"a": float("nan"), "b": [float("-inf"), "\0"]},
            {"a": "NaN", "b": ["-Infinity", "\ufffd"]},
        ),
    ],
)
def test_arguments_the_database_refuses_are_replaced(value: Any, stored: Any) -> None:
    assert json.loads(storable_json(value)) == (value if stored is None else stored)


def test_text_the_database_refuses_is_replaced() -> None:
    assert storable_text("a\0b\udfff\U0001f600") == "a\ufffdb\ufffd\U0001f600"
    assert storable_text(None) is None
