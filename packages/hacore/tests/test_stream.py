import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import duckdb
import pytest

from hacore import bronze
from hacore.ha_instance import Identity, InstanceGate, MemoryInstanceStore, fingerprint
from hacore.history import StateRow, iso_to_us
from hacore.stream import StateStream, StreamSettings
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA

FAST = StreamSettings(flush_interval=0.1, ping_interval=0.5, reconnect_min=0.05, reconnect_max=0.1)


def state_obj(entity_id: str, value: str, when: datetime) -> dict[str, Any]:
    ts = when.isoformat()
    return {
        "entity_id": entity_id,
        "state": value,
        "attributes": {},
        "last_changed": ts,
        "last_updated": ts,
        "context": {"id": "ctx"},
    }


async def wait_for(check: Callable[[], bool], timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.02)


def stored(lake: duckdb.DuckDBPyConnection) -> list[tuple[str, str, str]]:
    return lake.execute(
        "SELECT entity_id, state, source FROM lake.bronze.ha_states ORDER BY last_updated"
    ).fetchall()


async def test_catch_up_live_and_reconnect(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection
) -> None:
    fake, url = fake_ha
    now = datetime.now(UTC)
    old = now - timedelta(hours=1)
    gap = now - timedelta(minutes=30)
    bronze.write_states(
        lake,
        [StateRow("sensor.a", "1", None, iso_to_us(old.isoformat()), iso_to_us(old.isoformat()))],
        source="ha_live",
    )
    fake.results["get_states"] = [state_obj("sensor.a", "2", gap)]
    fake.results["config/entity_registry/list"] = [{"entity_id": "sensor.a"}]
    # The history API returns the stored state again (overlap) and the missed one.
    fake.handlers["history/history_during_period"] = lambda msg: {
        "sensor.a": [
            {"s": "1", "a": {}, "lu": old.timestamp()},
            {"s": "2", "a": {}, "lu": gap.timestamp()},
        ]
    }

    stream = StateStream(url, VALID_TOKEN, lake.cursor, FAST)
    task = asyncio.create_task(stream.run())
    await wait_for(lambda: len(stored(lake)) == 2)

    await wait_for(lambda: bool(fake.subscriptions))
    await fake.fire("state_changed", {"new_state": state_obj("sensor.a", "3", now)})
    await fake.fire("state_changed", {"new_state": None})  # removed entity: ignored
    await wait_for(lambda: len(stored(lake)) == 3)

    # Home Assistant restarts: the stream reconnects, catches up and continues.
    await fake.drop_connections()
    await wait_for(lambda: bool(fake.subscriptions))
    later = now + timedelta(seconds=1)
    await fake.fire("state_changed", {"new_state": state_obj("sensor.a", "4", later)})
    await wait_for(lambda: len(stored(lake)) == 4)

    stream.stop()
    await asyncio.wait_for(task, 5)
    assert bronze.gaps_since(lake, None) == []  # 1 h gap: covered by the silver lookback
    assert [(s, src) for _, s, src in stored(lake)] == [
        ("1", "ha_live"),
        ("2", "ha_history"),
        ("3", "ha_live"),
        ("4", "ha_live"),
    ]


async def test_no_catch_up_on_empty_lake(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection
) -> None:
    fake, url = fake_ha
    stream = StateStream(url, VALID_TOKEN, lake.cursor, FAST)
    task = asyncio.create_task(stream.run())
    await wait_for(lambda: bool(fake.subscriptions))
    await fake.fire("state_changed", {"new_state": state_obj("sensor.b", "x", datetime.now(UTC))})
    await wait_for(lambda: len(stored(lake)) == 1)
    stream.stop()
    await asyncio.wait_for(task, 5)
    assert not any(m["type"] == "history/history_during_period" for m in fake.received)


