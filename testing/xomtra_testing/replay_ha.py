"""A fake Home Assistant that replays a synthetic household, for the staging installation.

The WebSocket API of :class:`~xomtra_testing.fake_ha.FakeHA` serves one household of
:mod:`hacore.synthetic` (ADR 062) as Home Assistant would: registries with areas and
devices, current states, recorded history and statistics of the past days, and live
``state_changed`` events in real time (ADR 103 point 4). Only the read commands of
``hacore.client.READ_COMMANDS`` that ingest uses are answered. No real installation data:
every value comes from the generator, the same seed gives the same household.

Each hourly value of the generator becomes the states of that hour: a measurement
changes once at a fixed second of the hour (per entity, so that events spread over the
hour), an energy meter counts up, and an on/off entity is on for the share of the hour.
History, statistics and live events come from the same schedule, so the stream and the
catch-up agree.

    XOMTRA_FAKE_HA_TOKEN=<token> python -m xomtra_testing.replay_ha --port 8123

Never part of a runtime image (ADR 107 point 4): staging runs it in a throwaway container
with this directory mounted.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import uuid
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
from websockets.asyncio.server import serve

from hacore.synthetic.generator import ARCHETYPES, CLIMATES, Household, HouseholdSpec, generate
from xomtra_testing.fake_ha import FakeHA

HOUR = 3600.0
FIVE_MINUTES = 300.0
STATISTICS_5MIN_DAYS = 10  # Home Assistant keeps short-term statistics this long
NAMESPACE = uuid.UUID("0f1c6d52-5d1b-4bde-8e0c-7c4d3f8a9e21")

# Entity id suffix -> (unit, device_class); the first match wins.
UNITS: tuple[tuple[str, str, str], ...] = (
    ("_temperature", "°C", "temperature"),
    ("_humidity", "%", "humidity"),
    ("_co2", "ppm", "carbon_dioxide"),
    ("_power", "W", "power"),
    ("_energy", "kWh", "energy"),
)


def _ts(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat()


def _parse(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


@dataclass(frozen=True, slots=True)
class Entity:
    entity_id: str
    column: int
    metric: str  # mean | delta | share
    offset: float  # second of the hour at which a measurement changes, share of an hour
    attributes: dict[str, Any]

    @property
    def statistics(self) -> bool:
        return "state_class" in self.attributes


def _attributes(entity_id: str, metric: str) -> dict[str, Any]:
    name = entity_id.split(".", 1)[1].replace("_", " ").capitalize()
    attrs: dict[str, Any] = {"friendly_name": name}
    if metric == "share":
        return attrs
    for suffix, unit, device_class in UNITS:
        if entity_id.endswith(suffix) or f"{suffix}_" in entity_id:
            attrs.update(unit_of_measurement=unit, device_class=device_class)
            break
    attrs["state_class"] = "total_increasing" if metric == "delta" else "measurement"
    return attrs


class ReplayHome:
    """The synthetic household laid out on the wall clock: ``history_days`` before
    ``now`` (whole hours) and ``live_days`` after it."""

    def __init__(
        self,
        *,
        seed: int = 1,
        archetype: str = "house_pv_battery",
        n_series: int = 40,
        history_days: int = 60,
        live_days: int = 3,
        now: datetime | None = None,
    ) -> None:
        now = now or datetime.now(UTC)
        self.start = now.replace(minute=0, second=0, microsecond=0) - timedelta(days=history_days)
        spec = HouseholdSpec(
            archetype=archetype,
            n_series=n_series,
            days=history_days + live_days,
            seed=seed,
            start=self.start,
        )
        self.household: Household = generate(spec)
        grid = self.household.grid
        self.t0 = self.start.timestamp()
        self.hours = int(grid.values.shape[0])
        self.values = grid.values
        # Energy meters count up from 1000 kWh; a missing hour adds nothing.
        self.totals = 1000.0 + np.nancumsum(np.nan_to_num(grid.values, nan=0.0), axis=0)
        self.entities: dict[str, Entity] = {}
        for column, series in enumerate(grid.series):
            e = series.entity_id
            crc = zlib.crc32(e.encode())
            self.entities[e] = Entity(
                e, column, series.metric, (crc % 3540) + 30.0, _attributes(e, series.metric)
            )

    @property
    def end(self) -> float:
        return self.t0 + self.hours * HOUR

    # -- the schedule ------------------------------------------------------------------

    def changes(self, e: Entity, hour: int) -> list[tuple[float, str]]:
        """State changes of ``e`` within ``hour`` (index into the grid)."""
        start = self.t0 + hour * HOUR
        v = float(self.values[hour, e.column])
        if e.metric == "delta":
            # The meter reports at its second of the hour; a missing hour is unavailable.
            total = float(self.totals[hour, e.column])
            return [(start + e.offset, "unavailable" if math.isnan(v) else f"{total:.3f}")]
        if math.isnan(v):
            return [(start + e.offset, "unavailable")]
        if e.metric == "mean":
            return [(start + e.offset, str(round(v, 2)))]
        on, off = ("home", "not_home") if e.entity_id.startswith("person.") else ("on", "off")
        share = min(max(v, 0.0), 1.0)
        if share >= 0.999:
            return [(start + e.offset, on)]
        if share <= 0.001:
            return [(start + e.offset, off)]
        # Whole seconds, so that the ISO time of an event and the float of the history
        # give the same microsecond key in bronze.
        begin = start + round(e.offset * (1 - share))
        return [(begin, on), (begin + round(share * HOUR), off)]

    def timeline(self, e: Entity, lower: float, upper: float) -> list[tuple[float, str]]:
        """Changes with ``lower <= time < upper``, without repeats of the same state."""
        first = max(0, int((lower - self.t0) // HOUR) - 1)
        last = min(self.hours, int((upper - self.t0) // HOUR) + 1)
        out: list[tuple[float, str]] = []
        previous: str | None = None
        for hour in range(first, last):
            for when, state in self.changes(e, hour):
                if state == previous:
                    continue
                previous = state
                if lower <= when < upper:
                    out.append((when, state))
        return out

    def state_object(self, e: Entity, when: float, state: str) -> dict[str, Any]:
        stamp = _ts(when)
        return {
            "entity_id": e.entity_id,
            "state": state,
            "attributes": e.attributes,
            "last_changed": stamp,
            "last_updated": stamp,
            "context": {"id": uuid.uuid5(NAMESPACE, f"{e.entity_id}@{when}").hex},
        }

    def current(self, e: Entity, now: float) -> dict[str, Any] | None:
        changes = self.timeline(e, self.t0, now)
        return self.state_object(e, *changes[-1]) if changes else None

    # -- the API -----------------------------------------------------------------------

    def get_states(self, now: float) -> list[dict[str, Any]]:
        states = (self.current(e, now) for e in self.entities.values())
        return [s for s in states if s is not None]

    def get_config(self) -> dict[str, Any]:
        latitude = CLIMATES[self.household.climate][3]
        return {
            "location_name": "xomtra staging",
            "latitude": latitude,
            "longitude": 14.0,
            "elevation": 200,
            "time_zone": self.household.spec.timezone,
            "unit_system": {"temperature": "°C", "length": "km", "mass": "kg"},
            "version": "2026.11.0",
            "currency": "EUR",
            "country": "CZ",
            "state": "RUNNING",
        }

    def areas(self) -> list[dict[str, Any]]:
        return [
            {"area_id": a.area_id, "name": a.names[0].capitalize(), "aliases": [],
             "floor_id": None, "labels": [], "icon": None, "picture": None}
            for a in self.household.areas
        ]  # fmt: skip

    def _device_id(self, e: str) -> str:
        room = self.household.room_of.get(e, "house")
        return uuid.uuid5(NAMESPACE, f"device:{room}").hex

    def devices(self) -> list[dict[str, Any]]:
        rooms = sorted({"house", *self.household.room_of.values()})
        return [
            {"id": uuid.uuid5(NAMESPACE, f"device:{room}").hex,
             "name": f"{room.replace('_', ' ')} sensors", "name_by_user": None,
             "area_id": None, "manufacturer": "xomtra replay", "model": "synthetic",
             "labels": [], "disabled_by": None, "entry_type": None}
            for room in rooms
        ]  # fmt: skip

    def entity_registry(self) -> list[dict[str, Any]]:
        return [
            {"entity_id": e.entity_id, "id": uuid.uuid5(NAMESPACE, e.entity_id).hex,
             "unique_id": e.entity_id, "platform": "xomtra_replay",
             "device_id": self._device_id(e.entity_id),
             "area_id": self.household.ha_area.get(e.entity_id), "labels": [],
             "name": None, "original_name": e.attributes["friendly_name"],
             "original_device_class": e.attributes.get("device_class"),
             "disabled_by": None, "hidden_by": None, "entity_category": None}
            for e in self.entities.values()
        ]  # fmt: skip

    def statistic_ids(self) -> list[dict[str, Any]]:
        return [
            {"statistic_id": e.entity_id, "source": "recorder",
             "name": e.attributes["friendly_name"],
             "has_mean": e.metric == "mean", "has_sum": e.metric == "delta",
             "mean_type": 1 if e.metric == "mean" else 0,
             "statistics_unit_of_measurement": e.attributes.get("unit_of_measurement"),
             "display_unit_of_measurement": e.attributes.get("unit_of_measurement"),
             "unit_class": None}
            for e in self.entities.values() if e.statistics
        ]  # fmt: skip

    def history(self, msg: dict[str, Any], now: float) -> dict[str, list[dict[str, Any]]]:
        lower = _parse(msg["start_time"])
        upper = min(_parse(msg["end_time"]) if msg.get("end_time") else now, now)
        out: dict[str, list[dict[str, Any]]] = {}
        for entity_id in msg.get("entity_ids") or []:
            e = self.entities.get(entity_id)
            rows = [] if e is None else self.timeline(e, lower, upper)
            if rows:
                out[entity_id] = [{"s": s, "a": e.attributes, "lu": w} for w, s in rows]  # type: ignore[union-attr]
        return out

    def statistics(self, msg: dict[str, Any], now: float) -> dict[str, list[dict[str, Any]]]:
        step = FIVE_MINUTES if msg["period"] == "5minute" else HOUR
        lower = _parse(msg["start_time"])
        if step == FIVE_MINUTES:
            lower = max(lower, now - STATISTICS_5MIN_DAYS * 86400)
        # Only complete periods, like the recorder.
        upper = min(_parse(msg["end_time"]) if msg.get("end_time") else now, now - step)
        out: dict[str, list[dict[str, Any]]] = {}
        for statistic_id in msg.get("statistic_ids") or []:
            e = self.entities.get(statistic_id)
            if e is None or not e.statistics:
                continue
            rows = []
            begin = self.t0 + math.ceil(max(lower - self.t0, 0) / step) * step
            for start in np.arange(begin, min(upper, self.end), step):
                hour = int((start - self.t0) // HOUR)
                v = float(self.values[hour, e.column])
                if math.isnan(v):
                    continue
                if e.metric == "delta":
                    total = float(self.totals[hour, e.column])
                    rows.append({"start": start * 1000, "end": (start + step) * 1000,
                                 "state": total, "sum": total - 1000.0})  # fmt: skip
                else:
                    rows.append({"start": start * 1000, "end": (start + step) * 1000,
                                 "mean": v, "min": v, "max": v})  # fmt: skip
            if rows:
                out[statistic_id] = rows
        return out


def install(fake: FakeHA, home: ReplayHome, clock: Any = None) -> None:
    """Answer the read commands of ingest from ``home``."""
    now = clock or (lambda: datetime.now(UTC).timestamp())
    for name in ("floor_registry", "label_registry"):
        fake.results[f"config/{name}/list"] = []
    fake.results["config/area_registry/list"] = home.areas()
    fake.results["config/device_registry/list"] = home.devices()
    fake.results["config/entity_registry/list"] = home.entity_registry()
    fake.results["recorder/list_statistic_ids"] = home.statistic_ids()
    fake.handlers["get_config"] = lambda _m: home.get_config()
    fake.handlers["get_states"] = lambda _m: home.get_states(now())
    fake.handlers["history/history_during_period"] = lambda m: home.history(m, now())
    fake.handlers["recorder/statistics_during_period"] = lambda m: home.statistics(m, now())


async def pump(fake: FakeHA, home: ReplayHome, clock: Any = None, tick: float = 1.0) -> None:
    """Fire ``state_changed`` for every change of the schedule as the clock passes it."""
    now = clock or (lambda: datetime.now(UTC).timestamp())
    last = {e.entity_id: home.current(e, now()) for e in home.entities.values()}
    sent = now()
    while True:
        await asyncio.sleep(tick)
        upto = now()
        for e in home.entities.values():
            for when, state in home.timeline(e, sent, upto):
                new = home.state_object(e, when, state)
                await fake.fire(
                    "state_changed",
                    {"entity_id": e.entity_id, "old_state": last[e.entity_id], "new_state": new},
                )
                last[e.entity_id] = new
        sent = upto


async def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    # Loopback unless told otherwise; staging passes 0.0.0.0 inside its container network.
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8123)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--archetype", choices=ARCHETYPES, default="house_pv_battery")
    p.add_argument("--series", type=int, default=40)
    p.add_argument("--history-days", type=int, default=60)
    p.add_argument("--live-days", type=int, default=3)
    args = p.parse_args(argv)
    token = os.environ.get("XOMTRA_FAKE_HA_TOKEN", "")
    if len(token) < 16:
        raise SystemExit("set XOMTRA_FAKE_HA_TOKEN (at least 16 characters)")
    home = ReplayHome(
        seed=args.seed,
        archetype=args.archetype,
        n_series=args.series,
        history_days=args.history_days,
        live_days=args.live_days,
    )
    fake = FakeHA(token=token)
    install(fake, home)
    # Ingest sends only short commands; the answers (history) are not bounded by this.
    async with serve(fake.handler, args.host, args.port, max_size=2**20):
        print(f"replay HA: {len(home.entities)} entities on port {args.port}", flush=True)
        await pump(fake, home)


if __name__ == "__main__":
    asyncio.run(main())
