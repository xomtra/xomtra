"""Starts the pilot from the command line: the only way from here to the paid API (ADR 138, D).

    uv run python -m spike.evaluation.pilot create --ledger FILE --mark FILE
    uv run python -m spike.evaluation.pilot run --ledger FILE --mark FILE --key FILE \\
        --record FILE --branch A0 --branch A2 --seed 7 --price 0.01

``create`` is done once for all runs. ``run`` only shows what it would ask and what is spent,
until ``--pay`` is added: then it asks the paid API. A run stopped with Ctrl+C keeps the
answers it has in an invalid record. Until the record is written, every answer lies in a file
beside it that ends in ``.partial``, one JSON a line: a crash or a full disk leaves it there.
"""

import argparse
import asyncio
import os
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

from spike.evaluation.anthropic_api import Haiku, read_key
from spike.evaluation.budget import NANO, BudgetExceeded, Ledger
from spike.evaluation.criteria import Criteria, load
from spike.evaluation.harness import RunInvalid
from spike.evaluation.runner import SOURCES, Answer, Setup, check, dumps, run

ROOT = Path(__file__).resolve().parents[2]


def commit() -> str:
    """Of the harness. A changed or a new file is refused: the record would name other code.

    Also one that git was told to overlook, and another repository named by the environment.
    """
    clean = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}

    def git(*words: str) -> str:
        done = subprocess.run(  # noqa: S603 (fixed words)
            ["git", *words],  # noqa: S607
            cwd=ROOT,
            env=clean,
            capture_output=True,
            text=True,
            check=False,
        )
        if done.returncode:
            raise RunInvalid("the code has to be in a repository with a commit")
        return done.stdout.strip()

    overlooked = [line for line in git("ls-files", "-v").splitlines() if line[0] != "H"]
    if overlooked or git("status", "--porcelain", "--untracked-files=all"):
        raise RunInvalid("commit or remove the changes in the repository first")
    return git("rev-parse", "HEAD")


def outside(path: Path) -> Path:
    """The repository is public, so nothing of a run lies in it, in a clone or in any other.

    Folders are compared as the disk does it: some know no difference between a and A.
    """
    found = path.expanduser().resolve()
    for folder in (found, *found.parents):
        if (folder / ".git").exists() or (folder.exists() and folder.samefile(ROOT)):
            raise RunInvalid("the files of a run have to lie outside of every git repository")
    return found


def apart(ledger: Path, mark: Path) -> None:
    if ledger.parent == mark.parent:
        raise RunInvalid("the mark has to lie in another folder than the ledger")


@contextmanager
def new(path: Path) -> Iterator[Callable[[str], None]]:
    """Writes to a new file only its owner reads. Without a text the file is gone again."""
    opened = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)

    def write(text: str) -> None:
        left = text.encode()
        while left:  # a disk that is nearly full takes a part
            left = left[os.write(opened, left) :]
        os.fsync(opened)

    try:
        yield write
    finally:
        os.close(opened)
        if path.exists() and not path.stat().st_size:
            path.unlink()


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
        record, partial = None, record_file.with_name(f"{record_file.name}.partial")
        try:
            # Before the first request, so that a paid run always has a place for its record.
            with new(partial) as line, new(record_file) as whole:

                def keep(answer: Answer) -> None:
                    line(dumps(asdict(answer), indent=None) + "\n")

                record = await run(setup, model, criteria, ledger, given.price, keep)
                whole(dumps(record))
        except OSError as error:
            if record is None:
                raise
            print(f"the record was not written: {error}", file=sys.stderr)
            print(f"{len(record['answers'])} answers were paid, see {partial}", file=sys.stderr)
            return False
        partial.unlink(missing_ok=True)
    print(f"{len(record['answers'])} answers, {record['usd']:.4f} USD: {record_file}")
    if not record["valid"]:
        print(f"the run is invalid: {record['problem']}", file=sys.stderr)
    return bool(record["valid"])


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(description="The pilot of ADR 138", allow_abbrev=False)
    commands = top.add_subparsers(dest="command", required=True)
    files = argparse.ArgumentParser(add_help=False)
    files.add_argument("--ledger", type=Path, required=True, help="one for all runs")
    files.add_argument("--mark", type=Path, required=True, help="in another folder")
    # Without abbreviations: --pa is not --pay.
    whole: dict[str, Any] = {"parents": [files], "allow_abbrev": False}
    commands.add_parser("create", help="the ledger, once for all runs", **whole)
    asked = commands.add_parser("run", help="one run, a dry one without --pay", **whole)
    asked.add_argument("--key", type=Path, required=True, help="a file with the mode 0600")
    asked.add_argument("--record", type=Path, required=True, help="a new file")
    asked.add_argument("--source", choices=sorted(SOURCES), default="E-HA")
    asked.add_argument("--branch", action="append", required=True, help="repeat for more")
    asked.add_argument("--seed", type=int, required=True)
    asked.add_argument("--repetitions", type=int, default=1)
    asked.add_argument("--price", type=float, required=True, help="expected USD of an answer")
    asked.add_argument("--pay", action="store_true", help="really ask the paid API")
    return top


def as_ctrl_c() -> None:
    """A closed terminal or a stopped job ends a run like Ctrl+C: with a record, no files left."""
    if signal.getsignal(signal.SIGINT) is signal.SIG_IGN:  # a shell does that for a "&"
        signal.signal(signal.SIGINT, signal.default_int_handler)
    for number in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(number) is signal.SIG_DFL:  # nohup stays what it is
            signal.signal(number, lambda *_: signal.raise_signal(signal.SIGINT))


def main(words: Sequence[str] | None = None) -> int:
    words = sys.argv[1:] if words is None else words
    if any("sk-ant-" in word for word in words):  # before anything repeats it
        print("refused: a key is no argument. Revoke it: the shell keeps it", file=sys.stderr)
        return 2
    given = parser().parse_args(words)
    as_ctrl_c()
    criteria = load()
    try:
        given.ledger, given.mark = outside(given.ledger), outside(given.mark)
        apart(given.ledger, given.mark)
        if given.command == "create":
            Ledger.create(given.ledger, criteria.budget_usd, given.mark)
            return 0
        return 0 if asyncio.run(pilot(given, criteria)) else 1
    except KeyboardInterrupt:
        print("stopped; paid answers are in the file .partial beside the record", file=sys.stderr)
        return 130
    except (RunInvalid, BudgetExceeded, OSError, ValueError) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
