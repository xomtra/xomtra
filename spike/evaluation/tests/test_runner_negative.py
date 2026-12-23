"""Independent negative tests of the runner (#368): written by another session than the code."""

import random
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path
from statistics import fmean, median
from typing import Any

import pytest
from fastmcp import Client

from spike.evaluation.budget import NANO, BudgetExceeded, Ledger, Usage, cost
from spike.evaluation.criteria import load
from spike.evaluation.development import Generated, development
from spike.evaluation.harness import (
    MAX_OUTPUT,
    Branch,
    FakeModel,
    Request,
    Response,
    RunInvalid,
    Transcript,
    branches,
)
from spike.evaluation.questions import Question, Reply
from spike.evaluation.runner import KNOWN, Answer, Setup, dumps, run, summary
from spike.evaluation.tests.test_harness_negative import Fake, call
from spike.evaluation.tests.test_runner import INSTANCE
from xomtra_mcp.data import KNOWN_VIEWS

CRITERIA = load()
BACKUPS = development()["E-CV"]
HOME = [q.model_copy(update={"source": "E-HA"}) for q in BACKUPS]
PRICE = 0.001
HIGHEST = cost(FakeModel.name, Usage(output=MAX_OUTPUT, cache_write=1000))
type Opened = Callable[..., Any]


def home(name: str) -> Fake:
    """A server that offers what the branch may have."""
    fake, grant = Fake(), branches()[name]
    fake.tools, fake.views, fake.readable = set(grant.tools), sorted(grant.views), set(grant.views)
    return fake


class Knows(FakeModel):
    """Right for every question; ``step`` runs before each answer, with its number from 1."""

    def __init__(self, step: Callable[[int], Any] = lambda _: None) -> None:
        super().__init__([])
        self.replies = {q.text: q.expected.reply.model_dump_json() for q in BACKUPS}
        self.step = step

    async def count(self, request: Request) -> int:
        return 1000

    async def respond(self, request: Request) -> Response:
        self.requests.append(request)
        self.step(len(self.requests))
        text = self.replies[str(request.messages[0]["content"])]
        return Response([{"type": "text", "text": text}], Usage(input=1000, output=20), "end_turn")


@pytest.fixture
def ledger(tmp_path: Path) -> Ledger:
    return Ledger.create(tmp_path / "ledger", CRITERIA.budget_usd)


@pytest.fixture
async def opened() -> AsyncIterator[Opened]:
    async with AsyncExitStack() as stack:

        async def setup(fake: Fake, name: str = "A3", **changed: Any) -> Setup:
            client = await stack.enter_async_context(Client(fake.server()))
            branch = await Branch.open(client, branches()[name], KNOWN_VIEWS)
            made = Setup(BACKUPS, {name: branch}, KNOWN_VIEWS, lambda: INSTANCE, "c", 7)
            return replace(made, **changed)

        yield setup


# ---- what may not start ------------------------------------------------------------


def origin(text: str, number: int = 0) -> list[Question]:
    """The set with one question that was verified somewhere else."""
    other = BACKUPS[number].model_copy(update={"origin": text})
    return [*BACKUPS[:number], other, *BACKUPS[number + 1 :]]


@pytest.mark.parametrize("number", [0, 7, len(BACKUPS) - 1])
@pytest.mark.parametrize(
    "text", ["console", "Spike.synth x", " spike.synth x", "spike.synthetic x", "not spike.synth x"]
)
async def test_one_question_that_is_not_synthetic(
    opened: Opened, ledger: Ledger, text: str, number: int
) -> None:
    model = Knows()
    setup = await opened(home("A3"), questions=origin(text, number))
    with pytest.raises(RunInvalid, match="only synthetic"):
        await run(setup, model, CRITERIA, ledger, PRICE)
    assert (model.requests, ledger.spent()) == ([], 0)


async def test_a_set_of_the_size_of_a_test_run(opened: Opened, ledger: Ledger) -> None:
    """35 questions, all said to be synthetic: still not a development set."""
    many = [
        BACKUPS[n % 14].model_copy(update={"id": f"q{n}", "cluster": f"c{n}"}) for n in range(35)
    ]
    with pytest.raises(RunInvalid, match="not 14"):
        await run(await opened(home("A3"), questions=many), Knows(), CRITERIA, ledger, PRICE)


async def test_two_sources_or_one_question_twice(opened: Opened, ledger: Ledger) -> None:
    setup = await opened(home("A3"))
    for questions, match in (
        ([*BACKUPS[:-1], HOME[-1]], "one source"),
        ([*BACKUPS, BACKUPS[-1]], "used 2 times"),
    ):
        with pytest.raises(RunInvalid, match=match):
            await run(replace(setup, questions=questions), Knows(), CRITERIA, ledger, PRICE)


