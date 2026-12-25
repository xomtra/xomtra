"""Asks a whole development set and makes the record of the run (ADR 138, parts D and E).

A test run needs frozen criteria and the consent of the maintainer for the source. That is
not written yet, so a caller only names a source and its branches: the questions, the data
and the server of every branch are made here, and nothing real can take their place.
"""

import asyncio
import json
import random
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, AsyncExitStack
from dataclasses import asdict, dataclass
from functools import partial
from itertools import product
from statistics import fmean, median, quantiles
from typing import Any

from fastmcp import Client
from mcp.shared.exceptions import MCPError

from spike.evaluation import backups, home, home_questions
from spike.evaluation.budget import NANO, BudgetExceeded, Ledger
from spike.evaluation.criteria import Criteria
from spike.evaluation.development import Generated
from spike.evaluation.harness import (
    ANSWER_SECONDS,
    Branch,
    Model,
    RunInvalid,
    Transcript,
    ask,
    sha,
)
from spike.evaluation.intervals import cluster_bootstrap, cluster_posterior
from spike.evaluation.questions import CANNOT, COUNTED, Question, check_set, grade

# The pilot also runs A3 on the synthetic home, to measure the price of its answers.
PILOT = {"E-HA": {"A3"}}


@dataclass(frozen=True)
class Source:
    """What the generator has for a source: a set, and the instance it is asked at."""

    generated: Callable[[], Generated]
    place: Callable[[Sequence[str]], AbstractContextManager[home.Place]]


# Nothing else may run.
SOURCES = {
    "E-HA": Source(home_questions.generated, home.place),
    "E-CV": Source(partial(backups.generated, "E-CV"), backups.place),
    "E-CMDB": Source(partial(backups.generated, "E-CMDB"), backups.place),
}
# The connection or the instance, not the model: OSError has timeouts and lost connections.
OUTAGE = (OSError, MCPError)


@dataclass(frozen=True)
class Answer:
    question: str
    branch: str
    repetition: int
    right: bool
    retries: int
    transcript: Transcript


@dataclass
class _Try:
    question: str
    branch: str
    repetition: int
    retries: int = 0


@dataclass(frozen=True)
class Setup:
    """What a caller chooses. No question, no data and no server: see ``SOURCES``."""

    source: str
    branches: Sequence[str]
    commit: str  # of the harness
    seed: int
    repetitions: int = 1
    seconds: float = ANSWER_SECONDS


@dataclass(frozen=True)
class _Opened:
    questions: list[Question]
    place: home.Place
    branches: Mapping[str, Branch]


def check(setup: Setup, model: Model, criteria: Criteria) -> Generated:
    """The set of the source, or ``RunInvalid`` with everything that is wrong."""
    if setup.source not in SOURCES:
        raise RunInvalid(f"there is no synthetic instance for {setup.source!r}")
    known = SOURCES[setup.source].generated()
    wrong = check_set(known.questions, criteria, test=False)
    if {q.source for q in known.questions} != {setup.source}:
        wrong.append("the set is of another source")
    if len({q.cluster for q in known.questions if q.type in COUNTED}) == 1:
        wrong.append("one cluster gives no interval")
    allowed = {*criteria.sets[setup.source].branches, *PILOT.get(setup.source, set())}
    names = list(setup.branches)
    if not names or not set(names) <= allowed or len(set(names)) != len(names):
        wrong.append(f"the branches of {setup.source} are {sorted(allowed)}, each once")
    if model.name != criteria.model.id:
        wrong.append(f"the model is {criteria.model.id}")
    if setup.repetitions < 1:
        wrong.append("at least one repetition")
    if wrong:
        raise RunInvalid("; ".join(wrong))
    return known


