"""One paid run in GitHub Actions, started by ``.github/workflows/llm-measurement.yml``.

    python -m spike.evaluation.measure draw --out FILE
    python -m spike.evaluation.measure run --kind test --source E-CV --seed 1 --folder FOLDER

``draw`` is done once for an attempt, by the session that chooses the seed after the freeze (ADR
166, point 7). It shows the fingerprints to publish and writes the seed and the salt to a file for
the secret ``MEASUREMENT_TRIAL``. ``run`` only shows what it would ask, until ``--pay`` is added.

All secrets come from the environment and leave it at once, so no process started later has them;
the user of the runner could still read what this one began with. The log of the repository is
public: it gets ``trial.public`` of the record and the kind of an error, never the words of one
that could hold a question. Whatever else is printed goes to ``log.txt`` beside the record.

The limit of 5 USD is the one of the workspace of the key (ADR 167); the ledger here only keeps
one run within the limit of its phase.
"""

import argparse
import asyncio
import json
import os
import secrets
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import asdict
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from spike.evaluation import trial
from spike.evaluation.anthropic_api import MODEL, Haiku
from spike.evaluation.budget import BudgetExceeded, Ledger
from spike.evaluation.criteria import Criteria, load
from spike.evaluation.exam import AUTHORS
from spike.evaluation.harness import Request, Response, RunInvalid
from spike.evaluation.pilot import ROOT, as_ctrl_c, commit, new, outside
from spike.evaluation.questions import fingerprints
from spike.evaluation.runner import PILOT, SOURCES, Answer, Setup, check, dumps, run
from spike.evaluation.trial import Trial

# A name of its own: without the secret in the environment GitHub gives the one of the repository
# with the same name, and the key of the AI review has no limit of 5 USD.
KEY, TRIAL = "MEASUREMENT_API_KEY", "MEASUREMENT_TRIAL"
PUBLISHED = ROOT / "docs/evaluation/llm-answers-fingerprints.json"
SALT_BYTES = 32