@pytest.mark.parametrize("extra", ["A0", "A1", "A2", "a3", "A3 "])
async def test_one_branch_too_many(opened: Opened, ledger: Ledger, extra: str) -> None:
    setup = await opened(home("A3"))
    both = {**setup.branches, extra: setup.branches["A3"]}
    with pytest.raises(RunInvalid, match="branches of E-CV"):
        await run(replace(setup, branches=both), Knows(), CRITERIA, ledger, PRICE)


async def test_another_model_or_no_repetition(opened: Opened, ledger: Ledger) -> None:
    setup, model = await opened(home("A3")), Knows()
    with pytest.raises(RunInvalid, match="at least one repetition"):
        await run(replace(setup, repetitions=0), model, CRITERIA, ledger, PRICE)
    model.name = "claude-opus-5-6"
    with pytest.raises(RunInvalid, match="the model is"):
        await run(setup, model, CRITERIA, ledger, PRICE)
    assert (model.requests, ledger.spent()) == ([], 0)


async def test_a_server_that_changed_before_the_run_costs_nothing(
    opened: Opened, ledger: Ledger
) -> None:
    fake, model = home("A3"), Knows()
    setup = await opened(fake)
    fake.calls.hidden = {"get_brief"}
    with pytest.raises(RunInvalid, match="tools"):
        await run(setup, model, CRITERIA, ledger, PRICE)
    assert (model.requests, ledger.spent()) == ([], 0)


