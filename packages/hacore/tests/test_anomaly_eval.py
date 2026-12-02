"""The synthetic evaluation of the anomalies (Gate β point 2)."""

from collections import Counter
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from hacore import anomalies as an
from hacore import correlations as corr
from hacore.synthetic import anomaly_eval as ev
from hacore.synthetic.generator import Household, HouseholdSpec, InsertedEvent, generate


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


def test_false_change_points_are_per_counted_series() -> None:
    first, second = _null(0), _null(0)
    first.change_points, second.change_points = 3, 1
    out = ev.summarise([first, second], [])
    assert out["null_change_points"] == 4
    assert out["null_change_points_per_100_series"] == 2.0  # 4 on 200 counted series
    empty = ev.Result("apartment", 0, "2025-01-06")
    assert ev.summarise([empty], [])["null_change_points_per_100_series"] is None


def test_a_small_run_end_to_end() -> None:
    null, planted = ev.run(seeds=1, series=20, starts=ev.STARTS[:1], archetypes=("apartment",))
    assert len(null) == len(planted) == 1
    r = null[0]
    assert r.series > 0
    assert r.weeks_scanned == r.series  # recent_days = 7
    assert r.weeks_grid > 12 * r.series  # the whole window, about 13 weeks
    assert set(planted[0].found) <= set(planted[0].planted)
    # the cell is labelled by the start of the data; the run reports the turn of March
    assert r.scanned_week == "2025-03-31/2025-04-06"
    out = ev.summarise(null, planted)
    assert out["scanned_week_by_start"] == {"2025-01-06": ["2025-03-31/2025-04-06"]}


def test_cluster_share() -> None:
    null = [_null(n) for n in (5, 3, 1, 1, 0)] + [_null(0, start="2025-07-07")]
    share = ev.cluster_share(null)
    assert share["apartment 2025-01-06"] == 0.9  # 9 of 10 in the top 3 households
    assert share["apartment 2025-07-07"] is None  # no anomalies


def _planted(
    found: int = 10, found_no_rule: int = 10, found_no_level: int = 10, found_no_merge: int = 10
) -> ev.Result:
    r = ev.Result("apartment", 0, "2025-01-06")
    r.planted_size = Counter({"spike >=6": 10})
    r.found_size = Counter({"spike >=6": found})
    r.found_size_no_rule = Counter({"spike >=6": found_no_rule})
    r.found_size_no_level = Counter({"spike >=6": found_no_level})
    r.found_size_no_merge = Counter({"spike >=6": found_no_merge})
    return r


def test_check_fails_unless_the_gate_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ev, "run", lambda **_k: ([_null(5)], [_planted()]))
    assert ev.main(["--check"]) == 1
    assert ev.main([]) == 0  # without --check only reported
    monkeypatch.setattr(ev, "run", lambda **_k: ([_null(1)], [_planted()]))
    assert ev.main(["--check"]) == 0
    # a cell above 2 (but at most 3) passes only with the owner's consent: exit 3
    monkeypatch.setattr(
        ev,
        "run",
        lambda **_k: (
            [_null(0)] * 6 + [_null(3, start="2025-07-07"), _null(2, start="2025-07-07")],
            [_planted()],
        ),
    )
    assert ev.main(["--check"]) == ev.CONSENT_EXIT
    # the weather rule must not cost more than 5 points of recall from 6 deviations
    monkeypatch.setattr(ev, "run", lambda **_k: ([_null(1)], [_planted(9, 10, 9, 9)]))
    assert ev.main(["--check"]) == 1
    # nor the level of the last days (ADR 117)
    monkeypatch.setattr(ev, "run", lambda **_k: ([_null(1)], [_planted(9, 9, 10, 9)]))
    assert ev.main(["--check"]) == 1
    # nor merging the anomalies into change points (ADR 118)
    monkeypatch.setattr(ev, "run", lambda **_k: ([_null(1)], [_planted(9, 9, 9, 10)]))
    assert ev.main(["--check"]) == 1


