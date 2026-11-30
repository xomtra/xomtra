"""The synthetic evaluation of the anomalies (Gate β point 2)."""

from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest

from hacore import anomalies as an
from hacore import correlations as corr
from hacore.synthetic import anomaly_eval as ev
from hacore.synthetic.generator import HouseholdSpec, InsertedEvent, generate


def _null(anomalies: int, weather: int = 0, start: str = "2025-01-06") -> ev.Result:
    return ev.Result(
        "apartment",
        0,
        start,
        series=100,
        weeks_scanned=100.0,
        weeks_grid=1300.0,
        anomalies=anomalies,
        anomalies_weather=weather,
    )


def test_rates_are_per_scanned_series_week() -> None:
    planted = ev.Result("apartment", 0, "2025-01-06")
    planted.planted = Counter({"spike": 4, "level_shift": 2})
    planted.found = Counter({"spike": 3})
    out = ev.summarise([_null(2, 1), _null(0, start="2025-07-07")], [planted])
    assert out["per_100_series_weeks"] == 1.0  # 2 in 200 scanned series-weeks
    assert out["per_100_series_weeks_without_weather"] == 0.5
    assert out["per_100_series_weeks_of_grid"] == round(200 / 2600, 4)
    assert out["per_100_by_start"]["2025-01-06"]["per_100_series_weeks"] == 2.0
    assert out["recall"] == {"level_shift": 0.0, "spike": 0.75}


def test_a_small_run_end_to_end() -> None:
    null, planted = ev.run(seeds=1, series=20, starts=ev.STARTS[:1], archetypes=("apartment",))
    assert len(null) == len(planted) == 1
    r = null[0]
    assert r.series > 0
    assert r.weeks_scanned == r.series  # recent_days = 7
    assert r.weeks_grid > 12 * r.series  # the whole window, about 13 weeks
    assert set(planted[0].found) <= set(planted[0].planted)


def test_check_fails_above_the_target(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ev, "run", lambda **_k: ([_null(5)], []))
    assert ev.main(["--check"]) == 1
    assert ev.main([]) == 0  # without --check only reported
    monkeypatch.setattr(ev, "run", lambda **_k: ([_null(1)], []))
    assert ev.main(["--check"]) == 0


HOURS = [datetime(2025, 1, 6, tzinfo=UTC) + timedelta(hours=i) for i in range(91 * 24)]
T = len(HOURS)
PARAMS = an.AnomalyParams()


def _anomaly(entity: str, start: int, end: int) -> dict[str, object]:
    return {"entity_id": entity, "period_start": HOURS[start], "period_end": HOURS[end]}


def test_a_spike_is_found_by_an_overlapping_anomaly_on_its_series() -> None:
    spike = InsertedEvent("sensor.a", "spike", T - 50, T - 47, 5.0)
    assert ev.found_event(spike, "sensor.a", HOURS, [_anomaly("sensor.a", T - 48, T - 40)], [])
    # another series, or the same series at another time, does not find it
    assert not ev.found_event(spike, "sensor.a", HOURS, [_anomaly("sensor.b", T - 48, T - 40)], [])
    assert not ev.found_event(spike, "sensor.a", HOURS, [_anomaly("sensor.a", T - 30, T - 20)], [])


def test_a_level_shift_needs_a_change_point_near_its_start() -> None:
    shift = InsertedEvent("sensor.a", "level_shift", T - 20 * 24, T, 3.0)
    near = {"entity_id": "sensor.a", "period_start": HOURS[T - 18 * 24]}
    far = {"entity_id": "sensor.a", "period_start": HOURS[T - 60 * 24]}
    assert ev.found_event(shift, "sensor.a", HOURS, [], [near])
    assert not ev.found_event(shift, "sensor.a", HOURS, [], [far])


def test_only_events_a_run_can_report_count() -> None:
    assert ev.scanned(InsertedEvent("k", "spike", T - 30, T - 20, 5.0), T, PARAMS)
    assert not ev.scanned(InsertedEvent("k", "spike", T - 20 * 24, T - 19 * 24, 5.0), T, PARAMS)
    assert ev.scanned(InsertedEvent("k", "level_shift", T - 20 * 24, T, 3.0), T, PARAMS)
    assert not ev.scanned(InsertedEvent("k", "level_shift", T - 40 * 24, T, 3.0), T, PARAMS)


def test_an_event_on_a_dropped_series_counts_as_missed(monkeypatch: pytest.MonkeyPatch) -> None:
    h = generate(HouseholdSpec("apartment", 20, days=PARAMS.window_days + 1, events=True))
    target = h.grid.series[0]
    h.events[:] = [
        InsertedEvent(target.key, "spike", T - 30, T - 20, 5.0),
        InsertedEvent("sensor.not_in_the_grid", "drift", T - 30, T - 20, 5.0),
    ]
    others = [s for s in h.grid.series if s.entity_id != target.entity_id]
    empty = corr.Grid(h.grid.hours, h.grid.local_hour, h.grid.local_dow, others, h.grid.values)
    monkeypatch.setattr(ev, "detect", lambda *_a: (empty, [], []))
    r = ev.score_planted(h)
    assert (r.planted["spike"], r.planted["drift"]) == (1, 1)
    assert sum(r.found.values()) == 0
    assert r.dropped == 2


def test_score_null_counts_the_kept_series_and_the_weather(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = generate(HouseholdSpec("apartment", 20, days=PARAMS.window_days + 1))
    grid = corr.clean(h.grid, PARAMS.min_coverage, h.outside_temp)
    inside = [s.entity_id for s in grid.series if s.entity_id != h.outside_temp]
    end = corr._to_dt(grid.hours[-1]) + timedelta(hours=1)
    week, before = end - timedelta(days=2), end - timedelta(days=20)
    found = [
        {"entity_id": inside[0], "flags": ["weather"], "period_end": week},
        {"entity_id": inside[1], "flags": [], "period_end": week},
        {"entity_id": inside[2], "flags": [], "period_end": before},  # not scanned
        {"entity_id": h.outside_temp, "flags": [], "period_end": week},  # not counted
    ]
    monkeypatch.setattr(ev, "detect", lambda *_a: (grid, found, [{"entity_id": "x"}]))
    r = ev.score_null(h)
    outside = sum(1 for s in grid.series if s.entity_id == h.outside_temp)
    assert outside == 1  # the outside temperature is in the grid, not counted
    assert r.series == len(grid.series) - 1
    assert (r.anomalies, r.anomalies_weather, r.change_points) == (2, 1, 1)
    assert r.weeks_scanned == r.series * PARAMS.recent_days / 7


def test_check_fails_without_households(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ev, "run", lambda **_k: ([], []))
    assert ev.main(["--check"]) == 1
