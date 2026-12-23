"""What the runs cost and the stop before the limit (ADR 138, part D).

Counted in nano USD, whole numbers: a token of Claude Haiku 5.5 costs 10 to 2500 of them.
"""

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from spike.evaluation.criteria import Budget

type Phase = Literal["pilot", "test_runs"]
NANO = 1_000_000_000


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
    price. One file for all runs, because the limit is for all of them together.
    """

    def __init__(self, path: Path, budget: Budget) -> None:
        self._path = path
        self._limits: dict[str, int] = {
            "pilot": round(budget.pilot * NANO),
            "test_runs": round(budget.test_runs * NANO),
        }
        self._total = round((budget.total - budget.reserve) * NANO)
        self._entries: list[tuple[str, int]] = []
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                entry = json.loads(line)  # a damaged ledger stops the run
                self._apply(int(entry["id"]), str(entry["phase"]), int(entry["nano_usd"]))

    def _apply(self, number: int, phase: str, amount: int) -> None:
        if amount < 0 or phase not in self._limits or number > len(self._entries):
            raise ValueError("damaged ledger")
        self._entries[number : number + 1] = [(phase, amount)]

    def _write(self, number: int, phase: str, amount: int) -> None:
        self._apply(number, phase, amount)
        with self._path.open("a", encoding="utf-8") as file:
            file.write(json.dumps({"id": number, "phase": phase, "nano_usd": amount}) + "\n")
            file.flush()
            os.fsync(file.fileno())

    def spent(self, phase: Phase | None = None) -> int:
        return sum(amount for name, amount in self._entries if phase in (None, name))

    def reserve(self, phase: Phase, highest: int) -> int:
        """Books the highest price of a request, or refuses it; gives its number."""
        if (
            self.spent(phase) + highest > self._limits[phase]
            or self.spent() + highest > self._total
        ):
            raise BudgetExceeded(f"the next request could pass the limit of {phase}")
        number = len(self._entries)
        self._write(number, phase, highest)
        return number

    def settle(self, number: int, amount: int) -> None:
        self._write(number, self._entries[number][0], amount)
