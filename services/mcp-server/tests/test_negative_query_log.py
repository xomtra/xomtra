"""Independent negative tests: no value of the house in the log of the MCP server (N467-1).

Written by a session other than the author of the fix (ADR 104 point 3).

Requirement under test: the log holds the kind of a failed query and what the caller sent,
never a value from the data and never the text of a DuckDB error that the client was not
shown. That holds at every level of ``XOMTRA_LOG_LEVEL``, for every tool, every kind of error
and both forms of an answer over HTTP.

The log is read where it is written: at every logger that has handlers of its own (FastMCP's
does not pass its records on) and in what FastMCP itself prints. A gap is ``xfail(strict=True)``
with the ID of the finding; the author of the fix removes the marker with the fix.
"""

import asyncio
import io
import logging
import re
import shutil
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import duckdb
import httpx2
import pytest
from fastmcp import Client

from hacore.lake import LakeSettings, connect, connect_local
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.data import DataAccess
from xomtra_mcp.server import create_server

MARK = "zq9houseword"
TOOLS: dict[str, dict[str, Any]] = {
    "ha_overview": {},
    "list_views": {},
    "search_catalog": {},
    "describe_entity": {"entity_id": "sensor.temp"},
    "get_timeseries": {"entity_id": "sensor.temp", "start": "1d"},
    "get_findings": {},
    "get_weekly_summary": {},
    "get_brief": {},
    "query_sql": {"sql": "SELECT 1 AS x"},
}
NO_LAKE = {"whoami", "server_info"}  # ask the lake for nothing but the ages of the data
LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR"]
HERE = "FROM states WHERE state LIKE 'zq9%'"  # the caller does not send the whole word
# Statements that make the views of the caller or read the record of the runs.
AROUND = re.compile(r"duckdb_(tables|views|columns)\(\)|^CREATE TEMP VIEW|^DESCRIBE|analysis_run")
FAILING = [
    "state::INTEGER",
    "state::DATE",
    "state::BOOLEAN",
    "state::UUID",
    "state::INTERVAL",
    "state::DECIMAL(3, 1)",
    "state::TIMESTAMPTZ",
    "state::INTEGER[]",
    "state::STRUCT(a INTEGER)",
    "state::ENUM('a')",
    "state::BIT",
    "state::JSON",
    "strptime(state, '%Y')",
    "strptime('2020', state)",
    "date_trunc(state, now())",
    "date_part(state, now())",
    "now() AT TIME ZONE state",
    "regexp_matches('a', '(' || state)",
    "format('{' || state || '}', 1)",
    "printf('%' || state, 1)",
    "json_extract('{}', '$[' || state)",
    "json_merge_patch('{}', state)",
    "map([state, state], [1, 2])",
    "from_base64(state || '!')",
    "unhex(state)",
    "(SELECT state FROM states)::INTEGER",
]
# These would repeat a value too; since ADR 162 the guard refuses them before they run.
REFUSED = ["error(state)", "list_aggregate([1], state)"]

ERRORS = [
    duckdb.ConversionException,
    duckdb.IOException,
    duckdb.InterruptException,
    duckdb.OutOfRangeException,
    duckdb.InvalidInputException,
    duckdb.InternalException,
    duckdb.OutOfMemoryException,
    duckdb.NotImplementedException,
    duckdb.Error,
]


class Log:
    """Everything that is logged, formatted with its traceback as a handler would."""

    def __init__(self, printed: Callable[[], str]) -> None:
        self.stream = io.StringIO()
        self.printed = printed

    def clear(self) -> None:
        self.text()
        self.stream.seek(0)
        self.stream.truncate()

    def text(self) -> str:
        # The printed form breaks long lines inside a frame.
        return self.stream.getvalue() + re.sub(r"[\s│]+", "", self.printed())


