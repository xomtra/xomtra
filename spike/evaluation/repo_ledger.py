"""The one ledger of all paid runs of the spike: a branch of the repository (ADR 166, point 10).

``budget.py`` stops a run before it passes its own limit, but its file is gone with the machine
of a job. Here every run books its highest price before it may ask anything, and its real one
after. A run that never closes stays at the highest price.

The branch holds one file with a record in each line, and one commit for each record. It is
believed only when it begins with the commit the maintainer named, every later commit has the
one before as its only parent and adds one line, and nothing else ever changes. A record is
written only on top of the commit that was just checked. What this cannot see: an end that was
cut off, and a false price written by someone who may push. For the first there are the runs
GitHub knows (``--reached``), for both the bill of the provider.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from spike.evaluation.budget import NANO
from spike.evaluation.criteria import Budget, load

REMOTE = "https://github.com/xomtra/xomtra"
REF = "refs/heads/evaluation-ledger"
FILE = "ledger.jsonl"
VERSION = 1
# For the synthetic sources and for the home, which is asked later: half of the test runs each.
LATER_USD = 1.75
PURPOSES = ("pilot", "synthetic", "home")
TRIES = 3
SHA = re.compile(r"[0-9a-f]{40}")
RUN = re.compile(r"[a-z]{2,10}-[0-9a-z-]{1,40}")


class LedgerError(RuntimeError):
    """The ledger cannot be trusted, or does not allow this: no request may be sent."""


class Changed(LedgerError):  # noqa: N818 - reads better at the call site
    """Somebody wrote a record since the ledger was checked."""


@dataclass(frozen=True)
class Reservation:
    purpose: str
    commit: str  # of the harness
    highest: int  # nano USD
    price: int | None = None  # once it is closed

    @property
    def counted(self) -> int:
        return self.highest if self.price is None else self.price


@dataclass
class State:
    """What the records say together."""

    tip: str = ""
    before: int = 0  # spent before there was this ledger
    runs: dict[str, Reservation] = field(default_factory=dict)

    def spent(self, purpose: str | None = None) -> int:
        """Of a purpose, or of all with what was spent before."""
        booked = sum(r.counted for r in self.runs.values() if purpose in (None, r.purpose))
        return booked + (self.before if purpose is None else 0)

    def left(self, purpose: str, budget: Budget) -> int:
        limits = {
            "pilot": budget.pilot,
            "synthetic": budget.test_runs - LATER_USD,
            "home": LATER_USD,
        }
        whole = round((budget.total - budget.reserve) * NANO) - self.spent()
        return min(whole, round(limits[purpose] * NANO) - self.spent(purpose))

    def add(self, record: dict[str, Any], *, first: bool) -> None:
        """``LedgerError`` for a record that does not follow from the ones before."""
        kind = record.get("kind")
        amount = record.get("nano_usd")
        if type(amount) is not int or amount < 0:
            raise LedgerError("a record without a price")
        if first != (kind == "opened"):
            raise LedgerError("a ledger is opened once, by its first record")
        if kind == "opened":
            _only(record, "version")
            if type(record["version"]) is not int or record["version"] != VERSION:
                raise LedgerError("a ledger of another version")
            self.before = amount
            return
        run = record.get("run")
        if not isinstance(run, str) or not RUN.fullmatch(run):
            raise LedgerError("a record without a run")
        if kind == "reserve":
            _only(record, "run", "purpose", "commit")
            purpose, commit = record["purpose"], record["commit"]
            if run in self.runs or purpose not in PURPOSES or not amount:
                raise LedgerError(f"a second or an impossible reservation of {run}")
            if not isinstance(commit, str) or not SHA.fullmatch(commit):
                raise LedgerError("a reservation without a commit")
            self.runs[run] = Reservation(purpose, commit, amount)
        # "release" is the word of the maintainer, by the bill, for a run that did not end.
        elif kind in {"close", "release"}:
            _only(record, "run")
            known = self.runs.get(run)
            if known is None or known.price is not None or amount > known.highest:
                raise LedgerError(f"{run} has no open reservation of that size")
            self.runs[run] = Reservation(known.purpose, known.commit, known.highest, amount)
        else:
            raise LedgerError("a record of an unknown kind")

    def lacks(self, reached: Sequence[str]) -> list[str]:
        """Runs that came to the key and are not here: the end of the ledger was cut off."""
        return sorted(set(reached) - set(self.runs))

    def allows(self, run: str, tip: str | None = None) -> Reservation:
        """The open reservation of a run. With ``tip`` nothing may have come after it."""
        if tip is not None and tip != self.tip:
            raise Changed("the ledger changed since the reservation")
        known = self.runs.get(run)
        if known is None or known.price is not None:
            raise LedgerError(f"{run} has no open reservation")
        return known


def _only(record: dict[str, Any], *names: str) -> None:
    if set(record) != {"kind", "nano_usd", *names}:
        raise LedgerError("a record with other fields")


def _line(record: dict[str, Any]) -> bytes:
    return json.dumps(record, sort_keys=True).encode() + b"\n"


class Repository:
    """A copy of the branch, only of it, in a folder that is thrown away."""

    def __init__(self, folder: Path, remote: str) -> None:
        if remote.startswith("-") or re.match(r"\w+://[^/]*@", remote):
            raise LedgerError("the address of the repository holds an option or a password")
        self._folder, self._remote = folder, remote
        self._git("init", "--quiet", "--bare", ".")

    def _git(self, *words: str, given: bytes = b"") -> bytes:
        env = {k: v for k, v in os.environ.items() if k not in {"GIT_DIR", "GIT_WORK_TREE"}}
        env |= {"GIT_TERMINAL_PROMPT": "0"}
        done = subprocess.run(  # noqa: S603 (no shell, and the remote is checked)
            ["git", *words],  # noqa: S607
            cwd=self._folder,
            input=given,
            capture_output=True,
            env=env,
            check=False,
        )
        if done.returncode:
            raise LedgerError(f"git {words[0]}: {done.stderr.decode(errors='replace').strip()}")
        return done.stdout

    def read(self, root: str) -> tuple[State, bytes]:
        """Everything is checked again each time, from the first commit on."""
        if not SHA.fullmatch(root):
            raise LedgerError("the first commit of the ledger is not named")
        self._git("fetch", "--quiet", "--no-tags", "--", self._remote, f"+{REF}:{REF}")
        history = self._git("rev-list", "--topo-order", "--reverse", "--parents", REF)
        state, text, before = State(), b"", list[str]()
        for commit, *parents in (line.split() for line in history.decode().splitlines()):
            if parents != before:
                raise LedgerError(f"{commit} does not follow from the commit before")
            if not before and commit != root:
                raise LedgerError("the ledger begins with another commit")
            now = self._file(commit)
            if not now.startswith(text):
                raise LedgerError(f"{commit} does not add one record")
            line = now.removeprefix(text)
            try:
                record = json.loads(line)
            except ValueError as err:
                raise LedgerError(f"{commit} does not add one record") from err
            # Exactly as it is written here: one line, no key twice.
            if not isinstance(record, dict) or _line(record) != line:
                raise LedgerError(f"{commit} does not add one record")
            state.add(record, first=not before)
            state.tip, text, before = commit, now, [commit]
        return state, text

    def _file(self, commit: str) -> bytes:
        entries = self._git("ls-tree", "-r", "-t", "-z", commit).split(b"\0")[:-1]
        mode, _, name = entries[0].partition(b"\t") if len(entries) == 1 else (b"", b"", b"")
        if name != FILE.encode() or not mode.startswith(b"100644 blob "):
            raise LedgerError(f"{commit} holds something else than the ledger")
        return self._git("cat-file", "blob", mode.split()[2].decode())

    def _commit(self, text: bytes, message: str, parent: str = "") -> str:
        blob = self._git("hash-object", "-w", "--stdin", given=text).decode().strip()
        tree = self._git("mktree", given=f"100644 blob {blob}\t{FILE}\n".encode())
        after = ["-p", parent] if parent else []
        made = self._git("commit-tree", *after, "-m", message, tree.decode().strip())
        return made.decode().strip()

    def _push(self, commit: str, expected: str) -> None:
        """Only when the branch still ends with ``expected``; empty: when there is none."""
        lease = f"--force-with-lease={REF}:{expected}"
        self._git("push", "--quiet", lease, "--", self._remote, f"{commit}:{REF}")

    def open(self, spent: int) -> str:
        """The first commit, once, by the maintainer. An existing ledger is refused."""
        record = {"kind": "opened", "version": VERSION, "nano_usd": spent}
        State().add(record, first=True)
        root = self._commit(_line(record), "Open the ledger")
        self._push(root, "")
        return root

    def append(self, root: str, make: Callable[[State], dict[str, Any]]) -> State:
        """Writes what ``make`` answers to the checked state; starts again when it changed."""
        for _ in range(TRIES):
            state, text = self.read(root)
            record = make(state)
            state.add(record, first=False)  # what would be refused later is never written
            message = f"{record['kind']} {record['run']}"
            commit = self._commit(text + _line(record), message, state.tip)
            refused = None
            try:
                self._push(commit, state.tip)
            except LedgerError as error:
                refused = error
            now, _ = self.read(root)  # also after an error: the answer alone may be lost
            if self._has(commit):
                return now
            if refused and now.tip == state.tip:
                raise refused  # nobody was faster: no right to write, or a rule
        raise Changed("others keep writing to the ledger; try again")

    def _has(self, commit: str) -> bool:
        return commit in self._git("rev-list", REF).decode().split()


@contextmanager
def repository(remote: str = REMOTE) -> Iterator[Repository]:
    with tempfile.TemporaryDirectory(prefix="xomtra-ledger-") as folder:
        yield Repository(Path(folder), remote)


def reservation(  # noqa: PLR0917
    run: str, purpose: str, commit: str, highest: int, budget: Budget, reached: Sequence[str] = ()
) -> Callable[[State], dict[str, Any]]:
    """For ``append``: books the highest price of a whole run, or refuses it."""

    def make(state: State) -> dict[str, Any]:
        if lacking := state.lacks(reached):
            raise LedgerError(f"runs that came to the key are not in the ledger: {lacking}")
        if highest > (left := state.left(purpose, budget)):
            raise LedgerError(f"{usd(highest)} USD is more than the {usd(left)} left for {purpose}")
        return {
            "kind": "reserve",
            "run": run,
            "purpose": purpose,
            "commit": commit,
            "nano_usd": highest,
        }

    return make


def usd(nano: int) -> str:
    return f"{Decimal(nano) / NANO:.6f}"


def nano(text: str) -> int:
    """USD as written by a person, without a float between."""
    try:
        amount = Decimal(text) * NANO
        whole = int(amount)
    except (InvalidOperation, ValueError, OverflowError) as err:
        raise argparse.ArgumentTypeError("not an amount in USD") from err
    if amount < 0 or amount != whole:
        raise argparse.ArgumentTypeError("not an amount in USD")
    return whole


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(description="The ledger of the paid runs", allow_abbrev=False)
    top.add_argument("--remote", default=REMOTE)
    commands = top.add_subparsers(dest="command", required=True)
    opened = commands.add_parser("open", help="once, by the maintainer")
    opened.add_argument("--usd", type=nano, required=True, help="spent so far")
    for name, text in (
        ("status", "what is spent and left"),
        ("reserve", "books the highest price of a run"),
        ("check", "whether a run may ask"),
        ("close", "the real price of a run"),
        ("release", "the price by the bill of the provider, by the maintainer"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("--root", required=True, help="the first commit of the ledger")
        if name in {"status", "reserve"}:
            command.add_argument("--reached", action="append", default=[], help="a run; repeat")
        if name != "status":
            command.add_argument("--run", required=True)
        if name in {"reserve", "close", "release"}:
            command.add_argument("--usd", type=nano, required=True)
    commands.choices["reserve"].add_argument("--purpose", choices=PURPOSES, required=True)
    commands.choices["reserve"].add_argument("--commit", required=True, help="of the harness")
    commands.choices["check"].add_argument("--tip", help="the commit of the reservation")
    return top


def carry_out(given: argparse.Namespace, ledger: Repository, budget: Budget) -> State:
    if given.command == "reserve":
        make = reservation(given.run, given.purpose, given.commit, given.usd, budget, given.reached)
        return ledger.append(given.root, make)
    if given.command in {"close", "release"}:
        record = {"kind": given.command, "run": given.run, "nano_usd": given.usd}
        return ledger.append(given.root, lambda _: record)
    state, _ = ledger.read(given.root)
    if given.command == "check":
        state.allows(given.run, given.tip)
    elif lacking := state.lacks(given.reached):
        raise LedgerError(f"runs that came to the key are not in the ledger: {lacking}")
    return state


def main(words: Sequence[str] | None = None) -> int:
    given = parser().parse_args(words)
    budget = load().budget_usd
    try:
        with repository(given.remote) as ledger:
            if given.command == "open":
                print(f"root {ledger.open(given.usd)}")
                return 0
            state = carry_out(given, ledger, budget)
    except (LedgerError, OSError) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 1
    print(f"tip {state.tip}")
    print(f"spent {usd(state.spent())} USD, with every open run at its highest price")
    for run, booked in state.runs.items():
        if booked.price is None:
            print(f"open {run}: {usd(booked.highest)} USD for {booked.purpose}")
    for purpose in PURPOSES:
        print(f"left for {purpose}: {usd(state.left(purpose, budget))} USD")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
