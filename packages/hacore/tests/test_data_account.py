"""ADR 126 D: xomtra's own HA account must not be an administrator (release N: warned)."""

import asyncio
import logging
from datetime import UTC, datetime

import duckdb
import pytest

from hacore import data_account
from hacore.client import HAClient
from hacore.data_account import WARNING, DataAccount, check_data_account, through_supervisor
from hacore.stream import StateStream, StreamSettings
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA

FAST = StreamSettings(
    flush_interval=0.1,
    ping_interval=0.5,
    reconnect_min=0.05,
    reconnect_max=0.1,
    account_check=0.2,
)


@pytest.mark.parametrize(
    ("reply", "privileged"),
    [
        ({"name": "xomtra", "is_admin": False, "is_owner": False}, False),
        ({"name": "xomtra", "is_admin": True}, True),
        ({"name": "owner", "is_owner": True}, True),
        ({"name": "odd", "is_admin": "yes", "is_owner": False}, True),  # fail-closed
        ({"name": "no flags"}, True),  # fail-closed: HA always sends both
    ],
)
def test_privileged_is_admin_or_owner(reply: dict[str, object], privileged: bool) -> None:
    account = DataAccount.from_reply(reply)
    assert account is not None
    assert account.privileged is privileged


@pytest.fixture(autouse=True)
def _fresh_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(data_account, "_last_warning", None)


def test_warning_is_rate_limited(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="hacore.data_account"):
        data_account.warn_privileged()
        data_account.warn_privileged()
    assert caplog.text.count(WARNING) == 1


def test_no_reply_is_no_account() -> None:
    assert DataAccount.from_reply(None) is None
    assert DataAccount.from_reply(["x"]) is None


def test_supervisor_connection_is_not_a_data_account() -> None:
    assert through_supervisor("http://supervisor/core")
    assert through_supervisor("ws://supervisor/core/websocket")
    assert not through_supervisor("http://ha.local:8123")
    # Only the host supervisor counts, not the text somewhere in another URL.
    assert not through_supervisor("http://ha.example/x?next=http://supervisor/core")
    assert not through_supervisor("http://supervisor-core.example.org/core")
    assert not through_supervisor("http://supervisor/corex")


async def test_supervisor_connection_is_not_checked(fake_ha: tuple[FakeHA, str]) -> None:
    fake, url = fake_ha
    async with HAClient(url, VALID_TOKEN) as ha:
        assert await check_data_account(ha, "http://supervisor/core") is None
    assert "auth/current_user" not in [m["type"] for m in fake.received]


async def test_admin_account_is_warned_not_refused(
    fake_ha: tuple[FakeHA, str], caplog: pytest.LogCaptureFixture
) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = {"id": "x", "name": "xomtra", "is_admin": True}
    async with HAClient(url, VALID_TOKEN) as ha:
        with caplog.at_level(logging.WARNING, logger="hacore.data_account"):
            account = await check_data_account(ha, url)
        assert account is not None
        assert account.privileged
        assert WARNING in caplog.text
        assert await ha.get_states() is None  # the connection stays usable


async def test_plain_account_is_not_warned(
    fake_ha: tuple[FakeHA, str], caplog: pytest.LogCaptureFixture
) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = {
        "id": "x",
        "name": "xomtra",
        "is_admin": False,
        "is_owner": False,
    }
    async with HAClient(url, VALID_TOKEN) as ha:
        with caplog.at_level(logging.WARNING, logger="hacore.data_account"):
            account = await check_data_account(ha, url)
    assert account == DataAccount("xomtra", is_admin=False, is_owner=False)
    assert WARNING not in caplog.text


async def test_failed_check_does_not_raise(fake_ha: tuple[FakeHA, str]) -> None:
    fake, url = fake_ha
    fake.errors["auth/current_user"] = ("unknown_error", "boom")
    async with HAClient(url, VALID_TOKEN) as ha:
        assert await check_data_account(ha, url) is None


async def test_stream_checks_at_connect_and_again(
    fake_ha: tuple[FakeHA, str],
    lake: duckdb.DuckDBPyConnection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """D3/D4 in release N: the stream keeps running and warns, at the connect and on
    the periodic check (here every 0.2 s instead of every hour)."""
    fake, url = fake_ha
    fake.results["auth/current_user"] = {
        "id": "x",
        "name": "xomtra",
        "is_admin": False,
        "is_owner": False,
    }

    def checks() -> int:
        return sum(1 for m in fake.received if m["type"] == "auth/current_user")

    stream = StateStream(url, VALID_TOKEN, lake.cursor, FAST)
    with caplog.at_level(logging.WARNING, logger="hacore.data_account"):
        task = asyncio.create_task(stream.run())
        async with asyncio.timeout(5):
            while not fake.subscriptions or checks() < 1:
                await asyncio.sleep(0.02)
        assert WARNING not in caplog.text
        # Promoted to an administrator while connected: the next check warns.
        fake.results["auth/current_user"] = {"id": "x", "name": "xomtra", "is_admin": True}
        async with asyncio.timeout(5):
            while WARNING not in caplog.text:
                await asyncio.sleep(0.02)
        await fake.fire(
            "state_changed",
            {
                "new_state": {
                    "entity_id": "sensor.a",
                    "state": "1",
                    "attributes": {},
                    "last_changed": datetime.now(UTC).isoformat(),
                    "last_updated": datetime.now(UTC).isoformat(),
                    "context": {"id": "c"},
                }
            },
        )
        async with asyncio.timeout(5):  # still ingesting (warned, not refused)
            while not lake.execute("SELECT count(*) FROM lake.bronze.ha_states").fetchone()[0]:
                await asyncio.sleep(0.02)
        stream.stop()
        await asyncio.wait_for(task, 5)
    assert checks() >= 2