def test_gate_conditions() -> None:
    # pooled 1.5, but one cell at 3.5: the cell fails
    null = [_null(1, start=s) for s in ("2025-01-06", "2025-04-07", "2025-07-07")]
    null += [_null(2, start="2025-10-06")] * 3 + [_null(0, start="2025-10-06")] * 3
    null += [_null(6, start="2025-01-06")]
    out = ev.summarise(null, [_planted()])
    assert out["per_100_series_weeks"] == 1.5
    assert out["cell_max"] == 3.5
    assert out["cell_max_at"] == "apartment 2025-01-06"
    assert out["cells_above_consent"] == ["apartment 2025-01-06"]
    assert out["recall_loss_6sd"] == 0.0
    lo, hi = out["per_100_ci95"]
    assert lo < 1.5 < hi
    assert out["gate"]["checks"]["pooled"]
    assert not out["gate"]["checks"]["cells"]
    assert not out["gate"]["passed"]
    assert not out["gate"]["passed_with_consent"]
    assert out["gate"]["cells_needing_consent"] == ["apartment 2025-01-06"]


def test_no_events_of_6_deviations_fail_the_gate() -> None:
    out = ev.summarise([_null(0)], [])
    assert out["recall_loss_6sd"] is None
    assert not out["gate"]["checks"]["weather_rule_recall_loss"]
    assert out["level_recall_loss_6sd"] is None
    assert not out["gate"]["checks"]["level_recall_loss"]
    assert out["merge_recall_loss_6sd"] is None
    assert not out["gate"]["checks"]["merge_recall_loss"]


def test_the_interval_resamples_households() -> None:
    same = ev.cluster_interval([_null(1)] * 10)
    assert same == [1.0, 1.0]
    spread = ev.cluster_interval([_null(0)] * 5 + [_null(4)] * 5)
    assert spread is not None
    assert spread[0] < 2.0 < spread[1]


def test_size_bins() -> None:
    assert ev.size_bin(InsertedEvent("k", "spike", 0, 1, -6.0)) == "spike >=6"
    assert ev.size_bin(InsertedEvent("k", "dropout", 0, 1, 5.9)) == "dropout <6"
    assert ev.size_bin(InsertedEvent("k", "level_shift", 0, 1, -2.5)) == "level_shift 1-3"
    assert ev.size_bin(InsertedEvent("k", "level_shift", 0, 1, 3.0)) == "level_shift 3-5"
    assert ev.size_bin(InsertedEvent("k", "level_shift", 0, 1, 7.0)) == "level_shift >=6"


def test_without_weather_rule_keeps_everything_else() -> None:
    p = an.AnomalyParams(seed=3)
    q = ev.without_weather_rule(p)
    assert q.weather_min_effect_z == p.min_effect_z
    assert q.weather_min_shift_lr == p.min_shift_lr
    assert q.seed == 3


def test_without_level_keeps_everything_else() -> None:
    p = an.AnomalyParams(seed=3)
    assert p.level_days == 14
    q = ev.without_level(p)
    assert q.level_days == 0
    assert q.weather_min_effect_z == p.weather_min_effect_z
    assert q.seed == 3


def test_processes_do_not_change_the_result() -> None:
    kw = {"seeds": 1, "series": 20, "starts": ev.STARTS[:2], "archetypes": ("apartment",)}
    one = ev.run(**kw, first_seed=5)  # type: ignore[arg-type]
    two = ev.run(**kw, first_seed=5, jobs=2)  # type: ignore[arg-type]
    assert [(r.seed, r.anomalies) for r in one[0]] == [(r.seed, r.anomalies) for r in two[0]]
    assert [r.seed for r in one[0]] == [5, 5]
    assert [r.found_size for r in one[1]] == [r.found_size for r in two[1]]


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


def test_an_event_reported_as_a_change_point_is_found() -> None:
    """ADR 118: an anomaly after a change point is merged into it, so a change point on
    the series finds a drift from a day before the last possible split (7 days before
    the end of the data) or the drift's start, whichever is earlier, to its end."""
    drift = InsertedEvent("sensor.a", "drift", T - 5 * 24, T - 2 * 24, 6.0)
    near = {"entity_id": "sensor.a", "period_start": HOURS[T - 8 * 24], "score": 3.0}
    early = {**near, "period_start": HOURS[T - 8 * 24 - 1]}
    late = {**near, "period_start": HOURS[T - 1]}
    other = {**near, "entity_id": "sensor.b", "period_start": HOURS[T - 4 * 24]}
    assert ev.found_event(drift, "sensor.a", HOURS, [], [near])
    assert not ev.found_event(drift, "sensor.a", HOURS, [], [early])
    assert not ev.found_event(drift, "sensor.a", HOURS, [], [late])
    assert not ev.found_event(drift, "sensor.a", HOURS, [], [other])
    # an older event: from a day before its own start
    old = InsertedEvent("sensor.a", "drift", T - 12 * 24, T - 2 * 24, 6.0)
    day_before = {**near, "period_start": HOURS[T - 13 * 24]}
    two_days_before = {**near, "period_start": HOURS[T - 14 * 24]}
    assert ev.found_event(old, "sensor.a", HOURS, [], [day_before])
    assert not ev.found_event(old, "sensor.a", HOURS, [], [two_days_before])


