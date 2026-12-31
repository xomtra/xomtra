"""What ingest stores, from Home Assistant to silver, for one fixed stream of data.

Live events, the catch-up after a break, statistics and registries of a small invented
home go through the real client, stream and transformation. Every row of bronze and of
silver and the type of every column are compared with the recorded result
(:mod:`xomtra_testing.golden`), so moving this code cannot change stored data unnoticed.

SQLMesh builds only the last days, so the data are placed relative to today. The recorded
result has times as seconds after the start of the stream (``T0``).
"""

import asyncio
import math
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest

from hacore import bronze, ingest
from hacore.client import HAClient
from hacore.history import StateRow, iso_to_us
from hacore.lake import connect_local, install_extensions
from hacore.stream import StateStream, StreamSettings
from xomtra_ingest import transform
from xomtra_testing import golden
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA, running_fake_ha

EXT = os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR") or None
GOLDEN = Path(__file__).parent / "golden" / "data_writes.json"
T0 = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=3)
FAST = StreamSettings(flush_interval=0.05, ping_interval=5, max_catchup=timedelta(days=10))
BRONZE = (bronze.STATES, bronze.STATISTICS, bronze.REGISTRY, bronze.GAPS)
SILVER = ("states", "statistics", "entities", "registry_current", "statistics_meta")
# When something was written, and the end of a caught-up range: the time of the run.
RUN_TIMES = {"ingested_at", "fetched_at", "valid_from", "recorded_at", "range_end"}
TEMPERATURE = {
    "friendly_name": "Teplota obývák",
    "unit_of_measurement": "°C",
    "device_class": "temperature",
    "state_class": "measurement",
}
ENERGY = {
    "friendly_name": "Energy meter",
    "unit_of_measurement": "kWh",
    "device_class": "energy",
    "state_class": "total_increasing",
}


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def state(
    entity: str, value: str | None, seconds: float, changed: float | None = None, **attrs: Any
) -> dict[str, Any]:
    return {
        "entity_id": entity,
        "state": value,
        "attributes": attrs,
        "last_changed": at(seconds if changed is None else changed).isoformat(),
        "last_updated": at(seconds).isoformat(),
        "context": {"id": f"context-{seconds:g}"},
    }


# What the stream receives live. Not in the order of time, one event twice, one entity
# with the label for no ingest, one removed, one event that is not a state.
EVENTS: list[dict[str, Any]] = [
    {"new_state": state("sensor.temp", "21.5", 7200, **TEMPERATURE)},
    {"new_state": state("sensor.temp", "21.5", 7260, 7200, **TEMPERATURE)},
    {"new_state": state("sensor.temp", "unavailable", 7320.123456, **TEMPERATURE)},
    {"new_state": state("sensor.temp", "-3.25e1", 10800, **TEMPERATURE)},
    {"new_state": state("sensor.temp", "unknown", 9000, **TEMPERATURE)},
    {"new_state": state("binary_sensor.door", "on", 7201, friendly_name="Vstupní dveře")},
    {"new_state": state("binary_sensor.door", "on", 7201, friendly_name="Vstupní dveře")},
    {"new_state": state("binary_sensor.door", "off", 7300, nested={"a": [1, None, "é'\""]})},
    {"new_state": state("sensor.private", "1", 7400)},
    {"new_state": None, "old_state": state("sensor.gone", "1", 7000)},
    {"new_state": {"entity_id": "sensor.broken"}},
    {"new_state": state("climate.hall", "heat", 90000, temperature=21)},
]
# What Home Assistant recorded while the stream was away; the first row is stored already.
RECORDED = {
    "sensor.temp": [("19", 0), ("19.5", 1800), ("nan", 3600)],
    "binary_sensor.door": [("off", 600)],
    "sensor.private": [("2", 700)],
}


