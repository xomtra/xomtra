"""Independent negative test of ADR 126 D, release N, in the ingest tasks (#261).

Written by another session than the change (ADR 104): every task connects through
``_with_ha``, which checks the data account; an administrator's or owner's token, or a
failed check, is warned about at most and the task still runs. The lake and the
instance gate (ADR 096) are stubbed: only the connection is under test.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from hacore import ha_instance
from hacore.client import HAClient
from hacore.data_account import WARNING
from xomtra_ingest import tasks
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA, running_fake_ha


@pytest.fixture
async def fake_ha() -> AsyncIterator[tuple[FakeHA, str]]:
    async with running_fake_ha() as running:
        yield running


class Settings:
    def __init__(self, url: str) -> None:
        self.url = url

    def require_ha(self) -> tuple[str, str]:
        return self.url, VALID_TOKEN


@pytest.fixture
def stubbed(monkeypatch: pytest.MonkeyPatch) -> None:
    @contextmanager
    def no_lake() -> Iterator[None]:
        yield None

    async def same_instance(*_: Any) -> None:
        return None

    monkeypatch.setattr(tasks, "open_lake", no_lake)
    monkeypatch.setattr(tasks, "instance_gate", lambda _settings=None: None)
    monkeypatch.setattr(ha_instance, "verify_connection", same_instance)


@pytest.mark.usefixtures("stubbed")
@pytest.mark.parametrize(
    ("account", "error", "warned"),
    [
        ({"id": "x", "is_admin": True}, None, True),
        ({"id": "x", "is_owner": True}, None, True),
        (None, ("unauthorized", "Unauthorized"), False),
        ({"id": "x", "is_admin": False, "is_owner": False}, None, False),
    ],
    ids=["admin", "owner", "check-failed", "plain"],
)
async def test_task_runs_whatever_the_data_account(
    fake_ha: tuple[FakeHA, str],
    caplog: pytest.LogCaptureFixture,
    account: dict[str, Any] | None,
    error: tuple[str, str] | None,
    warned: bool,
) -> None:
    fake, url = fake_ha
    if error:
        fake.errors["auth/current_user"] = error
    else:
        fake.results["auth/current_user"] = account
    fake.results["get_states"] = [{"entity_id": "sensor.a"}]

    async def task(ha: HAClient, _con: Any) -> Any:
        return await ha.get_states()

    with caplog.at_level(logging.WARNING, logger="hacore"):
        result = await asyncio.to_thread(tasks._with_ha, task, Settings(url))  # type: ignore[arg-type]
    assert result == [{"entity_id": "sensor.a"}]
    kinds = [m["type"] for m in fake.received]
    assert kinds.index("auth/current_user") < kinds.index("get_states")
    assert (WARNING in caplog.text) is warned
