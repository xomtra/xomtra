"""Independent negative tests: no value of a source in the log of the server.

Written by another session than the code (ADR 104). The log has the kind of a failed query
and what the caller sent, and never a value, at every level and for every tool.
"""

import io
import logging
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import duckdb
import pytest
from fastmcp import Client

from spike.common import store
from spike.common.store import Stored
from spike.server.server import build
from spike.server.tests.lake import served
from spike.synth import Shape, make
from spike.synth.tests import contracts
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.identity import Identity

MARK = "zq9sourceword"
HERE = "FROM commvault_clients"
DATASETS = [
    Stored("commvault", contracts.CLIENTS),
    Stored("commvault", contracts.PLANS),
    Stored("commvault", contracts.JOBS, "end_utc"),
    Stored("commvault", contracts.STORAGE, "time_utc"),
    Stored("cmdb", contracts.CI),
    Stored("cmdb", contracts.APPLICATIONS),
    Stored("cmdb", contracts.APPLICATION_ITEMS),
]
# describe_dataset reads the contract only and asks the lake nothing.
TOOLS: dict[str, dict[str, Any]] = {
    "describe_source": {},
    "describe_column": {"view": "commvault_jobs", "column": "status"},
    "query_sql": {"sql": "SELECT 1 AS one"},
    "get_reconciliation": {},
    "get_application_backup": {},
}
# What of the data is in a good answer; the tools that describe tell of columns only.
TOLD = {
    "query_sql": MARK,
    "get_reconciliation": '"ci_id":"CI0',
    "get_application_backup": '"app_id":"APP0',
}
FAILING = [
    "display_name::INTEGER",
    "display_name::TIMESTAMPTZ",
    "display_name::UUID",
    "display_name::ENUM('a')",
    "display_name::JSON",
    "strptime(display_name, '%Y')",
    "date_trunc(display_name, now())",
    "now() AT TIME ZONE display_name",
    "regexp_matches('a', '(' || display_name)",
    "format('{' || display_name || '}', 1)",
    "json_extract('{}', '$[' || display_name)",
    "map([display_name, display_name], [1, 2])",
    "from_base64(display_name || '!')",
]
ERRORS = [
    duckdb.InterruptException,
    duckdb.ConversionException,
    duckdb.OutOfRangeException,
    duckdb.InvalidInputException,
    duckdb.IOException,
    duckdb.InternalException,
    duckdb.Error,
]


class Log:
    def __init__(self, printed: Callable[[], str]) -> None:
        self.stream, self.printed = io.StringIO(), printed

    def text(self) -> str:
        """Also what FastMCP prints itself, without the frame that breaks its lines."""
        return self.stream.getvalue() + re.sub(r"[\s│]+", "", self.printed())


@pytest.fixture
def log(capsys: pytest.CaptureFixture[str]) -> Iterator[Log]:
    kept = Log(lambda: "".join(capsys.readouterr()))
    handler = logging.StreamHandler(kept.stream)
    named = [logging.getLogger(name) for name in list(logging.root.manager.loggerDict)]
    heads = [logging.getLogger(), *(one for one in named if not one.propagate)]
    levels = {one: one.level for one in heads}
    for one in heads:
        one.addHandler(handler)
        one.setLevel(logging.DEBUG)
    yield kept
    for one, level in levels.items():
        one.removeHandler(handler)
        one.setLevel(level)


def fill(con: duckdb.DuckDBPyConnection) -> None:
    made = make(Shape(clients=40, days=21))
    tables = made["commcell"] | made["cmdb"] | {"ci": made["cmdb"]["items"]}
    names = {"display_name", "name", "owner", "pool"}
    for stored in DATASETS:
        rows = [
            {
                name: f"{MARK} {number}" if name in names else value
                for name, value in row.items()
                if value is not None and name in stored.columns
            }
            for number, row in enumerate(tables[stored.dataset.name])
        ]
        store.write(con, stored, rows, datetime(2026, 1, 5, 3, tzinfo=UTC))


