"""Independent negative tests of the ledger (#362): written by another session than the code."""

import fcntl
import json
import multiprocessing
import os
import random
import threading
from pathlib import Path
from typing import Any

import pytest

from spike.evaluation.budget import (
    HEADER,
    LONG_PROMPT,
    NANO,
    PRICES,
    BudgetExceeded,
    Ledger,
    Usage,
    cost,
)
from spike.evaluation.criteria import load
from spike.evaluation.harness import MAX_OUTPUT

HAIKU = "claude-haiku-5-5"
CRITERIA = load()
BUDGET = CRITERIA.budget_usd


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "ledger"


def lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text("utf-8").splitlines()]


def test_the_limits_are_those_of_the_decision(path: Path) -> None:
    """5 USD in all, 1 for the pilot, 3.50 for the test runs; half a dollar is never spent."""
    ledger = Ledger.create(path, BUDGET)
    with pytest.raises(BudgetExceeded):
        ledger.reserve("pilot", NANO + 1)
    with pytest.raises(BudgetExceeded):
        ledger.reserve("test_runs", 7 * NANO // 2 + 1)
    ledger.reserve("pilot", NANO)
    ledger.reserve("test_runs", 7 * NANO // 2)
    assert ledger.spent() == 9 * NANO // 2
    for phase in ("pilot", "test_runs"):
        with pytest.raises(BudgetExceeded):
            ledger.reserve(phase, 1)


def test_what_one_phase_leaves_is_not_for_the_other(path: Path) -> None:
    ledger = Ledger.create(path, BUDGET)
    ledger.reserve("test_runs", 7 * NANO // 2)
    with pytest.raises(BudgetExceeded):
        ledger.reserve("test_runs", 1)
    ledger = Ledger(path, BUDGET)
    ledger.reserve("pilot", NANO)
    with pytest.raises(BudgetExceeded):
        ledger.reserve("pilot", 1)


def test_the_total_holds_when_the_phases_would_allow_more(path: Path) -> None:
    wide = BUDGET.model_copy(update={"pilot": 5.0, "test_runs": 5.0})
    ledger = Ledger.create(path, wide)
    ledger.reserve("pilot", 4 * NANO)
    with pytest.raises(BudgetExceeded):
        ledger.reserve("test_runs", NANO // 2 + 1)
    ledger.reserve("test_runs", NANO // 2)


def test_a_refused_request_leaves_no_trace(path: Path) -> None:
    ledger = Ledger.create(path, BUDGET)
    ledger.reserve("pilot", NANO)
    before = path.read_bytes()
    with pytest.raises(BudgetExceeded):
        ledger.reserve("pilot", 1)
    assert path.read_bytes() == before
    assert ledger.spent() == NANO


def test_the_booking_is_on_disk_before_the_number_is_given(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced: list[bytes] = []
    real = os.fsync

    def fsync(number: int) -> None:
        real(number)
        synced.append(path.read_bytes())

    ledger = Ledger.create(path, BUDGET)
    monkeypatch.setattr(os, "fsync", fsync)
    ledger.reserve("pilot", 7)
    # The ledger, then its mark: the booking was there from the first on.
    assert [json.loads(data.splitlines()[-1]) for data in synced] == [
        {"id": 0, "phase": "pilot", "nano_usd": 7}
    ] * 2


def test_a_disk_that_fails_gives_no_number(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ledger = Ledger.create(path, BUDGET)

    def full(_number: int) -> None:
        raise OSError("no space left")

    monkeypatch.setattr(os, "fsync", full)
    with pytest.raises(OSError, match="no space"):
        ledger.reserve("pilot", 7)
    assert ledger.spent() == 7  # never less than what may have been booked


def test_a_request_without_an_answer_counts_after_every_restart(path: Path) -> None:
    Ledger.create(path, BUDGET)
    for n in range(5):
        ledger = Ledger(path, BUDGET)
        assert ledger.spent("pilot") == n * NANO // 5
        ledger.reserve("pilot", NANO // 5)
    with pytest.raises(BudgetExceeded):
        Ledger(path, BUDGET).reserve("pilot", 1)


def test_restarts_change_nothing(path: Path) -> None:
    """Any order of bookings and prices, with a restart at any point, gives the same sum."""
    chance = random.Random(362)  # noqa: S311 - not for security
    ledger, want = Ledger.create(path, BUDGET), dict[int, tuple[str, int]]()
    open_numbers: list[int] = []
    for _ in range(300):
        if chance.random() < 0.3:
            ledger = Ledger(path, BUDGET)
        if open_numbers and chance.random() < 0.5:
            number = open_numbers.pop(chance.randrange(len(open_numbers)))
            phase, highest = want[number]
            price = chance.randrange(highest + 1)
            ledger.settle(number, price)
            want[number] = (phase, price)
        else:
            phase, highest = chance.choice(["pilot", "test_runs"]), chance.randrange(1, 1_000_000)
            number = ledger.reserve(phase, highest)  # type: ignore[arg-type]
            assert number not in want
            want[number] = (phase, highest)
            open_numbers.append(number)
        assert ledger.spent() == sum(amount for _, amount in want.values())
    again = Ledger(path, BUDGET)
    for phase in ("pilot", "test_runs"):
        expected = sum(amount for name, amount in want.values() if name == phase)
        assert again.spent(phase) == expected


def test_a_file_cut_at_any_byte_never_forgets_an_older_booking(path: Path) -> None:
    """A crash while writing: the run stops, or it knows at least what was booked before."""
    ledger = Ledger.create(path, BUDGET)
    first = ledger.reserve("pilot", 900)
    ledger.settle(first, 400)
    start = path.stat().st_size
    second = ledger.reserve("pilot", 800)
    booked = path.stat().st_size
    ledger.settle(second, 300)
    whole = path.read_bytes()
    stopped = 0
    for cut in range(start, len(whole)):
        path.write_bytes(whole[:cut])
        try:
            spent = Ledger(path, BUDGET).spent()
        except (ValueError, KeyError):
            stopped += 1
            continue
        assert spent >= (400 if cut < booked - 1 else 400 + 300)
    assert stopped > len(whole[start:]) * 0.9


def _spend(path: Path) -> None:
    ledger = Ledger(path, BUDGET)
    try:
        while True:
            ledger.reserve("pilot", NANO // 200)
    except BudgetExceeded:
        pass


def test_processes_at_the_same_time_share_the_limit(path: Path) -> None:
    Ledger.create(path, BUDGET)
    context = multiprocessing.get_context("spawn")
    runs = [context.Process(target=_spend, args=(path,)) for _ in range(4)]
    for run in runs:
        run.start()
    for run in runs:
        run.join(60)
    assert [run.exitcode for run in runs] == [0] * 4
    assert [entry["id"] for entry in lines(path)[1:]] == list(range(200))
    assert Ledger(path, BUDGET).spent("pilot") == NANO


def test_a_booking_waits_for_whoever_reads(path: Path) -> None:
    """The lock is exclusive and comes before the file is read."""
    ledger = Ledger.create(path, BUDGET)
    booking = threading.Thread(target=ledger.reserve, args=("pilot", 7))
    with path.open("r+", encoding="utf-8") as other:
        fcntl.flock(other, fcntl.LOCK_SH)
        booking.start()
        booking.join(0.3)
        assert booking.is_alive()
        other.seek(0, os.SEEK_END)
        other.write('{"id": 0, "phase": "pilot", "nano_usd": 5}\n')
    booking.join(10)
    assert [entry["id"] for entry in lines(path)[1:]] == [0, 1]
    assert Ledger(path, BUDGET).spent() == 12


def test_a_ledger_is_made_once(path: Path) -> None:
    Ledger.create(path, BUDGET).reserve("pilot", NANO)
    with pytest.raises(FileExistsError):
        Ledger.create(path, BUDGET)
    assert Ledger(path, BUDGET).spent() == NANO


@pytest.mark.parametrize(
    "content",
    [
        b"\n",
        b"[]\n",
        b"0\n",
        b"null\n",
        b"\x00" * 64,
        b"\xff\xfe\n",
        b'{"id": 0, "phase": "pilot", "nano_usd": NaN}\n',
        b'{"id": 0, "phase": "pilot", "nano_usd": Infinity}\n',
        b'{"id": 0, "phase": "pilot", "nano_usd": null}\n',
        b'{"id": 0, "phase": null, "nano_usd": 1}\n',
        b'{"id": 0, "phase": "pilot", "nano_usd": -1}\n',
        b'{"id": 0.0, "phase": "pilot", "nano_usd": 1}\n',
        b'{"id": false, "phase": "pilot", "nano_usd": 1}\n',
        b'{"id": 0, "phase": "PILOT", "nano_usd": 1}\n',
        b'{"id": 1, "phase": "pilot", "nano_usd": 1}\n',
        b'{"id": 0, "phase": "pilot", "nano_usd": 1}{"id": 1, "phase": "pilot", "nano_usd": 1}\n',
        b'{"id": 0, "phase": "pilot", "nano_usd": 1}\n\n{"id": 1, "phase": "pilot"}\n',
    ],
)
def test_other_damage_stops_the_run(path: Path, content: bytes) -> None:
    Ledger.create(path, BUDGET)
    path.write_bytes(json.dumps(HEADER).encode() + b"\n" + content)
    with pytest.raises((ValueError, KeyError, TypeError, OverflowError)):
        Ledger(path, BUDGET)


def test_a_file_that_cannot_be_read_stops_the_run(path: Path) -> None:
    path.mkdir()
    with pytest.raises(OSError, match="directory"):
        Ledger(path, BUDGET)


def test_the_booked_price_is_the_highest_one() -> None:
    """However the tokens split, no usage within the counted prompt costs more."""
    chance = random.Random(362)  # noqa: S311 - not for security
    most = CRITERIA.limits.context_tokens - MAX_OUTPUT
    for prompt in [0, 1, most, *(chance.randrange(most) for _ in range(500))]:
        booked = cost(HAIKU, Usage(output=MAX_OUTPUT, cache_write=prompt))
        read = chance.randrange(prompt + 1)
        stored = chance.randrange(prompt - read + 1)
        for usage in (
            Usage(prompt - read - stored, chance.randrange(MAX_OUTPUT + 1), read, stored),
            Usage(input=prompt, output=MAX_OUTPUT),
            Usage(cache_read=prompt, output=MAX_OUTPUT),
        ):
            assert cost(HAIKU, usage) <= booked


def test_the_context_limit_stays_below_the_long_price() -> None:
    assert CRITERIA.limits.context_tokens <= LONG_PROMPT


@pytest.mark.parametrize("field", ["input", "cache_read", "cache_write"])
def test_the_whole_prompt_decides_about_the_long_price(field: str) -> None:
    """Also a prompt the cache served is long; the output does not count."""
    short, long = Usage(**{field: LONG_PROMPT}), Usage(**{field: LONG_PROMPT + 1})
    assert cost(HAIKU, long) > 4 * cost(HAIKU, short)
    assert cost(HAIKU, Usage(output=LONG_PROMPT + 1)) == 500 * (LONG_PROMPT + 1)


def test_every_kind_of_token_has_its_price() -> None:
    for prices in PRICES[HAIKU]:
        assert all(price > 0 for price in prices)
    for field, short in (("input", 100), ("output", 500), ("cache_read", 10), ("cache_write", 125)):
        assert cost(HAIKU, Usage(**{field: 1})) == short


@pytest.mark.parametrize(
    "model", ["", "claude-haiku", "claude-haiku-5-5-fast", "CLAUDE-HAIKU-5-5", "claude-haiku-4-5"]
)
def test_a_model_that_is_not_in_the_list_has_no_price(model: str) -> None:
    with pytest.raises(KeyError):
        cost(model, Usage(input=1))


def test_only_the_model_of_the_criteria_has_a_price() -> None:
    assert set(PRICES) == {CRITERIA.model.id}


@pytest.mark.parametrize(
    "usage",
    [
        Usage(),
        Usage(output=5),
        Usage(input=5),
        Usage(input=9, output=-1),
        Usage(input=-1, output=5, cache_read=9),
        Usage(input=9, output=5, cache_read=-1),
        Usage(input=9, output=5, cache_write=-1),
    ],
)
def test_a_usage_that_cannot_be(usage: Usage) -> None:
    assert not usage.possible
    assert Usage(cache_read=1, output=1).possible
