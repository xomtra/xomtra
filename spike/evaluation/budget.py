"""What the runs cost and the stop before the limit (ADR 138, part D).

Counted in nano USD, whole numbers: a token of Claude Haiku 5.5 costs 10 to 2500 of them.
"""

import fcntl
import hashlib
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Literal, Self

from spike.evaluation.criteria import Budget

type Phase = Literal["pilot", "test_runs", "later"]
type Entry = tuple[str, int, bool]  # phase, price, settled
NANO = 1_000_000_000
HEADER = {"ledger": "ADR-138", "version": 1}


class BudgetExceeded(RuntimeError):  # noqa: N818 - reads better at the call site
    """The next request could pass the limit: the run stops and is invalid."""


@dataclass(frozen=True)
class Usage:
    input: int = 0  # without what the cache served or stored
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0

    @property
    def prompt(self) -> int:
        return self.input + self.cache_read + self.cache_write

    @property
    def possible(self) -> bool:
        """A request has a prompt and an output, and no count is negative."""
        counts = (self.input, self.output, self.cache_read, self.cache_write)
        return min(counts) >= 0 and self.prompt > 0 and self.output > 0


# Nano USD a token: input, output, cache read, cache write (5 minutes). A prompt over
# 100 000 tokens has its own prices. platform.claude.com, pricing, read 2026-12-23.
LONG_PROMPT = 100_000
PRICES = {"claude-haiku-5-5": ((100, 500, 10, 125), (500, 2500, 50, 625))}


def cost(model: str, usage: Usage) -> int:
    """Nano USD of one request; a model without a price is refused (``KeyError``)."""
    prices = PRICES[model][usage.prompt > LONG_PROMPT]
    amounts = (usage.input, usage.output, usage.cache_read, usage.cache_write)
    return sum(price * amount for price, amount in zip(prices, amounts, strict=True))


