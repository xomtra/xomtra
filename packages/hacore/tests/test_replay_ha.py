"""The replay Home Assistant of the staging installation (ADR 103 point 4) against the
real ingest code: registries, history, statistics and live events of one household."""

import asyncio
import itertools
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import duckdb
import pytest
import pytest_asyncio
from websockets.asyncio.server import serve

from hacore.client import HAClient
from hacore.errors import HAAuthError
from hacore.ingest import backfill_history, sync_registries, sync_statistics
from xomtra_testing import replay_ha
from xomtra_testing.fake_ha import FakeHA
from xomtra_testing.replay_ha import HOUR, ReplayHome, install, pump
from xomtra_testing.replay_ha import main as replay_main

NOW = datetime(2026, 11, 30, 10, 30, tzinfo=UTC)
TOKEN = "replay-token-0123456789"


class Clock:
    def __init__(self) -> None:
        self.now = NOW.timestamp()

    def __call__(self) -> float:
        return self.now


def make_home() -> ReplayHome:
    return ReplayHome(seed=3, archetype="house_pv_battery", n_series=24, history_days=14,
                      live_days=2, now=NOW)  # fmt: skip


@pytest_asyncio.fixture
async def replay() -> AsyncIterator[tuple[FakeHA, ReplayHome, Clock, str]]:
    home, clock, fake = make_home(), Clock(), FakeHA(token=TOKEN)
    install(fake, home, clock)
    async with serve(fake.handler, "127.0.0.1", 0, max_size=None) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        yield fake, home, clock, f"http://127.0.0.1:{port}"


def test_same_seed_same_household() -> None:
    a, b = make_home(), make_home()
    assert list(a.entities) == list(b.entities)
    e = next(iter(a.entities.values()))
    assert a.timeline(e, a.t0, NOW.timestamp()) == b.timeline(e, b.t0, NOW.timestamp())


def test_timeline_has_no_repeated_states_and_stays_in_range() -> None:
    home = make_home()
    lower, upper = home.t0 + 24 * HOUR, home.t0 + 48 * HOUR
    for e in home.entities.values():
        rows = home.timeline(e, lower, upper)
        assert all(lower <= w < upper for w, _ in rows)
        assert all(x[1] != y[1] for x, y in itertools.pairwise(rows))
        assert [w for w, _ in rows] == sorted(w for w, _ in rows)


def test_entities_look_like_home_assistant() -> None:
    home = make_home()
    shares = [e for e in home.entities.values() if e.metric == "share"]
    states = {s for e in shares for _, s in home.timeline(e, home.t0, NOW.timestamp())}
    assert states <= {"on", "off", "home", "not_home", "unavailable"}
    power = [e for e in home.entities.values() if e.entity_id.endswith("_power")]
    assert power
    assert all(e.attributes["unit_of_measurement"] == "W" for e in power)
    assert all(e.attributes["state_class"] == "measurement" for e in power)
    meters = [e for e in home.entities.values() if e.metric == "delta"]
    for e in meters:
        values = [float(s) for _, s in home.timeline(e, home.t0, NOW.timestamp())
                  if s != "unavailable"]  # fmt: skip
        assert values == sorted(values), "an energy meter only counts up"
    # Nothing after the clock: the future of the household is not history yet.
    assert all(
        _parse(s["last_updated"]) <= NOW.timestamp() for s in home.get_states(NOW.timestamp())
    )