async def test_long_catch_up_records_gap(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection
) -> None:
    fake, url = fake_ha
    now = datetime.now(UTC)
    old = now - timedelta(hours=5)
    missed = now - timedelta(hours=4)
    bronze.write_states(
        lake,
        [StateRow("sensor.a", "1", None, iso_to_us(old.isoformat()), iso_to_us(old.isoformat()))],
        source="ha_live",
    )
    fake.results["get_states"] = [state_obj("sensor.a", "2", missed)]
    fake.results["config/entity_registry/list"] = [{"entity_id": "sensor.a"}]
    fake.handlers["history/history_during_period"] = lambda msg: {
        "sensor.a": [{"s": "2", "a": {}, "lu": missed.timestamp()}]
    }
    stream = StateStream(url, VALID_TOKEN, lake.cursor, FAST)
    task = asyncio.create_task(stream.run())
    await wait_for(lambda: bool(bronze.gaps_since(lake, None)))
    stream.stop()
    await asyncio.wait_for(task, 5)
    [(start, end, _)] = bronze.gaps_since(lake, None)
    assert start <= old
    assert end >= missed


async def test_labelled_entities_are_not_stored(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection
) -> None:
    fake, url = fake_ha
    now = datetime.now(UTC)
    old = now - timedelta(minutes=10)
    bronze.write_states(
        lake,
        [StateRow("sensor.a", "1", None, iso_to_us(old.isoformat()), iso_to_us(old.isoformat()))],
        source="ha_live",
    )
    fake.results["get_states"] = []
    fake.results["config/entity_registry/list"] = [
        {"entity_id": "sensor.a"},
        {"entity_id": "sensor.secret", "labels": ["xomtra_no_ingest"]},
    ]
    asked: set[str] = set()

    def history(msg: dict[str, Any]) -> dict[str, Any]:
        asked.update(msg["entity_ids"])
        return {"sensor.a": [{"s": "2", "a": {}, "lu": (old + timedelta(minutes=1)).timestamp()}]}

    fake.handlers["history/history_during_period"] = history
    stream = StateStream(url, VALID_TOKEN, lake.cursor, FAST)
    task = asyncio.create_task(stream.run())
    await wait_for(lambda: len(stored(lake)) == 2)  # catch-up done, labels known
    await fake.fire("state_changed", {"new_state": state_obj("sensor.secret", "x", now)})
    await fake.fire("state_changed", {"new_state": state_obj("sensor.a", "3", now)})
    await wait_for(lambda: len(stored(lake)) == 3)
    stream.stop()
    await asyncio.wait_for(task, 5)
    assert asked == {"sensor.a"}
    assert all(e == "sensor.a" for e, _, _ in stored(lake))


async def test_full_disk_pauses_the_stream(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection
) -> None:
    fake, url = fake_ha
    space = {"ok": False}
    settings = StreamSettings(
        flush_interval=0.1,
        ping_interval=0.5,
        reconnect_min=0.05,
        reconnect_max=0.1,
        can_write=lambda: space["ok"],
        paused_poll=0.05,
    )
    stream = StateStream(url, VALID_TOKEN, lake.cursor, settings)
    task = asyncio.create_task(stream.run())
    await asyncio.sleep(0.3)
    assert not fake.subscriptions  # paused before connecting

    space["ok"] = True
    await wait_for(lambda: bool(fake.subscriptions))
    await fake.fire("state_changed", {"new_state": state_obj("sensor.c", "1", datetime.now(UTC))})
    await wait_for(lambda: len(stored(lake)) == 1)

    space["ok"] = False
    await fake.fire("state_changed", {"new_state": state_obj("sensor.c", "2", datetime.now(UTC))})
    await wait_for(lambda: not fake.subscriptions)  # disconnected, nothing written
    assert len(stored(lake)) == 1

    stream.stop()
    await asyncio.wait_for(task, 5)


