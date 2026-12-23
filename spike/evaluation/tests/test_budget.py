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
    ledger.reserve("test_runs", 3 * NANO)
    with pytest.raises(BudgetExceeded):
        ledger.reserve("test_runs", NANO // 2 + 1)
    assert ledger.spent() == 4 * NANO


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
    path.write_text(json.dumps(HEADER) + "\n" + line + "\n", encoding="utf-8")
    with pytest.raises((ValueError, KeyError)):
        Ledger(path, BUDGET)