def test_a_change_point_in_the_other_direction_finds_nothing() -> None:
    """The merge merges only an anomaly in the direction of the shift, so only such a
    change point reports the event; a dropout goes towards zero."""
    drift = InsertedEvent("sensor.a", "drift", T - 5 * 24, T - 2 * 24, 6.0)
    up = {"entity_id": "sensor.a", "period_start": HOURS[T - 6 * 24], "score": 3.0}
    down = {**up, "score": -3.0}
    assert ev.found_event(drift, "sensor.a", HOURS, [], [up])
    assert not ev.found_event(drift, "sensor.a", HOURS, [], [down])
    dropout = InsertedEvent("sensor.a", "dropout", T - 5 * 24, T - 2 * 24, 6.0)
    assert ev.found_event(dropout, "sensor.a", HOURS, [], [down], direction=-1.0)
    assert not ev.found_event(dropout, "sensor.a", HOURS, [], [up], direction=-1.0)


def test_a_dropout_goes_against_the_mean_before_it() -> None:
    h = generate(HouseholdSpec("apartment", 20, days=PARAMS.window_days + 1))
    j = next(
        i
        for i, s in enumerate(h.grid.series)
        if s.metric == "mean" and float(np.nanmean(h.grid.values[:, i])) > 0
    )
    key = h.grid.series[j].key
    assert ev.event_direction(InsertedEvent(key, "dropout", T - 50, T - 20, 4.0), h) == -1.0
    assert ev.event_direction(InsertedEvent(key, "spike", T - 50, T - 20, 4.0), h) == 1.0
    way = ev.event_direction(InsertedEvent(key, "dropout", T - 50, T - 20, 4.0), h)
    cp = {"entity_id": "x", "period_start": HOURS[T - 40], "score": -3.0}
    reported = InsertedEvent(key, "dropout", T - 50, T - 20, 4.0)
    assert ev.found_event(reported, "x", HOURS, [], [cp], direction=way)
    assert not ev.found_event(reported, "x", HOURS, [], [{**cp, "score": 3.0}], direction=way)
    h.grid.values[: T - 50, j] = np.nan  # no mean before it: any direction
    dropout = InsertedEvent(key, "dropout", T - 50, T - 20, 4.0)
    assert ev.event_direction(dropout, h) == 0.0
    down = {"entity_id": "x", "period_start": HOURS[T - 40], "score": -3.0}
    up = {**down, "score": 3.0}
    assert ev.change_point_reports(dropout, "x", HOURS, [down], 0.0)
    assert ev.change_point_reports(dropout, "x", HOURS, [up], 0.0)


def test_a_change_point_the_household_has_without_events_finds_nothing() -> None:
    """A change point the same household also has without the inserted events is not
    the event's, so it does not count for the recall (ADR 118)."""
    drift = InsertedEvent("sensor.a", "drift", T - 5 * 24, T - 2 * 24, 6.0)
    cp = {"entity_id": "sensor.a", "period_start": HOURS[T - 6 * 24], "score": 3.0}
    same = [("sensor.a", HOURS[T - 7 * 24])]
    assert ev.found_event(drift, "sensor.a", HOURS, [], [cp])
    assert not ev.found_event(drift, "sensor.a", HOURS, [], [cp], unrelated=same)
    assert ev.found_event(
        drift, "sensor.a", HOURS, [], [cp], unrelated=[("sensor.b", HOURS[T - 7 * 24])]
    )
    hit = {
        "entity_id": "sensor.a",
        "period_start": HOURS[T - 4 * 24],
        "period_end": HOURS[T - 3 * 24],
    }
    assert ev.found_event(drift, "sensor.a", HOURS, [hit], [cp], unrelated=same)