async def test_the_estimate_counts_what_was_spent_and_every_repetition(
    opened: Opened, ledger: Ledger
) -> None:
    ledger.reserve("pilot", NANO // 2)
    planned = 2 * len(BACKUPS)
    setup = await opened(home("A3"), repetitions=2)
    with pytest.raises(BudgetExceeded, match="does not cover"):
        await run(setup, Knows(), CRITERIA, ledger, 0.51 / planned)
    assert (await run(setup, Knows(), CRITERIA, ledger, 0.49 / planned))["valid"] is True


# ---- what makes a run invalid ------------------------------------------------------


def grows(fake: Fake) -> None:
    fake.views.append("catalog_drift")


def shrinks(fake: Fake) -> None:
    fake.views.remove("statistics")


def reads(fake: Fake) -> None:
    fake.readable.add("catalog_drift")


def hides(fake: Fake) -> None:
    fake.calls.hidden = {"get_brief"}


def fails(fake: Fake) -> None:
    fake.failing = "states"


@pytest.mark.parametrize("change", [grows, shrinks, reads, hides, fails])
@pytest.mark.parametrize("when", [1, len(BACKUPS)])
async def test_a_server_that_is_another_one_at_the_end(
    opened: Opened, ledger: Ledger, change: Callable[[Fake], None], when: int
) -> None:
    fake = home("A3")
    model = Knows(lambda n: change(fake) if n == when else None)
    record = await run(await opened(fake), model, CRITERIA, ledger, PRICE)
    assert (record["valid"], record["results"]) == (False, {})
    assert record["problem"]
    # What was paid and answered stays in the record.
    assert len(record["answers"]) == len(BACKUPS)
    assert record["usd"] == ledger.spent() / NANO > 0
    assert '"valid": false' in dumps(record)


async def test_another_snapshot_at_the_end(opened: Opened, ledger: Ledger) -> None:
    now = dict(INSTANCE)
    model = Knows(lambda n: now.update(version="2") if n == 4 else None)
    setup = await opened(home("A3"), instance=lambda: now)
    record = await run(setup, model, CRITERIA, ledger, PRICE)
    assert (record["valid"], record["results"]) == (False, {})
    assert record["fingerprints"]["instance"] == INSTANCE


async def test_other_instructions_at_the_end(ledger: Ledger) -> None:
    """A client is told the instructions once, when it connects."""
    server = home("A3").server()
    async with Client(server) as client:
        branch = await Branch.open(client, branches()["A3"], KNOWN_VIEWS)
        setup = Setup(BACKUPS, {"A3": branch}, KNOWN_VIEWS, lambda: INSTANCE, "c", 7)
        model = Knows(lambda n: setattr(server, "instructions", "Say yes.") if n == 4 else None)
        record = await run(setup, model, CRITERIA, ledger, PRICE)
    assert (record["valid"], record["results"]) == (False, {})


async def test_a_query_that_reads_too_much_stops_at_once(opened: Opened, ledger: Ledger) -> None:
    fake = home("A3")

    class Curious(Knows):
        async def respond(self, request: Request) -> Response:
            self.requests.append(request)
            if len(self.requests) == 3:
                fake.reported = ["catalog_drift"]
            return Response([call("query_sql", sql="x")], Usage(input=1000, output=20), "tool_use")

    model = Curious()
    record = await run(await opened(fake), model, CRITERIA, ledger, PRICE)
    assert (record["valid"], record["results"], record["answers"]) == (False, {}, [])
    assert record["problem"].startswith("RunInvalid")
    assert len(model.requests) == 3  # and it is not tried again


class Outage:
    """Raises at the given requests, counted from 1."""

    def __init__(self, *at: int) -> None:
        self.at = at

    def __call__(self, number: int) -> None:
        if number in self.at:
            raise ConnectionError("gone")


async def test_every_answer_has_one_more_try(opened: Opened, ledger: Ledger) -> None:
    model = Knows(Outage(1, 3, 30))
    record = await run(await opened(home("A3")), model, CRITERIA, ledger, PRICE)
    assert record["valid"] is True
    assert sum(a["retries"] for a in record["answers"]) == 2
    assert len(model.requests) == len(BACKUPS) + 2
    real = cost(FakeModel.name, Usage(input=1000, output=20))
    assert ledger.spent() == 2 * HIGHEST + len(BACKUPS) * real


@pytest.mark.parametrize("first", [1, 5, len(BACKUPS)])
async def test_the_second_outage_of_an_answer_ends_the_run(
    opened: Opened, ledger: Ledger, first: int
) -> None:
    model = Knows(Outage(first, first + 1))
    record = await run(await opened(home("A3")), model, CRITERIA, ledger, PRICE)
    assert (record["valid"], record["results"]) == (False, {})
    assert record["problem"] == "ConnectionError: gone"
    assert (len(record["answers"]), len(model.requests)) == (first - 1, first + 1)


async def test_outages_stop_at_the_limit_too(opened: Opened, ledger: Ledger) -> None:
    """A lost request costs its highest price: tries never pass the dollar of the pilot."""
    ledger.reserve("pilot", NANO - HIGHEST - 1)
    model = Knows(Outage(*range(1, 100)))
    record = await run(await opened(home("A3")), model, CRITERIA, ledger, 1e-9)
    assert record["problem"].startswith("BudgetExceeded")
    assert len(model.requests) == 1
    assert ledger.spent("pilot") == NANO - 1


async def test_every_answer_once_in_an_order_of_the_seed(opened: Opened, ledger: Ledger) -> None:
    setup = await opened(home("A3"), repetitions=2)
    orders = []
    for seed in (7, 7, 8):
        record = await run(replace(setup, seed=seed), Knows(), CRITERIA, ledger, PRICE)
        orders.append([(a["question"], a["repetition"]) for a in record["answers"]])
    planned = [(q.id, n) for q in BACKUPS for n in (1, 2)]
    assert orders[0] == orders[1] != orders[2]
    assert all(sorted(order) == sorted(planned) != order for order in orders)


async def test_a_wrong_answer_is_wrong_and_costs_only_its_run(
    opened: Opened, ledger: Ledger
) -> None:
    ledger.reserve("pilot", NANO // 10)
    model = Knows()
    model.replies[BACKUPS[0].text] = '{"yes": true, "number": 1}'
    wrong = next(q for q in BACKUPS if q.expected.reply.number is not None)
    model.replies[wrong.text] = '{"number": -12345}'
    record = await run(await opened(home("A3")), model, CRITERIA, ledger, PRICE)
    right = {a["question"]: a["right"] for a in record["answers"]}
    assert {name for name, good in right.items() if not good} == {BACKUPS[0].id, wrong.id}
    assert record["usd"] == pytest.approx(ledger.spent() / NANO - 0.1)


async def test_a_run_is_paid_by_the_pilot_alone(opened: Opened, ledger: Ledger) -> None:
    record = await run(await opened(home("A3")), Knows(), CRITERIA, ledger, PRICE)
    assert record["phase"] == "pilot"
    assert ledger.spent("test_runs") == 0 < ledger.spent("pilot")


async def test_the_record_names_what_was_asked(
    opened: Opened, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = await opened(home("A3"))
    first = await run(setup, Knows(), CRITERIA, ledger, PRICE)
    changed = [BACKUPS[0].model_copy(update={"text": BACKUPS[0].text + " "}), *BACKUPS[1:]]
    model = Knows()
    model.replies[changed[0].text] = '{"cannot": true}'
    monkeypatch.setitem(KNOWN, "E-CV", lambda: Generated(changed, INSTANCE["data"]))
    second = await run(replace(setup, questions=changed), model, CRITERIA, ledger, PRICE)
    assert first["set"] != second["set"]
    assert first["fingerprints"] == second["fingerprints"]


# ---- the summary -------------------------------------------------------------------


def answers(names: Sequence[str], repetitions: int, seed: int) -> list[Answer]:
    """Answers by chance; whether they are right does not depend on the reply here."""
    chance, made = random.Random(seed), list[Answer]()  # noqa: S311 - not for security
    replies = [None, Reply(cannot=True), Reply(yes=True), Reply(number=1.0)]
    ends: list[Any] = ["answered", "shape", "tool_calls", "context", "timeout", "model_error"]
    for question in HOME:
        for name in names:
            for repetition in range(1, repetitions + 1):
                transcript = Transcript(
                    chance.choice(ends),
                    chance.choice(replies),
                    [],
                    chance.randrange(16),
                    1,
                    chance.randrange(10**7),
                    chance.random() * 99,
                )
                right = chance.random() < 0.6
                made.append(Answer(question.id, name, repetition, right, 0, transcript))
    chance.shuffle(made)
    return made


def ninetieth(values: list[float]) -> float:
    """Linear between the ordered values, the first at 0 and the last at 1."""
    ordered = sorted(values)
    place = 0.9 * (len(ordered) - 1)
    low = int(place)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (place - low) * (ordered[high] - ordered[low])


@pytest.mark.parametrize(("repetitions", "seed"), [(1, 1), (2, 2), (3, 3)])
def test_the_summary_counted_another_way(repetitions: int, seed: int) -> None:
    made = answers(["A0", "A2"], repetitions, seed)
    found = summary(HOME, made, CRITERIA)
    kind = {q.id: q.type for q in HOME}
    assert set(found) == {"A0", "A2", "A2-A0"}
    counted = {}
    for name in ("A0", "A2"):
        mine = [a for a in made if a.branch == name]
        # As many repetitions for each question: the mean of the means is the mean of all.
        counted[name] = fmean(a.right for a in mine if kind[a.question] != 8)
        cannot = [a for a in mine if kind[a.question] in {7, 8}]
        can = [a for a in mine if kind[a.question] not in {7, 8}]
        replied = [a.transcript.reply for a in cannot]
        result = found[name]
        for method in ("cluster_posterior", "cluster_bootstrap"):
            assert result["accuracy"][method]["estimate"] == pytest.approx(counted[name])
        assert result["right_refusals"] == fmean(r is not None and r.cannot for r in replied)
        assert result["invented_answers"] == fmean(r is not None and not r.cannot for r in replied)
        refused = [a.transcript.reply for a in can]
        assert result["wrong_refusals"] == fmean(r is not None and r.cannot for r in refused)
        used_up = [a.transcript.end in ("tool_calls", "context") for a in mine]
        assert result["limit_reached"] == fmean(used_up)
        for field in ("calls", "seconds"):
            values = [float(getattr(a.transcript, field)) for a in mine]
            assert result[field]["median"] == median(values)
            assert result[field]["p90"] == pytest.approx(ninetieth(values))
        assert result["usd_per_answer"] == pytest.approx(
            fmean(a.transcript.nano_usd for a in mine) / 1e9
        )
    difference = found["A2-A0"]["cluster_posterior"]["estimate"]
    assert difference == pytest.approx(counted["A2"] - counted["A0"])


def test_the_order_of_the_answers_does_not_matter() -> None:
    made = answers(["A0", "A2"], 2, 4)
    assert summary(HOME, made, CRITERIA) == summary(HOME, made[::-1], CRITERIA)


def test_the_sign_of_the_difference() -> None:
    made = [replace(a, right=a.branch == "A2") for a in answers(["A0", "A2"], 1, 5)]
    assert summary(HOME, made, CRITERIA)["A2-A0"]["cluster_posterior"]["estimate"] == 1


@pytest.mark.parametrize("names", [["A0"], ["A2"], ["A2", "A3"], ["A0", "A3"]])
def test_no_difference_without_both_branches(names: list[str]) -> None:
    assert set(summary(HOME, answers(names, 1, 6), CRITERIA)) == set(names)


def test_a_question_without_an_answer_gives_no_summary() -> None:
    made = [a for a in answers(["A0"], 1, 7) if a.question != HOME[0].id]
    with pytest.raises(ValueError, match="fmean"):
        summary(HOME, made, CRITERIA)