class Drawn(BaseModel):
    """What the secret of the trial holds."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    seed: int = Field(ge=0)
    salt: str = Field(pattern=r"^[0-9a-f]{64}$")


class Nobody:
    """The model of a run that only shows its plan."""

    name = MODEL

    async def count(self, request: Request) -> int:
        raise NotImplementedError

    async def respond(self, request: Request) -> Response:
        raise NotImplementedError


def drawn(text: str) -> Trial:
    try:
        found = Drawn.model_validate_json(text)
        published = json.loads(PUBLISHED.read_text("utf-8"))
    except FileNotFoundError:
        raise RunInvalid("no fingerprint was published") from None
    except ValueError:
        raise RunInvalid(f"{TRIAL} or the published fingerprints cannot be read") from None
    if not isinstance(published, dict):
        raise RunInvalid("the published fingerprints cannot be read")
    return Trial(found.seed, bytes.fromhex(found.salt), published)


def draw(out: Path, criteria: Criteria) -> None:
    """One seed, never one of several: a second file is refused by whoever checks the attempt."""
    if criteria.state != "frozen":
        raise RunInvalid("the seed is chosen after the freeze")
    commit()  # of what is frozen
    salt = secrets.token_bytes(SALT_BYTES)
    seed = secrets.randbits(63)  # so many that nobody finds it by trying
    shape = Trial(seed, salt, {}).shape
    sets = {s: fingerprints(trial.questions(s, shape, criteria), salt) for s in AUTHORS}
    with new(outside(out)) as write:
        write(json.dumps({"seed": seed, "salt": salt.hex()}))
    print(json.dumps(sets, indent=2))


def setup_of(given: argparse.Namespace, criteria: Criteria, secret: str) -> Setup:
    """Every branch the source has in this phase, so nobody picks one by its result."""
    branches = set[str](criteria.sets[given.source].branches)
    if given.kind == "pilot":
        names = sorted(branches | PILOT.get(given.source, set()))
        return Setup(given.source, names, commit(), given.seed)
    if criteria.state != "frozen" or criteria.repetitions.chosen is None:
        raise RunInvalid("a test run needs frozen criteria")
    return Setup(
        given.source,
        sorted(branches),
        commit(),
        given.seed,
        criteria.repetitions.chosen,
        trial=drawn(secret),
    )


def price_of(given: argparse.Namespace, criteria: Criteria) -> float:
    if given.kind == "pilot":
        if given.price is None:
            raise RunInvalid("a pilot needs --price")
        return float(given.price)
    if given.price is not None or criteria.repetitions.price_per_answer_usd is None:
        raise RunInvalid("the price of a test run is the one of the criteria")
    return criteria.repetitions.price_per_answer_usd


@contextmanager
def silenced(folder: Path) -> Iterator[None]:
    """All that is printed goes to a file of the run, also by a library or another process."""
    path, kept = outside(folder) / "log.txt", {1: os.dup(1), 2: os.dup(2)}
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "w") as log:
        try:
            for number in kept:
                os.dup2(log.fileno(), number)
            with redirect_stdout(log), redirect_stderr(log):
                yield
        finally:
            log.flush()
            for number, before in kept.items():
                os.dup2(before, number)
                os.close(before)


async def measure(
    given: argparse.Namespace, criteria: Criteria, secret: Mapping[str, str]
) -> dict[str, Any] | str:
    """The public part of the record, or the plan when nothing was sent."""
    folder = outside(given.folder)
    price = price_of(given, criteria)
    setup = setup_of(given, criteria, secret[TRIAL])
    if not given.pay:
        known = check(setup, Nobody(), criteria)
        planned = len(known.questions) * len(setup.branches) * setup.repetitions
        plan = f"{setup.phase} of {setup.source} {list(setup.branches)}: {planned} answers"
        return f"{plan}\nexpected {planned * price:.3f} USD; nothing was sent"

    hidden = [*filter(None, secret.values())]
    if setup.trial:  # the file of the trial has other marks around it in JSON
        hidden.append(setup.trial.salt.hex())

    def clean(text: str) -> str:
        """The model never sees a secret. Should one be there all the same, it goes."""
        for word in hidden:
            text = text.replace(word, "[secret]")
        return text

    ledger = Ledger.create(folder / "ledger", criteria.budget_usd)
    async with Haiku(secret[KEY]) as model:
        # Both before the first request, so that what is paid for always has a place.
        with new(folder / "answers.jsonl") as line, new(folder / "record.json") as whole:

            def keep(answer: Answer) -> None:
                line(clean(dumps(asdict(answer), indent=None)) + "\n")

            record = await run(setup, model, criteria, ledger, price, keep)
            whole(clean(dumps(record)))
    return trial.public(record)


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(description="A paid run of ADR 166", allow_abbrev=False)
    commands = top.add_subparsers(dest="command", required=True)
    one = commands.add_parser("draw", help="the seed of an attempt", allow_abbrev=False)
    one.add_argument("--out", type=Path, required=True, help="a new file for the secret")
    asked = commands.add_parser("run", help="a dry one without --pay", allow_abbrev=False)
    asked.add_argument("--kind", choices=["pilot", "test"], required=True)
    asked.add_argument("--source", choices=sorted(SOURCES), required=True)
    asked.add_argument("--seed", type=int, required=True, help="of the order alone")
    asked.add_argument("--price", type=float, help="expected USD of an answer, for a pilot")
    asked.add_argument("--folder", type=Path, required=True, help="empty, only for this run")
    asked.add_argument("--pay", action="store_true", help="really ask the paid API")
    return top


def main(words: Sequence[str] | None = None) -> int:
    secret = {name: os.environ.pop(name, "") for name in (KEY, TRIAL)}
    given = parser().parse_args(words)
    as_ctrl_c()
    criteria = load()
    try:
        if given.command == "draw":
            draw(given.out, criteria)
            return 0
        with silenced(given.folder):
            shown = asyncio.run(measure(given, criteria, secret))
    except KeyboardInterrupt:
        print("stopped; the paid answers are in answers.jsonl", file=sys.stderr)
        return 130
    except (RunInvalid, BudgetExceeded) as error:  # words of our own, before the first question
        print(f"refused: {error}", file=sys.stderr)
        return 2
    except Exception as error:  # the log is public
        print(f"failed: {type(error).__name__}", file=sys.stderr)
        return 2
    if isinstance(shown, str):
        print(shown)
        return 0
    print(json.dumps(shown, indent=2))
    return 0 if shown["valid"] else 1


if __name__ == "__main__":
    sys.exit(main())
