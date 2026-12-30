from datetime import UTC, datetime, timedelta
from typing import Any

import duckdb
import pytest

from hacore import HAClient, bronze, ingest
from hacore.errors import HACommandError
from hacore.history import Period
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA

NOW = datetime(2026, 3, 1, 12, tzinfo=UTC)


def setup_registries(fake: FakeHA) -> None:
    fake.results.update(
        {
            "config/floor_registry/list": [{"floor_id": "ground", "name": "Ground"}],
            "config/area_registry/list": [{"area_id": "kitchen", "name": "Kitchen"}],
            "config/label_registry/list": [],
            "config/device_registry/list": [{"id": "d1", "name": "Thermo", "area_id": "kitchen"}],
            "config/entity_registry/list": [
                {"id": "e1", "entity_id": "sensor.t", "device_id": "d1"}
            ],
            "recorder/list_statistic_ids": [
                {"statistic_id": "sensor.t", "display_unit_of_measurement": "°C"}
            ],
            "get_states": [
                {
                    "entity_id": "sensor.t",
                    "state": "21",
                    "attributes": {"unit_of_measurement": "°C", "state_class": "measurement"},
                    "last_changed": NOW.isoformat(),
                    "last_updated": NOW.isoformat(),
                }
            ],
        }
    )


async def test_sync_registries(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection
) -> None:
    fake, url = fake_ha
    setup_registries(fake)
    async with HAClient(url, VALID_TOKEN) as ha:
        first = await ingest.sync_registries(ha, lake)
        second = await ingest.sync_registries(ha, lake)
    assert first.written == {
        "floors": 1,
        "areas": 1,
        "labels": 0,
        "devices": 1,
        "entities": 1,
        "statistics_meta": 1,
        "entity_attributes": 1,
    }
    assert set(second.written.values()) == {0}
    row = lake.execute(
        "SELECT payload->>'state_class' FROM lake.bronze.ha_registry "
        "WHERE registry = 'entity_attributes'"
    ).fetchone()
    assert row == ("measurement",)


async def test_sync_statistics_resumes_from_watermark(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection
) -> None:
    fake, url = fake_ha
    setup_registries(fake)
    requests: list[dict[str, Any]] = []

    def stats(msg: dict[str, Any]) -> dict[str, Any]:
        requests.append(msg)
        start = datetime.fromisoformat(msg["start_time"])
        step = timedelta(minutes=5) if msg["period"] == "5minute" else timedelta(hours=1)
        first = start.replace(minute=0, second=0, microsecond=0) + step
        return {"sensor.t": [{"start": (first + i * step).timestamp() * 1000} for i in range(3)]}

    fake.handlers["recorder/statistics_during_period"] = stats
    async with HAClient(url, VALID_TOKEN) as ha:
        first = await ingest.sync_statistics(ha, lake, periods=("hour",), end=NOW)
        requests.clear()
        await ingest.sync_statistics(ha, lake, periods=("hour",), end=NOW)
    assert first.written["hour"] > 0
    # The second run starts shortly before the newest stored period, not a year back.
    assert datetime.fromisoformat(requests[0]["start_time"]) > NOW - timedelta(days=30)


async def test_backfill_uses_states_and_registry_ids(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection
) -> None:
    fake, url = fake_ha
    setup_registries(fake)
    fake.results["config/entity_registry/list"].append({"id": "e2", "entity_id": "sensor.gone"})
    seen: set[str] = set()

    def history(msg: dict[str, Any]) -> dict[str, Any]:
        seen.update(msg["entity_ids"])
        return {"sensor.t": [{"s": "1", "a": {}, "lu": NOW.timestamp()}]}

    fake.handlers["history/history_during_period"] = history
    async with HAClient(url, VALID_TOKEN) as ha:
        result = await ingest.backfill_history(ha, lake, NOW - timedelta(days=2), NOW)
    assert seen == {"sensor.t", "sensor.gone"}
    assert result.written == {"states": 1}


