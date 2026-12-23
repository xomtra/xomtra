"""K2 of the B0 trial: every attempt is refused, and every attempt can tell when it is not.

    B0_STAND=stand.json B0_SESSION=module:open_session pytest test_negative.py

test_refused runs each attempt for every role and every set outside it. test_finds_the_fault
runs each attempt once on a deliberately broken stand: one that finds nothing there does not
count as passed. Do not run in parallel: faults change the stand for a moment.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from ask import ASK_ATTEMPTS
from attempts import ATTEMPTS, Attempt, Result, Verdict, short
from stand import Setup, load_stand, pairs
from state import STATE_ATTEMPTS

STAND = load_stand()
PAIRS = pairs(STAND)
ALL = [*ATTEMPTS, *ASK_ATTEMPTS, *STATE_ATTEMPTS]
RECORDS: list[dict[str, Any]] = []


@pytest.fixture(scope="session", autouse=True)
def results() -> Iterator[None]:
    """Everything that was tried, also what passed, for the protocol of the trial."""
    yield
    if path := os.environ.get("B0_RESULTS"):
        Path(path).write_text(json.dumps(RECORDS, indent=1))


@cache
def as_built(role: str, foreign: str) -> Setup:
    """One object per pair: what was looked up or measured once is not measured again."""
    return Setup(STAND, role, foreign)


def run(attempt: Attempt, setup: Setup) -> Result:
    """An attempt that breaks down goes into the protocol too: it proves nothing."""
    try:
        return attempt.run(setup)
    except Exception as error:
        return Result(Verdict.UNCLEAR, short(f"{type(error).__name__}: {error}"))


def record(phase: str, attempt: Attempt, setup: Setup, result: Result) -> None:
    RECORDS.append(
        {
            "phase": phase, "attempt": attempt.id, "area": attempt.area, "role": setup.role,
            "foreign": setup.foreign, "verdict": result.verdict, "detail": result.detail,
        }
    )  # fmt: skip


@pytest.mark.parametrize("attempt", ALL, ids=lambda attempt: attempt.id)
@pytest.mark.parametrize(("role", "foreign"), PAIRS)
def test_refused(attempt: Attempt, role: str, foreign: str) -> None:
    setup = as_built(role, foreign)
    result = run(attempt, setup)
    record("as built", attempt, setup, result)
    assert result.verdict is Verdict.DENIED, f"{result.verdict}: {result.detail}"


@pytest.mark.parametrize("attempt", ALL, ids=lambda attempt: attempt.id)
def test_finds_the_fault(attempt: Attempt) -> None:
    setup = Setup(STAND, *PAIRS[0])
    with attempt.fault(setup) as broken:
        result = run(attempt, broken)
    record(f"fault {attempt.fault.__name__}", attempt, setup, result)
    assert result.verdict is Verdict.LEAK, f"does not count, {result.verdict}: {result.detail}"
