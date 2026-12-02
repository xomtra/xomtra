"""Evaluation of the anomalies and change points on synthetic households (Gate β point 2).

    python -m hacore.synthetic.anomaly_eval --seeds 2 --series 100

Runs the detection of the nightly analysis (:func:`hacore.anomalies.detect`, which
``anomalies.run`` calls: clean -> change points v2 -> anomalies v2, default
``AnomalyParams``) on generated households and reports:

``null``    households without inserted events: every reported anomaly is counted as
            false. The rate is per 100 series-weeks of the **scanned** window (the
            ``recent_days`` a run reports anomalies for), not of the whole grid: a
            nightly run reports on the last week only, so this is the rate a user
            meets (``hacore.public.crosshouse`` counts the same way, ADR 079). The
            rate over the whole grid is reported beside it. Findings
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
indoor series most. Gate β point 2 (ADR 079): at most 1.5 false anomalies per 100
scanned series-weeks pooled, the upper bound of its 95 % interval (bootstrap over
households, the cluster) at most 2, and no archetype x season cell above 3; ``--check``
exits 1 otherwise, and 3 when they hold but a cell above 2 still needs the owner's
consent in the gate report. Findings flagged ``weather`` need a stronger effect
(``AnomalyParams.weather_min_effect_z``, ``weather_min_shift_lr``); the recall with
that rule is reported beside the recall without it (the rule must not cost more than
5 percentage points on events of at least 6 deviations). The measurement of the gate
is preregistered in docs/analysis-evaluation.md (seeds, households, thresholds).

``loss_by_size`` says where each planted event of the scanned window ends in the
pipeline (:func:`stage`): found, or the first step that loses it (the cleaning, no
candidate, p, Benjamini-Hochberg, the weather rule, the top N, the merge into a change
point). It comes from one more detection with every gate open
(:func:`detect_open`) and changes no default: the evidence for the method of the
recall of the strong events (Gate 1.0), not a condition of the gate.

``null_by_outside_deviation`` splits the false anomalies by how far the outside
temperature was from its usual value during them (the absolute value of the mean z of
the outside temperature over the episode, as the ``weather`` flag computes it), against the scanned series-weeks spent at that
deviation: how much of the false rate the weather explains, per archetype x season
cell too. The evidence for the baseline adjusted for the outside temperature (Gate
1.0), not a condition of the gate.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import numpy.typing as npt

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
# Gate β point 2 (ADR 079): false anomalies per 100 scanned series-weeks.
TARGET_PER_100 = 1.5  # pooled
TARGET_UPPER = 2.0  # upper bound of the 95 % interval
TARGET_CELL = 3.0  # each archetype x season cell
CELL_CONSENT = 2.0  # a cell above this needs the owner's consent in the gate report
MAX_RECALL_LOSS = 0.05  # of the weather rule, events of at least 6 deviations
MAX_LEVEL_RECALL_LOSS = 0.05  # of the level of the last days (ADR 117), the same events
MAX_MERGE_RECALL_LOSS = 0.05  # of merging anomalies into change points (ADR 118)
BOOTSTRAP = 2000
CONSENT_EXIT = 3  # --check: the conditions hold, a cell above 2 waits for consent (argparse uses 2)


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
    # by kind and size ("spike >=6", "level_shift 1-3"); found without the weather rule
    planted_size: Counter[str] = field(default_factory=Counter)
    found_size: Counter[str] = field(default_factory=Counter)
    found_size_no_rule: Counter[str] = field(default_factory=Counter)
    found_size_no_level: Counter[str] = field(default_factory=Counter)
    found_size_no_merge: Counter[str] = field(default_factory=Counter)
    # ADR 118: anomalies merged into a change point (all, and those of |z| >= 6), the
    # events of at least 6 deviations whose anomaly the merge removed, and of those the
    # ones a change point still reports
    merged: int = 0
    merged_6sd: int = 0
    hidden_by_merge: Counter[str] = field(default_factory=Counter)
    hidden_reported: Counter[str] = field(default_factory=Counter)
    unrelated_change_points: int = 0  # change-point credits refused: the null run has it too
    change_points_at: list[tuple[str, datetime]] = field(default_factory=list)
    dropped: int = 0  # events on series the cleaning dropped (counted as missed)
    # by |z| of the outside temperature (:func:`outside_bin`): false anomalies, and the
    # scanned series-weeks at that deviation
    outside_anomalies: Counter[str] = field(default_factory=Counter)
    outside_weeks: dict[str, float] = field(default_factory=dict)
    # "size|stage" (:func:`stage`): where the planted events end in the pipeline
    stages: Counter[str] = field(default_factory=Counter)
    scanned_week: str = ""  # the dates of the week a run reports (the cell label is the start)
    seconds: float = 0.0


def params_of(h: Household, seed: int = 0) -> an.AnomalyParams:
    """The default parameters of a nightly run on ``h``; the scanned windows and the
    detection both come from this one object."""
    return an.AnomalyParams(timezone=h.spec.timezone, outside_temp=h.outside_temp, seed=seed)


def without_weather_rule(params: an.AnomalyParams) -> an.AnomalyParams:
    """``params`` with findings flagged ``weather`` held to the same effect as the rest."""
    return replace(
        params,
        weather_min_effect_z=params.min_effect_z,
        weather_min_shift_lr=params.min_shift_lr,
    )


def without_merge(params: an.AnomalyParams) -> an.AnomalyParams:
    """``params`` with the anomalies after a change point reported too (before ADR 118)."""
    return replace(params, anomalies_after_change_point=True)


def without_level(params: an.AnomalyParams) -> an.AnomalyParams:
    """``params`` with the usual level from the whole baseline (before ADR 117)."""
    return replace(params, level_days=0)


def size_bin(ev: InsertedEvent) -> str:
    """``kind size``: level shifts of 1-3 and 3-5 deviations (the generator inserts
    1-5), the other events below and from 6 deviations (the events the weather rule
    must not lose); a larger level shift would count from 6 too."""
    size = abs(ev.size)
    if size >= 6:
        return f"{ev.kind} >=6"
    if ev.kind == "level_shift":
        return f"{ev.kind} {'1-3' if size < 3 else '3-5'}"
    return f"{ev.kind} <6"


def reported_from(end: datetime, params: an.AnomalyParams) -> tuple[datetime, datetime]:
    """From when a run that ends at ``end`` reports anomalies (the scanned week: they end
    after it) and change points (they start at or after it)."""
    return (
        end - timedelta(days=params.recent_days),
        end - timedelta(days=params.changepoint_recent_days),
    )


def detect(
    h: Household, params: an.AnomalyParams
) -> tuple[corr.Grid, list[dict[str, Any]], list[dict[str, Any]]]:
    """Anomalies and change points of ``h`` as the nightly run finds them
    (:func:`hacore.anomalies.detect`, the function ``anomalies.run`` calls), limited to
    what a run reports: anomalies ending in the scanned week, change points starting in
    the change-point window, on the counted series (not the outside temperature)."""
    grid, cps, found, _ = an.detect(h.grid, params)
    first, first_cp = reported_from(corr._to_dt(grid.hours[-1]) + timedelta(hours=1), params)
    found = [f for f in found if f["period_end"] > first and f["entity_id"] != h.outside_temp]
    cps = [f for f in cps if f["period_start"] >= first_cp and f["entity_id"] != h.outside_temp]
    return grid, found, cps


def scanned_week(grid: corr.Grid, params: an.AnomalyParams) -> str:
    """``first/last`` date of the week a run on ``grid`` reports (UTC): the cells are
    labelled by the start of the data, 90 days earlier, so the label alone misleads (the
    cell 2025-01-06 reports the turn of March and April)."""
    end = corr._to_dt(grid.hours[-1]) + timedelta(hours=1)
    first = end - timedelta(days=params.recent_days)
    return f"{first.date().isoformat()}/{(end - timedelta(hours=1)).date().isoformat()}"


def cluster_share(null: list[Result], top: int = 3) -> dict[str, float | None]:
    """Per cell, the share of its false anomalies in its ``top`` households with the
    most: a high share means a few households (their weather, their people) make the
    cell, not the method in general."""
    out: dict[str, float | None] = {}
    for key in sorted({(r.archetype, r.start) for r in null}):
        counts = sorted((r.anomalies for r in null if (r.archetype, r.start) == key), reverse=True)
        out[" ".join(key)] = _ratio(sum(counts[:top]), sum(counts))
    return out


# Edges of |z| of the outside temperature; from WEATHER_Z an anomaly is flagged weather.
OUTSIDE_EDGES = (1.0, 2.0, an.WEATHER_Z)
OUTSIDE_BINS = (
    f"<{OUTSIDE_EDGES[0]:g}",
    *(f"{lo:g}-{hi:g}" for lo, hi in zip(OUTSIDE_EDGES, OUTSIDE_EDGES[1:], strict=False)),
    f">={OUTSIDE_EDGES[-1]:g}",
    "unknown",
)


def outside_bin(z: float) -> str:
    """The bin of the absolute value of a z of the outside temperature (``unknown``
    without one)."""
    if not np.isfinite(z):
        return "unknown"
    return OUTSIDE_BINS[int(np.searchsorted(OUTSIDE_EDGES, abs(z), side="right"))]


def outside_z(grid: corr.Grid, params: an.AnomalyParams) -> npt.NDArray[np.float64] | None:
    """z of the outside temperature in every hour of ``grid`` (cleaned), against its
    usual hour of the week over the baseline: what the anomalies' ``weather`` flag
    averages over an episode (:func:`hacore.anomalies.detect_anomalies_v2`)."""
    j = next(
        (
            i
            for i, s in enumerate(grid.series)
            if s.entity_id == params.outside_temp and s.metric == "mean"
        ),
        None,
    )
    t_len = len(grid.hours)
    first_recent = t_len - params.recent_days * 24
    if j is None or first_recent <= 0:
        return None
    idx = np.arange(t_len)
    baseline = (idx < first_recent) & (idx >= first_recent - params.baseline_days * 24)
    values = grid.values[:, [j]]
    how = (grid.local_dow - 1) * 24 + grid.local_hour
    exp = an.expectation(
        values, how, grid.local_hour, baseline, [grid.series[j]], level_days=params.level_days
    )
    z = an._z(values, exp, an.scale_floor(values, baseline, exp))
    return np.asarray(z[:, 0], dtype=np.float64)


def _episode_mean(z: npt.NDArray[np.float64], a: int, b: int) -> float:
    """Mean of the known signed ``z`` in hours ``a`` .. ``b``, NaN when none is known. The
    ``weather`` flag compares the absolute value of this mean with WEATHER_Z (it takes 0
    when none is known, so it does not flag; the report counts such an episode as
    ``unknown``)."""
    known = z[a : b + 1][~np.isnan(z[a : b + 1])]
    return float(known.mean()) if known.size else float("nan")


def count_by_outside(
    r: Result, grid: corr.Grid, params: an.AnomalyParams, found: list[dict[str, Any]]
) -> None:
    """The false anomalies of ``r`` and its scanned series-weeks by the deviation of the
    outside temperature: an anomaly by its mean over the episode, a scanned hour by its
    own."""
    tz = outside_z(grid, params)
    first = corr._to_dt(grid.hours[0])
    recent = params.recent_days * 24
    if tz is None:
        r.outside_anomalies["unknown"] += len(found)
        r.outside_weeks["unknown"] = r.outside_weeks.get("unknown", 0.0) + r.series * recent / 168
        return
    for f in found:
        a = int((f["period_start"] - first).total_seconds() // 3600)
        b = int((f["period_end"] - first).total_seconds() // 3600) - 1
        r.outside_anomalies[outside_bin(_episode_mean(tz, a, b))] += 1
    for z in tz[-recent:]:
        k = outside_bin(float(z))
        r.outside_weeks[k] = r.outside_weeks.get(k, 0.0) + r.series / 168


def score_null(h: Household, seed: int = 0) -> Result:
    params = params_of(h, seed)
    r = Result(h.spec.archetype, h.spec.seed, h.spec.start.date().isoformat())
    started = time.perf_counter()
    grid, found, cps = detect(h, params)
    r.seconds = round(time.perf_counter() - started, 2)
    _, found_nm, _ = detect(h, without_merge(params))
    r.merged = len(found_nm) - len(found)
    r.merged_6sd = _strong(found_nm) - _strong(found)
    r.change_points_at = [(f["entity_id"], f["period_start"]) for f in cps]
    r.scanned_week = scanned_week(grid, params)
    r.series = sum(1 for s in grid.series if s.entity_id != h.outside_temp)
    r.weeks_scanned = r.series * params.recent_days / 7
    r.weeks_grid = r.series * len(grid.hours) / (24 * 7)
    r.anomalies = len(found)
    r.anomalies_weather = sum(1 for f in found if "weather" in f.get("flags", ()))
    r.change_points = len(cps)  # in the change-point window (changepoint_recent_days)
    count_by_outside(r, grid, params, found)
    return r


CHANGE_TOLERANCE = timedelta(days=7)  # a change point this close to a level shift finds it
# ADR 118: a change point reports a spike, dropout or drift from this long before the
# earlier of the event's start and the last split the change points can have (at least
# MIN_AFTER_DAYS of data after it, so for an event of the scanned week the start of
# that week at the latest), to the event's end: the split is a local day, and on the
# exploratory seeds 0-9 the change point of a drift came 35 hours before its start.
CHANGE_POINT_LEAD = timedelta(days=1)


def _strong(found: list[dict[str, Any]]) -> int:
    return sum(1 for f in found if abs(float(f.get("score", 0))) >= 6)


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
    *,
    unrelated: Sequence[tuple[str, datetime]] = (),
    direction: float | None = None,
) -> bool:
    """Any reported anomaly on ``entity`` overlapping a spike, dropout or drift (an
    anomaly has no kind: the detector reports a deviation, not its shape), or a change
    point on ``entity`` in the event's ``direction`` (the sign of its size when not
    given; a dropout goes towards zero) that reports it (:func:`change_point_reports`,
    ADR 118) unless ``unrelated`` (the change points of the same household without
    events) has one there too, in any direction; a reported change point on ``entity``
    in the direction of a level shift and within :data:`CHANGE_TOLERANCE` of its
    start."""
    if ev.kind == "level_shift":
        at = hours[ev.start]
        return any(
            f["entity_id"] == entity
            and abs(f["period_start"] - at) <= CHANGE_TOLERANCE
            and float(f["score"]) * ev.size > 0
            for f in cps
        )
    if anomaly_found(ev, entity, hours, found):
        return True
    sign = ev.size if direction is None else direction
    return change_point_reports(ev, entity, hours, cps, sign) and not change_point_reports(
        ev, entity, hours, [{"entity_id": e, "period_start": at} for e, at in unrelated], None
    )


def anomaly_found(
    ev: InsertedEvent, entity: str, hours: list[datetime], found: list[dict[str, Any]]
) -> bool:
    lo, hi = hours[ev.start], hours[min(ev.end, len(hours)) - 1]
    return any(
        f["entity_id"] == entity and f["period_start"] <= hi and f["period_end"] > lo for f in found
    )


def change_point_reports(
    ev: InsertedEvent,
    entity: str,
    hours: list[datetime],
    cps: list[dict[str, Any]],
    sign: float | None,
) -> bool:
    """ADR 118: an anomaly after a change point is reported as that change point, so a
    change point on ``entity`` from :data:`CHANGE_POINT_LEAD` before the earlier of the
    event's start and the last possible split to the event's end reports the event, when
    it shifts in the direction ``sign`` (any direction with None or 0), as the merge merges
    only an anomaly in the direction of the shift."""
    lo, hi = hours[ev.start], hours[min(ev.end, len(hours)) - 1]
    last_split = hours[-1] + timedelta(hours=1) - timedelta(days=an.MIN_AFTER_DAYS)
    first = min(lo, last_split) - CHANGE_POINT_LEAD
    return any(
        f["entity_id"] == entity
        and first <= f["period_start"] <= hi
        and (not sign or float(f["score"]) * sign > 0)
        for f in cps
    )


def event_direction(ev: InsertedEvent, h: Household) -> float:
    """The sign of the change an event makes: a dropout sets the values to zero, so it
    goes against the series' mean before it (0, any direction, when that mean is 0 or
    unknown); the other events add their size."""
    if ev.kind != "dropout":
        return float(np.sign(ev.size))
    j = next(i for i, s in enumerate(h.grid.series) if s.key == ev.key)
    before = h.grid.values[: ev.start, j]
    known = before[~np.isnan(before)]
    return -float(np.sign(known.mean())) if known.size else 0.0


# Where an event ends in the pipeline, in its order (:func:`stage`). ``found`` and
# ``found_by_change_point`` are reported; the rest name the first step that loses it.
STAGES = (
    "found",
    "found_by_change_point",
    "dropped",  # the cleaning dropped the series
    "no_candidate",  # no episode (|z| below the effect, beyond the strongest 3) or no shift
    "p",  # p above max_q
    "bh",  # p at most max_q, q above it (Benjamini-Hochberg)
    "weather",  # held back by the weather rule (ADR 079)
    "top",  # below the top N of the run
    "merged",  # merged into a change point (ADR 118)
    "inconsistent",  # reported by the open run but not found: a defect of this module
)
_PIPELINE = ("p", "bh", "weather", "top", "merged", "found")  # how far a candidate got


@dataclass(slots=True)
class OpenRun:
    """Every candidate of a run with its p and q (all gates open) and what a run keeps
    of them: the reported change points and the anomalies before and after the merge."""

    anomalies: list[dict[str, Any]]
    change_points: list[dict[str, Any]]
    reported_change_points: list[dict[str, Any]]
    ranked_anomalies: list[dict[str, Any]]
    reported_anomalies: list[dict[str, Any]]


def _open(params: an.AnomalyParams) -> an.AnomalyParams:
    """``params`` releasing every candidate: q up to 1, no weather rule, no top N. The
    candidates, p and q do not depend on these (BH runs over all candidates)."""
    return replace(
        params,
        max_q=1.0,
        top=sys.maxsize,
        weather_min_effect_z=params.min_effect_z,
        weather_min_shift_lr=params.min_shift_lr,
    )


def _kept(
    cands: list[dict[str, Any]], params: an.AnomalyParams, weather_min: float, key: Any
) -> list[dict[str, Any]]:
    """What a run releases of ``cands``: q, the weather rule, then its top N."""
    out = [
        dict(f)
        for f in cands
        if f["q_value"] <= params.max_q and not an._held_for_weather(f, weather_min)
    ]
    return an._rank(out, params.top, key=key)


def detect_open(h: Household, params: an.AnomalyParams) -> OpenRun:
    """The detection of :func:`hacore.anomalies.detect` with every gate open, and what a
    run with ``params`` keeps: the same functions, so the kept findings are the run's
    (a test holds them equal). The anomalies take the change points the run reports, as
    the run does: they only flag ``level_shift`` and leave days after a change out of
    the reference, so the candidates, p and q of the anomalies are the run's."""
    grid = corr.clean(h.grid, params.min_coverage, params.outside_temp)
    wide = _open(params)
    cps, _ = an.detect_change_points_v2(grid, wide)
    reported_cps = _kept(
        cps, params, params.weather_min_shift_lr, lambda f: -abs(float(f["score"]))
    )
    anomalies, _ = an.detect_anomalies_v2(grid, wide, an._shift_hours(grid, reported_cps))
    ranked = _kept(
        anomalies,
        params,
        params.weather_min_effect_z,
        lambda f: (f["q_value"], -abs(float(f["score"]))),
    )
    reported, _ = an.merge_into_change_points(ranked, reported_cps, params)
    return OpenRun(anomalies, cps, reported_cps, ranked, reported)