class Ledger:
    """Every request on disk: its highest price before it is sent, the real one after.

    A request that was sent but never settled (a crash, a timeout) stays at its highest
    price. One file for all runs, because the limit is for all of them together: it is
    locked and read again for every booking, so that runs at the same time share the limit.
    A missing, empty or damaged file stops the run. It is never a new budget.

    A second file, the mark, holds how long the ledger was and its fingerprint, so a ledger
    that went back to an older copy is refused. In another folder (``mark``) it also shows a
    folder that went back. Both brought back together are not seen.
    """

    def __init__(self, path: Path, budget: Budget, mark: Path | None = None) -> None:
        self._path = path
        self.budget = budget
        self._mark = mark or path.with_name(f"{path.name}.mark")
        self._limits: dict[str, int] = {
            "pilot": round(budget.pilot * NANO),
            "test_runs": round((budget.test_runs - budget.reserved_for_later) * NANO),
            "later": round(budget.reserved_for_later * NANO),
        }
        self._total = round((budget.total - budget.reserve) * NANO)
        self._entries: list[Entry] = []
        self._bytes = b""
        self.own = 0  # nano USD booked through this ledger alone, without other runs
        self.refresh()

    @classmethod
    def create(cls, path: Path, budget: Budget, mark: Path | None = None) -> Self:
        """Once for all runs, by a person. An existing file is refused, also a mark alone."""
        mark = mark or path.with_name(f"{path.name}.mark")
        if mark.exists():
            raise FileExistsError(f"{mark} belongs to a ledger that is gone")
        with path.open("xb") as file:
            _append(file, _line(HEADER))
        _replace(mark, _line(HEADER))
        return cls(path, budget, mark)

    def refresh(self) -> None:
        """What other runs have booked in the meantime."""
        with self._open():
            pass

    @contextmanager
    def _open(self) -> Iterator[BinaryIO]:
        """The file for this ledger alone, read once: a copy may take its place meanwhile."""
        with self._path.open("r+b") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            self._bytes = file.read()
            self._check_mark()
            if not self._bytes.endswith(b"\n"):
                raise ValueError("a ledger with half a line")
            header, *lines = self._bytes.decode().splitlines()
            if header != json.dumps(HEADER):
                raise ValueError("not a ledger")
            known, self._entries = self._entries, []
            try:
                for line in lines:
                    entry = json.loads(line)
                    self._apply(entry["id"], entry["phase"], entry["nano_usd"])
            except Exception:
                self._entries = known  # the next booking is compared with it again
                raise
            if not _follows(self._entries, known):
                self._entries = known
                raise ValueError("a ledger that lost what was booked")
            yield file

    def _check_mark(self) -> None:
        """The ledger still begins with all that was there when the mark was written.

        It may be longer: a crash between the two files leaves the newest line without a mark.
        """
        mark = json.loads(self._mark.read_bytes())
        if not isinstance(mark, dict) or type(mark.get("bytes")) is not int:
            raise ValueError("a damaged mark")
        short = mark["bytes"] < len(_line(HEADER))  # it would fit any ledger
        if short or _mark(self._bytes[: mark["bytes"]]) != mark:
            raise ValueError("a ledger that lost what was booked")

    def _apply(self, number: int, phase: str, amount: int) -> None:
        """A new number, or the price of a request that has none yet."""
        whole = type(number) is int and type(amount) is int  # a bool is none
        if not whole or amount < 0 or phase not in self._limits:
            raise ValueError("damaged ledger")
        if number == len(self._entries):
            self._entries.append((phase, amount, False))
        elif 0 <= number < len(self._entries) and self._entries[number][::2] == (phase, False):
            self._entries[number] = (phase, amount, True)
        else:
            raise ValueError("damaged ledger")

    def _write(self, file: BinaryIO, number: int, phase: str, amount: int) -> None:
        booked = self._entries[number][1] if number < len(self._entries) else 0
        self._apply(number, phase, amount)
        self.own += amount - booked
        line = _line({"id": number, "phase": phase, "nano_usd": amount})
        _append(file, line)
        self._bytes += line
        _replace(self._mark, self._bytes)  # of what was read here, never of the disk again

    def _passed(self, phase: str, more: int = 0) -> bool:
        return self.spent(phase) + more > self._limits[phase] or self.spent() + more > self._total

    def spent(self, phase: str | None = None) -> int:
        """As of the last booking or price of this ledger."""
        return sum(amount for name, amount, _ in self._entries if phase in (None, name))

    def left(self, phase: Phase) -> int:
        """What this phase may still spend, as of the last booking or price."""
        return min(self._limits[phase] - self.spent(phase), self._total - self.spent())

    def reserve(self, phase: Phase, highest: int) -> int:
        """Books the highest price of a request, or refuses it; gives its number."""
        with self._open() as file:
            if self._passed(phase, highest):
                raise BudgetExceeded(f"the next request could pass the limit of {phase}")
            number = len(self._entries)
            self._write(file, number, phase, highest)
            return number

    def settle(self, number: int, amount: int) -> None:
        """The real price, once. One above the booked price can pass the limit: the run stops."""
        with self._open() as file:
            if not 0 <= number < len(self._entries):
                raise ValueError("no such request")
            phase = self._entries[number][0]
            self._write(file, number, phase, amount)
            if self._passed(phase):
                raise BudgetExceeded(f"a request cost more than booked, over the limit of {phase}")


def _follows(now: list[Entry], known: list[Entry]) -> bool:
    """Nothing of what this ledger knew is gone or changed, but for a price that was missing."""
    return len(now) >= len(known) and all(
        new == old or (not old[2] and new[2] and new[0] == old[0])
        for new, old in zip(now, known, strict=False)
    )


def _line(entry: dict[str, Any]) -> bytes:
    return json.dumps(entry).encode() + b"\n"


def _append(file: BinaryIO, line: bytes) -> None:
    file.write(line)
    file.flush()
    os.fsync(file.fileno())


def _mark(ledger: bytes) -> dict[str, Any]:
    return {"bytes": len(ledger), "sha256": hashlib.sha256(ledger).hexdigest()}


def _replace(path: Path, ledger: bytes) -> None:
    """The mark of a ledger, whole or not at all."""
    new = path.with_name(f"{path.name}.new")
    with new.open("wb") as file:
        _append(file, _line(_mark(ledger)))
    new.replace(path)
