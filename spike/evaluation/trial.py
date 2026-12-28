"""What a test run asks and where (ADR 166, points 1, 4 and 7).

The whole set of a source comes from two authors who do not know each other's questions, for a
seed that a third session chose after the freeze. It gave the fingerprints of the sets to the
public first, so a set that was changed or drawn again is refused. The questions are asked of
the lake that the whole chain filled night by night, not of one that was made for them.
"""

import hashlib
import hmac
import logging
import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from importlib import import_module
from pathlib import Path
from typing import Any

from spike import rehearsal
from spike.evaluation import exam
from spike.evaluation.backups import SHAPE, instance
from spike.evaluation.criteria import Criteria
from spike.evaluation.development import Generated
from spike.evaluation.harness import RunInvalid
from spike.evaluation.home import Place, not_installed, scratch
from spike.evaluation.questions import Question, canonical, fingerprints
from spike.synth import Shape, make

INDEPENDENT = "spike.evaluation.independent"  # of the other session; there from the second freeze


@dataclass(frozen=True)
class Trial:
    """The seed and the salt are secret until the last measurement, so neither is ever shown."""

    seed: int = field(repr=False)
    salt: bytes = field(repr=False)
    published: Mapping[str, Any]  # by source, as ``questions.fingerprints`` gives it
    extensions: str | None = None  # a folder with those of DuckDB

    @property
    def shape(self) -> Shape:
        return Shape(self.seed)


def questions(source: str, shape: Shape, criteria: Criteria) -> list[Question]:
    """The set of both authors, or ``RunInvalid``."""
    if source not in exam.AUTHORS:
        raise RunInvalid(f"there is no test set for {source!r}")
    if criteria.sets[source].independent != sum(exam.INDEPENDENT.values()):
        raise RunInvalid("the criteria want another number of independent questions")
    try:
        other = import_module(INDEPENDENT)
    except ModuleNotFoundError as err:
        raise RunInvalid("the questions of the other session are not here") from err
    try:
        own = exam.AUTHORS[source](make(shape), shape)
        # Tables of its own: a part that changes them changes nothing for the first one.
        return exam.assemble(own, other.questions(source, make(shape), shape), criteria)
    except Exception as err:  # its words can hold a question, and the log is public
        raise RunInvalid(f"the two parts are no set: {type(err).__name__}") from None


def generated(source: str, trial: Trial, criteria: Criteria) -> Generated:
    if criteria.state != "frozen":
        raise RunInvalid("a test run needs frozen criteria")
    if trial.seed == SHAPE.seed:
        raise RunInvalid("the prompt was made with the data of this seed")
    found = questions(source, trial.shape, criteria)
    if fingerprints(found, trial.salt) != trial.published.get(source):
        raise RunInvalid("the set is not the one whose fingerprint was published")
    return Generated(found, None)


@contextmanager
def place(trial: Trial, criteria: Criteria, names: Sequence[str]) -> Iterator[Place]:
    """The servers over the lake of the whole chain, with every trouble of the criteria.

    The questions know the tables of the generator, so every row of the lake has to be theirs."""
    not_installed()
    shape, plan = trial.shape, criteria.nights
    made = make(shape)
    with scratch() as name:
        folder = Path(name)
        con = rehearsal.lake(folder, trial.extensions)
        try:
            troubles = {t.night: t.kind for t in plan.troubles}
            done = rehearsal.nights(con, made, shape, plan.count, folder, troubles=troubles)
            if not all(n["as_planned"] and not n["not_whole"] for n in done):
                raise RunInvalid("a night of the chain did not end as planned")
            if any(rehearsal.differing(con, made).values()):
                raise RunInvalid("the lake is not what the generator made")
        finally:
            con.close()
        con = rehearsal.served(folder, trial.extensions)
        try:
            yield instance(con, names)
        finally:
            con.close()


# What the log of a test run may say. The rest of the record holds questions and answers, or tells
# whoever tries all seeds which one it was: it stays encrypted until the last measurement.
PUBLIC: tuple[str, ...] = (
    "valid",
    "phase",
    "source",
    "commit",
    "model",
    "criteria",
    "test_seed",
    "seed",
)
PUBLIC += ("repetitions", "planned", "usd", "results")


def public(record: Mapping[str, Any]) -> dict[str, Any]:
    problem = record["problem"]
    return {
        **{name: record[name] for name in PUBLIC},
        "problem": problem and str(problem).partition(":")[0],  # the kind of it alone
        "answered": len(record["answers"]),
    }


@contextmanager
def quiet() -> Iterator[None]:
    """Nothing is shown but by ``public``: a library logs a failed query with names of the data,
    and a name tells the seed to whoever tries them all."""
    before = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    with open(os.devnull, "w", encoding="utf-8") as nowhere:
        try:
            with redirect_stdout(nowhere), redirect_stderr(nowhere):
                yield
        finally:
            logging.disable(before)


def seal(trial: Trial) -> str:
    """Says in the record which seed it was, for whoever is told the seed and the salt later."""
    return hmac.new(trial.salt, canonical(["seed", trial.seed]), hashlib.sha256).hexdigest()