async def test_no_ingest_label_skips_states_and_statistics(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection
) -> None:
    fake, url = fake_ha
    setup_registries(fake)
    # Labelled on the device: every entity of the device is left out.
    fake.results["config/device_registry/list"].append(
        {"id": "d2", "name": "Noisy", "labels": ["xomtra_no_ingest"]}
    )
    fake.results["config/entity_registry/list"] += [
        {"id": "e2", "entity_id": "sensor.noisy", "device_id": "d2"},
        {"id": "e3", "entity_id": "sensor.private", "labels": ["xomtra_no_ingest"]},
    ]
    fake.results["recorder/list_statistic_ids"].append({"statistic_id": "sensor.noisy"})
    seen: set[str] = set()
    stat_ids: set[str] = set()

    def history(msg: dict[str, Any]) -> dict[str, Any]:
        seen.update(msg["entity_ids"])
        return {}

    def stats(msg: dict[str, Any]) -> dict[str, Any]:
        stat_ids.update(msg["statistic_ids"])
        return {}

    fake.handlers["history/history_during_period"] = history
    fake.handlers["recorder/statistics_during_period"] = stats
    async with HAClient(url, VALID_TOKEN) as ha:
        await ingest.backfill_history(ha, lake, NOW - timedelta(days=1), NOW)
        await ingest.sync_statistics(ha, lake, periods=("hour",), end=NOW)
    assert seen == {"sensor.t"}
    assert stat_ids == {"sensor.t"}


async def test_backfill_asks_for_nothing_when_all_is_labelled(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection
) -> None:
    """An empty list never becomes a request for everything."""
    fake, url = fake_ha
    fake.results["config/entity_registry/list"] = [
        {"id": "e1", "entity_id": "sensor.private", "labels": ["xomtra_no_ingest"]}
    ]
    fake.results["get_states"] = [{"entity_id": "sensor.private"}]
    async with HAClient(url, VALID_TOKEN) as ha:
        await ingest.backfill_history(ha, lake, NOW - timedelta(days=1), NOW)
    assert "history/history_during_period" not in [m["type"] for m in fake.received]


async def test_backfill_reads_the_labels_once(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection
) -> None:
    """The limit: a label added during a manual backfill counts from the next run on."""
    fake, url = fake_ha
    setup_registries(fake)
    asked: list[list[str]] = []

    def history(msg: dict[str, Any]) -> dict[str, Any]:
        asked.append(msg["entity_ids"])
        for entity in fake.results["config/entity_registry/list"]:
            entity["labels"] = ["xomtra_no_ingest"]
        return {}

    fake.handlers["history/history_during_period"] = history
    async with HAClient(url, VALID_TOKEN) as ha:
        await ingest.backfill_history(ha, lake, NOW - timedelta(days=2), NOW)
        first, rest = asked[0], asked[1:]
        assert rest
        assert all(ids == first for ids in rest)
        asked.clear()
        await ingest.backfill_history(ha, lake, NOW - timedelta(days=2), NOW)
    assert asked == []


@pytest.mark.parametrize("period", ["5minute", "hour"])
async def test_interrupted_statistics_leave_no_gap(
    fake_ha: tuple[FakeHA, str],
    lake: duckdb.DuckDBPyConnection,
    monkeypatch: pytest.MonkeyPatch,
    period: Period,
) -> None:
    """Statistics are read in batches of 100: the first batch alone would move the newest
    stored period past the hours the second one is still missing."""
    fake, url = fake_ha
    ids = [f"sensor.s{i:03}" for i in range(150)]
    fake.results["config/entity_registry/list"] = []
    fake.results["config/device_registry/list"] = []
    fake.results["recorder/list_statistic_ids"] = [{"statistic_id": i} for i in ids]
    # 72 values over one and a half windows and more: the last window breaks off.
    step = timedelta(minutes=30) if period == "5minute" else timedelta(hours=5)
    since = NOW - 72 * step
    last = since + 71 * step

    def stats(msg: dict[str, Any]) -> dict[str, Any]:
        lower, upper = (datetime.fromisoformat(msg[k]) for k in ("start_time", "end_time"))
        times = [t for i in range(72) if lower <= (t := since + i * step) < upper]
        return {i: [{"start": t.timestamp() * 1000} for t in times] for i in msg["statistic_ids"]}

    fake.handlers["recorder/statistics_during_period"] = stats
    reply = fake.reply

    def second_batch_fails(msg: dict[str, Any]) -> Any:
        if ids[-1] in msg.get("statistic_ids", []) and (
            datetime.fromisoformat(msg["start_time"])
            <= last
            < datetime.fromisoformat(msg["end_time"])
        ):
            error = {"code": "unknown_error", "message": "Home Assistant stops"}
            return {"id": msg["id"], "type": "result", "success": False, "error": error}
        return reply(msg)

    def counts() -> dict[str, int]:
        sql = "SELECT statistic_id, count(*) FROM lake.bronze.ha_statistics GROUP BY ALL"
        return dict(lake.execute(sql).fetchall())

    async with HAClient(url, VALID_TOKEN) as ha:
        with monkeypatch.context() as broken:
            broken.setattr(fake, "reply", second_batch_fails)
            with pytest.raises(HACommandError):
                await ingest.sync_statistics(ha, lake, periods=(period,), end=NOW)
        # The windows before stay; of the one that broke off nothing is stored.
        [stored] = set(counts().values())
        assert 0 < stored < 72
        assert set(counts()) == set(ids)
        await ingest.sync_statistics(ha, lake, periods=(period,), end=NOW)
    assert counts() == dict.fromkeys(ids, 72)