def test_without_merge_keeps_everything_else() -> None:
    p = an.AnomalyParams(seed=3)
    assert not p.anomalies_after_change_point
    q = ev.without_merge(p)
    assert q.anomalies_after_change_point
    assert (q.level_days, q.seed) == (p.level_days, 3)


def test_a_level_shift_needs_a_change_point_near_its_start() -> None:
    shift = InsertedEvent("sensor.a", "level_shift", T - 20 * 24, T, 3.0)
    near = {"entity_id": "sensor.a", "period_start": HOURS[T - 18 * 24], "score": 3.0}
    far = {"entity_id": "sensor.a", "period_start": HOURS[T - 60 * 24], "score": 3.0}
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


def test_detect_keeps_what_a_run_reports(monkeypatch: pytest.MonkeyPatch) -> None:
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
    cps = [
        {"entity_id": inside[0], "period_start": end - timedelta(days=10)},
        {"entity_id": inside[1], "period_start": end - timedelta(days=45)},  # too early
    ]
    seen = []

    def fake(g: corr.Grid, p: an.AnomalyParams) -> tuple[object, ...]:
        seen.append((g, p))
        return grid, cps, found, None

    monkeypatch.setattr(an, "detect", fake)
    params = ev.params_of(h, seed=3)
    _, kept, kept_cps = ev.detect(h, params)
    assert seen == [(h.grid, params)]  # the raw grid goes to the function the run calls
    assert [f["entity_id"] for f in kept] == inside[:2]
    assert [f["entity_id"] for f in kept_cps] == [inside[0]]