def stage(
    ev: InsertedEvent,
    entity: str | None,
    hours: list[datetime],
    run: OpenRun,
    params: an.AnomalyParams,
    *,
    hit: bool,
    by_anomaly: bool = False,
) -> str:
    """Where ``ev`` ends (:data:`STAGES`): found when ``hit`` (``by_anomaly``: the run
    reports an anomaly overlapping it; otherwise a change point reports it); otherwise,
    of its candidates (anomalies overlapping it, or change points near a level shift and
    in its direction), the one that went furthest names the step that lost it. Where the
    open run and the run disagree, ``inconsistent``: a defect of this module."""
    if entity is None:
        return "dropped"
    if ev.kind == "level_shift":
        at = hours[ev.start]
        _, first_cp = reported_from(hours[-1] + timedelta(hours=1), params)
        cands = [
            f
            for f in run.change_points
            if f["entity_id"] == entity
            and f["period_start"] >= first_cp
            and abs(f["period_start"] - at) <= CHANGE_TOLERANCE
            and float(f["score"]) * ev.size > 0
        ]
        kept, weather_min, merged = run.reported_change_points, params.weather_min_shift_lr, None
        reported = {f["finding_id"] for f in kept} & {f["finding_id"] for f in cands}
        if hit:
            return "found" if reported else "inconsistent"
    else:
        lo, hi = hours[ev.start], hours[min(ev.end, len(hours)) - 1]
        cands = [
            f
            for f in run.anomalies
            if f["entity_id"] == entity and f["period_start"] <= hi and f["period_end"] > lo
        ]
        kept, weather_min = run.ranked_anomalies, params.weather_min_effect_z
        merged = {f["finding_id"] for f in run.reported_anomalies}
        if hit:
            if anomaly_found(ev, entity, hours, run.reported_anomalies) != by_anomaly:
                return "inconsistent"
            return "found" if by_anomaly else "found_by_change_point"
    if not cands:
        return "no_candidate"
    kept_ids = {f["finding_id"] for f in kept}

    def reached(f: dict[str, Any]) -> str:
        if f["p_value"] > params.max_q:
            return "p"
        if f["q_value"] > params.max_q:
            return "bh"
        if an._held_for_weather(f, weather_min):
            return "weather"
        if f["finding_id"] not in kept_ids:
            return "top"
        # kept but not reported: only the merge removes a kept anomaly
        return "merged" if merged is not None and f["finding_id"] not in merged else "found"

    furthest = max((reached(f) for f in cands), key=_PIPELINE.index)
    # a reported candidate finds the event by the same rule as ``hit``; should the two
    # ever disagree, the report says so instead of counting a missed event as found
    return "inconsistent" if furthest == "found" else furthest