@pytest.fixture
def log(capsys: pytest.CaptureFixture[str]) -> Iterator[Log]:
    kept = Log(lambda: "".join(capsys.readouterr()))
    handler = logging.StreamHandler(kept.stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    named = [logging.getLogger(name) for name in list(logging.root.manager.loggerDict)]
    heads = [root, *(one for one in named if not one.propagate)]
    levels = {one: one.level for one in (root, *named)}
    for one in heads:
        one.addHandler(handler)
        one.setLevel(logging.DEBUG)
    yield kept
    for one in heads:
        one.removeHandler(handler)
    for one, level in levels.items():
        one.setLevel(level)


@pytest.fixture(scope="module")
def marked_paths(lake_paths: tuple[str, str]) -> tuple[str, str]:
    """The lake of the other tests with one state and one name more (a catalog of its own)."""
    catalog, files = lake_paths
    own = str(Path(catalog).with_name("query-log.ducklake"))
    shutil.copy(catalog, own)
    con = connect_local(own, files)
    con.execute(
        "INSERT INTO lake.silver.states (entity_id, domain, state, is_missing, last_updated, "
        "last_changed) VALUES ('sensor.temp', 'sensor', ?, FALSE, now(), now())",
        [MARK],
    )
    con.close()
    return own, files


@pytest.fixture
def house(marked_paths: tuple[str, str]) -> Iterator[DataAccess]:
    access = DataAccess.local(*marked_paths)
    yield access
    access.close()


def server(data: DataAccess, audit: MemoryAuditSink | None = None) -> Any:
    settings = Settings(auth_mode="none", host="127.0.0.1", dev_roles=["xomtra.Admin"])  # type: ignore[arg-type]
    return create_server(settings, data=data, audit=audit or MemoryAuditSink())


async def ask(srv: Any, tool: str, arguments: dict[str, Any]) -> tuple[bool, str]:
    async with Client(srv) as client:
        result = await client.call_tool(tool, arguments, raise_on_error=False)
    return result.is_error, "".join(getattr(part, "text", "") for part in result.content)


class Failing:
    """The connection of the lake whose statement number ``at`` fails with ``error``."""

    def __init__(self, con: Any, error: duckdb.Error) -> None:
        self.con, self.error = con, error
        self.at = 0
        self.seen: list[str] = []

    def cursor(self) -> Any:
        return _Cursor(self, self.con.cursor())

    def __getattr__(self, name: str) -> Any:
        return getattr(self.con, name)


class _Cursor:
    def __init__(self, head: Failing, cur: Any) -> None:
        self.head, self.cur = head, cur

    def execute(self, *arguments: Any) -> Any:
        self.head.seen.append(arguments[0])
        if len(self.head.seen) == self.head.at:
            raise self.head.error
        self.cur.execute(*arguments)
        return self

    def __getattr__(self, name: str) -> Any:
        return getattr(self.cur, name)


async def failures(data: DataAccess, tool: str, error: duckdb.Error, log: Log) -> dict[str, bool]:
    """Statement -> whether its failure put the text of the error into the log."""
    head = Failing(data._con, error)
    data._con = head  # type: ignore[assignment]
    try:
        srv = server(data)
        assert not (await ask(srv, tool, TOOLS[tool]))[0]
        found: dict[str, bool] = {}
        for number in range(1, len(head.seen) + 1):
            log.clear()
            head.seen, head.at = [], number
            failed, told = await ask(srv, tool, TOOLS[tool])
            assert not (failed and MARK in told)
            if len(head.seen) < number:
                continue  # the ages of the data are read beside the call, not each time
            statement = head.seen[number - 1]
            found[statement] = found.get(statement, False) or MARK in log.text()
        return found
    finally:
        data._con = head.con


@pytest.mark.parametrize(
    "name", ["xomtra_mcp.data", "fastmcp.server.server", "sse_starlette.sse", "xomtra.audit"]
)
def test_the_word_is_in_the_log_when_somebody_puts_it_there(log: Log, name: str) -> None:
    """Otherwise the tests below could pass because they read the wrong log."""
    logger = logging.getLogger(name)
    level = logger.level
    # A server made by an earlier test keeps sse_starlette at INFO in the whole process
    # (N467-4); here the question is only whether the fixture reads this logger.
    logger.setLevel(logging.DEBUG)
    try:
        for chained in (True, False):
            log.clear()
            try:
                try:
                    raise duckdb.ConversionException(MARK)
                except duckdb.Error as err:
                    raise ValueError("kind only") from (err if chained else None)
            except ValueError:
                logger.debug("failed", exc_info=True)
            assert (MARK in log.text()) is chained
    finally:
        logger.setLevel(level)


async def test_every_tool_of_the_server_is_tested_here(house: DataAccess) -> None:
    async with Client(server(house)) as client:
        assert {tool.name for tool in await client.list_tools()} == TOOLS.keys() | NO_LAKE


@pytest.mark.parametrize("made", FAILING)
async def test_a_failed_query_logs_its_kind_and_no_value(
    house: DataAccess, log: Log, made: str
) -> None:
    audit = MemoryAuditSink()
    failed, told = await ask(server(house, audit), "query_sql", {"sql": f"SELECT {made} {HERE}"})
    text = log.text()
    assert failed, told
    assert MARK not in told
    assert MARK not in text
    assert "Error calling tool 'query_sql'" in text
    assert re.search(r"Query ?[Ff]ailed", text)  # it ran: a refusal has no value to show
    assert MARK not in str(audit.records)
    assert [r.outcome for r in audit.records] == ["error"]


@pytest.mark.parametrize("made", REFUSED)
async def test_a_refused_query_does_not_run_and_logs_no_value(
    house: DataAccess, log: Log, made: str
) -> None:
    audit = MemoryAuditSink()
    failed, told = await ask(server(house, audit), "query_sql", {"sql": f"SELECT {made} {HERE}"})
    text = log.text()
    assert failed, told
    assert not re.search(r"Query ?[Ff]ailed", text)
    assert MARK not in told + text + str(audit.records)


@pytest.mark.parametrize(
    ("tool", "error"),
    [("query_sql", error) for error in ERRORS]
    + [(t, e) for t in TOOLS if t not in ("list_views", "query_sql") for e in ERRORS[:2]],
)
async def test_no_tool_logs_the_text_of_an_error_of_its_query(
    house: DataAccess, log: Log, tool: str, error: type[duckdb.Error]
) -> None:
    """What a tool reads of the house. For the statements around it see N467-5."""
    found = await failures(house, tool, error(f"Some Error: {MARK}"), log)
    own = {text: leaked for text, leaked in found.items() if not AROUND.search(text)}
    assert own
    assert not any(own.values()), own


async def test_the_rest_of_an_error_of_the_query_is_not_logged(house: DataAccess, log: Log) -> None:
    """The client is shown the first line only, so the log has no more of it."""
    error = duckdb.BinderException(f"Binder Error: no such column\n\nLINE 1: {MARK}")
    found = await failures(house, "query_sql", error, log)
    assert not next(leaked for text, leaked in found.items() if not AROUND.search(text))


@pytest.mark.parametrize("tool", list(TOOLS))
async def test_no_statement_of_a_tool_logs_the_text_of_its_error(
    house: DataAccess, log: Log, tool: str
) -> None:
    """When the catalog is away, the first statement of a call fails with its address."""
    found = await failures(house, tool, duckdb.IOException(f"IO Error: {MARK}"), log)
    assert any(AROUND.search(text) for text in found)
    assert not any(found.values()), found


def test_an_error_of_the_catalog_does_not_repeat_its_password(
    lake_paths: tuple[str, str], tmp_path: Path
) -> None:
    """The lake is opened at the start, and what comes out there ends in the log."""
    settings = LakeSettings(
        pg_host="127.0.0.1",
        pg_port=1,  # nobody listens
        pg_db="placeholder",
        pg_user="placeholder",
        pg_password=MARK,
        local_data_path=str(tmp_path),
    )
    with pytest.raises(duckdb.Error) as error:
        connect(settings, read_only=True)
    assert "onnect" in str(error.value)
    assert MARK not in str(error.value)


async def test_a_query_that_takes_too_long_logs_no_value(
    marked_paths: tuple[str, str], log: Log
) -> None:
    access = DataAccess.local(*marked_paths, query_timeout=0.2)
    sql = "SELECT max(a.state || b.state || c.state || d.state) FROM states a, states b, states c, states d"  # noqa: E501
    failed, told = await ask(server(access), "query_sql", {"sql": sql})
    access.close()
    assert failed
    assert "cancelled" in told
    assert MARK not in log.text()


async def test_a_call_that_the_client_gives_up_logs_no_value(house: DataAccess, log: Log) -> None:
    """The query goes on in its thread and fails after nobody waits for it."""
    audit = MemoryAuditSink()
    going, go = threading.Event(), threading.Event()
    timed = house._timed

    def later(cur: Any, fn: Any) -> Any:
        going.set()
        assert go.wait(30)
        return timed(cur, fn)

    house._timed = later  # type: ignore[method-assign]
    async with Client(server(house, audit)) as client:
        call = asyncio.create_task(
            client.call_tool("query_sql", {"sql": f"SELECT state::INTEGER {HERE}"})
        )
        assert await asyncio.to_thread(going.wait, 30)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        for _ in range(500):
            if audit.records:
                break
            await asyncio.sleep(0.02)
        assert [r.error for r in audit.records] == ["cancelled"]
        go.set()
        text = ""
        for _ in range(500):
            text += log.text()
            if "Query failed on a value" in text:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)  # what the end of the thread itself would log
    assert "Query failed on a value" in text
    assert MARK not in text + log.text()


