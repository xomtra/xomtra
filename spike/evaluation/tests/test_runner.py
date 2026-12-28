"""A whole run against the real MCP server in memory, with a model that knows the answers."""

import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import fields, replace
from typing import Any

import pytest
from fastmcp import FastMCP
from fastmcp.server.middleware import Middleware

from spike.evaluation.budget import BudgetExceeded, Ledger
from spike.evaluation.criteria import load
from spike.evaluation.development import Generated, development
from spike.evaluation.harness import (
    FakeModel,
    ModelError,
    Request,
    Response,
    RunInvalid,
)
from spike.evaluation.home import Place
from spike.evaluation.questions import Question
from spike.evaluation.real import Real
from spike.evaluation.runner import SOURCES, Setup, Source, dumps, run
from spike.evaluation.tests.test_harness import data, ledger, say, server  # noqa: F401
from spike.evaluation.trial import Trial
from xomtra_mcp.data import DataAccess

CRITERIA = load()
BACKUPS = development()["E-CV"]
# The same questions under another name: a set for the home comes later.
HOME = [q.model_copy(update={"source": "E-HA"}) for q in BACKUPS]
PRICE = 0.001
INSTANCE = {"version": "1", "data": "made", "policy": "p"}
type Opened = Callable[..., Setup]


def stage(
    patch: pytest.MonkeyPatch,
    questions: list[Question],
    servers: Mapping[str, FastMCP],
    instance: Callable[[], dict[str, str]] = lambda: INSTANCE,
    source: str = "E-CV",
) -> None:
    """Puts other servers in the place of those the runner makes: only a test can do that."""

    @contextmanager
    def place(names: Sequence[str]) -> Iterator[Place]:
        yield Place({name: servers[name] for name in names}, instance)

    patch.setitem(SOURCES, source, Source(lambda: Generated(questions, INSTANCE["data"]), place))


class Oracle(FakeModel):
    """Right for every question, but for those of ``wrong``: a branch it knows by its tools."""

    def __init__(self, questions: list[Question], wrong: Mapping[str, str] | None = None) -> None:
        super().__init__([])
        self._replies = {q.text: q.expected.reply.model_dump_json() for q in questions}
        self._wrong = wrong or {}
        self.asked: list[str] = []

    def text(self, request: Request) -> str:
        question = str(request.messages[0]["content"])
        self.asked.append(question)
        raw = not any(t["name"] == "get_findings" for t in request.tools)
        return self._wrong.get("A0" if raw else "rest", self._replies[question])

    async def respond(self, request: Request) -> Response:
        self._script = [[say(self.text(request))]]
        return await super().respond(request)


@pytest.fixture
def opened(data: DataAccess, monkeypatch: pytest.MonkeyPatch) -> Opened:  # noqa: F811
    def setup(questions: list[Question], *names: str, **changed: Any) -> Setup:
        source = questions[0].source
        servers = {n: server(data, f"evaluation.{n}") for n in names}
        stage(monkeypatch, questions, servers, source=source)
        return replace(Setup(source, names, "abc", seed=7), **changed)

    return setup


def test_a_caller_names_what_runs_and_brings_nothing() -> None:
    """No question, no data and no server: only names and numbers."""
    assert {f.name: f.type for f in fields(Setup)} == {
        "source": str,
        "branches": Sequence[str],
        "commit": str,
        "seed": int,
        "repetitions": int,
        "seconds": float,
        "trial": Trial | None,
        "real": Real | None,
    }
    assert set(SOURCES) == {"E-HA", "E-CV", "E-CMDB"}


async def test_a_run_and_its_record(opened: Opened, ledger: Ledger) -> None:  # noqa: F811
    setup = opened(BACKUPS, "A3", repetitions=2)
    model = Oracle(BACKUPS)
    record = await run(setup, model, CRITERIA, ledger, PRICE)
    assert (record["valid"], record["problem"]) == (True, None)
    assert record["planned"] == len(record["answers"]) == 2 * len(BACKUPS)
    assert all(a["right"] for a in record["answers"])
    result = record["results"]["A3"]
    assert result["accuracy"]["cluster_posterior"]["estimate"] == 1
    assert (result["right_refusals"], result["invented_answers"]) == (1, 0)
    assert (result["wrong_refusals"], result["limit_reached"]) == (0, 0)
    assert record["usd"] == pytest.approx(ledger.spent() / 1e9)
    assert record["usd"] == pytest.approx(result["usd_per_answer"] * record["planned"])
    assert json.loads(dumps(record))["answers"][0]["transcript"]["end"] == "answered"

    # Random, each as often as planned, and the same again with the same seed.
    assert model.asked != sorted(model.asked, key=[q.text for q in BACKUPS].index)
    again, other = Oracle(BACKUPS), Oracle(BACKUPS)
    await run(setup, again, CRITERIA, ledger, PRICE)
    await run(replace(setup, seed=8), other, CRITERIA, ledger, PRICE)
    assert again.asked == model.asked
    assert other.asked != model.asked


