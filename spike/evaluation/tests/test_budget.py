import json
from pathlib import Path

import pytest

from spike.evaluation.budget import HEADER, NANO, BudgetExceeded, Ledger, Usage, cost
from spike.evaluation.criteria import load

HAIKU = "claude-haiku-5-5"
BUDGET = load().budget_usd


def test_cost_by_the_price_list() -> None:
    million = 1_000_000
    short = Usage(input=50_000, output=2_000, cache_read=40_000, cache_write=10_000)
    assert cost(HAIKU, short) == 50_000 * 100 + 2_000 * 500 + 40_000 * 10 + 10_000 * 125
    # One token more and the whole prompt has the higher prices, also what the cache served.
    long = Usage(input=50_001, output=2_000, cache_read=40_000, cache_write=10_000)
    assert cost(HAIKU, long) == 50_001 * 500 + 2_000 * 2500 + 40_000 * 50 + 10_000 * 625
    assert cost(HAIKU, Usage(output=million)) == 0.5 * NANO
    with pytest.raises(KeyError):
        cost("claude-opus-5-6", short)


def test_the_limit_of_a_phase_and_of_all(tmp_path: Path) -> None:
    ledger = Ledger.create(tmp_path / "ledger", BUDGET)
    first = ledger.reserve("pilot", 1 * NANO)
    with pytest.raises(BudgetExceeded):
        ledger.reserve("pilot", 1)
    ledger.settle(first, NANO // 2)
    ledger.reserve("pilot", NANO // 2)
    ledger.reserve("test_runs", NANO)
    with pytest.raises(BudgetExceeded):
        ledger.reserve("test_runs", 3 * NANO // 4 + 1)
    assert ledger.spent() == 2 * NANO
    assert ledger.left("pilot") == 0
    assert ledger.left("test_runs") == 3 * NANO // 4


def test_a_request_without_an_answer_stays_at_its_highest_price(tmp_path: Path) -> None:
    path = tmp_path / "ledger"
    Ledger.create(path, BUDGET).reserve("pilot", 600_000_000)
    again = Ledger(path, BUDGET)  # after a crash
    assert again.spent("pilot") == 600_000_000
    with pytest.raises(BudgetExceeded):
        again.reserve("pilot", 500_000_000)


@pytest.mark.parametrize(
    "line",
    [
        "{",
        '{"id": 0, "phase": "pilot"}',
        '{"id": 0, "phase": "pilot", "nano_usd": -5}',
        '{"id": 0, "phase": "gift", "nano_usd": 5}',
        '{"id": 3, "phase": "pilot", "nano_usd": 5}',
    ],
)
def test_a_damaged_ledger_stops_the_run(tmp_path: Path, line: str) -> None:
    path = tmp_path / "ledger"
    Ledger.create(path, BUDGET)
    path.write_text(json.dumps(HEADER) + "\n" + line + "\n", encoding="utf-8")
    with pytest.raises((ValueError, KeyError)):
        Ledger(path, BUDGET)


@pytest.mark.parametrize("kept", [1, 2])
def test_a_ledger_that_lost_a_booking_stops_for_good(tmp_path: Path, kept: int) -> None:
    path = tmp_path / "ledger.jsonl"
    ledger = Ledger.create(path, BUDGET)
    ledger.reserve("pilot", 5)
    ledger.reserve("pilot", 7)
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    path.write_text("".join(lines[:kept]), encoding="utf-8")
    for _ in range(2):
        with pytest.raises(ValueError, match="lost"):
            ledger.reserve("pilot", 1)
    assert ledger.spent() == 12


def test_a_ledger_with_another_history_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "ledger.jsonl"
    ledger = Ledger.create(path, BUDGET)
    ledger.settle(ledger.reserve("pilot", 7), 5)
    path.unlink()
    path.with_name("ledger.jsonl.mark").unlink()
    other = Ledger.create(path, BUDGET)
    other.settle(other.reserve("pilot", 7), 1)
    with pytest.raises(ValueError, match="lost"):
        ledger.reserve("pilot", 1)


def test_a_damaged_ledger_is_still_compared_afterwards(tmp_path: Path) -> None:
    path = tmp_path / "ledger.jsonl"
    ledger = Ledger.create(path, BUDGET)
    ledger.reserve("pilot", 5)
    header = path.read_text(encoding="utf-8").splitlines()[0]
    for text in (f"{header}\ndamaged\n", f"{header}\n"):
        path.write_text(text, encoding="utf-8")
        with pytest.raises(ValueError, match=r"."):
            ledger.reserve("pilot", 1)


@pytest.mark.parametrize("kept", [1, 2, 3])
def test_an_older_copy_is_refused_by_a_new_run(tmp_path: Path, kept: int) -> None:
    """Cut at the end of a line it reads well, only the mark knows that it was longer."""
    path = tmp_path / "ledger"
    ledger = Ledger.create(path, BUDGET)
    ledger.settle(ledger.reserve("pilot", 7), 5)
    ledger.reserve("pilot", 9)
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(b"".join(lines[:kept]))
    with pytest.raises(ValueError, match="lost"):
        Ledger(path, BUDGET)


def test_a_changed_price_is_refused_by_a_new_run(tmp_path: Path) -> None:
    path = tmp_path / "ledger"
    Ledger.create(path, BUDGET).reserve("pilot", 700)
    path.write_bytes(path.read_bytes().replace(b"700", b"100"))
    with pytest.raises(ValueError, match="lost"):
        Ledger(path, BUDGET)


def test_a_folder_that_went_back_is_seen_by_a_mark_elsewhere(tmp_path: Path) -> None:
    folder, mark = tmp_path / "ledger", tmp_path / "elsewhere"
    folder.mkdir()
    ledger = Ledger.create(folder / "ledger", BUDGET, mark)
    before = {file: file.read_bytes() for file in folder.iterdir()}
    assert list(before) == [folder / "ledger"]
    ledger.reserve("pilot", 7)
    assert Ledger(folder / "ledger", BUDGET, mark).spent() == 7
    for file, content in before.items():
        file.write_bytes(content)
    with pytest.raises(ValueError, match="lost"):
        Ledger(folder / "ledger", BUDGET, mark)


@pytest.mark.parametrize("content", [None, b"", b"{}", b'{"bytes": null, "sha256": ""}', b"[]"])
def test_without_a_whole_mark_there_is_no_run(tmp_path: Path, content: bytes | None) -> None:
    path, mark = tmp_path / "ledger", tmp_path / "ledger.mark"
    Ledger.create(path, BUDGET).reserve("pilot", 7)
    mark.unlink()
    if content is not None:
        mark.write_bytes(content)
    with pytest.raises((OSError, ValueError, KeyError, TypeError)):
        Ledger(path, BUDGET)


def test_a_mark_alone_is_not_a_new_budget(tmp_path: Path) -> None:
    path = tmp_path / "ledger"
    Ledger.create(path, BUDGET).reserve("pilot", 7)
    path.unlink()
    with pytest.raises(FileExistsError):
        Ledger.create(path, BUDGET)
    assert not path.exists()


def test_a_crash_before_the_mark_keeps_the_booking(tmp_path: Path) -> None:
    path, mark = tmp_path / "ledger", tmp_path / "ledger.mark"
    ledger = Ledger.create(path, BUDGET)
    before = mark.read_bytes()
    ledger.reserve("pilot", 7)
    mark.write_bytes(before)
    again = Ledger(path, BUDGET)
    assert again.spent() == 7
    again.reserve("pilot", 5)
    assert Ledger(path, BUDGET).spent() == 12