async def test_another_instance_writes_nothing_until_reset(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection
) -> None:
    """ADR 096: the stream checks the instance on connect and before every write."""
    fake, url = fake_ha
    fake.results.update(
        {
            "get_config": {"location_name": "Cabin"},
            "config/device_registry/list": [{"id": "dev-x"}],
            "config/entity_registry/list": [{"id": "ent-9"}],
            "config/label_registry/list": [],
        }
    )
    store = MemoryInstanceStore()
    store.bind(Identity(fingerprint(["dev-a"]), "Home"), None, "connect", "ingest")
    gate = InstanceGate(store, by="ingest", ttl=0)
    settings = StreamSettings(
        flush_interval=0.1,
        ping_interval=0.5,
        reconnect_min=0.05,
        reconnect_max=0.1,
        paused_poll=0.05,
    )
    resolved: list[int] = []

    def resolve() -> tuple[str, str]:
        resolved.append(1)
        return url, VALID_TOKEN

    stream = StateStream(url, VALID_TOKEN, lake.cursor, settings, gate=gate, resolve=resolve)
    task = asyncio.create_task(stream.run())
    await wait_for(lambda: len(store.conflicts) >= 1)
    assert not fake.subscriptions  # refused before subscribing
    assert stored(lake) == []

    # The data were reset to this instance in the admin GUI: the stream starts writing.
    store.bound = None
    store.bind(Identity(fingerprint(["dev-x"]), "Cabin"), url, "connect", "admin")
    await wait_for(lambda: bool(fake.subscriptions))
    await fake.fire("state_changed", {"new_state": state_obj("sensor.c", "1", datetime.now(UTC))})
    await wait_for(lambda: len(stored(lake)) == 1)

    # A reset starts: nothing more is written, the stream reconnects and waits.
    store.resetting = True
    await fake.fire("state_changed", {"new_state": state_obj("sensor.c", "2", datetime.now(UTC))})
    await wait_for(lambda: not fake.subscriptions)
    assert len(stored(lake)) == 1
    assert len(resolved) >= 2  # the connection is read again before every connect

    stream.stop()
    await asyncio.wait_for(task, 5)


# ---- interrupted catch-up -----------------------------------------------------------
# A gap counts as filled only when all of it was read, whatever ended the catch-up.

HISTORY = "history/history_during_period"


class Recorder:
    """The recorder of the fake Home Assistant. It answers the first ``answers`` history
    requests; while ``answers`` is not None, the next ones wait until the connection
    drops, as when Home Assistant goes away."""

    def __init__(
        self,
        fake: FakeHA,
        monkeypatch: pytest.MonkeyPatch,
        states: dict[str, list[tuple[str, datetime]]],
        answers: int | None = None,
    ) -> None:
        self.fake = fake
        self.answers = answers
        self.asked: list[tuple[datetime, datetime]] = []
        fake.results["get_states"] = [{"entity_id": e} for e in states]
        fake.results["config/entity_registry/list"] = []
        reply = fake.reply

        def history(msg: dict[str, Any]) -> Any:
            lower, upper = (datetime.fromisoformat(msg[k]) for k in ("start_time", "end_time"))
            self.asked.append((lower, upper))
            if self.answers is not None and len(self.asked) > self.answers:
                return []  # an empty batch of messages: no answer
            return reply(msg)

        monkeypatch.setattr(
            fake, "reply", lambda msg: history(msg) if msg["type"] == HISTORY else reply(msg)
        )
        fake.handlers[HISTORY] = lambda msg: {
            e: [
                {"s": value, "a": {}, "lu": at.timestamp()}
                for value, at in states[e]
                if datetime.fromisoformat(msg["start_time"])
                <= at
                < datetime.fromisoformat(msg["end_time"])
            ]
            for e in msg["entity_ids"]
        }

    async def interrupted(self) -> None:
        """Wait for the request that gets no answer."""
        await wait_for(lambda: self.answers is not None and len(self.asked) > self.answers)

    async def back(self) -> None:
        """The connection drops; Home Assistant answers everything from now on."""
        self.answers = None
        self.asked.clear()
        await self.fake.drop_connections()


def store(lake: duckdb.DuckDBPyConnection, value: str, at: datetime, source: str) -> None:
    bronze.write_states(
        lake, [StateRow.from_state_object(state_obj("sensor.a", value, at))], source=source
    )


def values(lake: duckdb.DuckDBPyConnection) -> set[str]:
    return {s for _, s, _ in stored(lake.cursor())}


async def finish(stream: StateStream, task: asyncio.Task[None]) -> None:
    stream.stop()
    await asyncio.wait_for(task, 5)