def test_a_server_keeps_the_log_of_the_answers_at_info(house: DataAccess) -> None:
    logger = logging.getLogger("sse_starlette")
    level = logger.level
    try:
        logger.setLevel(logging.DEBUG)
        server(house)
        assert not logging.getLogger("sse_starlette.sse").isEnabledFor(logging.DEBUG)
    finally:
        logger.setLevel(level)


async def over_http(srv: Any, protocol: str, tool: str, arguments: dict[str, Any]) -> str:
    """One call as a client of that protocol makes it; the body of the answer."""
    app = srv.http_app(transport="http")
    heads = {"accept": "application/json, text/event-stream", "mcp-protocol-version": protocol}
    who = {
        "protocolVersion": protocol,
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"},
    }
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://127.0.0.1", headers=heads
        ) as http,
    ):

        async def send(method: str, params: dict[str, Any], number: int | None) -> Any:
            body = {"jsonrpc": "2.0", "method": method, "params": params}
            answer = await http.post("/mcp", json=body | ({"id": number} if number else {}))
            assert answer.is_success, answer.text
            return answer

        first = await send("initialize", who, 1)
        http.headers["mcp-session-id"] = first.headers["mcp-session-id"]
        await send("notifications/initialized", {}, None)
        return str((await send("tools/call", {"name": tool, "arguments": arguments}, 2)).text)


@pytest.mark.parametrize("level", LEVELS)
async def test_an_answer_over_http_is_not_in_the_log(
    house: DataAccess, log: Log, level: str
) -> None:
    """The form of an answer that clients of the protocol of 2025 get: a stream of events."""
    logging.getLogger().setLevel(level)
    body = await over_http(
        server(house), "2025-06-18", "query_sql", {"sql": f"SELECT state {HERE}"}
    )
    if MARK not in body:
        pytest.fail(body)
    assert MARK not in log.text()


@pytest.mark.parametrize("level", LEVELS)
async def test_a_failed_query_over_http_is_not_in_the_log(
    house: DataAccess, log: Log, level: str
) -> None:
    logging.getLogger().setLevel(level)
    sql = f"SELECT state::INTEGER {HERE}"
    body = await over_http(server(house), "2025-06-18", "query_sql", {"sql": sql})
    assert "the value is not shown" in body
    assert MARK not in body
    assert MARK not in log.text()