def score_planted(
    h: Household, seed: int = 0, unrelated: Sequence[tuple[str, datetime]] = ()
) -> Result:
    """Recall of the events a run can report. An event on a series the cleaning drops
    (too little coverage, a long dropout), or on a key the grid does not have, counts
    as missed, not as left out. ``unrelated``: the change points of the same household
    without events, which find no event (:func:`found_event`)."""
    params = params_of(h, seed)
    r = Result(h.spec.archetype, h.spec.seed, h.spec.start.date().isoformat())
    grid, found, cps = detect(h, params)
    _, found_nr, cps_nr = detect(h, without_weather_rule(params))
    _, found_nl, cps_nl = detect(h, without_level(params))
    _, found_nm, cps_nm = detect(h, without_merge(params))
    wide = detect_open(h, params)
    r.merged = len(found_nm) - len(found)
    r.merged_6sd = _strong(found_nm) - _strong(found)
    t = len(h.grid.hours)
    hours = [corr._to_dt(x) for x in h.grid.hours]
    entity = {s.key: s.entity_id for s in h.grid.series}
    kept = {s.entity_id for s in grid.series}
    for ev in h.events:
        if not scanned(ev, t, params):
            continue
        r.planted[ev.kind] += 1
        r.planted_size[size_bin(ev)] += 1
        e = entity.get(ev.key)
        if e is None or e not in kept:
            r.dropped += 1
            r.stages[f"{size_bin(ev)}|dropped"] += 1
            continue
        size = size_bin(ev)
        way = event_direction(ev, h)
        hit, hit_nr, hit_nl, hit_nm = (
            found_event(ev, e, hours, f, c, unrelated=unrelated, direction=way)
            for f, c in ((found, cps), (found_nr, cps_nr), (found_nl, cps_nl), (found_nm, cps_nm))
        )
        r.found[ev.kind] += hit
        r.found_size[size] += hit
        r.found_size_no_rule[size] += hit_nr
        r.found_size_no_level[size] += hit_nl
        r.found_size_no_merge[size] += hit_nm
        by_anomaly = anomaly_found(ev, e, hours, found)
        r.stages[f"{size}|{stage(ev, e, hours, wide, params, hit=hit, by_anomaly=by_anomaly)}"] += 1
        if ev.kind == "level_shift" or anomaly_found(ev, e, hours, found):
            continue
        r.unrelated_change_points += change_point_reports(ev, e, hours, cps, way) and not hit
        if size.endswith(">=6") and anomaly_found(ev, e, hours, found_nm):
            r.hidden_by_merge[ev.kind] += 1
            r.hidden_reported[ev.kind] += hit
    return r


