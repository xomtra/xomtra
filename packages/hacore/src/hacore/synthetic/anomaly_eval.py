"""Evaluation of the anomalies and change points on synthetic households (Gate β point 2).

    python -m hacore.synthetic.anomaly_eval --seeds 2 --series 100

Runs the detection of the nightly analysis (:func:`hacore.anomalies.detect`, which
``anomalies.run`` calls: clean -> change points v2 -> anomalies v2, default
``AnomalyParams``) on generated households and reports:

``null``    households without inserted events: every reported anomaly is counted as
            false. The rate is per 100 series-weeks of the **scanned** window (the
            ``recent_days`` a run reports anomalies for), not of the whole grid: a
            nightly run reports on the last week only, so this is the rate a user
            meets. The rate over the whole grid (as the cross-household null of
            ``hacore.public.crosshouse`` counts it) is reported beside it. Findings
            flagged ``weather`` are counted apart as well: the synthetic indoor
            climate follows the outside temperature, so a warm or cold spell moves it.
``planted`` the same households with inserted events (``HouseholdSpec.events``):
            the recall of spikes, dropouts and drifts that end inside the scanned
            window (an anomaly on the same series overlapping the event), and of level
            shifts that start inside the change-point window (a change point on the
            same series in the direction of the shift, within 7 days of its
            start). Only reported findings count (the scanned week, the
            change-point window), as in the null. An event on a series the
            cleaning drops counts as missed.

The households start in four seasons, since the change of the season is what moves an
indoor series most. The working target of Gate β is at most 1 false anomaly per 100
series-weeks; ADR 079 fixes how it is measured, so ``--check`` is not
used by CI yet: the nightly job only reports.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from hacore import anomalies as an
from hacore import correlations as corr
from hacore.synthetic.generator import (
    ARCHETYPES,
    Household,
    HouseholdSpec,
    InsertedEvent,
    generate,
)

# Mondays at midnight UTC, one per season.
STARTS = (
    datetime(2025, 1, 6, tzinfo=UTC),
    datetime(2025, 4, 7, tzinfo=UTC),
    datetime(2025, 7, 7, tzinfo=UTC),
    datetime(2025, 10, 6, tzinfo=UTC),
)
TARGET_PER_100 = 1.0  # false anomalies per 100 series-weeks (Gate β point 2)


@dataclass(slots=True)
class Result:
    archetype: str
    seed: int
    start: str
    series: int = 0
    weeks_scanned: float = 0.0
    weeks_grid: float = 0.0
    anomalies: int = 0
    anomalies_weather: int = 0
    change_points: int = 0
    planted: Counter[str] = field(default_factory=Counter)
    found: Counter[str] = field(default_factory=Counter)
    dropped: int = 0  # events on series the cleaning dropped (counted as missed)
    seconds: float = 0.0


def params_of(h: Household, seed: int = 0) -> an.AnomalyParams:
    """The default parameters of a nightly run on ``h``; the scanned windows and the
    detection both come from this one object."""
    return an.AnomalyParams(timezone=h.spec.timezone, outside_temp=h.outside_temp, seed=seed)


def detect(
    h: Household, params: an.AnomalyParams
) -> tuple[corr.Grid, list[dict[str, Any]], list[dict[str, Any]]]:
    """Anomalies and change points of ``h`` as the nightly run finds them
    (:func:`hacore.anomalies.detect`, the function ``anomalies.run`` calls), limited to
    what a run reports: anomalies ending in the scanned week, change points starting in
    the change-point window, on the counted series (not the outside temperature)."""
    grid, cps, found, _ = an.detect(h.grid, params)
    end = corr._to_dt(grid.hours[-1]) + timedelta(hours=1)
    first = end - timedelta(days=params.recent_days)
    first_cp = end - timedelta(days=params.changepoint_recent_days)
    found = [f for f in found if f["period_end"] > first and f["entity_id"] != h.outside_temp]
    cps = [f for f in cps if f["period_start"] >= first_cp and f["entity_id"] != h.outside_temp]
    return grid, found, cps


def score_null(h: Household, seed: int = 0) -> Result:
    params = params_of(h, seed)
    r = Result(h.spec.archetype, h.spec.seed, h.spec.start.date().isoformat())
    started = time.perf_counter()
    grid, found, cps = detect(h, params)
    r.seconds = round(time.perf_counter() - started, 2)
    r.series = sum(1 for s in grid.series if s.entity_id != h.outside_temp)
    r.weeks_scanned = r.series * params.recent_days / 7
    r.weeks_grid = r.series * len(grid.hours) / (24 * 7)
    r.anomalies = len(found)
    r.anomalies_weather = sum(1 for f in found if "weather" in f.get("flags", ()))
    r.change_points = len(cps)  # in the change-point window (changepoint_recent_days)
    return r


CHANGE_TOLERANCE = timedelta(days=7)  # a change point this close to a level shift finds it


def scanned(ev: InsertedEvent, t: int, params: an.AnomalyParams) -> bool:
    """Whether a run can report ``ev``: anomalies end inside the scanned week, level
    shifts start inside the window the change points are looked for in."""
    if ev.kind == "level_shift":
        return ev.start >= t - params.changepoint_recent_days * 24
    return ev.end > t - params.recent_days * 24


def found_event(
    ev: InsertedEvent,
    entity: str,
    hours: list[datetime],
    found: list[dict[str, Any]],
    cps: list[dict[str, Any]],
) -> bool:
    """Any reported anomaly on ``entity`` overlapping a spike, dropout or drift (an
    anomaly has no kind: the detector reports a deviation, not its shape); a reported
    change point on ``entity`` in the direction of a level shift and within
    :data:`CHANGE_TOLERANCE` of its start."""
    if ev.kind == "level_shift":
        at = hours[ev.start]
        return any(
            f["entity_id"] == entity
            and abs(f["period_start"] - at) <= CHANGE_TOLERANCE
            and float(f["score"]) * ev.size > 0
            for f in cps
        )
    lo, hi = hours[ev.start], hours[min(ev.end, len(hours)) - 1]
    return any(
        f["entity_id"] == entity and f["period_start"] <= hi and f["period_end"] > lo for f in found
    )


def score_planted(h: Household, seed: int = 0) -> Result:
    """Recall of the events a run can report. An event on a series the cleaning drops
    (too little coverage, a long dropout), or on a key the grid does not have, counts
    as missed, not as left out."""
    params = params_of(h, seed)
    r = Result(h.spec.archetype, h.spec.seed, h.spec.start.date().isoformat())
    grid, found, cps = detect(h, params)
    t = len(h.grid.hours)
    hours = [corr._to_dt(x) for x in h.grid.hours]
    entity = {s.key: s.entity_id for s in h.grid.series}
    kept = {s.entity_id for s in grid.series}
    for ev in h.events:
        if not scanned(ev, t, params):
            continue
        r.planted[ev.kind] += 1
        e = entity.get(ev.key)
        if e is None or e not in kept:
            r.dropped += 1
            continue
        r.found[ev.kind] += found_event(ev, e, hours, found, cps)
    return r


def _ratio(a: float, b: float) -> float | None:
    return round(a / b, 4) if b else None


def summarise(null: list[Result], planted: list[Result]) -> dict[str, Any]:
    anomalies = sum(r.anomalies for r in null)
    weather = sum(r.anomalies_weather for r in null)
    weeks = sum(r.weeks_scanned for r in null)
    grid = sum(r.weeks_grid for r in null)
    by_start: dict[str, dict[str, Any]] = {}
    for start in sorted({r.start for r in null}):
        rs = [r for r in null if r.start == start]
        by_start[start] = {
            "anomalies": sum(r.anomalies for r in rs),
            "per_100_series_weeks": _ratio(
                100 * sum(r.anomalies for r in rs), sum(r.weeks_scanned for r in rs)
            ),
        }
    by_archetype = {
        a: _ratio(
            100 * sum(r.anomalies for r in null if r.archetype == a),
            sum(r.weeks_scanned for r in null if r.archetype == a),
        )
        for a in sorted({r.archetype for r in null})
    }
    planted_n: Counter[str] = Counter()
    found_n: Counter[str] = Counter()
    for r in planted:
        planted_n.update(r.planted)
        found_n.update(r.found)
    return {
        "households": len(null),
        "series_weeks_scanned": round(weeks, 1),
        "null_anomalies": anomalies,
        "null_anomalies_weather": weather,
        "null_change_points": sum(r.change_points for r in null),
        "per_100_series_weeks": _ratio(100 * anomalies, weeks),
        "per_100_series_weeks_without_weather": _ratio(100 * (anomalies - weather), weeks),
        "per_100_series_weeks_of_grid": _ratio(100 * anomalies, grid),
        "target_per_100": TARGET_PER_100,
        "per_100_by_start": by_start,
        "per_100_by_archetype": by_archetype,
        "planted": dict(planted_n),
        "recall": {k: _ratio(found_n[k], planted_n[k]) for k in sorted(planted_n)},
        "planted_on_dropped_series": sum(r.dropped for r in planted),
        "seconds_per_household": _ratio(sum(r.seconds for r in null), len(null)),
    }


def run(
    *,
    seeds: int,
    series: int,
    starts: tuple[datetime, ...] = STARTS,
    archetypes: tuple[str, ...] = ARCHETYPES,
) -> tuple[list[Result], list[Result]]:
    days = an.AnomalyParams().window_days + 1
    null, planted = [], []
    for start in starts:
        for archetype in archetypes:
            for seed in range(seeds):
                spec = HouseholdSpec(archetype, series, days=days, seed=seed, start=start)
                null.append(score_null(generate(spec), seed))
                planted.append(score_planted(generate(_with_events(spec)), seed))
    return null, planted


def _with_events(spec: HouseholdSpec) -> HouseholdSpec:
    return replace(spec, events=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m hacore.synthetic.anomaly_eval")
    parser.add_argument("--seeds", type=int, default=2, help="households per archetype and season")
    parser.add_argument("--series", type=int, default=100)
    parser.add_argument(
        "--check",
        action="store_true",
        help=f"fail above {TARGET_PER_100:g} false anomalies per 100 scanned series-weeks",
    )
    args = parser.parse_args(argv)
    null, planted = run(seeds=args.seeds, series=args.series)
    out = summarise(null, planted)
    json.dump(out, sys.stdout, indent=2)
    print()
    rate = out["per_100_series_weeks"]
    return 1 if args.check and (rate is None or rate > TARGET_PER_100) else 0


if __name__ == "__main__":
    sys.exit(main())
