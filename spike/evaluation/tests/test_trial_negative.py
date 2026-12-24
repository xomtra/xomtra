"""What a test run refuses and what of it may be public, tried by another session than the code.

Only the fake model and synthetic data. The other session's questions are stood in for by those
of ``test_trial``: nothing here is, or says anything about, its real part.
"""

import asyncio
import hashlib
import hmac
import json
import os
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any

import duckdb
import pytest
from fastmcp import Client

from spike import rehearsal
from spike.evaluation import backups, exam, trial
from spike.evaluation.budget import NANO, BudgetExceeded, Ledger
from spike.evaluation.criteria import Criteria
from spike.evaluation.harness import ModelError, Request, Response, RunInvalid
from spike.evaluation.home import Place
from spike.evaluation.questions import Question, canonical
from spike.evaluation.runner import Answer, Setup, dumps, run, verdict
from spike.evaluation.tests.test_harness import ledger  # noqa: F401
from spike.evaluation.tests.test_runner import PRICE, Oracle
from spike.evaluation.tests.test_trial import (  # noqa: F401
    FROZEN,
    SALT,
    SEED,
    extensions,
    no_settings,
    other,
    others,
    published,
    test_run,
    whole,
)
from spike.evaluation.trial import Trial
from spike.synth import Shape, make

SOURCE = "E-CV"
# What a log may show, written down here once more: a new field has to be allowed twice.
SHOWN = {
    "valid", "phase", "source", "commit", "model", "criteria", "test_seed", "seed",
    "repetitions", "planned", "usd", "results", "problem", "answered",
}  # fmt: skip