async def test_statistics_from_a_start_fill_an_older_hole(
    fake_ha: tuple[FakeHA, str], lake: duckdb.DuckDBPyConnection
) -> None:
    """``sync --start``: an ordinary sync starts from the newest stored value."""
    fake, url = fake_ha
    setup_registries(fake)
    hours = [NOW - timedelta(hours=h) for h in range(1, 31)]
    missing = set(hours[10:20])

    def stats(msg: dict[str, Any]) -> dict[str, Any]:
        lower, upper = (datetime.fromisoformat(msg[k]) for k in ("start_time", "end_time"))
        times = [t for t in hours if lower <= t < upper and t not in missing]
        return {"sensor.t": [{"start": t.timestamp() * 1000, "mean": 1.0} for t in times]}

    fake.handlers["recorder/statistics_during_period"] = stats

    async def sync(start: datetime | None = None) -> int:
        async with HAClient(url, VALID_TOKEN) as ha:
            result = await ingest.sync_statistics(ha, lake, periods=("hour",), start=start, end=NOW)
        return result.written.get("hour", 0)

    assert await sync() == 20
    missing.clear()
    assert await sync() == 0
    assert await sync(NOW - timedelta(days=2)) == 10
    assert bronze.gaps_since(lake, None) == []  # the caller restates silver itself


@pytest.mark.parametrize("period", ["5minute", "hour"])
async def test_late_statistics_are_noted_for_silver(
    fake_ha: tuple[FakeHA, str],
    lake: duckdb.DuckDBPyConnection,
    monkeypatch: pytest.MonkeyPatch,
    period: Period,
) -> None:
    """RM-073: rows older than what silver computes again leave a gap for the restate."""
    fake, url = fake_ha
    setup_registries(fake)
    step = timedelta(minutes=5) if period == "5minute" else timedelta(hours=1)
    since = NOW - timedelta(hours=30)

    def stats(msg: dict[str, Any]) -> dict[str, Any]:
        lower, upper = (datetime.fromisoformat(msg[k]) for k in ("start_time", "end_time"))
        times = [t for i in range(1000) if lower <= (t := since + i * step) < min(upper, NOW)]
        return {"sensor.t": [{"start": t.timestamp() * 1000} for t in times]}

    fake.handlers["recorder/statistics_during_period"] = stats

    async def sync(end: datetime) -> list[tuple[datetime, datetime]]:
        async with HAClient(url, VALID_TOKEN) as ha:
            await ingest.sync_statistics(ha, lake, periods=(period,), end=end)
        return [(a, b) for a, b, _ in bronze.gaps_since(lake, None)]

    def stored() -> int:
        row = lake.execute("SELECT count(*) FROM lake.bronze.ha_statistics").fetchone()
        return row[0] if row else 0

    outage = NOW - timedelta(hours=21)
    assert await sync(outage - timedelta(hours=1)) == []  # the first sync
    assert await sync(outage) == []  # an ordinary hour, also with its overlap
    before = stored()

    # The rows and the gap are one commit: without the gap the next sync would pass over it.
    with monkeypatch.context() as broken:
        broken.setattr(bronze, "_GAP_SQL", "INSERT INTO {} VALUES (?, ?, ?, ?, 'no such column')")
        with pytest.raises(duckdb.Error):
            await sync(NOW)
    assert stored() == before

    gaps = await sync(NOW)
    assert min(a for a, _ in gaps) == outage
    assert max(b for _, b in gaps) == NOW - ingest.STATISTICS_RESTATE_THRESHOLD
    # Nothing new, although the hours read again are older than the threshold.
    assert await sync(NOW + timedelta(hours=9)) == gaps