def test_score_null_counts_the_kept_series_and_the_weather(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = generate(HouseholdSpec("apartment", 20, days=PARAMS.window_days + 1))
    grid = corr.clean(h.grid, PARAMS.min_coverage, h.outside_temp)
    end = corr._to_dt(grid.hours[-1]) + timedelta(hours=1)
    week = {"period_start": end - timedelta(days=2), "period_end": end - timedelta(days=1)}
    found = [{"flags": ["weather"], **week}, {"flags": [], **week}]
    at = datetime(2025, 3, 30, tzinfo=UTC)
    monkeypatch.setattr(
        ev, "detect", lambda *_a: (grid, found, [{"entity_id": "x", "period_start": at}])
    )
    r = ev.score_null(h)
    outside = sum(1 for s in grid.series if s.entity_id == h.outside_temp)
    assert outside == 1  # the outside temperature is in the grid, not counted
    assert r.series == len(grid.series) - 1
    assert (r.anomalies, r.anomalies_weather, r.change_points) == (2, 1, 1)
    assert r.change_points_at == [("x", at)]  # passed to score_planted as unrelated
    assert r.weeks_scanned == r.series * PARAMS.recent_days / 7


def _strong_events() -> tuple[Household, list[InsertedEvent]]:
    """A household without events and three strong ones put in by hand, in the scanned
    week, on three different indoor means."""
    h = generate(HouseholdSpec("apartment", 30, days=PARAMS.window_days + 1, seed=1))
    t = len(h.grid.hours)
    means = [
        j
        for j, s in enumerate(h.grid.series)
        if s.metric == "mean" and s.entity_id != h.outside_temp
    ][:3]
    assert len(means) == 3
    events = []
    for j, (kind, start, end) in zip(
        means,
        (("spike", t - 60, t - 54), ("drift", t - 100, t - 28), ("dropout", t - 90, t - 30)),
        strict=True,
    ):
        x = h.grid.values[:, j]
        sd = float(np.nanstd(x))
        if kind == "spike":
            x[start:end] += 10 * sd
        elif kind == "drift":
            x[start:end] += np.linspace(0, 10 * sd, end - start)
        else:
            x[start:end] = 0.0
        events.append(InsertedEvent(h.grid.series[j].key, kind, start, end, 10.0))
    return h, events


def test_strong_spike_drift_and_dropout_are_found() -> None:
    h, events = _strong_events()
    h.events[:] = events
    r = ev.score_planted(h)
    assert r.planted == Counter({"spike": 1, "drift": 1, "dropout": 1})
    assert r.dropped == 0
    assert r.found == r.planted


def test_events_without_a_change_in_the_data_are_not_found() -> None:
    """The same events listed but not put in the data: what the run reports there would
    be false positives that the recall must not count."""
    _, events = _strong_events()
    clean = generate(HouseholdSpec("apartment", 30, days=PARAMS.window_days + 1, seed=1))
    clean.events[:] = events
    r = ev.score_planted(clean)
    assert sum(r.planted.values()) == 3
    assert sum(r.found.values()) == 0


def test_a_level_shift_needs_a_change_point_in_its_direction() -> None:
    shift = InsertedEvent("sensor.a", "level_shift", T - 20 * 24, T, 3.0)
    up = {"entity_id": "sensor.a", "period_start": HOURS[T - 19 * 24], "score": 2.5}
    down = {**up, "score": -2.5}
    assert ev.found_event(shift, "sensor.a", HOURS, [], [up])
    assert not ev.found_event(shift, "sensor.a", HOURS, [], [down])


def test_check_fails_without_households(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ev, "run", lambda **_k: ([], []))
    assert ev.main(["--check"]) == 1


# ---- where the planted events end (loss_by_size) -----------------------------------


def _ids(findings: list[dict[str, object]]) -> list[object]:
    return [(f["finding_id"], f["rank"]) for f in findings]


@pytest.mark.parametrize("start", [ev.STARTS[0], ev.STARTS[3]])
def test_the_open_detection_keeps_what_the_run_reports(start: datetime) -> None:
    """The open run changes no candidate, p or q: what it keeps is the run's findings."""
    h = generate(
        HouseholdSpec("apartment", 30, days=PARAMS.window_days + 1, start=start, events=True)
    )
    params = ev.params_of(h, seed=1)
    _, cps, anomalies, _ = an.detect(h.grid, params)
    run = ev.detect_open(h, params)
    assert _ids(run.reported_change_points) == _ids(cps)
    assert {f["finding_id"] for f in run.reported_anomalies} == {f["finding_id"] for f in anomalies}
    assert len(run.anomalies) >= len(run.ranked_anomalies) >= len(run.reported_anomalies)
    # every open candidate is one a run can report: it ends in the scanned week, on a
    # counted series, so detect()'s filters drop none of the open run's anomalies
    _, kept, _ = ev.detect(h, params)
    first, _ = ev.reported_from(corr._to_dt(h.grid.hours[-1]) + timedelta(hours=1), params)
    assert all(f["period_end"] > first for f in run.anomalies)
    assert all(f["entity_id"] != h.outside_temp for f in run.anomalies)
    assert {f["finding_id"] for f in kept} == {f["finding_id"] for f in run.reported_anomalies}


def _cand(entity: str, start: int, end: int, **kw: object) -> dict[str, object]:
    f: dict[str, object] = {
        "finding_id": f"{entity}-{start}",
        "entity_id": entity,
        "period_start": HOURS[start],
        "period_end": HOURS[end],
        "score": 8.0,
        "flags": [],
        "p_value": 0.001,
        "q_value": 0.01,
    }
    return f | kw


def _open_run(cands: list[dict[str, object]], ranked: int, reported: int) -> ev.OpenRun:
    return ev.OpenRun(cands, [], [], cands[:ranked], cands[:reported])


def test_a_lost_spike_names_the_step_that_lost_it() -> None:
    spike = InsertedEvent("k", "spike", T - 50, T - 47, 7.0)

    def where(**kw: object) -> str:
        run = _open_run([_cand("sensor.a", T - 49, T - 48, **kw)], 0, 0)
        return ev.stage(spike, "sensor.a", HOURS, run, PARAMS, hit=False)

    assert where(p_value=0.2, q_value=0.4) == "p"
    assert where(p_value=0.01, q_value=0.2) == "bh"
    assert where(flags=["weather"], score=4.0) == "weather"
    assert where() == "top"  # released, but not ranked into the top N
    cand = _cand("sensor.a", T - 49, T - 48)
    run = _open_run([cand], 1, 0)
    assert ev.stage(spike, "sensor.a", HOURS, run, PARAMS, hit=False) == "merged"
    # elsewhere, or on another series: no candidate
    run = _open_run([_cand("sensor.a", T - 30, T - 20), _cand("sensor.b", T - 49, T - 48)], 0, 0)
    assert ev.stage(spike, "sensor.a", HOURS, run, PARAMS, hit=False) == "no_candidate"
    assert ev.stage(spike, None, HOURS, run, PARAMS, hit=False) == "dropped"


def test_the_candidate_that_got_furthest_names_the_stage() -> None:
    spike = InsertedEvent("k", "spike", T - 50, T - 40, 7.0)
    weak = _cand("sensor.a", T - 49, T - 48, p_value=0.3, q_value=0.5)
    strong = _cand("sensor.a", T - 45, T - 44, p_value=0.01, q_value=0.1)
    run = _open_run([weak, strong], 0, 0)
    assert ev.stage(spike, "sensor.a", HOURS, run, PARAMS, hit=False) == "bh"


def test_a_found_event_says_how() -> None:
    spike = InsertedEvent("k", "spike", T - 50, T - 47, 7.0)
    cand = _cand("sensor.a", T - 49, T - 48)
    run = _open_run([cand], 1, 1)
    assert ev.stage(spike, "sensor.a", HOURS, run, PARAMS, hit=True, by_anomaly=True) == "found"
    # merged, but the change point reports it
    merged = _open_run([cand], 1, 0)
    assert ev.stage(spike, "sensor.a", HOURS, merged, PARAMS, hit=True) == "found_by_change_point"


def test_a_found_event_the_open_run_disagrees_on_is_inconsistent() -> None:
    spike = InsertedEvent("k", "spike", T - 50, T - 47, 7.0)
    cand = _cand("sensor.a", T - 49, T - 48)
    # the run reports an anomaly the open run does not, and the other way round
    run = _open_run([cand], 1, 0)
    assert ev.stage(spike, "sensor.a", HOURS, run, PARAMS, hit=True, by_anomaly=True) == (
        "inconsistent"
    )
    run = _open_run([cand], 1, 1)
    assert ev.stage(spike, "sensor.a", HOURS, run, PARAMS, hit=True) == "inconsistent"


def test_a_lost_level_shift_looks_at_change_points_near_it_in_its_direction() -> None:
    shift = InsertedEvent("k", "level_shift", T - 10 * 24, T, 4.0)
    near = _cand("sensor.a", T - 9 * 24, T - 1, p_value=0.01, q_value=0.2, score=3.0)
    wrong_way = {**near, "score": -3.0, "p_value": 0.001, "q_value": 0.001}
    run = ev.OpenRun([], [near, wrong_way], [], [], [])
    assert ev.stage(shift, "sensor.a", HOURS, run, PARAMS, hit=False) == "bh"
    far = {**near, "period_start": HOURS[T - 20 * 24]}
    run = ev.OpenRun([], [far, wrong_way], [], [], [])
    assert ev.stage(shift, "sensor.a", HOURS, run, PARAMS, hit=False) == "no_candidate"


def test_loss_by_size_in_the_order_of_the_pipeline() -> None:
    stages = Counter(
        {"spike >=6|merged": 1, "spike >=6|bh": 3, "spike >=6|found": 5, "drift <6|p": 2}
    )
    out = ev.loss_by_size(stages)
    assert out == {"drift <6": {"p": 2}, "spike >=6": {"found": 5, "bh": 3, "merged": 1}}
    assert list(out["spike >=6"]) == ["found", "bh", "merged"]


@pytest.mark.parametrize("archetype", ["apartment", "house_heat_pump"])
def test_every_planted_event_has_a_stage(archetype: str) -> None:
    """In every season: one stage per planted event, the found ones are the recall, and
    the open run never reports what the run does not find."""
    _, planted = ev.run(seeds=1, series=20, archetypes=(archetype,))
    for r in planted:
        assert sum(r.stages.values()) == sum(r.planted.values())
        found = sum(n for k, n in r.stages.items() if k.split("|")[1].startswith("found"))
        assert found == sum(r.found.values())
        assert not any(k.endswith("|inconsistent") for k in r.stages)
    by_size = ev.summarise([], planted)["loss_by_size"]
    sizes = sum((r.planted_size for r in planted), Counter())
    assert {k: sum(v.values()) for k, v in by_size.items()} == dict(sizes)


def test_a_reported_candidate_of_a_missed_event_is_inconsistent() -> None:
    spike = InsertedEvent("k", "spike", T - 50, T - 47, 7.0)
    run = _open_run([_cand("sensor.a", T - 49, T - 48)], 1, 1)
    assert ev.stage(spike, "sensor.a", HOURS, run, PARAMS, hit=False) == "inconsistent"


def test_a_found_level_shift_is_found() -> None:
    shift = InsertedEvent("k", "level_shift", T - 10 * 24, T, 4.0)
    near = _cand("sensor.a", T - 9 * 24, T - 1, score=3.0)
    run = ev.OpenRun([], [near], [near], [], [])
    assert ev.stage(shift, "sensor.a", HOURS, run, PARAMS, hit=True) == "found"
    # the run finds it, the open run keeps no change point there
    run = ev.OpenRun([], [near], [], [], [])
    assert ev.stage(shift, "sensor.a", HOURS, run, PARAMS, hit=True) == "inconsistent"


# ---- false anomalies by the deviation of the outside temperature -------------------


def test_outside_bins() -> None:
    assert [ev.outside_bin(z) for z in (0.0, -0.99, 1.0, -2.5, 3.0, -7.0)] == [
        "<1",
        "<1",
        "1-2",
        "2-3",
        ">=3",
        ">=3",
    ]
    assert ev.outside_bin(float("nan")) == "unknown"


@pytest.mark.parametrize("start", [ev.STARTS[0], ev.STARTS[3]])
def test_the_outside_deviation_is_the_one_the_weather_flag_uses(start: datetime) -> None:
    """Every candidate is flagged weather exactly when its mean |z| of the outside
    temperature reaches WEATHER_Z: the evaluation measures the flag's own deviation."""
    h = generate(HouseholdSpec("apartment", 30, days=PARAMS.window_days + 1, start=start))
    params = ev.params_of(h)
    run = ev.detect_open(h, params)
    grid = corr.clean(h.grid, params.min_coverage, params.outside_temp)
    tz = ev.outside_z(grid, params)
    assert tz is not None
    assert run.anomalies
    first = corr._to_dt(grid.hours[0])
    for f in run.anomalies:
        a = int((f["period_start"] - first).total_seconds() // 3600)
        b = int((f["period_end"] - first).total_seconds() // 3600) - 1
        m = ev._episode_mean(tz, a, b)
        flagged = bool(np.isfinite(m)) and abs(m) >= an.WEATHER_Z
        assert flagged == ("weather" in f["flags"]), f


def test_the_episode_deviation_is_the_absolute_value_of_the_mean() -> None:
    """As the flag (``anomalies._anomaly_flags``): a warm and a cold hour cancel out."""
    z = np.array([3.5, -3.5, 4.0, 4.0, np.nan])
    assert ev._episode_mean(z, 0, 1) == 0.0
    assert ev.outside_bin(ev._episode_mean(z, 2, 4)) == ">=3"
    assert np.isnan(ev._episode_mean(z, 4, 4))
    assert ev.outside_bin(ev._episode_mean(z, 4, 4)) == "unknown"
    # the flag of an episode with the same z
    sel = slice(2, 5)
    assert "weather" in an._anomaly_flags(3, sel, z, None, 0)
    assert "weather" not in an._anomaly_flags(3, slice(0, 2), z, None, 0)


def test_the_bins_follow_the_edges() -> None:
    assert ev.OUTSIDE_BINS[-2] == f">={an.WEATHER_Z:g}"
    assert len(ev.OUTSIDE_BINS) == len(ev.OUTSIDE_EDGES) + 2


def test_the_null_is_counted_by_the_outside_deviation() -> None:
    h = generate(HouseholdSpec("apartment", 20, days=PARAMS.window_days + 1))
    r = ev.score_null(h)
    assert sum(r.outside_anomalies.values()) == r.anomalies
    assert sum(r.outside_weeks.values()) == pytest.approx(r.weeks_scanned)
    assert "unknown" not in r.outside_weeks


def test_rates_by_the_outside_deviation() -> None:
    cold, mild = _null(2), _null(1, start="2025-07-07")
    cold.outside_anomalies, cold.outside_weeks = Counter({">=3": 2}), {">=3": 20.0, "<1": 80.0}
    mild.outside_anomalies, mild.outside_weeks = Counter({"<1": 1}), {"<1": 100.0}
    out = ev.summarise([cold, mild], [])
    assert out["null_by_outside_deviation"] == {
        "<1": {"anomalies": 1, "series_weeks": 180.0, "per_100": round(100 / 180, 4)},
        ">=3": {"anomalies": 2, "series_weeks": 20.0, "per_100": 10.0},
    }
    assert out["per_100_by_cell_and_outside_deviation"]["apartment 2025-01-06"] == {
        "<1": 0.0,
        ">=3": 10.0,
    }
