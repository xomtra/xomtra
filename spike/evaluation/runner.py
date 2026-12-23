"""Asks a whole development set and makes the record of the run (ADR 138, parts D and E).

A test run needs frozen criteria, the consent of the maintainer for the source and the
client of a paid API. None of that is written yet, so only development questions pass.
"""

import json
import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from itertools import product
from statistics import fmean, median, quantiles
from typing import Any

from mcp.shared.exceptions import MCPError

from spike.evaluation.budget import NANO, BudgetExceeded, Ledger
from spike.evaluation.criteria import Criteria
from spike.evaluation.harness import ANSWER_SECONDS, Branch, Model, RunInvalid, Transcript, ask, sha
from spike.evaluation.intervals import cluster_bootstrap, cluster_posterior
from spike.evaluation.questions import CANNOT, COUNTED, Question, check_set, grade

# The pilot also runs A3 on the synthetic home, to measure the price of its answers.
PILOT = {"E-HA": {"A3"}}
SYNTHETIC = ("spike.synth ", "hacore.synthetic ")
# The connection or the instance, not the model: OSError has timeouts and lost connections,
# RuntimeError is what the MCP client says without a session.
OUTAGE = (OSError, MCPError, RuntimeError)


@dataclass(frozen=True)
class Answer:
    question: str
    branch: str
    repetition: int
    right: bool
    retries: int
    transcript: Transcript


@dataclass(frozen=True)
class Setup:
    """What one run is made of."""

    questions: Sequence[Question]
    branches: Mapping[str, Branch]
    known_views: frozenset[str]
    # Version, snapshot of the data and policy of the instance; read at both ends of a run.
    instance: Callable[[], Mapping[str, str]]
    commit: str  # of the harness
    seed: int
    repetitions: int = 1
    seconds: float = ANSWER_SECONDS


def check(setup: Setup, model: Model, criteria: Criteria) -> str:
    """The source of the questions, or ``RunInvalid`` with everything that is wrong."""
    wrong = check_set(setup.questions, criteria, test=False)
    if not all(q.origin.startswith(SYNTHETIC) for q in setup.questions):
        wrong.append("only synthetic questions may run, a test run is not possible yet")
    source = setup.questions[0].source if setup.questions else ""
    if source:
        allowed = {*criteria.sets[source].branches, *PILOT.get(source, set())}
        if not setup.branches or not set(setup.branches) <= allowed:
            wrong.append(f"the branches of {source} are {sorted(allowed)}")
    if model.name != criteria.model.id:
        wrong.append(f"the model is {criteria.model.id}")
    if setup.repetitions < 1:
        wrong.append("at least one repetition")
    if wrong:
        raise RunInvalid("; ".join(wrong))
    return source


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
    source = check(setup, model, criteria)
    order = list(product(setup.questions, setup.branches, range(1, setup.repetitions + 1)))
    random.Random(setup.seed).shuffle(order)  # noqa: S311 (an order, not a secret)
    before = ledger.spent()
    if ledger.spent("pilot") + len(order) * price_usd * NANO > criteria.budget_usd.pilot * NANO:
        raise BudgetExceeded("the rest of the pilot does not cover this run")
    start = await fingerprints(setup)
    answers: list[Answer] = []
    problem = None
    try:
        for question, name, repetition in order:
            retries, transcript = await _answer(setup, question, name, model, criteria, ledger)
            right = grade(question, transcript.reply)
            answers.append(Answer(question.id, name, repetition, right, retries, transcript))
        if await fingerprints(setup) != start:
            problem = "the instance or a branch changed during the run"
    except (BudgetExceeded, *OUTAGE) as error:  # RunInvalid is a RuntimeError
        problem = f"{type(error).__name__}: {error}"
    results = {} if problem else summary(setup.questions, answers, criteria)
    return {
        "valid": problem is None,
        "problem": problem,
        "phase": "pilot",
        "source": source,
        "commit": setup.commit,
        "model": criteria.model.model_dump(),
        "criteria": sha(criteria.model_dump(mode="json")),
        "set": sha([q.model_dump(mode="json") for q in setup.questions]),
        "seed": setup.seed,
        "repetitions": setup.repetitions,
        "planned": len(order),
        "fingerprints": start,
        "usd": (ledger.spent() - before) / NANO,
        "results": results,
        "answers": [asdict(a) for a in answers],
    }


async def _answer(  # noqa: PLR0917
    setup: Setup, question: Question, name: str, model: Model, criteria: Criteria, ledger: Ledger
) -> tuple[int, Transcript]:
    """One answer and how often an outage made it start again."""
    retries = 0
    while True:
        try:
            transcript = await ask(
                question.text,
                setup.branches[name],
                model,
                limits=criteria.limits,
                ledger=ledger,
                seconds=setup.seconds,
            )
        except (BudgetExceeded, RunInvalid):
            raise
        except OUTAGE:
            if retries == criteria.limits.infrastructure_retries:
                raise
            retries += 1
        else:
            return retries, transcript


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
