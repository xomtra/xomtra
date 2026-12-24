"""A test run: only what was frozen and published, over the lake of the whole chain."""

import json
import logging
import os
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from types import ModuleType
from typing import Any

import pytest

from hacore.lake import install_extensions
from spike import rehearsal
from spike.evaluation import backups, exam, trial
from spike.evaluation.budget import NANO, BudgetExceeded, Ledger
from spike.evaluation.criteria import Criteria, load
from spike.evaluation.harness import RunInvalid
from spike.evaluation.home import Place
from spike.evaluation.questions import COUNTED, Question, fingerprints
from spike.evaluation.runner import Answer, Setup, dumps, run
from spike.evaluation.tests.test_harness import ledger  # noqa: F401
from spike.evaluation.tests.test_runner import PRICE, Oracle
from spike.evaluation.trial import INDEPENDENT, Trial
from spike.synth import Shape, Tables

SEED, SALT = 41, bytes(range(32))
OPEN = load()
FROZEN = OPEN.model_copy(
    update={
        "state": "frozen",
        "repetitions": OPEN.repetitions.model_copy(
            update={"chosen": 1, "price_per_answer_usd": PRICE}
        ),
    }
)
WRONG = '{"number": -1}'


def others(source: str, made: dict[str, Tables], shape: Shape) -> list[Question]:
    """In the place of the other session: its form, with questions of ours."""
    found, left = [], dict(exam.INDEPENDENT)
    for q in exam.AUTHORS[source](made, shape):
        if left.get(q.type, 0):
            left[q.type] -= 1
            name = q.id.replace("-test-a-", "-test-b-")
            text = f"Please say: {q.text}"
            found.append(
                q.model_copy(update={"id": name, "cluster": f"b {q.cluster}", "text": text})
            )
    return found


EXTENSIONS = os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR") or None


@pytest.fixture(autouse=True)
def no_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XOMTRA_DUCKDB_EXTENSION_DIR", raising=False)


@pytest.fixture(autouse=True)
def other(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    module = ModuleType(INDEPENDENT)
    module.questions = others  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, INDEPENDENT, module)
    return module


def whole(source: str = "E-CV", seed: int = SEED) -> list[Question]:
    return trial.questions(source, Shape(seed), FROZEN)


def published(salt: bytes = SALT, seed: int = SEED) -> dict[str, Any]:
    return {source: fingerprints(whole(source, seed), salt) for source in exam.AUTHORS}


@pytest.fixture
def test_run(monkeypatch: pytest.MonkeyPatch) -> Setup:
    """Without the nights, which take a minute: they have a test of their own."""

    @contextmanager
    def quick(given: Trial, _: Criteria, names: Sequence[str]) -> Iterator[Place]:
        with backups.lake(given.shape) as con:
            yield backups.instance(con, names)

    monkeypatch.setattr(trial, "place", quick)
    return Setup("E-CV", ("A3",), "abc", seed=7, trial=Trial(SEED, SALT, published()))


@pytest.mark.parametrize("source", exam.AUTHORS)
async def test_a_test_run_and_its_verdict(
    test_run: Setup,
    ledger: Ledger,  # noqa: F811
    source: str,
) -> None:
    setup = replace(test_run, source=source)
    record = await run(setup, Oracle(whole(source)), FROZEN, ledger, PRICE)
    assert (record["valid"], record["problem"], record["phase"]) == (True, None, "test_runs")
    assert (record["planned"], len(record["answers"])) == (36, 36)
    results = record["results"]
    assert results["parts"] == {"author": 1, "independent": 1}
    assert (results["passed"], results["independent_much_lower"]) == (True, False)
    assert results["threshold"] in FROZEN.thresholds
    assert ledger.spent("test_runs") == ledger.spent() > 0