@pytest.fixture(scope="module")
def lake(tmp_path_factory: pytest.TempPathFactory) -> duckdb.DuckDBPyConnection:
    return served(tmp_path_factory.mktemp("lake") / "lake.db", fill)


async def ask(
    con: Any, tool: str, arguments: dict[str, Any], audit: MemoryAuditSink | None = None
) -> tuple[bool, str]:
    who = Identity(True, subject="u1", idp="dev", roles=("xomtra.Reader-both",))
    async with Client(build(con, DATASETS, audit or MemoryAuditSink(), lambda: who)) as client:
        result = await client.call_tool(tool, arguments, raise_on_error=False)
    return result.is_error, "".join(getattr(part, "text", "") for part in result.content)


class Failing:
    """The connection of the lake whose statement number ``at`` fails with ``error``."""

    def __init__(self, con: Any, error: duckdb.Error | None = None, at: int = 0) -> None:
        self.con, self.error, self.at = con, error, at
        self.count = 0

    def cursor(self) -> Any:
        return _Cursor(self, self.con.cursor())

    def __getattr__(self, name: str) -> Any:
        return getattr(self.con, name)


class _Cursor:
    def __init__(self, head: Failing, cursor: Any) -> None:
        self.head, self.cursor = head, cursor

    def execute(self, *arguments: Any) -> Any:
        self.head.count += 1
        if self.head.count == self.head.at and self.head.error:
            raise self.head.error
        self.cursor.execute(*arguments)
        return self

    def __getattr__(self, name: str) -> Any:
        return getattr(self.cursor, name)


@pytest.mark.parametrize("made", FAILING)
async def test_a_failed_query_logs_its_kind_and_no_value(
    lake: duckdb.DuckDBPyConnection, log: Log, made: str
) -> None:
    audit = MemoryAuditSink()
    failed, told = await ask(lake, "query_sql", {"sql": f"SELECT {made} {HERE}"}, audit)
    text = log.text()
    assert failed, told
    assert MARK not in told + text + str(audit.records)
    assert re.search(r"The query failed \(\w+Exception\)", text)
    assert "Error calling tool 'query_sql'" in text


async def test_an_error_with_a_text_of_the_data_is_refused(
    lake: duckdb.DuckDBPyConnection, log: Log
) -> None:
    """Since ADR 162 the guard refuses ``error``, so the engine never writes such a text."""
    failed, told = await ask(lake, "query_sql", {"sql": f"SELECT error(display_name) {HERE}"})
    assert failed
    assert "error() is not allowed" in told
    assert MARK not in told + log.text()


@pytest.mark.parametrize("error", ERRORS)
@pytest.mark.parametrize("tool", list(TOOLS))
async def test_no_statement_of_a_tool_logs_the_text_of_its_error(
    lake: duckdb.DuckDBPyConnection, log: Log, tool: str, error: type[duckdb.Error]
) -> None:
    whole = Failing(lake)
    assert not (await ask(whole, tool, TOOLS[tool]))[0]
    assert whole.count
    for number in range(1, whole.count + 1):
        broken = Failing(lake, error(f"Some Error: {MARK}"), number)
        failed, told = await ask(broken, tool, TOOLS[tool])
        assert failed
        assert MARK not in told, number
        assert MARK not in log.text(), number


@pytest.mark.parametrize("tool", list(TOOLS))
async def test_a_good_answer_is_not_in_the_log(
    lake: duckdb.DuckDBPyConnection, log: Log, tool: str
) -> None:
    arguments = {"sql": f"SELECT display_name {HERE}"} if tool == "query_sql" else TOOLS[tool]
    failed, told = await ask(lake, tool, arguments)
    assert not failed
    text = log.text()
    if tool in TOLD:
        value = TOLD[tool].rsplit('"', 1)[-1]
        assert TOLD[tool] in told
        assert value not in text
    assert MARK not in text
