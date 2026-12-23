"""Independent negative tests of the refused data account (ADR 126 D, #388): connection
and live stream.

Written by another session than the change (ADR 104). They try to get a connection of an
administrator past the check, to let an account promoted later go on, and to lose a
plain account's data to a check that failed for another reason.
"""

from __future__ import annotations

import ast
import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Self

import duckdb
import pytest

from hacore import bronze, data_account
from hacore.client import DEFAULT_TIMEOUT, UNGUARDED, HAClient
from hacore.data_account import (
    DataAccountAdminError,
    DataAccountError,
    DataAccountUnknownError,
    data_connection,
    through_supervisor,
)
from hacore.history import StateRow
from hacore.stream import StateStream, StreamSettings
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA

REPO = Path(__file__).parents[3]
PLAIN = {"id": "x", "name": "xomtra", "is_admin": False, "is_owner": False}
ADMIN = {"id": "x", "name": "xomtra", "is_admin": True, "is_owner": False}
OWNER = {"id": "x", "name": "xomtra", "is_admin": False, "is_owner": True}
CHECK = "auth/current_user"


def kinds(fake: FakeHA) -> list[str]:
    return [m["type"] for m in fake.received]


async def until(condition: Callable[[], object]) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.02)


# ---- the connection --------------------------------------------------------------------


@pytest.mark.parametrize("flag", ["is_admin", "is_owner"])
@pytest.mark.parametrize("value", [0, 0.0, "", "false", "False", [], {}, None, 1, "true"])
async def test_only_a_json_false_is_no_privilege(
    fake_ha: tuple[FakeHA, str], flag: str, value: Any
) -> None:
    fake, url = fake_ha
    fake.results[CHECK] = {**PLAIN, flag: value}
    with pytest.raises(DataAccountAdminError):
        async with data_connection(url, VALID_TOKEN):
            pytest.fail("a connection with an unclear flag was handed out")
    assert kinds(fake) == [CHECK]


async def test_every_connection_asks_again(fake_ha: tuple[FakeHA, str]) -> None:
    """No verdict is remembered: neither a good one after a promotion nor a bad one
    after the account lost its rights."""
    fake, url = fake_ha
    seen = []
    for account in (PLAIN, ADMIN, PLAIN, OWNER, PLAIN):
        fake.results[CHECK] = account
        try:
            async with data_connection(url, VALID_TOKEN):
                seen.append(True)
        except DataAccountAdminError:
            seen.append(False)
    assert seen == [True, False, True, False, True]
    assert kinds(fake) == [CHECK] * 5


