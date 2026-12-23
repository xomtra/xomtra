"""Independent negative tests of the refused data account in the ingest (ADR 126 D, #388).

Written by another session than the change (ADR 104): every task that reads Home
Assistant, with the token from ``XOMTRA_HA_TOKEN`` (D2), and the running analysis.
"""

from __future__ import annotations

import asyncio
import functools
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from hacore.data_account import DataAccountAdminError, DataAccountUnknownError
from xomtra_ingest import tasks
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA, running_fake_ha

CHECK = "auth/current_user"
TASKS: dict[str, Callable[[], Any]] = {
    "registries": tasks.sync_registries,
    "statistics": tasks.sync_statistics,
    "history": lambda: tasks.backfill_history(datetime.now(UTC) - timedelta(days=1)),
}


@pytest.fixture
async def env_ha(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[FakeHA]:
    """Home Assistant from the environment; the lake is a stub nothing may be written to."""

    @contextmanager
    def no_lake() -> Iterator[None]:
        yield None

    monkeypatch.setattr(tasks, "open_lake", no_lake)
    async with running_fake_ha() as (fake, url):
        monkeypatch.setenv("XOMTRA_HA_URL", url)
        monkeypatch.setenv("XOMTRA_HA_TOKEN", VALID_TOKEN)
        monkeypatch.delenv("XOMTRA_EDITION", raising=False)
        yield fake


@pytest.mark.parametrize("task", TASKS)
@pytest.mark.parametrize("flag", ["is_admin", "is_owner"])
async def test_no_task_reads_with_a_privileged_token_from_the_environment(
    env_ha: FakeHA, task: str, flag: str
) -> None:
    env_ha.results[CHECK] = {"id": "x", "is_admin": False, "is_owner": False, flag: True}
    with pytest.raises(DataAccountAdminError):
        await asyncio.to_thread(TASKS[task])
    assert [m["type"] for m in env_ha.received] == [CHECK]


@pytest.mark.parametrize("task", TASKS)
async def test_no_task_reads_after_an_unclear_answer(env_ha: FakeHA, task: str) -> None:
    env_ha.results[CHECK] = None
    with pytest.raises(DataAccountUnknownError):
        await asyncio.to_thread(TASKS[task])
    assert [m["type"] for m in env_ha.received] == [CHECK]


async def test_a_long_backfill_stops_when_the_account_is_promoted(
    env_ha: FakeHA, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding N388-2: the job, not only the stream, asks again (here every 0.05 s)."""
    history = "history/history_during_period"
    env_ha.results["get_states"] = [{"entity_id": "sensor.a"}]
    env_ha.results["config/entity_registry/list"] = []

    def promoted(_msg: dict[str, Any]) -> dict[str, Any]:
        env_ha.results[CHECK] = {"id": "x", "is_admin": True, "is_owner": False}
        time.sleep(0.1)
        return {}

    env_ha.handlers[history] = promoted
    monkeypatch.setattr(
        tasks, "data_connection", functools.partial(tasks.data_connection, check_every=0.05)
    )
    with pytest.raises(DataAccountAdminError):
        await asyncio.to_thread(tasks.backfill_history, datetime.now(UTC) - timedelta(days=9))
    seen = [m["type"] for m in env_ha.received]
    assert seen.count(history) == 1
    assert seen[-1] == CHECK


@pytest.mark.parametrize(
    "account",
    [{"id": "x", "is_admin": True, "is_owner": False}, None],
    ids=["admin", "unclear"],
)
async def test_the_outside_temperature_gives_no_location_and_does_not_fail_the_analysis(
    env_ha: FakeHA, monkeypatch: pytest.MonkeyPatch, account: Any
) -> None:
    """Nothing is asked of Open-Meteo and the nightly job goes on."""
    env_ha.results[CHECK] = account
    env_ha.results["get_config"] = {"latitude": 1.5, "longitude": 2.5}
    monkeypatch.setenv("XOMTRA_OPEN_METEO_ENABLED", "true")

    def no_request(*_: Any, **__: Any) -> Any:
        raise AssertionError("Open-Meteo was asked")

    monkeypatch.setattr(tasks.weather, "sync", no_request)
    result = await asyncio.to_thread(tasks.sync_outside_temperature)
    assert set(result) == {"error"}
    assert VALID_TOKEN not in result["error"]
    assert [m["type"] for m in env_ha.received] == [CHECK]