def _ratio(a: float, b: float) -> float | None:
    return round(a / b, 4) if b else None


def cluster_interval(null: list[Result], resamples: int = BOOTSTRAP) -> list[float] | None:
    """95 % interval of the pooled rate by resampling whole households (the cluster:
    the series of one household share its weather and its people)."""
    if not null:
        return None
    a = np.array([r.anomalies for r in null], dtype=np.float64)
    w = np.array([r.weeks_scanned for r in null], dtype=np.float64)
    idx = np.random.default_rng(0).integers(0, len(null), (resamples, len(null)))
    with np.errstate(all="ignore"):
        rates = 100 * a[idx].sum(axis=1) / w[idx].sum(axis=1)
    lo, hi = np.nanpercentile(rates, [2.5, 97.5])
    return [round(float(lo), 4), round(float(hi), 4)]


def cells(null: list[Result]) -> dict[str, float | None]:
    """The rate per archetype x season (start date)."""
    out: dict[str, float | None] = {}
    for key in sorted({(r.archetype, r.start) for r in null}):
        rs = [r for r in null if (r.archetype, r.start) == key]
        out[" ".join(key)] = _ratio(
            100 * sum(r.anomalies for r in rs), sum(r.weeks_scanned for r in rs)
        )
    return out


def by_outside(null: list[Result]) -> dict[str, dict[str, float | None]]:
    """Pooled false anomalies, scanned series-weeks and their rate by the deviation of
    the outside temperature (:func:`outside_bin`), bins without either left out."""
    a: Counter[str] = sum((r.outside_anomalies for r in null), Counter())
    w = {k: sum(r.outside_weeks.get(k, 0.0) for r in null) for k in OUTSIDE_BINS}
    return {
        k: {
            "anomalies": a[k],
            "series_weeks": round(w[k], 1),
            "per_100": _ratio(100 * a[k], w[k]),
        }
        for k in OUTSIDE_BINS
        if a[k] or w[k]
    }