def leaves(value: Any) -> Iterator[Any]:
    if isinstance(value, Mapping):
        for item in value.values():
            yield from leaves(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from leaves(item)
    else:
        yield value


def names(seed: int = SEED) -> set[str]:
    """Everything in the data that a person would call a name."""
    made = make(Shape(seed))
    tables = {**made["commcell"], **made["cmdb"]}
    keys = ("display_name", "host_name", "fqdn", "name", "ci_id", "app_id", "pool")
    return {str(row[k]) for rows in tables.values() for row in rows for k in keys if row.get(k)}


def assert_silent(shown: str, record: Mapping[str, Any], questions: list[Question]) -> None:
    prints = record["fingerprints"]
    secret = {SALT.hex(), record["set"], prints["instance"]["data"], *names()}
    for q in questions:
        secret |= {q.id, q.text, q.origin}
    assert [s for s in sorted(secret) if s in shown] == []


# What is public


@pytest.mark.parametrize("source", exam.AUTHORS)
async def test_the_public_part_names_nothing(
    test_run: Setup,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    source: str,
) -> None:
    record = await run(
        replace(test_run, source=source), Oracle(whole(source)), FROZEN, ledger, PRICE
    )
    shown = trial.public(record)
    assert set(shown) == SHOWN
    assert_silent(json.dumps(shown), record, whole(source))
    # Numbers and the name of a threshold: no text of a question, an answer or a tool.
    texts = {v for v in leaves(shown["results"]) if isinstance(v, str)}
    assert texts == {f"{source.lower().replace('-', '_')}_accuracy_a3"}


def test_a_new_field_of_the_record_stays_hidden() -> None:
    record = dict.fromkeys(trial.PUBLIC) | {"answers": [{"question": "q"}], "problem": None}
    shown = trial.public(record | {"new": "secret", "fingerprints": {"data": "secret"}})
    assert set(shown) == SHOWN
    assert "secret" not in json.dumps(shown)
    assert shown["answered"] == 1


class Breaks(Oracle):
    """Right for some answers, then an error whose words hold a name."""

    def __init__(self, error: BaseException, after: int = 3) -> None:
        super().__init__(whole())
        self.error, self.after = error, after

    async def respond(self, request: Request) -> Response:
        if len(self.asked) == self.after:
            raise self.error
        return await super().respond(request)


@pytest.mark.parametrize(
    "error",
    [
        RunInvalid("the check of web-00001 failed: {name}"),
        ValueError("{name}"),
        KeyError("{name}: {name}"),
        asyncio.CancelledError("{name}"),
    ],
    ids=lambda e: type(e).__name__,
)
async def test_an_error_in_the_middle_shows_its_kind_alone(
    test_run: Setup,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    error: BaseException,
) -> None:
    name = min(names())
    told = type(error)(str(error.args[0]).format(name=name))
    record = await run(test_run, Breaks(told), FROZEN, ledger, PRICE)
    shown = trial.public(record)
    assert name in record["problem"]
    assert (record["valid"], shown["problem"]) == (False, type(error).__name__)
    assert (shown["answered"], shown["results"]) == (3, {})
    assert_silent(json.dumps(shown), record, whole())


async def test_an_error_of_the_model_is_a_wrong_answer(
    test_run: Setup,  # noqa: F811
    ledger: Ledger,  # noqa: F811
) -> None:
    model = Breaks(ModelError("overloaded"), after=0)
    record = await run(test_run, model, FROZEN, ledger, PRICE)
    assert (record["valid"], record["results"]["passed"]) == (True, False)
    assert record["results"]["parts"] == {"author": 0, "independent": 0}


def test_the_seal_needs_the_salt() -> None:
    """The seeds are few, so whatever can be made without the salt would give the seed away."""
    seal = trial.seal(Trial(SEED, SALT, {}))
    assert seal == hmac.new(SALT, canonical(["seed", SEED]), hashlib.sha256).hexdigest()
    tried = set[str]()
    for seed in range(200):
        for text in (str(seed).encode(), canonical(seed), canonical(["seed", seed])):
            tried |= {hashlib.sha256(text).hexdigest(), hmac.new(b"", text, "sha256").hexdigest()}
        tried.add(trial.seal(Trial(seed, bytes(32), {})))
    assert seal not in tried
    assert len({trial.seal(Trial(seed, SALT, {})) for seed in range(200)}) == 200


@pytest.mark.parametrize("salt", [b"", b"short", SALT[:15]])
async def test_a_salt_that_can_be_guessed(
    test_run: Setup,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    salt: bytes,
) -> None:
    model = Oracle(whole())
    given = Trial(SEED, salt, published())
    with pytest.raises(ValueError, match="a salt of at least"):
        await run(replace(test_run, trial=given), model, FROZEN, ledger, PRICE)
    assert (model.asked, ledger.spent()) == ([], 0)


# What was published


def _one_answer(sets: dict[str, Any]) -> dict[str, Any]:
    answers = list(sets["answers"])
    answers[-1] = answers[0]
    return sets | {"answers": answers}


TAMPERED: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "one answer": _one_answer,
    "the order of the answers": lambda sets: sets | {"answers": sets["answers"][::-1]},
    "an answer less": lambda sets: sets | {"answers": sets["answers"][:-1]},
    "the number": lambda sets: sets | {"questions": sets["questions"] - 1},
    "the set": lambda sets: sets | {"set": sets["answers"][0]},
    "only the answers": lambda sets: {"answers": sets["answers"]},
    "only the set": lambda sets: {"set": sets["set"], "questions": sets["questions"]},
}


def closed(patch: pytest.MonkeyPatch) -> list[str]:
    """Nothing may be opened for a set that is refused: the chain takes minutes."""
    opened: list[str] = []

    def place(*_: Any) -> Any:
        opened.append("opened")
        raise AssertionError("the instance was opened")

    patch.setattr(trial, "place", place)
    return opened