def first_registries(fake: FakeHA) -> None:
    fake.results |= {
        "config/floor_registry/list": [{"floor_id": "ground", "name": "Ground", "level": 0}],
        "config/label_registry/list": [{"label_id": "xomtra_no_ingest", "name": "No ingest"}],
        "config/area_registry/list": [
            {"area_id": "living", "name": "Obývák", "floor_id": "ground"},
            {"area_id": "hall", "name": "Hall", "floor_id": None},
        ],
        "config/device_registry/list": [
            {"id": "d1", "name": "Sensor", "name_by_user": "Čidlo", "manufacturer": "Acme",
             "model": "T1", "area_id": "living", "labels": ["battery"]},
            {"id": "d2", "name": "Door contact", "area_id": "living", "labels": []},
        ],
        "config/entity_registry/list": [
            {"id": "e1", "entity_id": "sensor.temp", "platform": "mqtt", "device_id": "d1",
             "labels": ["climate", "battery"], "original_name": "Temperature"},
            {"id": "e2", "entity_id": "binary_sensor.door", "platform": "zha", "device_id": "d2",
             "area_id": "living", "name": "Front door", "labels": [],
             "entity_category": "diagnostic", "hidden_by": "user"},
            {"id": "e3", "entity_id": "sensor.private", "platform": "mqtt",
             "labels": ["xomtra_no_ingest"]},
            {"id": "e4", "entity_id": "sensor.energy", "platform": "mqtt", "labels": [],
             "disabled_by": "user"},
        ],
        "recorder/list_statistic_ids": [
            {"statistic_id": "sensor.temp", "source": "recorder", "name": None, "has_mean": True,
             "has_sum": False, "mean_type": 1, "statistics_unit_of_measurement": "°C",
             "unit_class": "temperature"},
            {"statistic_id": "sensor.energy", "source": "recorder", "name": "Energy",
             "has_mean": False, "has_sum": True, "mean_type": 0,
             "statistics_unit_of_measurement": "kWh", "unit_class": "energy"},
        ],
        "get_states": [
            state("sensor.temp", "21.5", 7200, **TEMPERATURE),
            state("sensor.energy", "102.5", 7200, **ENERGY),
            state("climate.hall", "heat", 7200, friendly_name="Hall heating"),
        ],
    }  # fmt: skip


def later_registries(fake: FakeHA) -> None:
    """A room renamed, a door moved to another room, an entity removed, one untouched."""
    results = fake.results
    results["config/area_registry/list"][0] = {
        "area_id": "living", "name": "Living room", "floor_id": "ground"
    }  # fmt: skip
    door = results["config/entity_registry/list"][1]
    results["config/entity_registry/list"][1] = {**door, "area_id": "hall"}
    del results["config/entity_registry/list"][3]


