"""False change points on real daily levels without a change (ADR 165).

A *home without a change* takes the daily means of random channels of a public dataset,
each over ``SPAN_DAYS`` days, and puts their weeks in a random order. The levels, their
spread and the dependence within a week stay real; a lasting change at the end of the
window, which the change points look for, does not survive the order. So every change
point is false. Unlike synthetic AR(1) series, these do not follow the model the
permutation test assumes.

The criteria (days of history, homes, the most false change points allowed) are read from
``docs/evaluation/change-points-criteria.toml`` and are merged before the change they
judge. ``--check`` fails when a limit is exceeded
or no series was tested. Only aggregate counts are printed.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import tomllib
from multiprocessing import Pool
from pathlib import Path
from typing import Any

import numpy as np

from hacore import anomalies as an
from hacore import correlations as corr
from hacore.public.crosshouse import EPOCH, load
from hacore.public.houses import FloatArray, House

SPAN_DAYS = 150  # days of a channel its shuffled weeks come from
WEEK = 7


def daily_levels(houses: list[House]) -> list[FloatArray]:
    """The known daily means of every channel with at least ``SPAN_DAYS`` of them, in
    order; days without a reading are left out."""
    out = []
    for h in houses:
        days = len(h.values) // 24
        block = h.values[: days * 24].reshape(days, 24, -1)
        count = (~np.isnan(block)).sum(axis=1)
        mean = np.nansum(block, axis=1) / np.maximum(count, 1)
        for c in range(mean.shape[1]):
            known = mean[count[:, c] >= an.MIN_DAY_HOURS, c]
            if len(known) >= SPAN_DAYS and np.ptp(known) > 0:
                out.append(known)
    return out


def home(levels: list[FloatArray], days: int, series: int, rng: np.random.Generator) -> corr.Grid:
    """A home of ``series`` channels with ``days`` of history each and no change."""
    weeks = SPAN_DAYS // WEEK
    if not 0 < days <= weeks * WEEK:
        raise ValueError(f"days of history must be 1 to {weeks * WEEK}, not {days}")
    values = np.empty((days, series))
    for j in range(series):
        x = levels[int(rng.integers(len(levels)))]
        first = int(rng.integers(0, len(x) - SPAN_DAYS + 1))
        order = rng.permutation(weeks)
        shuffled = x[first : first + weeks * WEEK].reshape(weeks, WEEK)[order].ravel()
        values[:, j] = shuffled[-days:]
    t = days * 24
    return corr.Grid(
        hours=(EPOCH + np.arange(t).astype("timedelta64[h]")).astype("datetime64[us]"),
        local_hour=(np.arange(t) % 24).astype(np.int64),
        local_dow=((np.arange(t) // 24) % 7 + 1).astype(np.int64),
        series=[corr.Series(f"sensor.s{j}", "mean") for j in range(series)],
        values=np.repeat(values, 24, axis=0),
    )


def false_change_points(
    levels: list[FloatArray], days: int, series: int, seed: int
) -> tuple[int, int]:
    """False change points of one home and the series tested in it."""
    grid = home(levels, days, series, np.random.default_rng([seed, days]))
    params = an.AnomalyParams(timezone="UTC", top=series, seed=seed)
    found, stats = an.detect_change_points_v2(grid, params)
    return len(found), int(stats["tested"])


def summarise(counts: list[tuple[int, int]], limit: float | None) -> dict[str, Any]:
    false = [n for n, _ in counts]
    tested = sum(t for _, t in counts)
    mean = float(np.mean(false))
    return {
        "homes": len(counts),
        "tested": tested,
        "false": sum(false),
        "false_per_home": round(mean, 3),
        "most_in_a_home": max(false),
        "limit": limit,
        "passed": None if limit is None else tested > 0 and mean <= limit,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m hacore.public.change_null")
    parser.add_argument("--dataset", choices=["refit", "ideal"], default="ideal")
    parser.add_argument("--data", type=Path, required=True, help="directory with the house files")
    parser.add_argument("--criteria", type=Path, required=True)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--check", action="store_true", help="fail when a limit is exceeded")
    args = parser.parse_args(argv)
    c = tomllib.loads(args.criteria.read_text())
    levels = daily_levels(load(args.dataset, args.data))
    failed = False
    with Pool(args.jobs) as pool:
        for case in c["history"]:
            start = time.monotonic()
            seeds = range(c["first_seed"], c["first_seed"] + c["homes"])
            jobs = [(levels, case["days"], c["series"], s) for s in seeds]
            result = summarise(pool.starmap(false_change_points, jobs), case.get("limit"))
            failed |= result["passed"] is False
            out = {"days": case["days"], "channels": len(levels), **result}
            print(json.dumps(out | {"seconds": round(time.monotonic() - start, 1)}), flush=True)
    return int(args.check and failed)


if __name__ == "__main__":
    sys.exit(main())