@pytest.mark.parametrize("change", TAMPERED.values(), ids=list(TAMPERED))
async def test_a_fingerprint_that_is_not_whole(
    test_run: Setup,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    opened, model, sets = closed(monkeypatch), Oracle(whole()), published()
    given = Trial(SEED, SALT, sets | {SOURCE: change(sets[SOURCE])})
    with pytest.raises(RunInvalid, match="fingerprint was published") as found:
        await run(replace(test_run, trial=given), model, FROZEN, ledger, PRICE)
    assert (opened, model.asked, ledger.spent()) == ([], [], 0)
    assert [n for n in names() if n in str(found.value)] == []


CHANGES: dict[str, Callable[[Question], dict[str, Any]]] = {
    "the answer": lambda q: {
        "expected": q.expected.model_copy(
            update={"reply": q.expected.reply.model_copy(update={"number": 1.5})}
        )
    },
    "how far off is right": lambda q: {
        "expected": q.expected.model_copy(update={"tolerance": q.expected.tolerance + 1})
    },
    "the cluster": lambda _: {"cluster": "b another"},
    "the origin": lambda _: {"origin": "elsewhere"},
    "the day": lambda _: {"verified": "2026-12-25"},
}


@pytest.mark.parametrize("change", CHANGES.values(), ids=list(CHANGES))
async def test_any_part_of_a_question_changed(
    test_run: Setup,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    other: ModuleType,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[Question], dict[str, Any]],
) -> None:
    """``test_run`` holds the fingerprints of before."""
    opened, model = closed(monkeypatch), Oracle(whole())

    def changed(*given: Any) -> list[Question]:
        first, *rest = others(*given)
        return [first.model_copy(update=change(first)), *rest]

    other.questions = changed  # type: ignore[attr-defined]
    with pytest.raises(RunInvalid, match="fingerprint was published"):
        await run(test_run, model, FROZEN, ledger, PRICE)
    assert (opened, model.asked) == ([], [])


# What was frozen


async def test_frozen_without_the_number_of_repetitions(
    test_run: Setup,  # noqa: F811
    ledger: Ledger,  # noqa: F811
) -> None:
    empty = FROZEN.repetitions.model_copy(update={"chosen": None})
    criteria = FROZEN.model_copy(update={"repetitions": empty})
    model = Oracle(whole())
    with pytest.raises(RunInvalid, match="frozen number of repetitions is None"):
        await run(test_run, model, criteria, ledger, PRICE)
    assert model.asked == []


async def test_another_model(test_run: Setup, ledger: Ledger) -> None:  # noqa: F811
    model = Oracle(whole())
    model.name = "claude-opus-5-6"
    with pytest.raises(RunInvalid, match="the model is claude-haiku-5-5"):
        await run(test_run, model, FROZEN, ledger, PRICE)
    assert model.asked == []


async def test_the_questions_are_the_ones_of_the_test(
    test_run: Setup,  # noqa: F811
    ledger: Ledger,  # noqa: F811
) -> None:
    """Every question of the set once, and none of the development."""
    model = Oracle(whole())
    await run(test_run, model, FROZEN, ledger, PRICE)
    assert sorted(model.asked) == sorted(q.text for q in whole())
    known = {q.id for q in backups.generated(SOURCE).questions}
    assert not known & {q.id for q in whole()}


async def test_the_pilot_does_not_touch_the_other_part(
    test_run: Setup,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    other: ModuleType,  # noqa: F811
) -> None:
    def called(*_: Any) -> Any:
        raise AssertionError("the pilot asked for the test questions")

    other.questions = called  # type: ignore[attr-defined]
    model = Oracle(backups.generated(SOURCE).questions)
    record = await run(replace(test_run, trial=None), model, FROZEN, ledger, PRICE)
    assert record["valid"]
    assert ledger.spent("test_runs") == 0


async def test_the_money_of_the_pilot_is_not_for_test_runs(
    test_run: Setup,  # noqa: F811
    ledger: Ledger,  # noqa: F811
) -> None:
    ledger.settle(ledger.reserve("test_runs", 1), round(1.74 * NANO))
    model = Oracle(whole())
    with pytest.raises(BudgetExceeded):
        await run(test_run, model, FROZEN, ledger, PRICE)
    assert (model.asked, ledger.left("pilot")) == ([], NANO)


