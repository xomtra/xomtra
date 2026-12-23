"""Findings of the independent negative tests of #368, each fixed."""

import math
from contextlib import suppress
from typing import Any

import pytest

from spike.evaluation import runner
from spike.evaluation.budget import NANO, BudgetExceeded, Ledger
from spike.evaluation.harness import RunInvalid
from spike.evaluation.runner import run
from spike.evaluation.tests.test_runner import INSTANCE
from spike.evaluation.tests.test_runner_negative import (  # noqa: F401
    BACKUPS,
    CRITERIA,
    HOME,
    PRICE,
    Knows,
    Opened,
    Outage,
    home,
    ledger,
    opened,
)


async def starts(setup: Any, ledger: Ledger, price: float = PRICE) -> bool:  # noqa: F811
    model = Knows()
    with suppress(RunInvalid, BudgetExceeded, ValueError):
        await run(setup, model, CRITERIA, ledger, price)
    return bool(model.requests)


@pytest.mark.parametrize("instance", [{}, INSTANCE | {"data": "production"}])
async def test_an_instance_that_is_not_said_to_be_synthetic(
    opened: Opened,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    instance: dict[str, str],
) -> None:
    """Synthetic questions over real data send real data to the provider all the same."""
    assert not await starts(opened(home("A3"), instance=lambda: instance), ledger)


async def test_a_branch_under_the_name_of_another(
    opened: Opened,  # noqa: F811
    ledger: Ledger,  # noqa: F811
) -> None:
    assert not await starts(opened(home("A0")), ledger)


@pytest.mark.parametrize("price", [math.nan, -1.0])
async def test_a_price_that_is_none(
    opened: Opened,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    price: float,
) -> None:
    assert not await starts(opened(home("A3")), ledger, price)


async def test_a_ledger_with_another_limit(
    opened: Opened,  # noqa: F811
    tmp_path: Any,
) -> None:
    """The limits of the ledger are its own: 50 USD here, and the run takes it."""
    wide = CRITERIA.budget_usd.model_copy(update={"pilot": 40.0, "total": 50.0})
    assert not await starts(opened(home("A3")), Ledger.create(tmp_path / "wide", wide))


async def test_the_estimate_knows_what_another_run_spent(
    opened: Opened,  # noqa: F811
    tmp_path: Any,
) -> None:
    path = tmp_path / "shared"
    mine = Ledger.create(path, CRITERIA.budget_usd)
    Ledger(path, CRITERIA.budget_usd).reserve("pilot", NANO - 10_000_000)
    assert not await starts(opened(home("A3")), mine)


@pytest.mark.parametrize("error", [ValueError("damaged ledger"), KeyError("x"), TypeError("x")])
async def test_every_run_that_paid_gives_its_record(
    opened: Opened,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    error: Exception,
) -> None:
    def fail(number: int) -> None:
        if number == 5:
            raise error

    record = await run(opened(home("A3")), Knows(fail), CRITERIA, ledger, PRICE)
    assert (record["valid"], len(record["answers"])) == (False, 4)


async def test_a_summary_that_fails_does_not_lose_the_run(
    opened: Opened,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*_: Any) -> None:
        raise ZeroDivisionError("summary")

    monkeypatch.setattr(runner, "summary", fail)
    record = await run(opened(home("A3")), Knows(), CRITERIA, ledger, PRICE)
    assert (record["valid"], record["problem"]) == (False, "ZeroDivisionError: summary")
    assert len(record["answers"]) == len(BACKUPS)
    assert record["stopped_at"] is None  # every question has its answer


async def test_a_fault_of_the_code_is_no_outage(
    opened: Opened,  # noqa: F811
    ledger: Ledger,  # noqa: F811
) -> None:
    """``RuntimeError`` also is ``NotImplementedError`` and ``RecursionError``."""

    def fail(number: int) -> None:
        if number == 1:
            raise RecursionError("fault")

    record = await run(opened(home("A3")), Knows(fail), CRITERIA, ledger, PRICE)
    assert record["valid"] is False


async def test_the_record_tells_the_try_that_ended_the_run(
    opened: Opened,  # noqa: F811
    ledger: Ledger,  # noqa: F811
) -> None:
    record = await run(opened(home("A3")), Knows(Outage(3, 4)), CRITERIA, ledger, PRICE)
    stopped = record["stopped_at"]
    assert len(record["answers"]) == 2
    assert stopped["question"] in {q.id for q in BACKUPS}
    assert stopped["question"] not in {a["question"] for a in record["answers"]}
    assert (stopped["branch"], stopped["repetition"], stopped["retries"]) == ("A3", 1, 1)


async def test_one_cluster_does_not_start(
    opened: Opened,  # noqa: F811
    ledger: Ledger,  # noqa: F811
) -> None:
    one = [q.model_copy(update={"cluster": "c"}) for q in BACKUPS]
    with pytest.raises(RunInvalid, match="one cluster"):
        await run(opened(home("A3"), questions=one), Knows(), CRITERIA, ledger, PRICE)