async def test_no_answer_hands_out_nothing(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, url = fake_ha

    class Opened(HAClient):
        """The short timeout is for the answer, not for opening the connection: on a busy
        machine that alone may take longer."""

        async def __aenter__(self) -> Self:
            short, self._timeout = self._timeout, DEFAULT_TIMEOUT
            await super().__aenter__()
            self._timeout = short
            return self

    monkeypatch.setattr(data_account, "HAClient", Opened)
    monkeypatch.setattr(fake, "reply", lambda _msg: [])  # an empty batch: never a result
    with pytest.raises(TimeoutError):
        async with data_connection(url, VALID_TOKEN, timeout=0.3):
            pytest.fail("a connection was handed out without an answer")
    await until(lambda: fake.received and not fake.connections)
    assert kinds(fake) == [CHECK]


async def test_an_answer_to_another_question_is_not_the_answer(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain user's reply under another id, then the real one: the real one counts."""
    fake, url = fake_ha

    def reply(msg: dict[str, Any]) -> Any:
        ok = {"type": "result", "success": True}
        return [
            {**ok, "id": msg["id"] + 1, "result": PLAIN},
            {**ok, "id": str(msg["id"]), "result": PLAIN},
            {**ok, "id": msg["id"], "result": ADMIN},
            {**ok, "id": msg["id"], "result": PLAIN},
        ]

    monkeypatch.setattr(fake, "reply", reply)
    with pytest.raises(DataAccountAdminError):
        async with data_connection(url, VALID_TOKEN):
            pytest.fail("the wrong answer was used")


async def test_the_error_of_home_assistant_is_not_repeated(
    fake_ha: tuple[FakeHA, str], caplog: pytest.LogCaptureFixture
) -> None:
    """A proxy may echo the request in its error: the refusal and the log do not."""
    fake, url = fake_ha
    fake.errors[CHECK] = ("unauthorized", f"bad token {VALID_TOKEN}")
    with caplog.at_level(logging.DEBUG), pytest.raises(DataAccountUnknownError) as refused:
        async with data_connection(url, VALID_TOKEN):
            pass
    assert VALID_TOKEN not in str(refused.value)
    logged = [r.getMessage() for r in caplog.records if not r.name.startswith("websockets")]
    assert VALID_TOKEN not in "\n".join(logged)


@pytest.mark.parametrize(
    "url",
    [
        "http://supervisor@ha.example/core",
        "http://supervisor:x@ha.example/core",
        "http://supervisor.ha.example/core",
        "http://ha.example#@supervisor/core",
        "http://ha.example?@supervisor/core",
        "http://ha.example/supervisor/core",
        "http://supervisor",
        "http://supervisor/",
        "http://supervisor/api/core",
        "http://supervisor/Core",
        "http://supervisor/core-x/",
    ],
)
def test_no_lookalike_of_the_supervisor_skips_the_check(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv("XOMTRA_EDITION", "lite")
    assert not through_supervisor(url)


async def test_the_add_on_connects_as_before(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole way of the add-on: the Supervisor's user is an administrator and is not
    asked about. The same address in the Docker edition is refused."""
    fake, url = fake_ha
    fake.results[CHECK] = {**ADMIN, "is_owner": True}
    asked: list[str] = []

    def supervisor(address: str, token: str, **kwargs: Any) -> HAClient:
        asked.append(address)
        return HAClient(url, token, **kwargs)

    monkeypatch.setattr(data_account, "HAClient", supervisor)
    monkeypatch.setenv("XOMTRA_EDITION", "lite")
    async with data_connection("http://supervisor/core", VALID_TOKEN) as ha:
        await ha.get_states()
    assert kinds(fake) == ["get_states"]
    monkeypatch.delenv("XOMTRA_EDITION")
    with pytest.raises(DataAccountAdminError):
        async with data_connection("http://supervisor/core", VALID_TOKEN):
            pytest.fail("the address alone skipped the check")
    assert asked == ["http://supervisor/core"] * 2


# ---- a connection that lasts longer than the interval (findings N388-2) ----------------


@pytest.mark.parametrize("later", [ADMIN, OWNER, None], ids=["admin", "owner", "unclear"])
async def test_no_command_gets_past_a_later_refusal(
    fake_ha: tuple[FakeHA, str], later: Any
) -> None:
    """Whatever the client can send, also a new subscription; and once the account is
    plain again the same connection may go on."""
    fake, url = fake_ha
    async with data_connection(url, VALID_TOKEN, check_every=0.05) as ha:
        fake.results[CHECK] = later
        await asyncio.sleep(0.1)
        for command in (
            ha.get_states,
            ha.get_config,
            ha.ping,
            lambda: ha.send_command("history/history_during_period"),
            lambda: ha.subscribe_events(lambda _event: None, "state_changed"),
        ):
            with pytest.raises(DataAccountError):
                await command()
        assert set(kinds(fake)) == {CHECK}
        assert not fake.subscriptions
        fake.results[CHECK] = PLAIN
        await ha.get_states()
    assert kinds(fake)[-1] == "get_states"


async def test_a_long_connection_of_the_add_on_is_never_asked(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, url = fake_ha
    fake.results[CHECK] = ADMIN
    monkeypatch.setattr(data_account, "HAClient", lambda _url, *a, **kw: HAClient(url, *a, **kw))
    monkeypatch.setenv("XOMTRA_EDITION", "lite")
    async with data_connection("http://supervisor/core", VALID_TOKEN, check_every=0.0) as ha:
        await ha.get_states()
        await ha.ping()
        await ha.check()
    assert kinds(fake) == ["get_states", "ping"]


def test_the_later_check_cannot_be_switched_off() -> None:
    """Only the two commands that read nothing of the house are sent without it, and only
    ``data_connection`` sets it."""
    assert {CHECK, "unsubscribe_events"} == UNGUARDED
    setters = [
        (name, node.lineno)
        for name, tree in _sources()
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr in {"guard", "check_every", "_every"}
        and isinstance(node.ctx, ast.Store)
        and name != "packages/hacore/src/hacore/client.py"
    ]
    assert {name for name, _ in setters} == {"packages/hacore/src/hacore/data_account.py"}


# ---- the live stream -------------------------------------------------------------------


def settings(**kwargs: Any) -> StreamSettings:
    values: dict[str, Any] = {
        "flush_interval": 0.05,
        "reconnect_min": 0.05,
        "reconnect_max": 0.1,
        "paused_poll": 0.05,
        "account_check": 0.1,
        **kwargs,
    }
    return StreamSettings(**values)


@asynccontextmanager
async def running(stream: StateStream) -> AsyncIterator[asyncio.Task[None]]:
    """Stops the stream also after a failed assertion: a stream that goes on
    reconnecting would keep the fake Home Assistant from closing."""
    task = asyncio.create_task(stream.run())
    try:
        yield task
    finally:
        stream.stop()
        await asyncio.wait_for(task, 5)


def state(entity_id: str, value: str, at: datetime) -> dict[str, Any]:
    return {
        "entity_id": entity_id,
        "state": value,
        "attributes": {},
        "last_changed": at.isoformat(),
        "last_updated": at.isoformat(),
        "context": {"id": "c"},
    }


def stored(lake: duckdb.DuckDBPyConnection) -> set[str]:
    rows = lake.cursor().execute("SELECT state FROM lake.bronze.ha_states").fetchall()
    return {r[0] for r in rows}


class Gate:
    """An instance gate that must not be asked about an administrator's connection."""

    enabled = True

    def __init__(self) -> None:
        self.asked = 0

    def verify(self, *_: Any) -> Any:
        self.asked += 1
        raise AssertionError("the instance was checked with a refused connection")

    def may_write(self) -> bool:
        return True


async def test_a_refused_stream_touches_neither_instance_nor_lake(
    fake_ha: tuple[FakeHA, str],
) -> None:
    fake, url = fake_ha
    fake.results[CHECK] = OWNER
    gate = Gate()

    def no_lake() -> Any:
        raise AssertionError("the lake was opened")

    stream = StateStream(url, VALID_TOKEN, no_lake, settings(), gate=gate)  # type: ignore[arg-type]
    async with running(stream) as task:
        await until(lambda: len(fake.received) >= 3)
        assert not task.done()
    assert set(kinds(fake)) == {CHECK}
    assert gate.asked == 0


async def test_a_promoted_account_stores_nothing_and_the_gap_is_filled_later(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection
) -> None:
    """While refused, nothing of Home Assistant reaches the lake; with a plain account
    again the stream reads the states of the pause from the history."""
    fake, url = fake_ha
    start = datetime.now(UTC) - timedelta(minutes=30)
    first = StateRow.from_state_object(state("sensor.a", "before", start))
    bronze.write_states(lake, [first], source="test")
    fake.results["get_states"] = [{"entity_id": "sensor.a"}]
    fake.results["config/entity_registry/list"] = []
    in_pause = start + timedelta(minutes=10)
    fake.handlers["history/history_during_period"] = lambda msg: (
        {"sensor.a": [{"s": "in pause", "a": {}, "lu": in_pause.timestamp()}]}
        if datetime.fromisoformat(msg["start_time"]) <= in_pause
        else {}
    )
    fake.results[CHECK] = ADMIN
    stream = StateStream(url, VALID_TOKEN, lake.cursor, settings())
    async with running(stream):
        await until(lambda: len(fake.received) >= 3)
        await fake.fire("state_changed", {"new_state": state("sensor.a", "x", datetime.now(UTC))})
        assert stored(lake) == {"before"}
        assert set(kinds(fake)) == {CHECK}
        fake.results[CHECK] = PLAIN
        await until(lambda: "in pause" in stored(lake))
        await until(lambda: fake.subscriptions)
        # Promoted while running: the subscription ends and later events are not stored.
        fake.results[CHECK] = ADMIN
        await until(lambda: not fake.connections or not fake.subscriptions)
        seen = len(fake.received)
        await until(lambda: len(fake.received) >= seen + 2)
        await fake.fire(
            "state_changed", {"new_state": state("sensor.a", "late", datetime.now(UTC))}
        )
        await asyncio.sleep(0.2)
    assert stored(lake) == {"before", "in pause"}


async def test_promoted_during_a_catch_up_of_several_days(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection
) -> None:
    """N388-2 with the real catch-up: it stops at the next request, the live state that
    arrived meanwhile is not stored, and after a demotion the whole gap is filled."""
    fake, url = fake_ha
    start = datetime.now(UTC) - timedelta(days=5)
    in_gap = start + timedelta(days=3)
    first = StateRow.from_state_object(state("sensor.a", "before", start))
    bronze.write_states(lake, [first], source="test")
    fake.results["get_states"] = [{"entity_id": "sensor.a"}]
    fake.results["config/entity_registry/list"] = []
    reads: list[str] = []  # the answer of the check at every read of the history

    def history(msg: dict[str, Any]) -> dict[str, Any]:
        first_read = not reads
        reads.append("admin" if fake.results[CHECK] is ADMIN else "plain")
        if first_read:
            fake.results[CHECK] = ADMIN
            time.sleep(0.3)  # longer than account_check
        lower, upper = (datetime.fromisoformat(msg[k]) for k in ("start_time", "end_time"))
        if lower <= in_gap < upper:
            return {"sensor.a": [{"s": "in gap", "a": {}, "lu": in_gap.timestamp()}]}
        return {}

    fake.handlers["history/history_during_period"] = history
    stream = StateStream(url, VALID_TOKEN, lake.cursor, settings(account_check=0.2))
    now = datetime.now(UTC)
    async with running(stream):
        await until(lambda: fake.subscriptions)
        await fake.fire("state_changed", {"new_state": state("sensor.a", "live", now)})
        await until(lambda: reads)
        seen = len(fake.received)
        await until(lambda: len(fake.received) >= seen + 4)
        assert reads == ["plain"]
        assert stored(lake) == {"before"}
        fake.results[CHECK] = PLAIN
        await until(lambda: "in gap" in stored(lake))
    assert "admin" not in reads


async def test_a_failed_hourly_check_is_no_refusal_of_a_plain_account(
    fake_ha: tuple[FakeHA, str],
    lake: duckdb.DuckDBPyConnection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One failed check of a plain account: the stream reconnects at its normal pace (not
    the pause of a refused one), does not call the account an administrator and keeps
    what it received."""
    fake, url = fake_ha
    caplog.set_level(logging.INFO)
    fail_next = False
    after_failure = 0

    def account(_msg: dict[str, Any]) -> Any:
        nonlocal fail_next, after_failure
        if fail_next:
            fail_next = False
            return None
        after_failure += "could not be checked" in caplog.text
        return PLAIN

    fake.handlers[CHECK] = account
    fake.results["get_states"] = [{"entity_id": "sensor.a"}]
    fake.results["config/entity_registry/list"] = []
    stream = StateStream(
        url,
        VALID_TOKEN,
        lake.cursor,
        settings(paused_poll=60.0, flush_interval=60.0, account_check=0.1),
    )
    async with running(stream):
        # Only a check after the catch-up may fail, however slow the machine is.
        await until(lambda: "no catch-up" in caplog.text)
        await fake.fire(
            "state_changed", {"new_state": state("sensor.a", "kept", datetime.now(UTC))}
        )
        fail_next = True
        await until(lambda: after_failure and fake.subscriptions)
        await until(lambda: "kept" in stored(lake))
        assert "could not be checked" in caplog.text
        assert "is an administrator" not in caplog.text


# ---- no way around the check in the runtime code ----------------------------------------


def _sources() -> list[tuple[str, ast.Module]]:
    paths = [*REPO.glob("packages/*/src/**/*.py"), *REPO.glob("services/*/src/**/*.py")]
    assert len(paths) > 50
    return [(p.relative_to(REPO).as_posix(), ast.parse(p.read_text())) for p in paths]


def test_the_client_has_no_other_name_and_no_other_transport() -> None:
    """``test_unchecked_connections_are_pinned`` looks for calls of ``HAClient`` inside
    functions. An alias, a subclass, a call at module level or a WebSocket opened without
    the client would pass it; none of them may exist."""
    found = []
    for name, tree in _sources():
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom | ast.Import):
                for a in node.names:
                    if a.name.split(".")[-1] == "HAClient" and a.asname not in (None, "HAClient"):
                        found.append(f"{name}: HAClient as {a.asname}")
                module = getattr(node, "module", None) or node.names[0].name
                if (
                    module.startswith("websockets")
                    and module != "websockets.exceptions"
                    and name != "packages/hacore/src/hacore/client.py"
                ):
                    found.append(f"{name}: {module}")
            elif isinstance(node, ast.ClassDef):
                found += [f"{name}: {node.name}" for b in node.bases if "HAClient" in ast.dump(b)]
            elif (
                isinstance(node, ast.Assign | ast.AnnAssign | ast.Return)
                and isinstance(node.value, ast.Name)
                and node.value.id == "HAClient"
            ):
                found.append(f"{name}:{node.lineno}: HAClient under another name")
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                found += [
                    f"{name}:{node.lineno}: a call outside a function"
                    for c in ast.walk(node)
                    if isinstance(c, ast.Call) and "HAClient" in ast.dump(c.func)
                ]
    assert found == []


def test_the_user_list_is_read_unchecked_only_at_a_sign_in() -> None:
    """``list_ha_users`` connects without the check unless it is told how to connect."""
    unchecked = set()
    for name, tree in _sources():
        for func in ast.walk(tree):
            if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for c in ast.walk(func):
                if (
                    isinstance(c, ast.Call)
                    and "list_ha_users" in ast.dump(c.func)
                    and not any(
                        k.arg == "open_with"
                        and isinstance(k.value, ast.Name)
                        and k.value.id == "data_connection"
                        for k in c.keywords
                    )
                ):
                    unchecked.add((name, func.name))
    assert unchecked == {("services/mcp-server/src/xomtra_mcp/ha_auth.py", "exchange")}
