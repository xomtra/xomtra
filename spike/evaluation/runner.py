"""Asks a whole development set and makes the record of the run (ADR 138, parts D and E).

A test run needs frozen criteria and the consent of the maintainer for the source. That is
not written yet, so only the questions of the generator pass, over the data it made.
"""

import json
import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from itertools import product
from statistics import fmean, median, quantiles
from typing import Any

from fastmcp.client.transports import FastMCPTransport
from mcp.shared.exceptions import MCPError

from spike.evaluation import home_questions
from spike.evaluation.budget import NANO, BudgetExceeded, Ledger
from spike.evaluation.criteria import Criteria
from spike.evaluation.development import Generated, generated
from spike.evaluation.harness import (
    ANSWER_SECONDS,
    Branch,
    Model,
    RunInvalid,
    Transcript,
    ask,
    branches,
    sha,
)
from spike.evaluation.intervals import cluster_bootstrap, cluster_posterior
from spike.evaluation.questions import CANNOT, COUNTED, Question, check_set, grade

# The pilot also runs A3 on the synthetic home, to measure the price of its answers.
PILOT = {"E-HA": {"A3"}}
# What the generator gives for each source. Nothing else may run.
KNOWN: dict[str, Callable[[], Generated]] = {
    "E-HA": home_questions.generated,
    "E-CV": lambda: generated("E-CV"),
    "E-CMDB": lambda: generated("E-CMDB"),
}
INSTANCE = {"version", "data", "policy"}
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
    """What one run is made of."""

    questions: Sequence[Question]
    branches: Mapping[str, Branch]
    known_views: frozenset[str]
    # ``INSTANCE``, read at both ends of a run. "data" is the fingerprint of what is in the
    # lake, made from the lake itself: it has to be that of the generator.
    instance: Callable[[], Mapping[str, str]]
    commit: str  # of the harness
    seed: int
    repetitions: int = 1
    seconds: float = ANSWER_SECONDS


def check(setup: Setup, model: Model, criteria: Criteria) -> str:
    """The source of the questions, or ``RunInvalid`` with everything that is wrong."""
    wrong = check_set(setup.questions, criteria, test=False)
    source = setup.questions[0].source if setup.questions else ""
    wrong += _not_synthetic(setup, KNOWN[source]() if source in KNOWN else Generated([], ""))
    if len({q.cluster for q in setup.questions if q.type in COUNTED}) == 1:
        wrong.append("one cluster gives no interval")
    if source:
        allowed = {*criteria.sets[source].branches, *PILOT.get(source, set())}
        if not setup.branches or not set(setup.branches) <= allowed:
            wrong.append(f"the branches of {source} are {sorted(allowed)}")
        roles = branches()
        wrong += [
            f"{name} does not have the role of {name}"
            for name, branch in setup.branches.items()
            if branch.grant != roles.get(name)
        ]
    if model.name != criteria.model.id:
        wrong.append(f"the model is {criteria.model.id}")
    if setup.repetitions < 1:
        wrong.append("at least one repetition")
    if wrong:
        raise RunInvalid("; ".join(wrong))
    return source


def _not_synthetic(setup: Setup, known: Generated) -> list[str]:
    """A synthetic question over real data sends real data to the provider all the same."""
    wrong = []
    if not all(q in known.questions for q in setup.questions):
        wrong.append("only synthetic questions may run, a test run is not possible yet")
    instance = setup.instance()
    if not all(instance.get(key) for key in INSTANCE):
        wrong.append(f"the instance has to tell {sorted(INSTANCE)}")
    if instance.get("data") != known.data:
        wrong.append("the data of the instance are not those of the generator")
    # Of a server somewhere else nobody here knows what it reads.
    if not all(isinstance(b.client.transport, FastMCPTransport) for b in setup.branches.values()):
        wrong.append("the server of a branch has to run in this process")
    return wrong


async def fingerprints(setup: Setup) -> dict[str, Any]:
    """Opens every branch over a new connection: an old one keeps what it was told first."""
    found: dict[str, Any] = {"instance": dict(setup.instance())}
    for name, branch in sorted(setup.branches.items()):
        async with branch.client.new() as client:
            again = await Branch.open(client, branch.grant, setup.known_views)
        found[name] = again.fingerprint
    return found


async def run(
    setup: Setup, model: Model, criteria: Criteria, ledger: Ledger, price_usd: float
) -> dict[str, Any]:
    """The record of one run, also of an invalid one. ``price_usd`` is the expected price
    of an answer: a run that would not fit into the rest of the pilot does not start."""
    if not price_usd > 0:  # also of a NaN
        raise RunInvalid("the expected price of an answer has to be above zero")
    if ledger.budget != criteria.budget_usd:
        raise RunInvalid("the limits of the ledger are not those of the criteria")
    source = check(setup, model, criteria)
    order = list(product(setup.questions, setup.branches, range(1, setup.repetitions + 1)))
    random.Random(setup.seed).shuffle(order)  # noqa: S311 (an order, not a secret)
    ledger.refresh()
    before = ledger.spent()
    if ledger.spent("pilot") + len(order) * price_usd * NANO > criteria.budget_usd.pilot * NANO:
        raise BudgetExceeded("the rest of the pilot does not cover this run")
    start = await fingerprints(setup)
    answers: list[Answer] = []
    problem = None
    now: _Try | None = None
    results: dict[str, Any] = {}
    try:
        for question, name, repetition in order:
            now = _Try(question.id, name, repetition)
            transcript = await _answer(setup, question, now, model, criteria, ledger)
            right = grade(question, transcript.reply)
            answers.append(Answer(question.id, name, repetition, right, now.retries, transcript))
        now = None
        if await fingerprints(setup) != start:
            problem = "the instance or a branch changed during the run"
        else:
            results = summary(setup.questions, answers, criteria)
    except Exception as error:  # whatever it is, what was paid for is kept
        problem = f"{type(error).__name__}: {error}"
    return {
        "valid": problem is None,
        "problem": problem,
        "stopped_at": asdict(now) if now else None,
        "phase": "pilot",
        "source": source,
        "commit": setup.commit,
        "model": criteria.model.model_dump(),
        "criteria": sha(criteria.model_dump(mode="json")),
        "set": sha([q.model_dump(mode="json") for q in setup.questions]),
        "seed": setup.seed,
        "repetitions": setup.repetitions,
        "seconds": setup.seconds,
        "planned": len(order),
        "fingerprints": start,
        "usd": (ledger.spent() - before) / NANO,
        "results": results,
        "answers": [asdict(a) for a in answers],
    }


async def _answer(  # noqa: PLR0917
    setup: Setup, question: Question, now: _Try, model: Model, criteria: Criteria, ledger: Ledger
) -> Transcript:
    """One answer; ``now`` counts how often an outage made it start again."""
    while True:
        try:
            return await ask(
                question.text,
                setup.branches[now.branch],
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


def dumps(record: Mapping[str, Any]) -> str:
    """For a file of its own; the transcripts hold text of the source."""
    return json.dumps(record, ensure_ascii=False, indent=1, default=lambda v: v.model_dump())
