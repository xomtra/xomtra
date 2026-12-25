"""Independent negative tests of the ledger (#362): written by another session than the code."""

import fcntl
import json
import multiprocessing
import os
import random
import threading
from functools import partial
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
    """5 USD in all, 1 for the pilot, 3.50 for the test runs, of which half is kept for the
    test runs of the home (ADR 166); half a dollar is never spent."""
    ledger = Ledger.create(path, BUDGET)
    with pytest.raises(BudgetExceeded):
        ledger.reserve("pilot", NANO + 1)
    with pytest.raises(BudgetExceeded):
        ledger.reserve("test_runs", 7 * NANO // 4 + 1)
    ledger.reserve("pilot", NANO)
    ledger.reserve("test_runs", 7 * NANO // 4)
    assert ledger.spent() == 11 * NANO // 4
    for phase in ("pilot", "test_runs"):
        with pytest.raises(BudgetExceeded):
            ledger.reserve(phase, 1)


def test_what_one_phase_leaves_is_not_for_the_other(path: Path) -> None:
    ledger = Ledger.create(path, BUDGET)
    ledger.reserve("test_runs", 7 * NANO // 4)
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


def mark_of(path: Path) -> Path:
    return path.with_name(f"{path.name}.mark")


def test_every_booking_and_every_price_is_marked(path: Path) -> None:
    """Whatever the last line is, a new run sees that it is gone: also a price over the booked."""
    ledger = Ledger.create(path, BUDGET)
    for number, highest, price in ((0, 7, None), (0, 0, 900), (1, 5, None), (1, 0, 0)):
        before = path.read_bytes()
        if price is None:
            assert ledger.reserve("pilot", highest) == number
        else:
            ledger.settle(number, price)
        after = path.read_bytes()
        path.write_bytes(before)
        with pytest.raises(ValueError, match="lost"):
            Ledger(path, BUDGET)
        path.write_bytes(after)
        assert Ledger(path, BUDGET).spent() == ledger.spent()


@pytest.mark.parametrize("booked", [False, True])
def test_every_shorter_ledger_is_refused(path: Path, booked: bool) -> None:
    ledger = Ledger.create(path, BUDGET)
    if booked:
        ledger.settle(ledger.reserve("pilot", 7), 5)
    whole = path.read_bytes()
    for size in range(len(whole)):
        path.write_bytes(whole[:size])
        with pytest.raises(ValueError, match="lost"):
            Ledger(path, BUDGET)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b'"nano_usd": 700', b'"nano_usd": 007'),
        (b'"nano_usd": 700', b'"nano_usd": 100'),
        (b'"nano_usd": 700', b'"nano_usd": 7'),
        (b'"nano_usd": 700', b'"nano_usd": 7000'),
        (b'"phase": "pilot"', b'"phase": "test_runs"'),
        (b'{"id": 0, "phase": "pilot", "nano_usd": 700}\n', b""),
        (b"\n", b"\r\n"),
    ],
)
def test_a_changed_ledger_is_refused_even_when_it_got_longer(
    path: Path, old: bytes, new: bytes
) -> None:
    ledger = Ledger.create(path, BUDGET)
    ledger.reserve("pilot", 700)
    ledger.settle(ledger.reserve("test_runs", 9), 3)
    content = path.read_bytes()
    assert old in content
    more = b'{"id": 2, "phase": "pilot", "nano_usd": 1}\n'
    for tail in (b"", more):
        path.write_bytes(content.replace(old, new) + tail)
        with pytest.raises(ValueError, match="lost"):
            Ledger(path, BUDGET)


def test_the_mark_is_checked_again_at_every_booking(path: Path) -> None:
    """Not only when a run starts: what another run booked is lost for this one, too."""
    first = Ledger.create(path, BUDGET)
    first.reserve("pilot", 5)
    second = Ledger(path, BUDGET)
    before = path.read_bytes()
    first.reserve("pilot", 7)
    path.write_bytes(before)
    held = mark_of(path).read_bytes()
    for ledger in (second, first):
        with pytest.raises(ValueError, match="lost"):
            ledger.reserve("pilot", 1)
        with pytest.raises(ValueError, match="lost"):
            ledger.settle(0, 1)
    assert (path.read_bytes(), mark_of(path).read_bytes()) == (before, held)