async def test_the_record_does_not_give_the_seed_away(
    test_run: Setup,
    ledger: Ledger,  # noqa: F811
) -> None:
    record = await run(test_run, Oracle(whole()), FROZEN, ledger, PRICE)
    setup = test_run.trial
    assert setup is not None
    assert record["test_seed"] == trial.seal(setup) != trial.seal(replace(setup, seed=SEED + 1))
    assert trial.seal(setup) != trial.seal(replace(setup, salt=SALT[::-1]))
    assert SALT.hex() not in dumps(record)
    assert "41" not in repr(setup)[: repr(setup).index("published")]
    assert "\\x01" not in repr(setup)
    shown = json.dumps(trial.public(record))
    data = record["fingerprints"]["instance"]["data"]
    for secret in (record["set"], data, *(q.id for q in whole()), *(q.text for q in whole())):
        assert secret in dumps(record) or secret in {q.text for q in whole()}
        assert secret not in shown
    assert json.loads(shown)["results"] == json.loads(dumps(record))["results"]
    assert (json.loads(shown)["answered"], json.loads(shown)["problem"]) == (36, None)


def test_nothing_else_is_shown(capsys: pytest.CaptureFixture[str]) -> None:
    """Also what goes to a stream that was opened before."""
    told: list[str] = []
    handler = logging.Handler()
    handler.emit = lambda record: told.append(record.getMessage())  # type: ignore[method-assign]
    log = logging.getLogger("fastmcp.test")
    log.addHandler(handler)
    try:
        with trial.quiet():
            log.critical("client-7")
            print("client-7")
            print("client-7", file=sys.stderr)
        assert (told, *capsys.readouterr()) == ([], "", "")
        log.critical("again")
        assert told == ["again"]
    finally:
        log.removeHandler(handler)


def test_a_problem_is_shown_without_its_words() -> None:
    record = dict.fromkeys(trial.PUBLIC) | {"answers": [], "problem": "ToolError: client-7: no"}
    assert trial.public(record)["problem"] == "ToolError"


async def test_an_error_of_the_parts_tells_no_question(other: ModuleType) -> None:
    def broken(*given: Any) -> list[Question]:
        raise KeyError(others(*given)[0].text)

    other.questions = broken  # type: ignore[attr-defined]
    with pytest.raises(RunInvalid) as found:
        whole()
    assert str(found.value) == "the two parts are no set: KeyError"
    assert found.value.__suppress_context__


async def test_a_source_below_the_threshold(
    test_run: Setup,
    ledger: Ledger,  # noqa: F811
) -> None:
    """All of the author's questions right and none of the others: 23 of 35."""
    model = Oracle(whole())
    model._replies |= {q.text: WRONG for q in whole() if "-test-b-" in q.id}
    results = (await run(test_run, model, FROZEN, ledger, PRICE))["results"]
    assert results["parts"] == {"author": 1, "independent": 0}
    assert results["independent_much_lower"] is True
    accuracy = results["A3"]["accuracy"]["cluster_posterior"]
    assert accuracy["estimate"] == pytest.approx(23 / 35)
    assert accuracy["low"] < 0.6 < accuracy["estimate"]
    assert results["passed"] is False


async def refused(
    setup: Setup,
    book: Ledger,
    says: str,
    criteria: Criteria = FROZEN,
    error: type[Exception] = RunInvalid,
) -> None:
    model = Oracle(whole())
    with pytest.raises(error, match=says):
        await run(setup, model, criteria, book, PRICE)
    assert (model.asked, book.spent()) == ([], 0)


def with_trial(setup: Setup, **changed: Any) -> Setup:
    assert setup.trial is not None
    return replace(setup, trial=replace(setup.trial, **changed))


async def test_criteria_that_are_open(test_run: Setup, ledger: Ledger) -> None:  # noqa: F811
    await refused(test_run, ledger, "needs frozen criteria", OPEN)


