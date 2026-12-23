"""Independent negative tests of #379, part 3: a caller cannot keep a call out of the store.

Written by another session than the code (ADR 104); regressions of its findings
N379-1 to N379-3. The Postgres test needs ``XOMTRA_TEST_PG_DSN`` (a superuser); CI sets it.
"""

import asyncio
import json
import logging
import os
import threading
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from typing import Any

import pytest
from fastmcp import Client

from hacore import migrations as mig
from xomtra_mcp import guard
from xomtra_mcp.audit import AuditRecord, LogAuditSink, MemoryAuditSink, PostgresAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.reader_filter import CachedReaderFilter
from xomtra_mcp.server import create_server


class Data:
    """Every method waits in its thread until the test lets it go."""

    def __init__(self) -> None:
        self.calls, self.release = 0, threading.Event()

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)

        def method(*_a: Any, **_k: Any) -> dict[str, Any]:
            self.calls += 1
            self.release.wait(10)
            return {"rows": [], "row_count": 0}

        return method


def server(data: Any, audit: Any, reader_filter: Any = None) -> Any:
    settings = Settings(auth_mode="none", host="127.0.0.1", dev_roles=["xomtra.Reader"])
    return create_server(settings, data=data, audit=audit, reader_filter=reader_filter)


async def until(done: Any) -> None:
    async with asyncio.timeout(8):
        while not done():
            await asyncio.sleep(0.01)


async def cancel(task: asyncio.Task[Any]) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_queries_that_go_on_do_not_hold_up_the_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(2))
    monkeypatch.setattr(guard, "AUDIT_WRITE_SECONDS", 1.0)
    stored: list[AuditRecord] = []
    monkeypatch.setattr(PostgresAuditSink, "_insert", lambda _self, r: stored.append(r))
    data = Data()
    try:
        async with Client(server(data, PostgresAuditSink("unused"))) as client:
            tasks = [
                asyncio.create_task(client.call_tool("query_sql", {"sql": "SELECT 1"}))
                for _ in range(2)
            ]
            await until(lambda: data.calls == 2)  # every shared thread is taken
            for task in tasks:
                await cancel(task)
            await until(lambda: len(stored) == 2)  # while the queries still run
            assert not data.release.is_set()
    finally:
        data.release.set()
    assert [(r.outcome, r.error) for r in stored] == [("error", "cancelled")] * 2


async def test_a_call_cancelled_before_the_access_check_is_recorded() -> None:
    gate, asked = threading.Event(), threading.Event()
    slow = False

    def source() -> dict[str, Any]:
        if slow:
            asked.set()
            gate.wait(5)
        return {}

    data, audit = Data(), MemoryAuditSink()
    try:
        async with Client(server(data, audit, CachedReaderFilter(source, ttl=0))) as client:
            slow = True
            task = asyncio.create_task(client.call_tool("query_sql", {"sql": "SELECT 1"}))
            await until(asked.is_set)
            await cancel(task)
            await until(lambda: bool(audit.records))
            slow = False
            gate.set()
            await asyncio.sleep(0.1)
    finally:
        gate.set()
        data.release.set()
    (record,) = audit.records
    assert (record.tool, record.decision, record.outcome) == ("query_sql", "denied", "error")
    assert (record.subject, record.arguments) == ("dev", {"sql": "SELECT 1"})
    assert record.error is not None
    assert "cancelled" in record.error
    assert data.calls == 0


async def test_the_log_line_of_any_text_can_be_written(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="xomtra.audit")
    arguments = {"a": "\0 \ud800 \udfff ž \U0001f600", "\ud800": 1}
    await LogAuditSink().write(AuditRecord("t\ud800", "denied", "denied", arguments))
    line = caplog.records[-1].getMessage()
    line.encode("utf-8")
    assert "ž \U0001f600" in json.loads(line)["arguments"]["a"]


@pytest.fixture
def store() -> Iterator[tuple[str, Any]]:
    """A migrated audit database: the DSN of the MCP server's role, and a superuser's cursor."""
    psycopg2 = pytest.importorskip("psycopg2")
    dsn, suffix = os.environ["XOMTRA_TEST_PG_DSN"], uuid.uuid4().hex[:10]
    name = f"neg379_{suffix}"
    params = ("audit_user", "audit_admin_user", "ops_user")
    roles = {p: f"neg379_{i}_{suffix}" for i, p in enumerate(params)}
    su = psycopg2.connect(dsn)
    su.autocommit = True
    with su.cursor() as cur:
        for role in roles.values():
            cur.execute(f"CREATE ROLE {role}")
        cur.execute(f"CREATE DATABASE {name}")
    try:
        with closing(psycopg2.connect(dsn, dbname=name)) as conn:
            mig.migrate(
                conn,
                mig.load("audit"),
                mig.Params({**roles, "audit_db": name}, {"audit_retention_days": 90}),
                lambda n: '"' + n.replace('"', '""') + '"',
                version="test",
            )
            conn.autocommit = True
            with conn.cursor() as cur:
                yield (
                    psycopg2.extensions.make_dsn(
                        dsn, dbname=name, options=f"-c role={roles['audit_user']}"
                    ),
                    cur,
                )
    finally:
        with su.cursor() as cur:
            cur.execute(f"DROP DATABASE {name} WITH (FORCE)")
            for role in roles.values():
                cur.execute(f"DROP ROLE {role}")
        su.close()


# What a caller sends, and what the record keeps of it.
ODD = [
    ("SELECT 1 -- \0", "SELECT 1 -- \ufffd"),
    ("SELECT 1 -- \ud800", "SELECT 1 -- \ufffd"),
    ("SELECT 1 -- \udfff", "SELECT 1 -- \ufffd"),
    ("SELECT 1 -- \udc00\ud800", "SELECT 1 -- \ufffd\ufffd"),
    ("SELECT 1 -- \\\0", "SELECT 1 -- \\\ufffd"),
    (r"SELECT 1 -- \u0000 \ud800", r"SELECT 1 -- \u0000 \ud800"),
]


@pytest.mark.skipif(not os.environ.get("XOMTRA_TEST_PG_DSN"), reason="needs XOMTRA_TEST_PG_DSN")
async def test_no_text_of_a_caller_keeps_a_call_out_of_postgres(store: tuple[str, Any]) -> None:
    dsn, cur = store
    sink = PostgresAuditSink(dsn)
    data = Data()
    data.release.set()
    expected = []
    async with Client(server(data, sink)) as client:
        for sql, kept in ODD:
            result = await client.call_tool("query_sql", {"sql": sql}, raise_on_error=False)
            assert not result.is_error, repr(sql)
            expected.append(("query_sql", "ok", kept))
        await client.call_tool("no\0tool", {"\0": "\ud800"}, raise_on_error=False)
        expected.append(("no\ufffdtool", "denied", None))
        data.release.clear()
        calls = data.calls
        task = asyncio.create_task(client.call_tool("query_sql", {"sql": "SELECT 1 -- \0"}))
        await until(lambda: data.calls > calls)
        await cancel(task)
        expected.append(("query_sql", "error", "SELECT 1 -- \ufffd"))
        rows: list[Any] = []

        def stored() -> bool:
            cur.execute("SELECT tool, outcome, arguments->>'sql' FROM audit.tool_call ORDER BY id")
            rows[:] = cur.fetchall()
            return len(rows) >= len(expected)

        await until(stored)
        data.release.set()
    assert rows == expected
    if sink._conn is not None:
        sink._conn.close()