def test_the_mark_of_another_ledger_does_not_fit(tmp_path: Path) -> None:
    one, two = tmp_path / "one", tmp_path / "two"
    Ledger.create(one, BUDGET).reserve("pilot", 7)
    Ledger.create(two, BUDGET).reserve("pilot", 8)
    with pytest.raises(ValueError, match="lost"):
        Ledger(one, BUDGET, mark_of(two))
    with pytest.raises(FileExistsError):
        Ledger.create(tmp_path / "three", BUDGET, mark_of(two))
    assert not (tmp_path / "three").exists()


@pytest.mark.parametrize("change", [{"bytes": 10**6}, {"bytes": -1}, {"sha256": ""}])
def test_a_mark_that_says_something_else_stops_the_run(path: Path, change: dict[str, Any]) -> None:
    Ledger.create(path, BUDGET).reserve("pilot", 7)
    mark = json.loads(mark_of(path).read_bytes())
    mark_of(path).write_text(json.dumps(mark | change), encoding="utf-8")
    with pytest.raises(ValueError, match="lost"):
        Ledger(path, BUDGET)


@pytest.mark.parametrize("fails", ["fsync of the ledger", "fsync of the mark", "rename"])
@pytest.mark.parametrize("price", [False, True])
def test_a_booking_cut_off_anywhere_is_never_less(
    path: Path, monkeypatch: pytest.MonkeyPatch, fails: str, price: bool
) -> None:
    """The mark in place stays whole, the line counts, and the next booking marks it."""
    ledger = Ledger.create(path, BUDGET)
    ledger.reserve("pilot", 7)
    book: partial[Any] = (
        partial(ledger.settle, 0, 900) if price else partial(ledger.reserve, "pilot", 893)
    )
    held, synced, real = mark_of(path).read_bytes(), 0, os.fsync

    def fsync(number: int) -> None:
        nonlocal synced
        synced += 1
        assert mark_of(path).read_bytes() == held
        if fails == ("fsync of the ledger", "fsync of the mark")[synced - 1]:
            raise OSError("cut off")
        real(number)

    def replace(_self: Path, _target: Path) -> None:
        assert synced == 2
        raise OSError("cut off")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fsync)
        if fails == "rename":
            patch.setattr(Path, "replace", replace)
        with pytest.raises(OSError, match="cut off"):
            book()
    assert mark_of(path).read_bytes() == held
    again = Ledger(path, BUDGET)
    assert again.spent() == 900
    before = path.read_bytes()
    again.reserve("pilot", 1)
    path.write_bytes(before)
    with pytest.raises(ValueError, match="lost"):
        Ledger(path, BUDGET)


def test_a_ledger_cut_off_while_it_is_made_is_no_ledger(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def replace(_self: Path, _target: Path) -> None:
        raise OSError("cut off")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", replace)
        with pytest.raises(OSError, match="cut off"):
            Ledger.create(path, BUDGET)
    with pytest.raises(FileNotFoundError):
        Ledger(path, BUDGET)
    with pytest.raises(FileExistsError):
        Ledger.create(path, BUDGET)


def test_a_refused_request_keeps_the_mark(path: Path) -> None:
    ledger = Ledger.create(path, BUDGET)
    ledger.reserve("pilot", NANO)
    held = mark_of(path).read_bytes()
    with pytest.raises(BudgetExceeded):
        ledger.reserve("pilot", 1)
    assert mark_of(path).read_bytes() == held


def test_a_mark_in_another_folder_is_the_only_one(tmp_path: Path) -> None:
    folder, mark = tmp_path / "ledger", tmp_path / "elsewhere"
    folder.mkdir()
    ledger = Ledger.create(folder / "ledger", BUDGET, mark)
    before = (folder / "ledger").read_bytes()
    ledger.reserve("pilot", 7)
    assert [file.name for file in folder.iterdir()] == ["ledger"]
    with pytest.raises(FileNotFoundError):
        Ledger(folder / "ledger", BUDGET)
    (folder / "ledger").write_bytes(before)
    with pytest.raises(ValueError, match="lost"):
        Ledger(folder / "ledger", BUDGET, mark)


def test_a_running_ledger_knows_when_both_files_went_back(path: Path) -> None:
    """The mark fits then, also after a damaged file in between: only the memory is left."""
    ledger = Ledger.create(path, BUDGET)
    old = path.read_bytes(), mark_of(path).read_bytes()
    ledger.reserve("pilot", 7)
    mark_of(path).write_bytes(old[1])
    for content, message in ((old[0], "lost"), (old[0] + b"{}\n", "id"), (old[0], "lost")):
        path.write_bytes(content)
        with pytest.raises((ValueError, KeyError), match=message):
            ledger.reserve("pilot", 1)
        assert ledger.spent() == 7
