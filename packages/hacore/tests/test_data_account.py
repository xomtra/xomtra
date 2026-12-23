"""ADR 126 D: xomtra's own HA account must not be an administrator (release N+1: refused)."""

import ast
import asyncio
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hacore.client import HAClient
from hacore.data_account import (
    DataAccount,
    DataAccountAdminError,
    DataAccountError,
    DataAccountUnknownError,
    data_connection,
    require_plain_account,
    through_supervisor,
)
from hacore.errors import HAAuthError
from hacore.ingest import backfill_history
from hacore.stream import StateStream, StreamSettings
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA

REPO = Path(__file__).parents[3]
PLAIN = {"id": "x", "name": "xomtra", "is_admin": False, "is_owner": False}
ADMIN = {"id": "x", "name": "xomtra", "is_admin": True, "is_owner": False}


def kinds(fake: FakeHA) -> list[str]:
    return [m["type"] for m in fake.received]


@pytest.mark.parametrize(
    ("reply", "privileged"),
    [
        (PLAIN, False),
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


def test_no_reply_is_no_account() -> None:
    assert DataAccount.from_reply(None) is None
    assert DataAccount.from_reply(["x"]) is None


def test_supervisor_connection_is_the_add_ons(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XOMTRA_EDITION", "lite")
    assert through_supervisor("http://supervisor/core")
    assert through_supervisor("ws://supervisor/core/websocket")
    assert not through_supervisor("http://ha.local:8123")
    # Only the host supervisor counts, not the text somewhere in another URL.
    assert not through_supervisor("http://ha.example/x?next=http://supervisor/core")
    assert not through_supervisor("http://supervisor-core.example.org/core")
    assert not through_supervisor("http://supervisor/corex")
    # The address alone does not make a Docker installation the add-on.
    for edition in ("full", ""):
        monkeypatch.setenv("XOMTRA_EDITION", edition)
        assert not through_supervisor("http://supervisor/core")


async def test_supervisor_connection_is_not_checked(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = ADMIN
    monkeypatch.setenv("XOMTRA_EDITION", "lite")
    async with HAClient(url, VALID_TOKEN) as ha:
        await require_plain_account(ha, "http://supervisor/core")
        assert "auth/current_user" not in kinds(fake)
        with pytest.raises(DataAccountAdminError):  # the add-on's edition, another address
            await require_plain_account(ha, url)


async def test_plain_account_connects(fake_ha: tuple[FakeHA, str]) -> None:
    fake, url = fake_ha
    fake.results["get_states"] = [{"entity_id": "sensor.a"}]
    async with data_connection(url, VALID_TOKEN) as ha:
        assert await ha.get_states() == [{"entity_id": "sensor.a"}]
    assert kinds(fake) == ["auth/current_user", "get_states"]


async def test_admin_account_is_refused_and_the_connection_closed(
    fake_ha: tuple[FakeHA, str],
) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = ADMIN
    with pytest.raises(DataAccountAdminError) as refused:
        async with data_connection(url, VALID_TOKEN):
            pytest.fail("an administrator's connection was handed out")
    assert VALID_TOKEN not in str(refused.value)
    assert kinds(fake) == ["auth/current_user"]
    async with asyncio.timeout(5):
        while fake.connections:
            await asyncio.sleep(0.01)


async def test_failed_check_refuses(fake_ha: tuple[FakeHA, str]) -> None:
    fake, url = fake_ha
    fake.errors["auth/current_user"] = ("unknown_error", "boom")
    with pytest.raises(DataAccountUnknownError):
        async with data_connection(url, VALID_TOKEN):
            pytest.fail("a connection was handed out without a check")


async def test_rejected_token_keeps_its_own_error(fake_ha: tuple[FakeHA, str]) -> None:
    _, url = fake_ha
    with pytest.raises(HAAuthError):
        async with data_connection(url, "wrong"):
            pass


async def test_a_long_connection_asks_again_before_its_next_command(
    fake_ha: tuple[FakeHA, str],
) -> None:
    """A task that runs longer than an hour (here 0.1 s): the promoted account reads
    nothing more, however the caller handles the refusal; pings and concurrent commands
    included. One question answers all commands that wait for it."""
    fake, url = fake_ha
    async with data_connection(url, VALID_TOKEN, check_every=0.1) as ha:
        await ha.get_states()
        assert kinds(fake) == ["auth/current_user", "get_states"]
        await asyncio.sleep(0.15)
        await asyncio.gather(ha.get_states(), ha.get_states(), ha.ping())
        assert kinds(fake).count("auth/current_user") == 2
        fake.results["auth/current_user"] = ADMIN
        await asyncio.sleep(0.15)
        seen = len(fake.received)
        for read in (ha.get_states, ha.ping, ha.check, ha.get_states):
            with pytest.raises(DataAccountAdminError):
                await read()
        assert set(kinds(fake)[seen:]) == {"auth/current_user"}


async def test_a_backfill_stops_reading_when_the_account_is_promoted(
    fake_ha: tuple[FakeHA, str],
) -> None:
    fake, url = fake_ha
    history = "history/history_during_period"

    def slow_window(_msg: dict[str, Any]) -> dict[str, Any]:
        fake.results["auth/current_user"] = ADMIN
        time.sleep(0.15)
        return {}

    fake.handlers[history] = slow_window
    end = datetime.now(UTC)
    with pytest.raises(DataAccountAdminError):
        async with data_connection(url, VALID_TOKEN, check_every=0.1) as ha:
            await backfill_history(
                ha,
                None,  # type: ignore[arg-type] # nothing is written
                end - timedelta(days=10),
                end,
                entity_ids=["sensor.a"],
                exclude=(),
            )
    assert kinds(fake).count(history) == 1


# ---- the live stream -------------------------------------------------------------------


class NoLakeStream(StateStream):
    """The connection of the stream without a lake: nothing to catch up from."""

    async def _catch_up(self, ha: HAClient) -> None:
        return None


def no_lake() -> Any:
    raise AssertionError("the lake was opened")


def stream_for(url: str, tmp_path: Path, **kwargs: Any) -> NoLakeStream:
    settings = StreamSettings(
        reconnect_min=0.05,
        reconnect_max=0.1,
        paused_poll=0.05,
        account_check=0.2,
        heartbeat_file=tmp_path / "heartbeat",
    )
    return NoLakeStream(url, VALID_TOKEN, no_lake, settings, **kwargs)


async def until(condition: Callable[[], object]) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.02)


async def test_stream_pauses_on_an_admin_account_until_the_token_changes(
    fake_ha: tuple[FakeHA, str], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """D2: nothing is read with the administrator's token; the process stays healthy
    and takes over a new token of the admin GUI without a restart."""
    fake, url = fake_ha
    fake.results["auth/current_user"] = ADMIN
    resolved = 0

    def resolve() -> tuple[str, str]:
        nonlocal resolved
        resolved += 1
        return url, VALID_TOKEN

    stream = stream_for(url, tmp_path, resolve=resolve)
    task = asyncio.create_task(stream.run())
    await until(lambda: resolved >= 3)
    assert set(kinds(fake)) == {"auth/current_user"}
    assert (tmp_path / "heartbeat").exists()
    assert "is an administrator of Home Assistant" in caplog.text
    fake.results["auth/current_user"] = PLAIN
    await until(lambda: fake.subscriptions)
    stream.stop()
    await asyncio.wait_for(task, 5)


async def test_stream_ends_the_connection_of_an_account_promoted_meanwhile(
    fake_ha: tuple[FakeHA, str], tmp_path: Path
) -> None:
    """D4: the periodic check (here every 0.2 s instead of every hour)."""
    fake, url = fake_ha
    stream = stream_for(url, tmp_path)
    task = asyncio.create_task(stream.run())
    await until(lambda: fake.subscriptions)
    fake.results["auth/current_user"] = ADMIN
    await until(lambda: not fake.subscriptions and not fake.connections)
    seen = len(fake.received)
    await until(lambda: len(fake.received) > seen + 1)
    assert set(kinds(fake)[seen:]) == {"auth/current_user"}
    stream.stop()
    await asyncio.wait_for(task, 5)


async def test_an_interrupted_catch_up_stores_no_live_states(
    fake_ha: tuple[FakeHA, str], tmp_path: Path
) -> None:
    """The refusal can now end a catch-up. A live state stored then would become the
    newest one and hide the rest of the gap from the next catch-up; the lake is not
    opened at all here."""
    fake, url = fake_ha
    caught_up = 0

    class Interrupted(NoLakeStream):
        async def _catch_up(self, ha: HAClient) -> None:
            nonlocal caught_up
            caught_up += 1
            if caught_up > 1:
                return
            new = {
                "entity_id": "sensor.a",
                "state": "1",
                "attributes": {},
                "last_changed": "2026-12-01T00:00:00+00:00",
                "last_updated": "2026-12-01T00:00:00+00:00",
            }
            await fake.fire("state_changed", {"new_state": new})
            await until(lambda: self._buffer)
            fake.results["auth/current_user"] = ADMIN
            await asyncio.sleep(0.15)
            await ha.get_states()

    settings = StreamSettings(paused_poll=0.05, account_check=0.1)
    stream = Interrupted(url, VALID_TOKEN, no_lake, settings)
    with pytest.raises(DataAccountAdminError):
        await stream.run_once()
    assert stream._buffer == []
    assert "get_states" not in kinds(fake)


async def test_states_received_before_the_refusal_are_not_stored(
    fake_ha: tuple[FakeHA, str], tmp_path: Path
) -> None:
    """A state that arrived between the promotion and the next check is still in the
    buffer when the stream is refused; the lake is not opened for it."""
    fake, url = fake_ha
    stream = stream_for(url, tmp_path)
    task = asyncio.create_task(stream.run_once())
    await until(lambda: fake.subscriptions)
    fake.results["auth/current_user"] = ADMIN
    at = "2026-12-01T00:00:00+00:00"
    new = {"entity_id": "sensor.a", "state": "1", "attributes": {}}
    await fake.fire("state_changed", {"new_state": {**new, "last_changed": at, "last_updated": at}})
    await until(lambda: stream._buffer or task.done())
    assert not task.done()
    with pytest.raises(DataAccountAdminError):
        await asyncio.wait_for(task, 5)
    assert stream._buffer == []


async def test_stream_retries_after_a_failed_check(
    fake_ha: tuple[FakeHA, str], tmp_path: Path
) -> None:
    fake, url = fake_ha
    fake.errors["auth/current_user"] = ("unknown_error", "boom")
    stream = stream_for(url, tmp_path)
    task = asyncio.create_task(stream.run())
    await until(lambda: len(fake.received) >= 2)
    assert set(kinds(fake)) == {"auth/current_user"}
    fake.errors.clear()
    await until(lambda: fake.subscriptions)
    stream.stop()
    await asyncio.wait_for(task, 5)


# ---- every connection with the data token is checked ------------------------------------

#: Functions of the runtime code that open an unchecked connection, and why they may.
UNCHECKED = {
    # The checked connection itself.
    ("packages/hacore/src/hacore/data_account.py", "data_connection"),
    # The token of the person who signs in (ADR 081, 084, 126 D), never the data token.
    ("services/mcp-server/src/xomtra_mcp/ha_auth.py", "delete_ha_session"),
    ("services/mcp-server/src/xomtra_mcp/ha_auth.py", "fetch_current_user"),
    # The sign-in's token by default; with the data token through ``open_with``.
    ("services/mcp-server/src/xomtra_mcp/ha_auth.py", "list_ha_users"),
}


def test_unchecked_connections_are_pinned() -> None:
    """Precondition R6 of the review of #261: a new use of ``HAClient`` outside the list
    fails here; with the data token it must be :func:`data_connection`."""
    found = set()
    sources = [*REPO.glob("packages/*/src/**/*.py"), *REPO.glob("services/*/src/**/*.py")]
    assert len(sources) > 50
    for path in sources:
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for call in ast.walk(node):
                if isinstance(call, ast.Call) and any(
                    (isinstance(n, ast.Name) and n.id == "HAClient")
                    or (isinstance(n, ast.Attribute) and n.attr == "HAClient")
                    for n in ast.walk(call.func)
                ):
                    found.add((path.relative_to(REPO).as_posix(), node.name))
    assert found == UNCHECKED


def test_refusals_are_home_assistant_errors() -> None:
    """Callers that handle an unreachable Home Assistant handle a refusal too."""
    assert issubclass(DataAccountAdminError, DataAccountError)
    assert issubclass(DataAccountUnknownError, DataAccountError)