@pytest.mark.parametrize("restart", [False, True], ids=["reconnect", "restart"])
@pytest.mark.parametrize("live_event", [False, True], ids=["no-event", "live-event"])
async def test_interrupted_catch_up_is_finished_later(
    fake_ha: tuple[FakeHA, str],
    lake: duckdb.DuckDBPyConnection,
    monkeypatch: pytest.MonkeyPatch,
    live_event: bool,
    restart: bool,
) -> None:
    fake, url = fake_ha
    now = datetime.now(UTC)
    store(lake, "before", now - timedelta(days=2), "ha_live")
    states = {
        "sensor.a": [("early", now - timedelta(hours=40)), ("late", now - timedelta(hours=5))]
    }
    recorder = Recorder(fake, monkeypatch, states, answers=20)

    stream = StateStream(url, VALID_TOKEN, lake.cursor, FAST)
    task = asyncio.create_task(stream.run())
    await recorder.interrupted()
    if live_event:
        # An entity the recorder leaves out: only the event has its state.
        await fake.fire("state_changed", {"new_state": state_obj("sensor.live", "live", now)})
        await wait_for(lambda: bool(stream._buffer))
    if restart:
        stream.stop()
    await recorder.back()
    if restart:
        await asyncio.wait_for(task, 5)
        assert "late" not in values(lake)
        stream = StateStream(url, VALID_TOKEN, lake.cursor, FAST)
        task = asyncio.create_task(stream.run())
    await wait_for(lambda: "late" in values(lake))
    await wait_for(lambda: bool(bronze.gaps_since(lake.cursor(), None)))
    await finish(stream, task)

    assert values(lake) == {"before", "early", "late"} | ({"live"} if live_event else set())
    # Silver is restated for the whole gap, not only for what the last attempt read.
    [(start, end, _)] = bronze.gaps_since(lake, None)
    assert start <= now - timedelta(days=2)
    assert end >= now