async def test_the_difference_of_two_branches(
    opened: Opened,
    ledger: Ledger,  # noqa: F811
) -> None:
    setup = opened(HOME, "A0", "A2")
    record = await run(setup, Oracle(HOME, {"A0": '{"cannot": true}'}), CRITERIA, ledger, PRICE)
    raw, findings = record["results"]["A0"], record["results"]["A2"]
    # Two of the 14 counted questions have no answer, the one of type 8 does not count.
    assert raw["accuracy"]["cluster_posterior"]["estimate"] == pytest.approx(2 / 14)
    assert (raw["right_refusals"], raw["wrong_refusals"]) == (1, 1)
    assert findings["accuracy"]["cluster_posterior"]["estimate"] == 1
    difference = record["results"]["A2-A0"]["cluster_posterior"]
    assert difference["estimate"] == pytest.approx(12 / 14)
    assert difference["low"] < 12 / 14 < difference["high"]


async def test_invented_answers_and_another_shape(opened: Opened, ledger: Ledger) -> None:  # noqa: F811
    setup = opened(BACKUPS, "A3")
    invents = Oracle(BACKUPS, {"rest": '{"number": 1}'})
    result = (await run(setup, invents, CRITERIA, ledger, PRICE))["results"]["A3"]
    assert (result["right_refusals"], result["invented_answers"]) == (0, 1)
    talks = Oracle(BACKUPS, {"rest": "I do not know."})
    result = (await run(setup, talks, CRITERIA, ledger, PRICE))["results"]["A3"]
    assert (result["right_refusals"], result["invented_answers"]) == (0, 0)
    assert result["wrong_refusals"] == 0


@pytest.mark.parametrize(
    ("changed", "match"),
    [
        ({"source": "E-REC"}, "no synthetic instance"),
        ({"source": "a lake"}, "no synthetic instance"),
        ({"branches": ()}, "branches of E-CV"),
        ({"branches": ("A3", "A3")}, "branches of E-CV"),
        ({"repetitions": 0}, "repetition"),
    ],
)
async def test_what_does_not_start(
    opened: Opened,
    ledger: Ledger,  # noqa: F811
    changed: dict[str, Any],
    match: str,
) -> None:
    setup = replace(opened(BACKUPS, "A3"), **changed)
    model = Oracle(BACKUPS)
    with pytest.raises(RunInvalid, match=match):
        await run(setup, model, CRITERIA, ledger, PRICE)
    assert (model.asked, ledger.spent()) == ([], 0)


