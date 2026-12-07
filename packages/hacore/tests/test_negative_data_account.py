"""Independent negative tests of ADR 126 D, release N, at the connection (RM-043 PR 1, #261).

Written by another session than the change (ADR 104): an administrator's or owner's
data token is only warned about whenever a service connects; nothing is refused and a
failed check never stops the ingest. The add-on's Supervisor connection is not checked.

Finding N261-3 (the Supervisor connection is told from the URL by a substring) was
fixed in the PR; its test now passes.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

import duckdb
import pytest

from hacore.client import HAClient
from hacore.data_account import WARNING, check_data_account, through_supervisor
from hacore.stream import StateStream, StreamSettings
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA

FAST = StreamSettings(
    flush_interval=0.1,
    ping_interval=0.5,
    reconnect_min=0.05,
    reconnect_max=0.1,
    account_check=0.2,
)
PRIVILEGED = [
    {"id": "x", "name": "xomtra", "is_admin": True, "is_owner": False},
    {"id": "x", "name": "xomtra", "is_admin": False, "is_owner": True},
    {"id": "x", "name": "xomtra", "is_admin": True, "is_owner": True},
]


def own_logs(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("hacore"))


def checks(fake: FakeHA) -> int:
    return sum(1 for m in fake.received if m["type"] == "auth/current_user")


@pytest.mark.parametrize("account", PRIVILEGED, ids=["admin", "owner", "both"])
async def test_privileged_account_is_warned_and_the_connection_goes_on(
    fake_ha: tuple[FakeHA, str], caplog: pytest.LogCaptureFixture, account: dict[str, Any]
) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = account
    fake.results["get_states"] = [{"entity_id": "sensor.a"}]
    async with HAClient(url, VALID_TOKEN) as ha:
        with caplog.at_level(logging.DEBUG, logger="hacore"):
            found = await check_data_account(ha, url)
        assert found is not None
        assert found.privileged
        assert await ha.get_states() == [{"entity_id": "sensor.a"}]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert [r.getMessage() for r in warnings] == [WARNING]
    assert VALID_TOKEN not in own_logs(caplog)


@pytest.mark.parametrize(
    "broken",
    [
        ("error", ("unauthorized", "Unauthorized")),
        ("error", ("unknown_command", "Unknown command.")),
        ("result", None),
        ("result", ["is_admin", True]),
        ("result", "admin"),
    ],
    ids=["unauthorized", "unknown-command", "none", "list", "string"],
)
async def test_failed_or_odd_check_never_raises(
    fake_ha: tuple[FakeHA, str], caplog: pytest.LogCaptureFixture, broken: tuple[str, Any]
) -> None:
    fake, url = fake_ha
    kind, value = broken
    if kind == "error":
        fake.errors["auth/current_user"] = value
    else:
        fake.results["auth/current_user"] = value
    async with HAClient(url, VALID_TOKEN) as ha:
        with caplog.at_level(logging.WARNING, logger="hacore"):
            found = await check_data_account(ha, url)
        assert found is None or not found.privileged
        assert await ha.get_states() is None  # the connection stays usable
    assert WARNING not in caplog.text


@pytest.mark.parametrize(
    "reply",
    [
        {"id": "x", "is_admin": "true", "is_owner": False},
        {"id": "x", "is_admin": False, "is_owner": 1},
        {"id": "x", "is_admin": None, "is_owner": False},
        {"id": "x", "is_owner": False},
        {"id": "x"},
    ],
    ids=["admin-string", "owner-int", "admin-null", "admin-missing", "both-missing"],
)
async def test_unclear_flags_count_as_privileged_and_only_warn(
    fake_ha: tuple[FakeHA, str], caplog: pytest.LogCaptureFixture, reply: dict[str, Any]
) -> None:
    """Fail-closed flags (review round 1 of #261): a flag that is missing or not a JSON
    bool counts as set. Release N only warns: nothing is refused, the connection goes on."""
    fake, url = fake_ha
    fake.results["auth/current_user"] = reply
    async with HAClient(url, VALID_TOKEN) as ha:
        with caplog.at_level(logging.WARNING, logger="hacore"):
            found = await check_data_account(ha, url)
        assert found is not None
        assert found.privileged
        assert await ha.get_states() is None  # the connection stays usable
    assert WARNING in caplog.text


async def test_connection_lost_during_the_check_does_not_raise(
    fake_ha: tuple[FakeHA, str],
) -> None:
    fake, url = fake_ha

    def drop(_: dict[str, Any]) -> Any:
        asyncio.get_running_loop().create_task(fake.drop_connections())
        return {"id": "x", "is_admin": True}

    fake.handlers["auth/current_user"] = drop
    async with HAClient(url, VALID_TOKEN) as ha:
        await check_data_account(ha, url)  # must not raise, whatever arrives first


@pytest.mark.parametrize("supervisor", ["http://supervisor/core", "ws://supervisor/core/websocket"])
async def test_supervisor_connection_is_not_checked(
    fake_ha: tuple[FakeHA, str], caplog: pytest.LogCaptureFixture, supervisor: str
) -> None:
    """The add-on's connection uses the Supervisor's token: no auth/current_user at all,
    even if HA would call that user an administrator."""
    fake, url = fake_ha
    fake.results["auth/current_user"] = {"id": "s", "is_admin": True, "is_owner": True}
    async with HAClient(url, VALID_TOKEN) as ha:
        with caplog.at_level(logging.WARNING, logger="hacore"):
            assert await check_data_account(ha, supervisor) is None
    assert checks(fake) == 0
    assert WARNING not in caplog.text


@pytest.mark.parametrize(
    "url",
    [
        "http://ha.example.org:8123",
        "https://ha.example.org",
        "http://supervisor.example.org/core",
        "http://192.0.2.10:8123/core",
    ],
)
def test_compose_addresses_are_checked(url: str) -> None:
    assert not through_supervisor(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://ha.example.org:8123/?x=://supervisor/core",
        "http://ha.example.org:8123/#://supervisor/core",
        "http://ha.example.org:8123/proxy/http://supervisor/core",
    ],
)
def test_supervisor_is_told_by_host_not_substring(url: str) -> None:
    assert not through_supervisor(url)


async def test_stream_with_an_admin_account_from_the_start_ingests(
    fake_ha: tuple[FakeHA, str],
    lake: duckdb.DuckDBPyConnection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """D3 in release N: an administrator's token at the very first connect is warned
    about, and the stream subscribes and writes anyway."""
    fake, url = fake_ha
    fake.results["auth/current_user"] = PRIVILEGED[1]
    await _ingests_one_state(fake, url, lake, caplog, warned=True)


async def test_stream_with_a_failing_check_ingests(
    fake_ha: tuple[FakeHA, str],
    lake: duckdb.DuckDBPyConnection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake, url = fake_ha
    fake.errors["auth/current_user"] = ("unauthorized", "Unauthorized")
    await _ingests_one_state(fake, url, lake, caplog, warned=False)


async def _ingests_one_state(
    fake: FakeHA,
    url: str,
    lake: duckdb.DuckDBPyConnection,
    caplog: pytest.LogCaptureFixture,
    *,
    warned: bool,
) -> None:
    stream = StateStream(url, VALID_TOKEN, lake.cursor, FAST)
    with caplog.at_level(logging.WARNING, logger="hacore"):
        task = asyncio.create_task(stream.run())
        async with asyncio.timeout(5):
            while not fake.subscriptions:
                await asyncio.sleep(0.02)
        now = datetime.now(UTC).isoformat()
        await fake.fire(
            "state_changed",
            {
                "new_state": {
                    "entity_id": "sensor.a",
                    "state": "1",
                    "attributes": {},
                    "last_changed": now,
                    "last_updated": now,
                    "context": {"id": "c"},
                }
            },
        )
        async with asyncio.timeout(5):
            while not lake.execute("SELECT count(*) FROM lake.bronze.ha_states").fetchone()[0]:
                await asyncio.sleep(0.02)
        async with asyncio.timeout(5):  # the periodic check runs too, and refuses nothing
            while checks(fake) < 2:
                await asyncio.sleep(0.02)
        assert not task.done()
        stream.stop()
        await asyncio.wait_for(task, 5)
    assert (WARNING in caplog.text) is warned