@pytest.mark.parametrize(
    "changed",
    [
        {"seed": SEED + 1},
        {"salt": SALT[::-1]},
        {"published": {}},
        {"published": {"E-CMDB": {}, "E-CV": None}},
    ],
)
async def test_a_set_that_was_not_published(
    test_run: Setup,
    ledger: Ledger,  # noqa: F811
    changed: dict[str, Any],
) -> None:
    await refused(with_trial(test_run, **changed), ledger, "fingerprint was published")


async def test_the_fingerprint_of_the_other_source(
    test_run: Setup,
    ledger: Ledger,  # noqa: F811
) -> None:
    sets = published()
    swapped = {"E-CV": sets["E-CMDB"], "E-CMDB": sets["E-CV"]}
    await refused(with_trial(test_run, published=swapped), ledger, "fingerprint was published")


async def test_a_question_that_changed_after_it_was_published(
    test_run: Setup,
    ledger: Ledger,  # noqa: F811
    other: ModuleType,
) -> None:
    def changed(*given: Any) -> list[Question]:
        first, *rest = others(*given)
        return [first.model_copy(update={"text": f"{first.text} "}), *rest]

    other.questions = changed  # type: ignore[attr-defined]
    await refused(test_run, ledger, "fingerprint was published")


async def test_without_the_part_of_the_other_session(
    test_run: Setup,
    ledger: Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = Oracle(whole())
    monkeypatch.delitem(sys.modules, INDEPENDENT)
    with pytest.raises(RunInvalid, match="of the other session are not here"):
        await run(test_run, model, FROZEN, ledger, PRICE)
    assert model.asked == []


async def test_a_part_that_does_not_fit(
    test_run: Setup,
    ledger: Ledger,  # noqa: F811
    other: ModuleType,
) -> None:
    model = Oracle(whole())
    other.questions = lambda *given: others(*given)[1:]  # type: ignore[attr-defined]
    with pytest.raises(RunInvalid, match="the two parts are no set"):
        await run(test_run, model, FROZEN, ledger, PRICE)
    assert model.asked == []


def test_a_part_that_changes_the_tables(other: ModuleType) -> None:
    def careless(source: str, made: dict[str, Tables], shape: Shape) -> list[Question]:
        found = others(source, made, shape)
        for tables in made.values():
            tables.clear()
        return found

    before = whole()
    other.questions = careless  # type: ignore[attr-defined]
    assert whole() == before


@pytest.mark.parametrize(
    ("changed", "says"),
    [
        ({"source": "E-HA", "branches": ("A0", "A2")}, "no test set for 'E-HA'"),
        ({"source": "E-REC"}, "no synthetic instance"),
        ({"branches": ("A2",)}, "the branches of E-CV"),
        ({"branches": ()}, "the branches of E-CV"),
        ({"repetitions": 2}, "the frozen number of repetitions is 1"),
    ],
)
async def test_a_run_that_was_not_frozen(
    test_run: Setup,
    ledger: Ledger,  # noqa: F811
    changed: dict[str, Any],
    says: str,
) -> None:
    await refused(replace(test_run, **changed), ledger, says)


async def test_another_share_in_the_criteria(test_run: Setup, ledger: Ledger) -> None:  # noqa: F811
    rule = FROZEN.sets["E-CV"].model_copy(update={"independent": 0})
    criteria = FROZEN.model_copy(update={"sets": FROZEN.sets | {"E-CV": rule}})
    await refused(test_run, ledger, "another number of independent questions", criteria)


async def test_what_is_kept_for_later_is_not_spent(
    test_run: Setup,
    ledger: Ledger,  # noqa: F811
) -> None:
    """3.50 USD for test runs, of which these sources have the half."""
    assert ledger.left("test_runs") == round(1.75 * NANO)
    model = Oracle(whole())
    with pytest.raises(BudgetExceeded, match="rest of the test_runs"):
        await run(test_run, model, FROZEN, ledger, 1.76 / 36)
    ledger.reserve("test_runs", round(1.75 * NANO))
    with pytest.raises(BudgetExceeded):
        ledger.reserve("test_runs", 1)
    assert ledger.left("pilot") == NANO


async def test_a_pilot_does_not_count(test_run: Setup, ledger: Ledger) -> None:  # noqa: F811
    questions = backups.generated("E-CV").questions
    setup = replace(test_run, trial=None)
    record = await run(setup, Oracle(questions), FROZEN, ledger, PRICE)
    assert (record["phase"], record["test_seed"]) == ("pilot", None)
    assert set(record["results"]) == {"A3"}


@pytest.mark.parametrize(("right", "much"), [(23, True), (18, False)])
def test_when_the_independent_part_is_much_lower(right: int, much: bool) -> None:
    """9 of 12 are right there: 25 points less than all, 3 less than 18 of 23."""
    from spike.evaluation.runner import verdict

    def half(mark: str, total: int, good: int) -> list[Answer]:
        numbers = [
            f"E-CV-{mark}-{t}-{n}"
            for t, count in (exam.AUTHOR if mark == "test-a" else exam.INDEPENDENT).items()
            for n in range(count)
        ]
        assert (len(numbers), {int(i.split("-")[-2]) for i in numbers}) == (total, set(COUNTED))
        return [Answer(i, "A3", 1, n < good, 0, None) for n, i in enumerate(numbers)]  # type: ignore[arg-type]

    extra = Answer("E-CV-test-a-8-1", "A3", 1, False, 0, None)  # type: ignore[arg-type]
    answers = [*half("test-a", 23, right), *half("test-b", 12, 9), extra]
    accuracy: Mapping[str, Any] = {"cluster_posterior": {"estimate": 0.9, "low": 0.6}}
    asked = [q for q in whole() if q.type in COUNTED]
    asked = [q.model_copy(update={"id": a.question}) for q, a in zip(asked, answers, strict=False)]
    found = verdict("E-CV", asked, answers, {"A3": {"accuracy": accuracy}}, FROZEN)
    assert found["parts"] == {"author": right / 23, "independent": 9 / 12}
    assert found["independent_much_lower"] is much
    assert found["passed"] is True


# The lake of the whole chain


@pytest.fixture(scope="module")
def extensions() -> str | None:
    if not EXTENSIONS:
        install_extensions()
    return EXTENSIONS


async def test_a_test_run_over_the_whole_chain(
    ledger: Ledger,  # noqa: F811
    extensions: str | None,
) -> None:
    """Every trouble of the criteria happens, and the server still knows what was asked."""
    given = Trial(SEED, SALT, published(), extensions)
    setup = Setup("E-CMDB", ("A3",), "abc", seed=7, trial=given)
    record = await run(setup, Oracle(whole("E-CMDB")), FROZEN, ledger, PRICE)
    assert (record["valid"], record["results"]["passed"]) == (True, True)
    assert len(json.loads(dumps(record))["answers"]) == 36


@pytest.mark.parametrize("wrong", ["a night", "a row"])
def test_a_chain_that_went_wrong(
    wrong: str, monkeypatch: pytest.MonkeyPatch, extensions: str | None
) -> None:
    good = {"as_planned": True, "not_whole": []}
    nights = [good, good | ({"not_whole": ["commvault.jobs"]} if wrong == "a night" else {})]
    differing = {"commvault.jobs": 0, "cmdb.ci": int(wrong == "a row")}
    made: Callable[..., Any] = lambda *_, **__: nights  # noqa: E731
    monkeypatch.setattr(rehearsal, "nights", made)
    monkeypatch.setattr(rehearsal, "differing", lambda *_: differing)
    given = Trial(SEED, SALT, {}, extensions)
    with (
        pytest.raises(RunInvalid, match=r"did not end as planned|not what the generator made"),
        trial.place(given, FROZEN, ["A3"]),
    ):
        pytest.fail("it opened")
