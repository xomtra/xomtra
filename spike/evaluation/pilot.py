"""Starts the pilot from the command line: the only way from here to the paid API (ADR 138, D).

    uv run python -m spike.evaluation.pilot create --ledger FILE --mark FILE
    uv run python -m spike.evaluation.pilot run --ledger FILE --mark FILE --key FILE \\
        --record FILE --branch A0 --branch A2 --seed 7 --price 0.01

``create`` is done once for all runs. ``run`` only shows what it would ask and what is spent,
until ``--pay`` is added: then it asks the paid API. A run stopped with Ctrl+C keeps the
answers it has in an invalid record.
"""

import argparse
import asyncio
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from spike.evaluation.anthropic_api import Haiku, read_key
from spike.evaluation.budget import NANO, BudgetExceeded, Ledger
from spike.evaluation.criteria import Criteria, load
from spike.evaluation.harness import RunInvalid
from spike.evaluation.runner import SOURCES, Setup, check, dumps, run

ROOT = Path(__file__).resolve().parents[2]


def commit() -> str:
    """Of the harness. A changed or a new file is refused: the record would name other code."""

    def git(*words: str) -> str:
        done = subprocess.run(  # noqa: S603 (fixed words)
            ["git", *words],  # noqa: S607
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout.strip()

    if git("status", "--porcelain"):
        raise RunInvalid("commit or remove the changes in the repository first")
    return git("rev-parse", "HEAD")


def outside(path: Path) -> Path:
    """The repository is public, so nothing of a run lies in it."""
    found = path.expanduser().resolve()
    if found.is_relative_to(ROOT):
        raise RunInvalid(f"{found.name} has to lie outside the repository")
    return found


def apart(ledger: Path, mark: Path) -> None:
    if ledger.parent == mark.parent:
        raise RunInvalid("the mark has to lie in another folder than the ledger")


async def pilot(given: argparse.Namespace, criteria: Criteria) -> bool:
    setup = Setup(given.source, given.branch, commit(), given.seed, given.repetitions)
    key, record_file = outside(given.key), outside(given.record)
    ledger = Ledger(given.ledger, criteria.budget_usd, given.mark)
    async with Haiku(read_key(key)) as model:
        known = check(setup, model, criteria)
        planned = len(known.questions) * len(setup.branches) * setup.repetitions
        spent = ledger.spent("pilot") / NANO
        print(f"{planned} answers of {model.name}, expected {planned * given.price:.3f} USD")
        print(f"the pilot has booked {spent:.3f} of {criteria.budget_usd.pilot:.2f} USD")
        if not given.pay:
            print("nothing was sent; add --pay to ask the paid API")
            return True
        # Before the first request, so that a paid run always has a place for its record.
        opened = os.open(record_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(opened, "w", encoding="utf-8") as file:
            try:
                record = await run(setup, model, criteria, ledger, given.price)
            except Exception:  # only before the first answer: later ones are in the record
                record_file.unlink()
                raise
            file.write(dumps(record))
    print(f"{len(record['answers'])} answers, {record['usd']:.4f} USD: {record_file}")
    if not record["valid"]:
        print(f"the run is invalid: {record['problem']}", file=sys.stderr)
    return bool(record["valid"])


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(description="The pilot of ADR 138")
    commands = top.add_subparsers(dest="command", required=True)
    files = argparse.ArgumentParser(add_help=False)
    files.add_argument("--ledger", type=Path, required=True, help="one for all runs")
    files.add_argument("--mark", type=Path, required=True, help="in another folder")
    commands.add_parser("create", parents=[files], help="the ledger, once for all runs")
    asked = commands.add_parser("run", parents=[files], help="one run, a dry one without --pay")
    asked.add_argument("--key", type=Path, required=True, help="a file with the mode 0600")
    asked.add_argument("--record", type=Path, required=True, help="a new file")
    asked.add_argument("--source", choices=sorted(SOURCES), default="E-HA")
    asked.add_argument("--branch", action="append", required=True, help="repeat for more")
    asked.add_argument("--seed", type=int, required=True)
    asked.add_argument("--repetitions", type=int, default=1)
    asked.add_argument("--price", type=float, required=True, help="expected USD of an answer")
    asked.add_argument("--pay", action="store_true", help="really ask the paid API")
    return top


def main(words: Sequence[str] | None = None) -> int:
    given = parser().parse_args(words)
    criteria = load()
    try:
        given.ledger, given.mark = outside(given.ledger), outside(given.mark)
        apart(given.ledger, given.mark)
        if given.command == "create":
            Ledger.create(given.ledger, criteria.budget_usd, given.mark)
            return 0
        return 0 if asyncio.run(pilot(given, criteria)) else 1
    except (RunInvalid, BudgetExceeded, OSError, ValueError) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