async def test_an_instance_that_changes_gives_no_verdict(
    test_run: Setup,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = iter(range(10))

    @contextmanager
    def moving(given: Trial, _: Criteria, wanted: Sequence[str]) -> Iterator[Place]:
        with backups.lake(given.shape) as con:
            place = backups.instance(con, wanted)
            yield replace(place, instance=lambda: {"data": str(next(calls))})

    monkeypatch.setattr(trial, "place", moving)
    record = await run(test_run, Oracle(whole()), FROZEN, ledger, PRICE)
    assert (record["valid"], record["results"]) == (False, {})
    assert trial.public(record)["problem"] == "the instance or a branch changed during the run"
    assert len(json.loads(dumps(record))["answers"]) == 36  # what was paid for is kept


# The verdict


def answered(source: str, author: int, independent: int, of: int = 100) -> list[Answer]:
    parts = (("test-a", author), ("test-b", independent))
    return [
        Answer(f"{source}-{mark}-1-{n}", "A3", 1, n < good, 0, None)  # type: ignore[arg-type]
        for mark, good in parts
        for n in range(of)
    ]


def judged(author: int = 90, independent: int = 90, low: float = 0.7, **more: Any) -> Any:
    source, criteria = more.get("source", SOURCE), more.get("criteria", FROZEN)
    accuracy = {
        "cluster_posterior": {"estimate": 0.99, "low": low},
        "cluster_bootstrap": {"estimate": 0.99, "low": 0.99},
    }
    answers = answered(source, author, independent)
    return verdict(source, answers, {"A3": {"accuracy": accuracy}}, criteria)


@pytest.mark.parametrize(
    ("author", "independent", "much"),
    [(90, 70, True), (90, 71, False), (70, 90, False), (100, 0, True), (30, 10, True)],
)
def test_twenty_points_and_not_one_less(author: int, independent: int, much: bool) -> None:
    """The ADR says 20 points or more; the bare difference of 0.3 and 0.1 is below 0.2."""
    assert judged(author, independent)["independent_much_lower"] is much


@pytest.mark.parametrize(
    ("low", "passed"), [(0.6, True), (0.5999, False), (float("nan"), False), (1.01, False)]
)
def test_the_lower_bound_decides(low: float, passed: bool) -> None:
    """Of the frozen method, not of the other one that is reported beside it."""
    assert judged(low=low)["passed"] is passed


@pytest.mark.parametrize("source", exam.AUTHORS)
def test_the_threshold_of_the_source_itself(source: str) -> None:
    mine = f"{source.lower().replace('-', '_')}_accuracy_a3"
    strict = FROZEN.thresholds[mine].model_copy(update={"minimum": 0.8})
    criteria = FROZEN.model_copy(update={"thresholds": FROZEN.thresholds | {mine: strict}})
    assert judged(source=source, criteria=criteria)["passed"] is False
    (another,) = set(exam.AUTHORS) - {source}
    assert judged(source=another, criteria=criteria)["passed"] is True


# The lake of the chain


GOOD = {"as_planned": True, "not_whole": []}


class Chain:
    """In the place of the nights: says what a test wants and notes how it was asked."""

    def __init__(self, patch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.done: list[dict[str, Any]] = [GOOD] * 3
        self.wrong: dict[str, int] = dict.fromkeys(rehearsal.NAMES, 0)
        self.asked: list[tuple[int, int, dict[int, str]]] = []
        self.opened: list[duckdb.DuckDBPyConnection] = []
        self.served = False
        self.folder = tmp_path
        patch.setattr(tempfile, "tempdir", str(tmp_path))
        patch.setattr(rehearsal, "lake", self.lake)
        patch.setattr(rehearsal, "nights", self.nights)
        patch.setattr(rehearsal, "differing", lambda *_: self.wrong)
        patch.setattr(rehearsal, "served", self.serve)

    def lake(self, *_: Any, **__: Any) -> duckdb.DuckDBPyConnection:
        self.opened.append(duckdb.connect())
        return self.opened[-1]

    def nights(
        self, _: Any, __: Any, shape: Shape, count: int, ___: Path, *, troubles: dict[int, str]
    ) -> list[dict[str, Any]]:
        self.asked.append((shape.seed, count, dict(troubles)))
        return self.done

    def serve(self, *_: Any) -> duckdb.DuckDBPyConnection:
        self.served = True
        raise RuntimeError("served")

    def refused(self, says: str) -> None:
        given = Trial(SEED, SALT, {})
        with pytest.raises(RunInvalid, match=says), trial.place(given, FROZEN, ["A3"]):
            pytest.fail("it opened")
        assert not self.served
        self.is_gone()

    def is_gone(self) -> None:
        with pytest.raises(duckdb.ConnectionException):
            self.opened[0].execute("SELECT 1")
        assert list(self.folder.iterdir()) == []


@pytest.fixture
def chain(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Chain:
    return Chain(monkeypatch, tmp_path)


@pytest.mark.parametrize("night", [0, 1, 2])
@pytest.mark.parametrize("bad", [{"as_planned": False}, {"not_whole": ["cmdb.ci"]}])
def test_one_night_is_enough(chain: Chain, night: int, bad: dict[str, Any]) -> None:
    chain.done[night] = GOOD | bad
    chain.refused("did not end as planned")


@pytest.mark.parametrize("name", rehearsal.NAMES)
def test_one_row_of_any_dataset_is_enough(chain: Chain, name: str) -> None:
    chain.wrong[name] = 1
    chain.refused("not what the generator made")


def test_the_nights_are_those_of_the_criteria(chain: Chain) -> None:
    """All of them with every trouble, on the seed of the trial; then the folder is gone."""
    given = Trial(SEED, SALT, {})
    with pytest.raises(RuntimeError, match="served"), trial.place(given, FROZEN, ["A3"]):
        pytest.fail("it opened")
    planned = {
        3: "slow_answer", 5: "short_page", 6: "expired_token", 8: "cmdb_down",
        10: "late_job", 11: "changed_job", 12: "renamed_client",
    }  # fmt: skip
    assert chain.asked == [(SEED, 14, planned)]
    chain.is_gone()


@pytest.mark.parametrize("name", ["XOMTRA_ANYTHING", "XOMTRA_LEAK_DENYLIST_FILE"])
def test_settings_of_an_installation(
    chain: Chain, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "1")
    with pytest.raises(RunInvalid), trial.place(Trial(SEED, SALT, {}), FROZEN, ["A3"]):
        pytest.fail("it opened")
    assert (chain.opened, chain.asked) == ([], [])


async def test_the_real_chain_can_only_be_read(
    extensions: str | None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lake with all nights: locked, without what was planted, and gone at the end."""
    kept: list[tuple[Path, duckdb.DuckDBPyConnection]] = []
    real = rehearsal.served

    def served(folder: Path, given: str | None = None) -> duckdb.DuckDBPyConnection:
        kept.append((folder, real(folder, given)))
        return kept[-1][1]

    monkeypatch.setattr(rehearsal, "served", served)
    made = make(Shape(SEED))
    with trial.place(Trial(SEED, SALT, {}, extensions), FROZEN, ["A3"]) as place:
        ((folder, con),) = kept
        for sql in (
            "CREATE TABLE lake.more (a INTEGER)",
            "SET lock_configuration = false",
            "COPY (SELECT 1) TO '/tmp/xomtra-negative.csv'",
        ):
            with pytest.raises(duckdb.Error):
                con.execute(sql)
        tables = {
            str(n) for (n,) in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()
        }
        planted = made["truth"].keys() - made["cmdb"].keys()  # both have applications
        assert planted
        assert not [t for t in tables for name in planted if name in t]
        async with Client(place.servers["A3"]) as client:
            told = (await client.call_tool("describe_source", {})).structured_content or {}
        rows = {d["view"]: d["rows"] for d in told["datasets"]}
        assert rows["commvault_jobs"] == len(made["commcell"]["jobs"])
        assert rows["cmdb_ci"] == len(made["cmdb"]["items"])
    with pytest.raises(duckdb.ConnectionException):
        con.execute("SELECT 1")
    assert not os.path.lexists(folder)  # noqa: ASYNC240 (nothing else runs)