def cells_by_outside(null: list[Result]) -> dict[str, dict[str, float | None]]:
    """The rate per archetype x season cell and deviation of the outside temperature."""
    out: dict[str, dict[str, float | None]] = {}
    for key in sorted({(r.archetype, r.start) for r in null}):
        rs = [r for r in null if (r.archetype, r.start) == key]
        out[" ".join(key)] = {k: v["per_100"] for k, v in by_outside(rs).items()}
    return out


def gate(out: dict[str, Any]) -> dict[str, Any]:
    """The conditions of Gate β point 2 (ADR 079) on a summary."""
    rate, interval = out["per_100_series_weeks"], out["per_100_ci95"]
    cell = out["cell_max"]
    loss = out["recall_loss_6sd"]
    level_loss = out["level_recall_loss_6sd"]
    merge_loss = out["merge_recall_loss_6sd"]
    checks = {
        "pooled": rate is not None and rate <= TARGET_PER_100,
        "upper_bound": interval is not None and interval[1] <= TARGET_UPPER,
        "cells": cell is not None and cell <= TARGET_CELL,
        "weather_rule_recall_loss": loss is not None and loss <= MAX_RECALL_LOSS,
        "level_recall_loss": level_loss is not None and level_loss <= MAX_LEVEL_RECALL_LOSS,
        "merge_recall_loss": merge_loss is not None and merge_loss <= MAX_MERGE_RECALL_LOSS,
    }
    return {
        "targets": {
            "pooled": TARGET_PER_100,
            "upper_bound": TARGET_UPPER,
            "cell": TARGET_CELL,
            "cell_needs_consent_above": CELL_CONSENT,
            "weather_rule_recall_loss": MAX_RECALL_LOSS,
            "level_recall_loss": MAX_LEVEL_RECALL_LOSS,
            "merge_recall_loss": MAX_MERGE_RECALL_LOSS,
        },
        "checks": checks,
        "cells_needing_consent": out["cells_above_consent"],
        # the conditions hold and no cell is above 2; with such cells the gate passes
        # only once the owner's consent is written in the gate report
        "passed": all(checks.values()) and not out["cells_above_consent"],
        "passed_with_consent": all(checks.values()),
    }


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
    size_n: Counter[str] = Counter()
    size_found: Counter[str] = Counter()
    size_found_nr: Counter[str] = Counter()
    size_found_nl: Counter[str] = Counter()
    size_found_nm: Counter[str] = Counter()
    stages: Counter[str] = Counter()
    for r in planted:
        stages.update(r.stages)
        planted_n.update(r.planted)
        found_n.update(r.found)
        size_n.update(r.planted_size)
        size_found.update(r.found_size)
        size_found_nr.update(r.found_size_no_rule)
        size_found_nl.update(r.found_size_no_level)
        size_found_nm.update(r.found_size_no_merge)
    by_cell = cells(null)
    known = {k: v for k, v in by_cell.items() if v is not None}
    big = [k for k in size_n if k.endswith(">=6")]
    losses = [(size_found_nr[k] - size_found[k]) / size_n[k] for k in big if size_n[k]]
    level_losses = [(size_found_nl[k] - size_found[k]) / size_n[k] for k in big if size_n[k]]
    merge_losses = [(size_found_nm[k] - size_found[k]) / size_n[k] for k in big if size_n[k]]
    out: dict[str, Any] = {
        "households": len(null),
        "series_weeks_scanned": round(weeks, 1),
        "null_anomalies": anomalies,
        "null_anomalies_weather": weather,
        "null_change_points": sum(r.change_points for r in null),
        # false change points, per 100 counted series (looked for over the last 30 days)
        "null_change_points_per_100_series": _ratio(
            100 * sum(r.change_points for r in null), sum(r.series for r in null)
        ),
        "per_100_series_weeks": _ratio(100 * anomalies, weeks),
        "per_100_ci95": cluster_interval(null),
        "per_100_series_weeks_without_weather": _ratio(100 * (anomalies - weather), weeks),
        "per_100_series_weeks_of_grid": _ratio(100 * anomalies, grid),
        "target_per_100": TARGET_PER_100,
        "per_100_by_start": by_start,
        "per_100_by_archetype": by_archetype,
        "per_100_by_cell": by_cell,
        "cell_max": max(known.values()) if known else None,
        "cell_max_at": max(known, key=lambda k: known[k]) if known else None,
        "cells_above_consent": sorted(k for k, v in known.items() if v > CELL_CONSENT),
        "scanned_week_by_start": {
            start: sorted({r.scanned_week for r in null if r.start == start})
            for start in sorted({r.start for r in null})
        },
        "top3_household_share_by_cell": cluster_share(null),
        "null_by_outside_deviation": by_outside(null),
        "per_100_by_cell_and_outside_deviation": cells_by_outside(null),
        "planted": dict(planted_n),
        "recall": {k: _ratio(found_n[k], planted_n[k]) for k in sorted(planted_n)},
        "planted_by_size": dict(sorted(size_n.items())),
        "recall_by_size": {k: _ratio(size_found[k], size_n[k]) for k in sorted(size_n)},
        "recall_by_size_without_weather_rule": {
            k: _ratio(size_found_nr[k], size_n[k]) for k in sorted(size_n)
        },
        "recall_loss_6sd": round(max(losses), 4) if losses else None,
        "recall_by_size_without_level": {
            k: _ratio(size_found_nl[k], size_n[k]) for k in sorted(size_n)
        },
        "level_recall_loss_6sd": round(max(level_losses), 4) if level_losses else None,
        "recall_by_size_without_merge": {
            k: _ratio(size_found_nm[k], size_n[k]) for k in sorted(size_n)
        },
        "merge_recall_loss_6sd": round(max(merge_losses), 4) if merge_losses else None,
        "merged_into_change_points": {
            "null": sum(r.merged for r in null),
            "null_6sd": sum(r.merged_6sd for r in null),
            "planted": sum(r.merged for r in planted),
            "planted_6sd": sum(r.merged_6sd for r in planted),
        },
        "hidden_by_merge_6sd": dict(sum((r.hidden_by_merge for r in planted), Counter())),
        "hidden_by_merge_6sd_reported_by_change_point": dict(
            sum((r.hidden_reported for r in planted), Counter())
        ),
        "change_point_credits_refused_as_unrelated": sum(
            r.unrelated_change_points for r in planted
        ),
        "planted_on_dropped_series": sum(r.dropped for r in planted),
        "loss_by_size": loss_by_size(stages),
        "seconds_per_household": _ratio(sum(r.seconds for r in null), len(null)),
    }
    out["gate"] = gate(out)
    return out