async def test_a_damaged_set_does_not_start(
    opened: Opened,
    ledger: Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = opened(BACKUPS, "A3")
    for questions, match in ((BACKUPS[:-3], "not 14"), ([], "one source"), (HOME, "another")):
        stage(monkeypatch, questions, {})
        with pytest.raises(RunInvalid, match=match):
            await run(setup, Oracle(BACKUPS), CRITERIA, ledger, PRICE)


async def test_an_error_while_closing_keeps_the_record(
    opened: Opened,
    ledger: Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = opened(BACKUPS, "A3")
    plain = SOURCES["E-CV"]

    @contextmanager
    def breaks(names: Sequence[str]) -> Iterator[Place]:
        with plain.place(names) as place:
            yield place
        raise OSError("closing")

    monkeypatch.setitem(SOURCES, "E-CV", replace(plain, place=breaks))
    assert (await run(setup, Oracle(BACKUPS), CRITERIA, ledger, PRICE))["valid"] is True


async def test_another_branch_or_model_does_not_start(
    opened: Opened,
    ledger: Ledger,  # noqa: F811
) -> None:
    with pytest.raises(RunInvalid, match="branches of E-CV"):
        await run(opened(BACKUPS, "A0"), Oracle(BACKUPS), CRITERIA, ledger, PRICE)
    model = Oracle(BACKUPS)
    model.name = "another"
    with pytest.raises(RunInvalid, match="the model is"):
        await run(opened(BACKUPS, "A3"), model, CRITERIA, ledger, PRICE)


async def test_a_run_that_does_not_fit_the_budget_does_not_start(
    opened: Opened,
    ledger: Ledger,  # noqa: F811
) -> None:
    model = Oracle(BACKUPS)
    with pytest.raises(BudgetExceeded, match="does not cover"):
        await run(opened(BACKUPS, "A3"), model, CRITERIA, ledger, 0.07)
    assert (model.asked, ledger.spent()) == ([], 0)


async def test_the_limit_makes_a_running_run_invalid(opened: Opened, ledger: Ledger) -> None:  # noqa: F811
    ledger.reserve("pilot", 996_000_000)
    record = await run(opened(BACKUPS, "A3"), Oracle(BACKUPS), CRITERIA, ledger, 1e-9)
    assert record["valid"] is False
    assert record["problem"].startswith("BudgetExceeded")
    assert record["results"] == {}
    assert len(record["answers"]) < record["planned"]
    assert ledger.spent("pilot") <= 1_000_000_000


class Flaky(Oracle):
    """Loses the connection the first ``times`` times."""

    times = 1

    async def respond(self, request: Request) -> Response:
        if self.times:
            self.times -= 1
            raise ConnectionError("gone")
        return await super().respond(request)


async def test_one_outage_is_tried_again_and_recorded(opened: Opened, ledger: Ledger) -> None:  # noqa: F811
    setup = opened(BACKUPS, "A3")
    record = await run(setup, Flaky(BACKUPS), CRITERIA, ledger, PRICE)
    assert record["valid"] is True
    assert [a["retries"] for a in record["answers"]] == [1] + [0] * (len(BACKUPS) - 1)
    # What the lost request may have cost counts to the run, not to an answer.
    assert record["usd"] > sum(a["transcript"]["nano_usd"] for a in record["answers"]) / 1e9

    twice = Flaky(BACKUPS)
    twice.times = 2
    record = await run(setup, twice, CRITERIA, ledger, PRICE)
    assert (record["valid"], record["problem"]) == (False, "ConnectionError: gone")


class Overloaded(Oracle):
    async def respond(self, request: Request) -> Response:
        raise ModelError("overloaded")


async def test_an_error_of_the_model_is_a_wrong_answer_and_no_outage(
    opened: Opened,
    ledger: Ledger,  # noqa: F811
) -> None:
    record = await run(opened(BACKUPS, "A3"), Overloaded(BACKUPS), CRITERIA, ledger, PRICE)
    assert record["valid"] is True
    assert {a["retries"] for a in record["answers"]} == {0}
    assert record["results"]["A3"]["accuracy"]["cluster_posterior"]["estimate"] == 0


async def test_a_change_during_the_run_makes_it_invalid(
    opened: Opened,
    ledger: Ledger,  # noqa: F811
    data: DataAccess,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup, versions = opened(BACKUPS, "A3"), iter(["1", "2"])
    servers = {"A3": server(data, "evaluation.A3")}
    stage(monkeypatch, BACKUPS, servers, lambda: INSTANCE | {"version": next(versions)})
    record = await run(setup, Oracle(BACKUPS), CRITERIA, ledger, PRICE)
    assert record["valid"] is False
    assert "changed" in record["problem"]
    assert (record["results"], len(record["answers"])) == ({}, len(BACKUPS))

    # A server that tells the model something else at the end, and one with another role.
    for change in ("instructions", "role"):
        home = server(data, "evaluation.A3")
        stage(monkeypatch, BACKUPS, {"A3": home})
        record = await run(setup, Changes(home, change), CRITERIA, ledger, PRICE)
        assert record["valid"] is False
        assert ("changed" if change == "instructions" else "tools") in record["problem"]


class Changes(Oracle):
    """The server is another one after the first answer."""

    def __init__(self, home: FastMCP, change: str) -> None:
        super().__init__(BACKUPS)
        self._home, self._change = home, change

    async def respond(self, request: Request) -> Response:
        if self._change == "instructions":
            self._home.instructions = "Something else"
        elif len(self.asked) == 0:
            self._home.add_middleware(NoTools())
        return await super().respond(request)


class NoTools(Middleware):
    async def on_list_tools(self, context: Any, call_next: Any) -> Any:
        return []
