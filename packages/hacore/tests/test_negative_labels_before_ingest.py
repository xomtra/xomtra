"""Independent negative tests: nothing of an entity labelled ``xomtra_no_ingest`` is stored
while its label is not known (live stream, catch-up, backfill, statistics).

Written by another session than the change (ADR 104). They break the reading of the
labels in every way Home Assistant can and look at what reached the lake.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import duckdb
import pytest

from hacore import bronze, ingest
from hacore.client import HAClient
from hacore.errors import HAError
from hacore.exclusions import ExclusionLabels
from hacore.history import StateRow
from hacore.stream import StateStream, StreamSettings
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA

ENTITIES = "config/entity_registry/list"
DEVICES = "config/device_registry/list"
HISTORY = "history/history_during_period"
LABEL = "xomtra_no_ingest"


async def until(condition: Callable[[], object]) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.02)


def settings(**kwargs: Any) -> StreamSettings:
    values: dict[str, Any] = {
        "flush_interval": 0.05,
        "reconnect_min": 0.05,
        "reconnect_max": 0.1,
        "exclusions_refresh": 0.1,
        **kwargs,
    }
    return StreamSettings(**values)


@asynccontextmanager
async def running(stream: StateStream) -> AsyncIterator[asyncio.Task[None]]:
    task = asyncio.create_task(stream.run())
    try:
        yield task
    finally:
        stream.stop()
        await asyncio.wait_for(task, 5)


def event(entity_id: str, value: str) -> dict[str, Any]:
    now = datetime.now(UTC).isoformat()
    new = {"entity_id": entity_id, "state": value, "last_changed": now, "last_updated": now}
    return {"new_state": new}


def stored(lake: duckdb.DuckDBPyConnection) -> set[str]:
    rows = lake.cursor().execute("SELECT DISTINCT entity_id FROM lake.bronze.ha_states")
    return {r[0] for r in rows.fetchall()}


def store_before(lake: duckdb.DuckDBPyConnection, age: timedelta) -> None:
    at = (datetime.now(UTC) - age).isoformat()
    obj = {"entity_id": "sensor.a", "state": "0", "last_changed": at, "last_updated": at}
    bronze.write_states(lake, [StateRow.from_state_object(obj)], source="ha_live")


def label_on_a_device(fake: FakeHA) -> None:
    fake.results[ENTITIES] = [
        {"entity_id": "sensor.a"},
        {"entity_id": "sensor.secret", "device_id": "d1", "labels": []},
    ]
    fake.results[DEVICES] = [{"id": "d1", "labels": [LABEL]}]
    fake.results["get_states"] = [{"entity_id": "sensor.a"}, {"entity_id": "sensor.secret"}]


@pytest.mark.parametrize("answer", ["error", None, {}, "", {"entities": []}])
async def test_the_devices_alone_fail(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection, answer: Any
) -> None:
    """The label is on the device: the entity registry alone looks as if nothing were
    labelled. No live state, no history; after the recovery only the allowed entity."""
    fake, url = fake_ha
    label_on_a_device(fake)
    store_before(lake, timedelta(hours=1))
    good = fake.results[DEVICES]
    asked = 0

    def devices(_msg: dict[str, Any]) -> Any:
        nonlocal asked
        asked += 1
        stream._on_event({"data": event("sensor.secret", "x")})
        return answer if broken else good

    broken = True
    if answer == "error":
        fake.errors[DEVICES] = ("unknown_error", "not now")
    else:
        fake.handlers[DEVICES] = devices
    stream = StateStream(url, VALID_TOKEN, lake.cursor, settings())
    async with running(stream):
        await until(lambda: [m["type"] for m in fake.received].count(DEVICES) >= 3)
        assert HISTORY not in {m["type"] for m in fake.received}
        assert not stream._labels_read
        broken = False
        fake.errors.clear()
        await until(lambda: stream._caught_up and fake.subscriptions)
        await fake.fire("state_changed", event("sensor.secret", "y"))
        await fake.fire("state_changed", event("sensor.b", "1"))
        await until(lambda: "sensor.b" in stored(lake))
    assert stored(lake) == {"sensor.a", "sensor.b"}
    history = [m for m in fake.received if m["type"] == HISTORY]
    assert history
    assert all("sensor.secret" not in m["entity_ids"] for m in history)


async def test_stopped_while_the_labels_are_read(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both last writes (of the connection and of the stream) keep the rule."""
    fake, url = fake_ha
    label_on_a_device(fake)
    reply = fake.reply
    monkeypatch.setattr(fake, "reply", lambda m: [] if m["type"] == ENTITIES else reply(m))
    stream = StateStream(url, VALID_TOKEN, lake.cursor, settings())
    async with running(stream):
        await until(lambda: any(m["type"] == ENTITIES for m in fake.received))
        await fake.fire("state_changed", event("sensor.secret", "x"))
        await until(lambda: stream._buffer)
        stream.stop()
        await fake.drop_connections()
    assert stored(lake) == set()