async def test_catch_up_interrupted_between_entity_batches(
    fake_ha: tuple[FakeHA, str],
    lake: duckdb.DuckDBPyConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One hour is read in batches of 50 entities: the first batch alone moves the newest
    stored state to the end of the hour, although the second one is still missing."""
    fake, url = fake_ha
    now = datetime.now(UTC)
    store(lake, "before", now - timedelta(minutes=50), "ha_live")
    states = {f"sensor.n{i:02}": [(f"v{i}", now - timedelta(minutes=2))] for i in range(50)}
    states["sensor.z"] = [("second batch", now - timedelta(minutes=40))]
    recorder = Recorder(fake, monkeypatch, states, answers=1)

    stream = StateStream(url, VALID_TOKEN, lake.cursor, FAST)
    task = asyncio.create_task(stream.run())
    await recorder.interrupted()
    assert "v0" in values(lake)
    await recorder.back()
    try:
        await wait_for(lambda: "second batch" in values(lake))
    finally:
        await finish(stream, task)


async def test_resumed_catch_up_does_not_start_over(
    fake_ha: tuple[FakeHA, str],
    lake: duckdb.DuckDBPyConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, url = fake_ha
    now = datetime.now(UTC)
    store(lake, "before", now - timedelta(days=2), "ha_live")
    recorder = Recorder(
        fake, monkeypatch, {"sensor.a": [("late", now - timedelta(hours=1))]}, answers=40
    )
    stream = StateStream(url, VALID_TOKEN, lake.cursor, FAST)
    task = asyncio.create_task(stream.run())
    await recorder.interrupted()
    await recorder.back()
    await wait_for(lambda: "late" in values(lake))
    resumed_from = recorder.asked[0][0]
    assert resumed_from > now - timedelta(days=1)  # not from the start of the gap

    # The gap is filled: the next connection reads only what is new.
    await wait_for(lambda: bool(bronze.gaps_since(lake.cursor(), None)))
    await recorder.back()
    await wait_for(lambda: bool(recorder.asked))
    assert recorder.asked[0][0] > now - timedelta(minutes=10)
    await finish(stream, task)
    assert len(bronze.gaps_since(lake, None)) == 1


async def test_backfilled_states_do_not_hide_a_gap(
    fake_ha: tuple[FakeHA, str],
    lake: duckdb.DuckDBPyConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """States of a backfill are newer than the gap, as when it covered only a part."""
    fake, url = fake_ha
    now = datetime.now(UTC)
    store(lake, "before", now - timedelta(days=2), "ha_live")
    store(lake, "backfilled", now - timedelta(hours=1), "ha_history")
    Recorder(fake, monkeypatch, {"sensor.a": [("missed", now - timedelta(hours=20))]})
    stream = StateStream(url, VALID_TOKEN, lake.cursor, FAST)
    task = asyncio.create_task(stream.run())
    await wait_for(lambda: "missed" in values(lake))
    await finish(stream, task)
    assert ("sensor.a", "missed", "ha_history") in stored(lake)


async def test_catch_up_interrupted_after_a_good_connection(
    fake_ha: tuple[FakeHA, str],
    lake: duckdb.DuckDBPyConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A finished catch-up says nothing about the next one of the same process."""
    fake, url = fake_ha
    now = datetime.now(UTC)
    store(lake, "before", now - timedelta(minutes=20), "ha_live")
    recorder = Recorder(fake, monkeypatch, {"sensor.a": []})
    stream = StateStream(url, VALID_TOKEN, lake.cursor, FAST)
    task = asyncio.create_task(stream.run())
    await wait_for(lambda: stream._caught_up)

    recorder.answers = 0
    recorder.asked.clear()
    await fake.drop_connections()
    await recorder.interrupted()
    await fake.fire("state_changed", {"new_state": state_obj("sensor.a", "live", now)})
    await wait_for(lambda: bool(stream._buffer))
    await recorder.back()
    await wait_for(lambda: "live" in values(lake))
    await finish(stream, task)
    assert ("sensor.a", "live", "ha_catchup") in stored(lake)


async def test_live_states_are_stored_right_after_the_catch_up(
    fake_ha: tuple[FakeHA, str],
    lake: duckdb.DuckDBPyConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """They mark the gap as filled, so a restart does not read all of it again."""
    fake, url = fake_ha
    now = datetime.now(UTC)
    store(lake, "before", now - timedelta(minutes=20), "ha_live")
    Recorder(fake, monkeypatch, {"sensor.a": []})
    history = fake.handlers[HISTORY]
    stream = StateStream(url, VALID_TOKEN, lake.cursor, StreamSettings(flush_interval=3600))

    def event_meanwhile(msg: dict[str, Any]) -> Any:
        stream._on_event({"data": {"new_state": state_obj("sensor.a", "live", now)}})
        return history(msg)

    fake.handlers[HISTORY] = event_meanwhile
    task = asyncio.create_task(stream.run())
    try:
        await wait_for(lambda: "live" in values(lake))
    finally:
        await finish(stream, task)
    assert ("sensor.a", "live", "ha_live") in stored(lake)


@pytest.mark.parametrize("since", [timedelta(hours=5), timedelta(days=20)])
async def test_a_quiet_house_is_not_restated(
    fake_ha: tuple[FakeHA, str],
    lake: duckdb.DuckDBPyConnection,
    monkeypatch: pytest.MonkeyPatch,
    since: timedelta,
) -> None:
    """Nothing changed for long: every restart reads the time again, silver stays."""
    fake, url = fake_ha
    store(lake, "before", datetime.now(UTC) - since, "ha_live")
    Recorder(fake, monkeypatch, {"sensor.a": []})
    stream = StateStream(url, VALID_TOKEN, lake.cursor, FAST)
    task = asyncio.create_task(stream.run())
    await wait_for(lambda: stream._caught_up)
    await finish(stream, task)
    assert bronze.gaps_since(lake, None) == []


async def test_rows_of_the_attempt_before_a_restart_are_restated(
    fake_ha: tuple[FakeHA, str],
    lake: duckdb.DuckDBPyConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The last attempt finds nothing new, yet silver has not seen the gap."""
    fake, url = fake_ha
    now = datetime.now(UTC)
    store(lake, "before", now - timedelta(days=2), "ha_live")
    states = {"sensor.a": [("early", now - timedelta(hours=40))]}
    recorder = Recorder(fake, monkeypatch, states, answers=20)
    stream = StateStream(url, VALID_TOKEN, lake.cursor, FAST)
    task = asyncio.create_task(stream.run())
    await recorder.interrupted()
    stream.stop()
    await recorder.back()
    await asyncio.wait_for(task, 5)
    assert values(lake) == {"before", "early"}

    stream = StateStream(url, VALID_TOKEN, lake.cursor, FAST)
    task = asyncio.create_task(stream.run())
    await wait_for(lambda: stream._caught_up)
    await finish(stream, task)
    [(start, _, _)] = bronze.gaps_since(lake, None)
    assert start <= now - timedelta(days=2)


async def test_a_newer_backfill_is_restated_until_the_first_live_state(
    fake_ha: tuple[FakeHA, str],
    lake: duckdb.DuckDBPyConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Accepted: rows of a backfill look like those of an attempt that broke off, so each
    restart restates silver again (same result) as long as no live state follows."""
    fake, url = fake_ha
    now = datetime.now(UTC)
    store(lake, "before", now - timedelta(days=2), "ha_live")
    store(lake, "backfilled", now - timedelta(hours=1), "ha_history")
    Recorder(fake, monkeypatch, {"sensor.a": []})

    async def restart() -> int:
        stream = StateStream(url, VALID_TOKEN, lake.cursor, FAST)
        task = asyncio.create_task(stream.run())
        await wait_for(lambda: stream._caught_up)
        await finish(stream, task)
        return len(bronze.gaps_since(lake, None))

    assert [await restart(), await restart()] == [1, 2]
    store(lake, "live", now, "ha_live")
    assert await restart() == 2


@pytest.mark.parametrize("why", ["disk", "instance"])
async def test_states_dropped_by_a_pause_are_read_again(
    fake_ha: tuple[FakeHA, str],
    lake: duckdb.DuckDBPyConnection,
    monkeypatch: pytest.MonkeyPatch,
    why: str,
) -> None:
    """A state that arrives while the stream disconnects does not hide the dropped ones."""
    fake, url = fake_ha
    now = datetime.now(UTC)
    store(lake, "before", now - timedelta(hours=1), "ha_live")
    states: dict[str, list[tuple[str, datetime]]] = {"sensor.a": []}
    Recorder(fake, monkeypatch, states)
    refuse = False

    def may_write() -> bool:
        nonlocal refuse
        refused, refuse = refuse, False
        return not refused

    settings = StreamSettings(
        flush_interval=0.05,
        reconnect_min=0.05,
        reconnect_max=0.1,
        paused_poll=0.05,
        catchup_overlap=timedelta(0),
        can_write=may_write if why == "disk" else None,
    )
    stream = StateStream(url, VALID_TOKEN, lake.cursor, settings)
    if why == "instance":

        async def verified(*_args: object) -> None:
            return None

        monkeypatch.setattr("hacore.stream.verify_connection", verified)
        stream._gate = SimpleNamespace(may_write=may_write)  # type: ignore[assignment]
    reply = fake.reply

    def late_event(msg: dict[str, Any]) -> Any:
        if msg["type"] == "unsubscribe_events" and len(states["sensor.a"]) == 1:
            at = datetime.now(UTC)
            states["sensor.a"].append(("late", at))
            stream._on_event({"data": {"new_state": state_obj("sensor.a", "late", at)}})
        return reply(msg)

    task = asyncio.create_task(stream.run())
    try:
        await wait_for(lambda: stream._caught_up)
        monkeypatch.setattr(fake, "reply", late_event)
        at = datetime.now(UTC)
        states["sensor.a"].append(("dropped", at))
        refuse = True
        stream._on_event({"data": {"new_state": state_obj("sensor.a", "dropped", at)}})
        await wait_for(lambda: {"dropped", "late"} <= values(lake))
    finally:
        await finish(stream, task)


# ---- the no-ingest labels are not known yet -----------------------------------------

REGISTRY = "config/entity_registry/list"


@pytest.mark.parametrize("answer", ["none", "null", "error"])
async def test_nothing_is_stored_before_the_labels_are_read(
    fake_ha: tuple[FakeHA, str],
    lake: duckdb.DuckDBPyConnection,
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
) -> None:
    """The connection ends before Home Assistant said which entities are left out."""
    fake, url = fake_ha
    now = datetime.now(UTC)
    reply = fake.reply
    broken = True
    refused = 0
    event = {"new_state": state_obj("sensor.secret", "x", now)}
    stream = StateStream(url, VALID_TOKEN, lake.cursor, FAST)

    def answers(msg: dict[str, Any]) -> Any:
        nonlocal refused
        if msg["type"] != REGISTRY or not broken:
            return reply(msg)
        stream._on_event({"data": event})
        refused += 1
        if answer == "none":
            return []  # an empty message: the command never gets a result
        if answer == "null":
            return {"id": msg["id"], "type": "result", "success": True, "result": None}
        error = {"code": "unknown_error", "message": "not now"}
        return {"id": msg["id"], "type": "result", "success": False, "error": error}

    monkeypatch.setattr(fake, "reply", answers)
    fake.results[REGISTRY] = [
        {"entity_id": "sensor.a"},
        {"entity_id": "sensor.secret", "labels": ["xomtra_no_ingest"]},
    ]
    task = asyncio.create_task(stream.run())
    try:
        await wait_for(lambda: refused > 0)
        broken = False
        if answer == "none":  # the other answers end the connection themselves
            await fake.drop_connections()
        await wait_for(lambda: stream._labels_read and bool(fake.subscriptions))
        await fake.fire("state_changed", event)
        await fake.fire("state_changed", {"new_state": state_obj("sensor.a", "1", now)})
        await wait_for(lambda: "1" in values(lake))
    finally:
        await finish(stream, task)
    assert values(lake) == {"1"}


async def test_the_labels_of_the_last_connection_do_not_count(
    fake_ha: tuple[FakeHA, str],
    lake: duckdb.DuckDBPyConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """They may be old: nothing gets through before this connection has read its own."""
    fake, url = fake_ha
    now = datetime.now(UTC)
    fake.results[REGISTRY] = [{"entity_id": "sensor.a"}]
    stream = StateStream(url, VALID_TOKEN, lake.cursor, FAST)
    task = asyncio.create_task(stream.run())
    try:
        await wait_for(lambda: stream._caught_up)
        reply = fake.reply
        monkeypatch.setattr(fake, "reply", lambda m: [] if m["type"] == REGISTRY else reply(m))
        seen = len(fake.received)
        await fake.drop_connections()
        await wait_for(lambda: any(m["type"] == REGISTRY for m in fake.received[seen:]))
        await fake.fire("state_changed", {"new_state": state_obj("sensor.a", "x", now)})
        await wait_for(lambda: bool(stream._buffer))
        await fake.drop_connections()
        await wait_for(lambda: not stream._buffer)
    finally:
        await finish(stream, task)
    assert values(lake) == set()


async def test_nothing_is_stored_when_reading_the_labels_again_fails(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection
) -> None:
    """The last write of the connection does not go by the old labels."""
    fake, url = fake_ha
    now = datetime.now(UTC)
    fake.results[REGISTRY] = [{"entity_id": "sensor.a"}]
    settings = StreamSettings(
        flush_interval=60, exclusions_refresh=0.5, reconnect_min=0.05, reconnect_max=0.1
    )
    stream = StateStream(url, VALID_TOKEN, lake.cursor, settings)
    task = asyncio.create_task(stream.run())
    try:
        await wait_for(lambda: stream._caught_up)
        fake.errors[REGISTRY] = ("unknown_error", "not now")
        await fake.fire("state_changed", {"new_state": state_obj("sensor.a", "x", now)})
        # The second reading after the error belongs to the next connection.
        seen = len(fake.received)
        await wait_for(
            lambda: sum(m["type"] == REGISTRY for m in fake.received[seen:]) >= 2,
        )
    finally:
        await finish(stream, task)
    assert values(lake) == set()


async def test_a_label_counts_from_the_next_reading(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection
) -> None:
    """The limit: a label added on a live connection counts once the labels are read
    again (``exclusions_refresh``, 5 minutes by default), not before."""
    assert StreamSettings().exclusions_refresh == 300
    fake, url = fake_ha
    now = datetime.now(UTC)
    fake.results[REGISTRY] = [{"entity_id": "sensor.a"}]
    stream = StateStream(url, VALID_TOKEN, lake.cursor, FAST)
    task = asyncio.create_task(stream.run())
    try:
        await wait_for(lambda: stream._caught_up)
        fake.results[REGISTRY] = [{"entity_id": "sensor.a", "labels": ["xomtra_no_ingest"]}]
        await fake.fire("state_changed", {"new_state": state_obj("sensor.a", "before", now)})
        await wait_for(lambda: "before" in values(lake))
        stream._labels_at -= 300
        await wait_for(lambda: "sensor.a" in stream._exclude)
        later = state_obj("sensor.a", "after", now + timedelta(seconds=1))
        await fake.fire("state_changed", {"new_state": later})
        await asyncio.sleep(0.3)
    finally:
        await finish(stream, task)
    assert values(lake) == {"before"}