async def fingerprints(opened: _Opened) -> dict[str, Any]:
    """Opens every branch over a new connection: an old one keeps what it was told first."""
    found: dict[str, Any] = {"instance": dict(opened.place.instance())}
    for name, branch in sorted(opened.branches.items()):
        async with branch.client.new() as client:
            again = await Branch.open(
                client, branch.grant, opened.place.views, opened.place.roles[name]
            )
        found[name] = again.fingerprint
    return found


async def _open(
    stack: AsyncExitStack, known: Generated, place: home.Place, names: Sequence[str]
) -> tuple[_Opened, dict[str, Any]]:
    found = {}
    for name in names:
        client = await stack.enter_async_context(Client(place.servers[name]))
        found[name] = await Branch.open(client, place.grants[name], place.views, place.roles[name])
    opened = _Opened(known.questions, place, found)
    start = await fingerprints(opened)
    # A second check of what ``place`` made, should it ever read anything else.
    if start["instance"].get("data") != known.data:
        raise RunInvalid("the data of the instance are not those of the generator")
    return opened, start


async def run(  # noqa: PLR0917
    setup: Setup,
    model: Model,
    criteria: Criteria,
    ledger: Ledger,
    price_usd: float,
    keep: Callable[[Answer], None] = lambda _: None,
) -> dict[str, Any]:
    """The record of one run, also of an invalid one. ``price_usd`` is the expected price
    of an answer: a run that would not fit into the rest of the pilot does not start.
    ``keep`` is given every answer at once, so that a crash does not lose what was paid for."""
    if not price_usd > 0:  # also of a NaN
        raise RunInvalid("the expected price of an answer has to be above zero")
    if ledger.budget != criteria.budget_usd:
        raise RunInvalid("the limits of the ledger are not those of the criteria")
    known = check(setup, model, criteria)
    planned = len(known.questions) * len(setup.branches) * setup.repetitions
    ledger.refresh()
    if ledger.spent("pilot") + planned * price_usd * NANO > criteria.budget_usd.pilot * NANO:
        raise BudgetExceeded("the rest of the pilot does not cover this run")
    names = list(setup.branches)  # once: what was checked is what is opened
    record: dict[str, Any] | None = None
    try:
        with SOURCES[setup.source].place(names) as place:
            async with AsyncExitStack() as stack:
                opened, start = await _open(stack, known, place, names)
                record = await _ask_all(setup, opened, start, model, criteria, ledger, keep)
    except (Exception, asyncio.CancelledError):
        if record is None:  # an error, or Ctrl+C, while closing does not lose what was paid for
            raise
    return record


async def _ask_all(  # noqa: PLR0917
    setup: Setup,
    opened: _Opened,
    start: dict[str, Any],
    model: Model,
    criteria: Criteria,
    ledger: Ledger,
    keep: Callable[[Answer], None],
) -> dict[str, Any]:
    order = list(product(opened.questions, opened.branches, range(1, setup.repetitions + 1)))
    random.Random(setup.seed).shuffle(order)  # noqa: S311 (an order, not a secret)
    before = ledger.own
    answers: list[Answer] = []
    problem = None
    now: _Try | None = None
    results: dict[str, Any] = {}
    try:
        for question, name, repetition in order:
            now = _Try(question.id, name, repetition)
            branch = opened.branches[name]
            transcript = await _answer(setup, question, branch, now, model, criteria, ledger)
            right = grade(question, transcript.reply)
            answers.append(Answer(question.id, name, repetition, right, now.retries, transcript))
            keep(answers[-1])
        now = None
        if await fingerprints(opened) != start:
            problem = "the instance or a branch changed during the run"
        else:
            results = summary(opened.questions, answers, criteria)
    # Whatever it is, also Ctrl+C, what was paid for is kept.
    except (Exception, asyncio.CancelledError) as error:
        problem = f"{type(error).__name__}: {error}"
    return {
        "valid": problem is None,
        "problem": problem,
        "stopped_at": asdict(now) if now else None,
        "phase": "pilot",
        "source": setup.source,
        "commit": setup.commit,
        "model": criteria.model.model_dump(),
        "criteria": sha(criteria.model_dump(mode="json")),
        "set": sha([q.model_dump(mode="json") for q in opened.questions]),
        "seed": setup.seed,
        "repetitions": setup.repetitions,
        "seconds": setup.seconds,
        "planned": len(order),
        "fingerprints": start,
        "usd": (ledger.own - before) / NANO,
        "results": results,
        "answers": [asdict(a) for a in answers],
    }