def statistics(correction: float) -> Callable[[dict[str, Any]], Any]:
    """Three hours of statistics. ``correction``: another value for hours stored before."""

    def answer(msg: dict[str, Any]) -> dict[str, Any]:
        step = 300 if msg["period"] == "5minute" else 3600
        lower, upper = (iso_to_us(msg[k]) / 1e6 for k in ("start_time", "end_time"))
        out: dict[str, Any] = {}
        for i in range(3 * 3600 // step):
            start = at(i * step).timestamp()
            if not lower <= start < upper:
                continue
            span = {"start": start * 1000, "end": (start + step) * 1000}
            mean = 20 + i / 4 + correction
            out.setdefault("sensor.temp", []).append(
                {**span, "mean": mean, "min": mean - 0.5, "max": mean + 0.5}
            )
            out.setdefault("sensor.energy", []).append(
                {**span, "state": 100 + i, "sum": i * 1.5, "last_reset": at(0).timestamp() * 1000}
            )
        return {k: v for k, v in out.items() if k in msg["statistic_ids"]}

    return answer


def history(msg: dict[str, Any]) -> dict[str, Any]:
    lower, upper = (iso_to_us(msg[k]) / 1e6 for k in ("start_time", "end_time"))
    return {
        entity: rows
        for entity in msg["entity_ids"]
        if (
            rows := [
                {"s": s, "a": {"friendly_name": entity}, "lu": at(t).timestamp()}
                for s, t in RECORDED.get(entity, [])
                if lower <= at(t).timestamp() < upper
            ]
        )
    }


async def write_everything(fake: FakeHA, url: str, connect: Callable[[], Any]) -> None:
    con = connect()
    bronze.ensure_schema(con)
    # Stored live before the break.
    before = StateRow.from_state_object(state("sensor.temp", "19", 0, **TEMPERATURE))
    bronze.write_states(con, [before], source="ha_live")
    first_registries(fake)
    fake.handlers["history/history_during_period"] = history
    fake.handlers["recorder/statistics_during_period"] = statistics(0)
    async with HAClient(url, VALID_TOKEN) as ha:
        await ingest.sync_registries(ha, con)
        await ingest.sync_statistics(ha, con, start=T0, end=at(7200))

    stream = StateStream(url, VALID_TOKEN, connect, FAST)
    task = asyncio.create_task(stream.run())
    async with asyncio.timeout(60):
        while not con.execute(f"SELECT 1 FROM {bronze.table(bronze.GAPS)}").fetchall():
            assert not task.done()
            await asyncio.sleep(0.05)
        for data in EVENTS:
            await fake.fire("state_changed", data)
        last = "SELECT 1 FROM lake.bronze.ha_states WHERE entity_id = 'climate.hall'"
        while not con.execute(last).fetchall():
            assert not task.done()
            await asyncio.sleep(0.05)
        stream.stop()
        await task

    later_registries(fake)
    fake.handlers["recorder/statistics_during_period"] = statistics(5)
    async with HAClient(url, VALID_TOKEN) as ha:
        await ingest.sync_registries(ha, con)
        await ingest.sync_statistics(ha, con, end=at(10800))  # from what is stored on
        await ingest.sync_registries(ha, con)  # nothing changed: nothing written
    con.close()


def plain(value: Any) -> Any:
    if isinstance(value, datetime):
        return {"seconds": (value - T0).total_seconds()}
    if isinstance(value, float) and math.isnan(value):
        return "NaN"
    return value


def dump(con: duckdb.DuckDBPyConnection, table: str) -> dict[str, Any]:
    cur = con.execute(f"SELECT * FROM lake.{table}")
    names = [d[0] for d in cur.description or []]
    rows = []
    for values in cur.fetchall():
        row = dict(zip(names, values, strict=True))
        for name in RUN_TIMES & row.keys():
            assert row[name] is not None, f"{table}.{name}"
            row[name] = "time of the run"
        rows.append({name: plain(value) for name, value in row.items()})
    types = con.execute(f"DESCRIBE lake.{table}").fetchall()
    return {"columns": {t[0]: t[1] for t in types}, "rows": sorted(rows, key=golden.dumps)}


@pytest.fixture(scope="module")
def results(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    install_extensions(EXT)
    base = tmp_path_factory.mktemp("lake")
    catalog, data = str(base / "c.ducklake"), str(base / "data") + "/"

    def connect() -> duckdb.DuckDBPyConnection:
        return connect_local(catalog, data, extension_dir=EXT)

    async def write() -> None:
        root = connect()  # one DuckDB instance for both writers, as in the worker
        async with running_fake_ha() as (fake, url):

            def cursor() -> duckdb.DuckDBPyConnection:
                con = root.cursor()
                con.execute("SET TimeZone = 'UTC'")  # as lake.connect does, not inherited
                return con

            await write_everything(fake, url, cursor)
        root.close()

    asyncio.run(write())
    config = transform.local_config(catalog, data, str(base / "state.db"), EXT)
    transform.apply_and_run(config)
    con = connect()
    out = {f"bronze.{t}": dump(con, f"bronze.{t}") for t in BRONZE}
    out |= {f"silver.{t}": dump(con, f"silver.{t}") for t in SILVER}
    con.close()
    transform.restate(T0, at(86400 * 2), config)
    con = connect()
    out["after restate"] = {f"silver.{t}": dump(con, f"silver.{t}") for t in SILVER}
    con.close()
    return out


def test_stored_data_are_the_recorded_ones(results: dict[str, Any]) -> None:
    golden.check(GOLDEN, {k: v for k, v in results.items() if k != "after restate"})


def test_a_restate_stores_the_same_again(results: dict[str, Any]) -> None:
    assert results["after restate"] == {k: v for k, v in results.items() if k.startswith("silver.")}


def test_the_stream_covers_what_it_says(results: dict[str, Any]) -> None:
    """Without these rows the comparison would pass and check nothing."""
    states = results["bronze.ha_states"]["rows"]
    assert {r["source"] for r in states} == {"ha_live", "ha_history"}
    assert "sensor.private" not in {r["entity_id"] for r in states}
    assert len(results["bronze.ingest_gaps"]["rows"]) == 1
    assert any(r["removed"] for r in results["bronze.ha_registry"]["rows"])
    assert {r["period"] for r in results["silver.statistics"]["rows"]} == {"5minute", "hour"}
    assert all(results[name]["rows"] for name in results if name != "after restate")