def loss_by_size(stages: Counter[str]) -> dict[str, dict[str, int]]:
    """``{size: {stage: events}}`` in the order of :data:`STAGES`, empty stages left out."""
    out: dict[str, dict[str, int]] = {}
    for key in sorted(stages):
        size, where = key.split("|")
        out.setdefault(size, {})[where] = stages[key]
    return {
        size: dict(sorted(by.items(), key=lambda kv: STAGES.index(kv[0])))
        for size, by in out.items()
    }


def _household(spec: HouseholdSpec) -> tuple[Result, Result]:
    null = score_null(generate(spec), spec.seed)
    return null, score_planted(generate(_with_events(spec)), spec.seed, null.change_points_at)


def run(
    *,
    seeds: int,
    series: int,
    starts: tuple[datetime, ...] = STARTS,
    archetypes: tuple[str, ...] = ARCHETYPES,
    first_seed: int = 0,
    jobs: int = 1,
) -> tuple[list[Result], list[Result]]:
    """Households ``first_seed`` .. ``first_seed + seeds - 1`` of every archetype and
    season, in ``jobs`` processes (the result does not depend on them)."""
    days = an.AnomalyParams().window_days + 1
    specs = [
        HouseholdSpec(archetype, series, days=days, seed=seed, start=start)
        for start in starts
        for archetype in archetypes
        for seed in range(first_seed, first_seed + seeds)
    ]
    if jobs > 1:
        with ProcessPoolExecutor(jobs) as pool:
            pairs = list(pool.map(_household, specs))
    else:
        pairs = [_household(spec) for spec in specs]
    return [n for n, _ in pairs], [p for _, p in pairs]


def _with_events(spec: HouseholdSpec) -> HouseholdSpec:
    return replace(spec, events=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m hacore.synthetic.anomaly_eval")
    parser.add_argument("--seeds", type=int, default=2, help="households per archetype and season")
    parser.add_argument("--series", type=int, default=100)
    parser.add_argument("--first-seed", type=int, default=0)
    parser.add_argument("--jobs", type=int, default=1, help="processes")
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 unless the conditions of Gate β point 2 (ADR 079) hold, 3 when they "
        "hold but a cell above 2 needs the owner's consent in the gate report",
    )
    args = parser.parse_args(argv)
    started = time.perf_counter()
    null, planted = run(
        seeds=args.seeds, series=args.series, first_seed=args.first_seed, jobs=args.jobs
    )
    out = summarise(null, planted)
    out["seeds"] = [args.first_seed, args.first_seed + args.seeds - 1]
    out["wall_seconds"] = round(time.perf_counter() - started, 1)
    json.dump(out, sys.stdout, indent=2)
    print()
    if not args.check or out["gate"]["passed"]:
        return 0
    return CONSENT_EXIT if out["gate"]["passed_with_consent"] else 1


if __name__ == "__main__":
    sys.exit(main())