async def _answer(  # noqa: PLR0917
    setup: Setup,
    question: Question,
    branch: Branch,
    now: _Try,
    model: Model,
    criteria: Criteria,
    ledger: Ledger,
) -> Transcript:
    """One answer; ``now`` counts how often an outage made it start again."""
    while True:
        try:
            return await ask(
                question.text,
                branch,
                model,
                limits=criteria.limits,
                ledger=ledger,
                seconds=setup.seconds,
            )
        except OUTAGE:
            if now.retries == criteria.limits.infrastructure_retries:
                raise
            now.retries += 1


def _interval(values: list[float], clusters: list[str], criteria: Criteria) -> dict[str, Any]:
    rule = criteria.interval
    drawn = cluster_bootstrap(
        values, clusters, resamples=rule.bootstrap_resamples, seed=rule.seed, level=rule.level
    )
    return {
        "cluster_posterior": asdict(cluster_posterior(values, clusters, rule.level)),
        "cluster_bootstrap": asdict(drawn),
    }


def _spread(values: Sequence[float]) -> dict[str, float]:
    p90 = quantiles(values, n=10, method="inclusive")[-1] if len(values) > 1 else values[0]
    return {"median": median(values), "p90": p90}


def _share(hits: Sequence[bool]) -> float | None:
    return fmean(hits) if hits else None


def _cannot(answer: Answer) -> bool | None:
    reply = answer.transcript.reply
    return None if reply is None else reply.cannot


def summary(
    questions: Sequence[Question], answers: Sequence[Answer], criteria: Criteria
) -> dict[str, Any]:
    """Accuracy of types 1 to 7 by branch, what else ADR 138 asks for, and A2 - A0."""
    by_id = {q.id: q for q in questions}
    counted = [q for q in questions if q.type in COUNTED]
    clusters = [q.cluster for q in counted]
    names = sorted({a.branch for a in answers})
    means = {
        name: [
            fmean(a.right for a in answers if (a.branch, a.question) == (name, q.id))
            for q in counted
        ]
        for name in names
    }
    found: dict[str, Any] = {}
    for name in names:
        mine = [a for a in answers if a.branch == name]
        refusable = [a for a in mine if by_id[a.question].type in CANNOT]
        others = [a for a in mine if by_id[a.question].type not in CANNOT]
        found[name] = {
            "accuracy": _interval(means[name], clusters, criteria),
            "right_refusals": _share([_cannot(a) is True for a in refusable]),
            "invented_answers": _share([_cannot(a) is False for a in refusable]),
            "wrong_refusals": _share([_cannot(a) is True for a in others]),
            "limit_reached": _share([a.transcript.end in {"tool_calls", "context"} for a in mine]),
            "calls": _spread([a.transcript.calls for a in mine]),
            "seconds": _spread([a.transcript.seconds for a in mine]),
            "usd_per_answer": fmean(a.transcript.nano_usd for a in mine) / NANO,
        }
    if {"A0", "A2"} <= set(names):
        difference = [b - a for a, b in zip(means["A0"], means["A2"], strict=True)]
        found["A2-A0"] = _interval(difference, clusters, criteria)
    return found


def dumps(record: Mapping[str, Any], indent: int | None = 1) -> str:
    """For a file of its own; the transcripts hold text of the source.

    In ASCII: a model can answer with half a character, which UTF-8 does not have.
    """
    return json.dumps(record, indent=indent, default=lambda v: v.model_dump())
