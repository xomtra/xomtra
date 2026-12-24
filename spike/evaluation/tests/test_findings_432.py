"""What the negative tests of the test runs found (another session than the code)."""

import json
import sys
from collections.abc import Callable
from dataclasses import replace
from types import ModuleType
from typing import Any

import duckdb
import pytest

from spike import rehearsal
from spike.evaluation import backups, exam, trial
from spike.evaluation.budget import Ledger, Usage
from spike.evaluation.harness import Request, Response, RunInvalid
from spike.evaluation.questions import Question, fingerprints
from spike.evaluation.runner import Setup, run
from spike.evaluation.tests.test_harness import ledger, use  # noqa: F401
from spike.evaluation.tests.test_runner import PRICE, Oracle
from spike.evaluation.tests.test_trial import (  # noqa: F401
    FROZEN,
    SALT,
    SEED,
    no_settings,
    other,
    others,
    published,
    test_run,
    whole,
)
from spike.evaluation.trial import Trial
from spike.synth import Shape, make

QUERIES = {
    "a cast": "SELECT CAST(display_name AS INTEGER) FROM commvault_clients",
    "a function": "SELECT strptime(display_name, '%Y') FROM commvault_clients",
    "a column": "SELECT nothing FROM commvault_clients WHERE display_name = '{name}'",
    "a schema": 'SELECT 1 FROM lake."{name}"',
    "no SQL": "SELECT * FROM commvault_clients WHERE '{name}' = = 1",
}


class Asks(Oracle):
    """Puts one query first, as a model does that has to find out what works."""

    def __init__(self, questions: list[Question], sql: str) -> None:
        super().__init__(questions)
        self.sql = sql

    async def respond(self, request: Request) -> Response:
        if len(request.messages) == 1:
            block = use("query_sql", sql=self.sql)
            return Response([block], Usage(input=10, output=10), "tool_use")
        return await super().respond(request)


@pytest.mark.parametrize("sql", QUERIES.values(), ids=list(QUERIES))
async def test_n432_1_a_query_that_fails_prints_no_data(
    test_run: Setup,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    capfd: pytest.CaptureFixture[str],
    sql: str,
) -> None:
    """The log of the workflow is public, and names of clients tell the seed."""
    names = {str(c["display_name"]) for c in make(Shape(SEED))["commcell"]["clients"]}
    model = Asks(whole(), sql.format(name=min(names)))
    record = await run(test_run, model, FROZEN, ledger, PRICE)
    assert record["valid"]
    out, err = capfd.readouterr()
    shown = " ".join((out + err).split())
    assert [name for name in sorted(names) if name in shown] == []


async def test_n432_2_the_order_does_not_tell_the_seed(
    test_run: Setup,  # noqa: F811
    ledger: Ledger,  # noqa: F811
) -> None:
    """``public`` shows the seed of the order, so it may not be the one of the data."""
    model = Oracle(whole())
    with pytest.raises(RunInvalid):
        await run(replace(test_run, seed=SEED), model, FROZEN, ledger, PRICE)
    assert model.asked == []


async def test_n432_3_the_seed_of_the_development(
    test_run: Setup,  # noqa: F811
    ledger: Ledger,  # noqa: F811
) -> None:
    """Its data are what the prompt was made with, and everyone knows the number."""
    seed = backups.SHAPE.seed
    given = Trial(seed, SALT, published(seed=seed))
    model = Oracle(whole(seed=seed))
    with pytest.raises(RunInvalid):
        await run(replace(test_run, trial=given), model, FROZEN, ledger, PRICE)
    assert model.asked == []


def _word(found: list[Question]) -> list[Question]:
    return [found[0].model_copy(update={"id": "E-CV-test-b-one"}), *found[1:]]


def _another_type(found: list[Question]) -> list[Question]:
    return [q.model_copy(update={"id": f"E-CV-test-b-8-{n}"}) for n, q in enumerate(found)]


@pytest.mark.parametrize("change", [_word, _another_type])
async def test_n432_4_an_id_that_does_not_say_the_type(
    test_run: Setup,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    other: ModuleType,  # noqa: F811
    change: Callable[[list[Question]], list[Question]],
) -> None:
    """The verdict reads the type from the id: refused before, not after all was paid for."""
    other.questions = lambda *given: change(others(*given))  # type: ignore[attr-defined]
    model = None
    try:
        found = whole()
    except RunInvalid:
        return
    model = Oracle(found)
    given = Trial(SEED, SALT, {"E-CV": fingerprints(found, SALT)})
    try:
        record = await run(replace(test_run, trial=given), model, FROZEN, ledger, PRICE)
    except RunInvalid:
        assert model.asked == []
    else:
        assert record["valid"], (len(model.asked), record["problem"], ledger.spent())


async def test_n432_5_an_error_of_the_chain_tells_nothing(
    test_run: Setup,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whoever starts the run prints an error; ``public`` only knows a record."""
    name = str(make(Shape(SEED))["commcell"]["clients"][0]["display_name"])

    def broken(*_: Any, **__: Any) -> Any:
        raise ValueError(f"cannot store {name}")

    monkeypatch.undo()
    module = ModuleType(trial.INDEPENDENT)
    module.questions = others  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, trial.INDEPENDENT, module)
    monkeypatch.delenv("XOMTRA_DUCKDB_EXTENSION_DIR", raising=False)
    monkeypatch.setattr(rehearsal, "lake", lambda *_: duckdb.connect())
    monkeypatch.setattr(rehearsal, "nights", broken)
    with pytest.raises(Exception) as found:  # noqa: PT011 (any)
        await run(test_run, Oracle(whole()), FROZEN, ledger, PRICE)
    assert name not in str(found.value)


async def test_n432_6_another_time_for_an_answer(
    test_run: Setup,  # noqa: F811
    ledger: Ledger,  # noqa: F811
) -> None:
    """Frozen is what everyone can check: neither the criteria nor the log say 5 seconds."""
    try:
        record = await run(replace(test_run, seconds=5.0), Oracle(whole()), FROZEN, ledger, PRICE)
    except RunInvalid:
        return
    assert trial.public(record).get("seconds") == 5.0


def test_n432_7_the_same_question_in_both_parts(other: ModuleType) -> None:  # noqa: F811
    """Then the independent part is not independent, and one answer counts twice."""

    def copied(source: str, made: Any, shape: Shape) -> list[Question]:
        texts = {q.id: q.text for q in exam.AUTHORS[source](make(shape), shape)}
        return [
            q.model_copy(update={"text": texts[q.id.replace("-test-b-", "-test-a-")]})
            for q in others(source, made, shape)
        ]

    other.questions = copied  # type: ignore[attr-defined]
    with pytest.raises(RunInvalid):
        whole()


async def test_n432_8_a_record_that_is_invalid_shows_no_result(
    test_run: Setup,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*_: Any) -> Any:
        raise KeyError("no such threshold")

    monkeypatch.setattr("spike.evaluation.runner.verdict", broken)
    record = await run(test_run, Oracle(whole()), FROZEN, ledger, PRICE)
    assert record["valid"] is False
    assert json.loads(json.dumps(trial.public(record)))["results"] == {}