def _parse(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


async def test_wrong_token_is_refused(replay: tuple[FakeHA, ReplayHome, Clock, str]) -> None:
    _, _, _, url = replay
    with pytest.raises(HAAuthError):
        async with HAClient(url, "wrong-token-0123456789"):
            pass


async def test_ingest_reads_the_household(
    replay: tuple[FakeHA, ReplayHome, Clock, str], lake: duckdb.DuckDBPyConnection
) -> None:
    _, home, _, url = replay
    async with HAClient(url, TOKEN) as ha:
        config = await ha.get_config()
        assert config["time_zone"] == "Europe/Prague"
        registries = await sync_registries(ha, lake)
        assert registries.written["entities"] == len(home.entities)
        assert registries.written["areas"] == len(home.household.areas)
        start = NOW - timedelta(days=2)
        history = await backfill_history(ha, lake, start, NOW)
        statistics = await sync_statistics(ha, lake, start=start, end=NOW)
    assert history.written["states"] > 2 * 24 * len(home.entities) // 2
    assert statistics.written["hour"] > 0
    assert statistics.written["5minute"] > 0
    (n,) = lake.execute("SELECT count(DISTINCT entity_id) FROM lake.bronze.ha_states").fetchone()  # type: ignore[misc]
    assert n == len(home.entities)


async def test_live_events_follow_the_clock(
    replay: tuple[FakeHA, ReplayHome, Clock, str],
) -> None:
    fake, home, clock, url = replay
    lower, upper = NOW.timestamp(), NOW.timestamp() + HOUR
    expected = sorted(
        (e.entity_id, w, s)
        for e in home.entities.values()
        for w, s in home.timeline(e, lower, upper)
    )
    # Measurements change every hour; an on/off entity only when its state changes.
    assert len({e for e, _, _ in expected}) > len(home.entities) // 2
    events: list[dict[str, Any]] = []
    task = asyncio.create_task(pump(fake, home, clock, tick=0.01))
    try:
        async with HAClient(url, TOKEN) as ha:
            await ha.subscribe_events(events.append, "state_changed")
            clock.now = upper
            for _ in range(500):
                await asyncio.sleep(0.01)
                if len(events) >= len(expected):
                    break
    finally:
        task.cancel()
    # Exactly the rows the history returns for that hour, each once, nothing after it.
    got = sorted(
        (ev["data"]["new_state"]["entity_id"], _parse(ev["data"]["new_state"]["last_updated"]),
         ev["data"]["new_state"]["state"])
        for ev in events
    )  # fmt: skip
    assert got == expected


async def test_empty_token_refuses_everyone() -> None:
    fake = FakeHA(token="")
    async with serve(fake.handler, "127.0.0.1", 0) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        with pytest.raises(HAAuthError):
            async with HAClient(f"http://127.0.0.1:{port}", ""):
                pass


def test_tick_by_tick_equals_one_window() -> None:
    """The pump asks for one short window per tick: no state repeats at the window edges."""
    home = make_home()
    lower, upper = NOW.timestamp(), NOW.timestamp() + 6 * HOUR
    for e in home.entities.values():
        ticks: list[tuple[float, str]] = []
        t = lower
        while t < upper:
            ticks += home.timeline(e, t, t + 7)
            t += 7
        assert ticks == home.timeline(e, lower, upper), e.entity_id


@pytest.mark.parametrize("token", [None, "", "short-token"])
async def test_cli_refuses_a_missing_or_short_token(
    token: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("XOMTRA_FAKE_HA_TOKEN", raising=False)
    if token is not None:
        monkeypatch.setenv("XOMTRA_FAKE_HA_TOKEN", token)
    with pytest.raises(SystemExit, match="XOMTRA_FAKE_HA_TOKEN"):
        await replay_main(["--port", "0"])


async def test_cli_listens_on_loopback_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    class StopError(Exception):
        pass

    def fake_serve(_handler: Any, host: str, port: int, **kwargs: Any) -> Any:
        seen.update(host=host, port=port, **kwargs)
        raise StopError

    monkeypatch.setenv("XOMTRA_FAKE_HA_TOKEN", TOKEN)
    monkeypatch.setattr(replay_ha, "serve", fake_serve)
    with pytest.raises(StopError):
        await replay_main(["--history-days", "14", "--series", "8"])
    assert seen["host"] == "127.0.0.1"
    assert seen["max_size"] == 2**20