async def test_rows_kept_after_a_failed_write_obey_the_labels_of_the_next_connection(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write fails, the rows stay in the buffer, the entity is labelled before the
    stream is connected again."""
    fake, url = fake_ha
    label_on_a_device(fake)
    fake.results[DEVICES] = [{"id": "d1", "labels": []}]
    write = bronze.write_states
    failed = 0

    def failing(*args: Any, **kwargs: Any) -> Any:
        nonlocal failed
        if failed < 2:  # the write and its repeat when the connection ends
            failed += 1
            fake.results[DEVICES] = [{"id": "d1", "labels": [LABEL]}]
            raise duckdb.Error("no space")
        return write(*args, **kwargs)

    stream = StateStream(url, VALID_TOKEN, lake.cursor, settings(exclusions_refresh=60.0))
    async with running(stream):
        await until(lambda: stream._caught_up and fake.subscriptions)
        monkeypatch.setattr(bronze, "write_states", failing)
        await fake.fire("state_changed", event("sensor.secret", "x"))
        await until(lambda: failed == 2)
        await until(lambda: "sensor.secret" in stream._exclude and stream._caught_up)
        await fake.fire("state_changed", event("sensor.a", "1"))
        await until(lambda: "sensor.a" in stored(lake))
    assert stored(lake) == {"sensor.a"}


async def test_renamed_while_disconnected(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection
) -> None:
    """The exclusion list of the last connection knows only the old name."""
    fake, url = fake_ha
    label_on_a_device(fake)
    stream = StateStream(url, VALID_TOKEN, lake.cursor, settings(exclusions_refresh=60.0))
    async with running(stream):
        await until(lambda: stream._caught_up and fake.subscriptions)
        fake.results[ENTITIES][1]["entity_id"] = "sensor.renamed"
        await fake.drop_connections()
        await until(lambda: "sensor.renamed" in stream._exclude and fake.subscriptions)
        await fake.fire("state_changed", event("sensor.renamed", "x"))
        await fake.fire("state_changed", event("sensor.a", "1"))
        await until(lambda: "sensor.a" in stored(lake))
    assert stored(lake) == {"sensor.a"}


async def test_labelled_while_disconnected_and_the_next_connection_breaks_too(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The labels of the first connection do not open the second one."""
    fake, url = fake_ha
    label_on_a_device(fake)
    labelled = fake.results[DEVICES]
    fake.results[DEVICES] = [{"id": "d1", "labels": []}]
    stream = StateStream(url, VALID_TOKEN, lake.cursor, settings(exclusions_refresh=60.0))
    async with running(stream):
        await until(lambda: stream._caught_up and fake.subscriptions)
        fake.results[DEVICES] = labelled
        reply = fake.reply
        monkeypatch.setattr(fake, "reply", lambda m: [] if m["type"] == DEVICES else reply(m))
        seen = len(fake.received)
        await fake.drop_connections()
        await until(lambda: any(m["type"] == DEVICES for m in fake.received[seen:]))
        await fake.fire("state_changed", event("sensor.secret", "x"))
        await until(lambda: stream._buffer)
        await fake.drop_connections()
        await until(lambda: not stream._buffer)
    assert stored(lake) == set()


async def test_an_own_label_name_counts(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection
) -> None:
    fake, url = fake_ha
    fake.results[ENTITIES] = [{"entity_id": "sensor.secret", "labels": ["private"]}]
    labels = ExclusionLabels(no_ingest="private")
    stream = StateStream(url, VALID_TOKEN, lake.cursor, settings(labels=labels))
    async with running(stream):
        await until(lambda: stream._caught_up and fake.subscriptions)
        await fake.fire("state_changed", event("sensor.secret", "x"))
        await fake.fire("state_changed", event("sensor.a", "1"))
        await until(lambda: "sensor.a" in stored(lake))
    assert stored(lake) == {"sensor.a"}


@pytest.mark.parametrize("registry", [ENTITIES, DEVICES])
@pytest.mark.parametrize("task", ["statistics", "backfill"])
async def test_the_jobs_read_nothing_without_the_labels(
    fake_ha: tuple[FakeHA, str], registry: str, task: str
) -> None:
    fake, url = fake_ha
    label_on_a_device(fake)
    fake.results[registry] = None
    now = datetime.now(UTC)
    async with HAClient(url, VALID_TOKEN) as ha:
        job = (
            ingest.sync_statistics(ha, None)  # type: ignore[arg-type]
            if task == "statistics"
            else ingest.backfill_history(ha, None, now - timedelta(hours=2), now)  # type: ignore[arg-type]
        )
        with pytest.raises(HAError):
            await job
    assert {m["type"] for m in fake.received} <= {ENTITIES, DEVICES}


async def test_a_label_added_during_the_catch_up_counts(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection
) -> None:
    fake, url = fake_ha
    label_on_a_device(fake)
    fake.results[DEVICES] = [{"id": "d1", "labels": []}]
    store_before(lake, timedelta(days=5))
    labelled_at: datetime | None = None
    late: list[str] = []

    def history(msg: dict[str, Any]) -> dict[str, Any]:
        nonlocal labelled_at
        if labelled_at is None:
            fake.results[DEVICES] = [{"id": "d1", "labels": [LABEL]}]
            labelled_at = datetime.now(UTC)
            time.sleep(0.3)  # three times the interval of the labels
            return {}
        if "sensor.secret" in msg["entity_ids"]:
            late.append(msg["start_time"])
            at = datetime.fromisoformat(msg["start_time"]) + timedelta(minutes=1)
            return {"sensor.secret": [{"s": "x", "a": {}, "lu": at.timestamp()}]}
        return {}

    fake.handlers[HISTORY] = history
    stream = StateStream(url, VALID_TOKEN, lake.cursor, settings())
    async with running(stream):
        await until(lambda: stream._caught_up)
        await fake.fire("state_changed", event("sensor.a", "1"))
        await until(lambda: "sensor.secret" in stream._exclude)
    assert late == [], f"{len(late)} history requests after the label"
    assert "sensor.secret" not in stored(lake)
