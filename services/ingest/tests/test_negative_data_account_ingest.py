"""Independent negative test of ADR 126 D in the ingest tasks (#261).

Written by another session than the change (ADR 104) for release N, which only warned;
the author of the enforcing change (release N+1) switched the expected result: every
task connects through ``_with_ha``, and with an administrator's or owner's token, or a
failed check, the task reads nothing. The lake and the instance gate (ADR 096) are
stubbed: only the connection is under test.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from hacore import ha_instance
from hacore.client import HAClient
from hacore.data_account import DataAccountAdminError, DataAccountUnknownError
from xomtra_ingest import tasks
from xomtra_ingest.settings import IngestSettings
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


async def read_states(ha: HAClient, _con: Any) -> Any:
    return await ha.get_states()


@pytest.mark.usefixtures("stubbed")
@pytest.mark.parametrize(
    ("account", "error", "refusal"),
    [
        ({"id": "x", "is_admin": True}, None, DataAccountAdminError),
        ({"id": "x", "is_owner": True}, None, DataAccountAdminError),
        (None, ("unauthorized", "Unauthorized"), DataAccountUnknownError),
    ],
    ids=["admin", "owner", "check-failed"],
)
async def test_task_reads_nothing_with_a_refused_account(
    fake_ha: tuple[FakeHA, str],
    account: dict[str, Any] | None,
    error: tuple[str, str] | None,
    refusal: type[Exception],
) -> None:
    fake, url = fake_ha
    if error:
        fake.errors["auth/current_user"] = error
    else:
        fake.results["auth/current_user"] = account
    with pytest.raises(refusal):
        await asyncio.to_thread(tasks._with_ha, read_states, Settings(url))  # type: ignore[arg-type]
    assert [m["type"] for m in fake.received] == ["auth/current_user"]


@pytest.mark.usefixtures("stubbed")
async def test_task_runs_with_a_plain_account(fake_ha: tuple[FakeHA, str]) -> None:
    fake, url = fake_ha
    fake.results["get_states"] = [{"entity_id": "sensor.a"}]
    result = await asyncio.to_thread(tasks._with_ha, read_states, Settings(url))  # type: ignore[arg-type]
    assert result == [{"entity_id": "sensor.a"}]
    assert [m["type"] for m in fake.received] == ["auth/current_user", "get_states"]


def test_nightly_analysis_goes_on_without_the_outside_temperature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The analysis of the stored data does not depend on the refused connection."""

    def refused(*_: Any) -> Any:
        raise DataAccountAdminError

    monkeypatch.setattr(tasks, "_with_ha", refused)
    settings = IngestSettings(open_meteo_enabled=True)
    assert "administrator" in tasks.sync_outside_temperature(settings)["error"]
