"""What the independent negative tests of #362 found, fixed since: by another session."""

import contextlib
import hashlib
import json
import math
from pathlib import Path
from typing import Annotated, Any

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from spike.evaluation.budget import HEADER, NANO, BudgetExceeded, Ledger, Usage
from spike.evaluation.harness import Branch, FakeModel, Request, Response, RunInvalid
from spike.evaluation.tests.test_harness_negative import (
    A0,
    CRITERIA,
    YES,
    Counted,
    Fake,
    answer,
    call,
)
from xomtra_mcp.data import KNOWN_VIEWS

BUDGET = CRITERIA.budget_usd


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "ledger"


@pytest.fixture
def ledger(path: Path) -> Ledger:
    return Ledger.create(path, BUDGET)


@pytest.fixture
def fake() -> Fake:
    return Fake()


def reserved(ledger: Ledger, amount: Any) -> int | None:
    """The number, or None when the ledger refuses, in whatever way."""
    try:
        return ledger.reserve("pilot", amount)
    except (BudgetExceeded, ValueError, TypeError, OSError):
        return None


def test_two_runs_at_once_share_the_limit(path: Path) -> None:
    Ledger.create(path, BUDGET)
    first, second = Ledger(path, BUDGET), Ledger(path, BUDGET)
    assert first.reserve("pilot", 6 * NANO // 10) is not None
    with pytest.raises(BudgetExceeded):
        second.reserve("pilot", 6 * NANO // 10)
    assert Ledger(path, BUDGET).spent() == 6 * NANO // 10


def test_two_runs_at_once_lose_no_booking(path: Path) -> None:
    Ledger.create(path, BUDGET)
    first, second = Ledger(path, BUDGET), Ledger(path, BUDGET)
    assert first.reserve("pilot", 9 * NANO // 10) != second.reserve("pilot", 1)
    assert Ledger(path, BUDGET).spent() == 9 * NANO // 10 + 1


async def test_a_model_may_list_the_views(fake: Fake, ledger: Ledger) -> None:
    found = await answer(fake, FakeModel([[call("list_views")], [YES]]), ledger)
    assert found.end == "answered"
    assert "entities" in found.messages[2]["content"][0]["content"]


class Reporting(Counted):
    """Answers with a usage of its own."""

    def __init__(self, usage: Any) -> None:
        super().__init__(1000, [])
        self.usage = usage

    async def respond(self, request: Request) -> Response:
        self.requests.append(request)
        return Response([YES], self.usage, "end_turn")


@pytest.mark.parametrize("usage", [Usage(), Usage(input=-1000, output=250), Usage(input=1000)])
async def test_an_impossible_usage_does_not_make_a_request_free(
    fake: Fake, ledger: Ledger, usage: Usage
) -> None:
    """No prompt, no output or a negative number: the highest price stays."""
    with contextlib.suppress(RunInvalid, ValueError):
        await answer(fake, Reporting(usage), ledger)
    assert ledger.spent() == 1000 * 125 + 4000 * 500


@pytest.mark.parametrize("content", [None, b""])
def test_a_lost_ledger_is_not_a_new_budget(path: Path, content: bytes | None) -> None:
    Ledger.create(path, BUDGET).reserve("pilot", NANO)
    path.unlink()
    if content is not None:
        path.write_bytes(content)
    with pytest.raises((OSError, ValueError)):
        Ledger(path, BUDGET).reserve("pilot", NANO)
    assert not path.exists() or path.read_bytes() == content


def test_a_ledger_without_its_mark_is_not_made_again(path: Path) -> None:
    Ledger.create(path, BUDGET).reserve("pilot", NANO)
    before = path.read_bytes()
    path.with_name(f"{path.name}.mark").unlink()
    with pytest.raises(FileExistsError):
        Ledger.create(path, BUDGET)
    assert path.read_bytes() == before


def test_a_file_without_a_header_and_with_a_mark_that_fits_is_none(path: Path) -> None:
    Ledger.create(path, BUDGET)
    path.write_bytes(b"\n" * 99)
    fits = {"bytes": 99, "sha256": hashlib.sha256(b"\n" * 99).hexdigest()}
    path.with_name(f"{path.name}.mark").write_text(json.dumps(fits), encoding="utf-8")
    with pytest.raises(ValueError, match="not a ledger"):
        Ledger(path, BUDGET)


async def test_an_answer_that_passes_the_limit_does_not_count(fake: Fake, ledger: Ledger) -> None:
    """The count was too low: ten times the prompt, and the pilot is over its dollar."""
    ledger.reserve("pilot", NANO - 2_200_000)
    model = Reporting(Usage(input=90_000, output=100))
    stopped = False
    try:
        await answer(fake, model, ledger)
    except (BudgetExceeded, RunInvalid):
        stopped = True
    assert ledger.spent("pilot") > NANO  # it is booked, as it should be
    assert stopped


ONE = {"id": 0, "phase": "pilot", "nano_usd": 900_000_000}


@pytest.mark.parametrize(
    "entries",
    [
        [ONE, {**ONE, "phase": "test_runs"}],
        [ONE, {**ONE, "nano_usd": 5}, {**ONE, "nano_usd": 0}],
        [ONE, {**ONE, "id": -1}],
        [{**ONE, "nano_usd": 0.9}],
        [{**ONE, "nano_usd": True}],
        [{**ONE, "nano_usd": "5"}],
        [{**ONE, "id": "0"}],
    ],
    ids=["phase", "third", "negative", "fraction", "bool", "text", "text-id"],
)
def test_more_damage_stops_the_run(path: Path, entries: list[dict[str, Any]]) -> None:
    Ledger.create(path, BUDGET)
    path.write_text("".join(json.dumps(e) + "\n" for e in [HEADER, *entries]), encoding="utf-8")
    try:
        Ledger(path, BUDGET)
    except (ValueError, KeyError, TypeError):
        return
    raise AssertionError("a damaged ledger was read")


def test_a_price_that_is_no_number_is_refused(ledger: Ledger) -> None:
    assert reserved(ledger, math.nan) is None
    assert reserved(ledger, NANO + 1) is None


def test_a_request_is_settled_once(ledger: Ledger) -> None:
    number = ledger.reserve("pilot", 900)
    ledger.settle(number, 800)
    with contextlib.suppress(ValueError, RuntimeError):
        ledger.settle(number, 0)
    assert ledger.spent() == 800


async def opens(fake: Fake) -> bool:
    try:
        async with fake.branch():
            return True
    except RunInvalid:
        return False


async def test_a_view_too_few_is_refused(fake: Fake) -> None:
    """A branch without one of its views measures another branch."""
    fake.views.remove("statistics")
    assert not await opens(fake)


@pytest.mark.parametrize("text", ["Too many requests", "Audit is unavailable", "Query failed"])
async def test_a_disturbance_is_no_refusal(fake: Fake, text: str) -> None:
    """The view can be read, only not at the moment of the check."""

    async def busy(sql: str) -> dict[str, Any]:
        raise ToolError(text)

    fake.query_sql = busy  # type: ignore[method-assign]
    assert not await opens(fake)


async def test_a_query_that_does_not_say_what_it_read_stops_the_run(
    fake: Fake, ledger: Ledger
) -> None:
    async def silent(sql: str) -> dict[str, Any]:
        if "catalog" in sql:
            raise ToolError("Unknown or not permitted view")
        return {"rows": []}

    fake.query_sql = silent  # type: ignore[method-assign]
    stopped = False
    try:
        await answer(fake, FakeModel([[call("query_sql", sql="x")], [YES]]), ledger)
    except RunInvalid:
        stopped = True
    assert stopped


@pytest.mark.parametrize("name", [["query_sql"], {"a": 1}])
async def test_a_name_that_is_no_text_is_no_tool(fake: Fake, ledger: Ledger, name: Any) -> None:
    found = await answer(fake, FakeModel([[call(name)], [YES]]), ledger)
    assert found.end == "answered"
    assert found.messages[2]["content"][0]["is_error"]
    assert not fake.calls.names


@pytest.mark.parametrize("block", [{"type": "text"}, {"type": "text", "text": None}])
async def test_a_damaged_text_is_a_wrong_answer(
    fake: Fake, ledger: Ledger, block: dict[str, Any]
) -> None:
    found = await answer(fake, FakeModel([[block]]), ledger)
    assert found.reply is None


def described(text: str) -> FastMCP:
    """The server of A0 with a parameter that has a description."""
    fake = Fake()
    fake.tools.remove("get_timeseries")
    server = fake.server()

    @server.tool(description="A tool.")
    def get_timeseries(entity_id: Annotated[str, Field(description=text)]) -> dict[str, Any]:
        return {"id": entity_id}

    return server


async def test_a_parameter_that_names_a_tool_of_another_branch() -> None:
    refused = False
    async with Client(described("From search_catalog")) as client:
        try:
            await Branch.open(client, A0, KNOWN_VIEWS, "evaluation.A0")
        except RunInvalid:
            refused = True
    assert refused


@pytest.mark.parametrize("name", ["ha_overview", "catalog_finding"])
async def test_a_description_that_names_what_only_the_server_has(fake: Fake, name: str) -> None:
    fake.descriptions["query_sql"] = f"Better use {name}."
    assert not await opens(fake)


async def test_a_tool_outside_the_harness_stops_the_run(fake: Fake, ledger: Ledger) -> None:
    """A tool the provider runs itself: outside the branch and outside the price."""
    script: list[list[dict[str, Any]]] = [
        [{"type": "server_tool_use", "id": "s", "name": "web_search", "input": {}}, YES]
    ]
    counted = True
    try:
        counted = (await answer(fake, FakeModel(script), ledger)).end == "answered"
    except RunInvalid:
        counted = False
    assert not counted
