"""Criteria of the corrected correlations (ADR 165, part B), measured before and after.

``houses``: pairs of channels of different IDEAL houses (:mod:`hacore.public.crosshouse`)
share neither the weather nor the dates, so every accepted pair is false. All accepted
pairs count, before they are grouped into findings.

``hundred``: homes like a large installation (rare spikes, heavy tails, many near copies)
with known truth. The true relations among the first 100 findings before the change must
stay accepted after it; the overlap of both hundreds is only reported.

Both run on the version before the change with ``--write`` and on the changed one with
``--against``. The criteria are read from ``docs/evaluation/correlations-criteria.toml``,
which is merged before the change. Only aggregate counts are printed.
"""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
from collections.abc import Callable
from multiprocessing import Pool
from pathlib import Path
from typing import Any

import numpy as np

from hacore import correlations as corr
from hacore.public.crosshouse import _house, load, mixed_grid
from hacore.public.houses import FloatArray, House
from hacore.synthetic.evaluate import analyse_grid, correlate_grid
from hacore.synthetic.generator import (
    ARCHETYPES,
    Household,
    HouseholdSpec,
    Parent,
    Relation,
    generate,
)

COPIES = 60  # series that follow another one closely, of a home like an installation
SPIKY = 0.08  # share of series with rare spikes
HEAVIEST = 4.0  # largest exponent that makes the tails of a series heavier

type Result = dict[str, Any]


def accepted(grid: corr.Grid, params: corr.CorrelationParams) -> set[tuple[str, str]]:
    """Keys of the pairs the run accepts, before the limit and the groups."""
    pairs, series, _ = correlate_grid(grid, params)
    ok = (pairs.q <= params.max_q) & (np.abs(pairs.r) >= params.min_r)
    out = set()
    for a, b in zip(pairs.leader[ok], pairs.follower[ok], strict=True):
        x, y = sorted((series[a].key, series[b].key))
        out.add((x, y))
    return out


# ---- pairs between houses ----------------------------------------------------------------


def between_houses(houses: list[House], days: int, channels: int, seed: int) -> Result:
    mixed = mixed_grid(houses, days, channels, np.random.default_rng([seed, days]))
    if mixed is None:
        raise ValueError(f"seed {seed}: the houses give no mix of {days} days")
    params = corr.CorrelationParams(window_days=days, outside_temp=None, timezone="UTC")
    pairs = accepted(mixed[0], params)
    return {
        "seed": seed,
        "accepted": len(pairs),
        "false": sum(_house(a) != _house(b) for a, b in pairs),
    }


def judge_houses(runs: list[Result], limit: float, before: float | None) -> Result:
    """``before``: the share of the version before the change, None when it is this one."""
    total, false = (sum(r[k] for r in runs) for k in ("accepted", "false"))
    share = false / total if total else None
    passed = None
    if before is not None:
        passed = share is not None and share <= min(limit, before)
    return {
        "homes": len(runs),
        "accepted": total,
        "false": false,
        "share": share,
        "limit": limit,
        "before": before,
        "passed": passed,
    }


# ---- the first hundred -------------------------------------------------------------------


def _spikes(t: int, rng: np.random.Generator) -> FloatArray:
    """Idle but for a few hours on two to five days, at about the same time of day."""
    x = 1e-3 * rng.normal(size=t)
    hour = int(rng.integers(0, 24))
    for d in rng.choice(t // 24, int(rng.integers(2, 6)), replace=False):
        start = int(d) * 24 + (hour + int(rng.integers(-1, 2))) % 24
        x[start : start + int(rng.integers(1, 4))] += 1
    return x


def _heavier(x: FloatArray, exponent: float) -> FloatArray:
    spread = np.nanstd(x)
    if not spread > 0:
        return x
    z = (x - np.nanmedian(x)) / spread
    out: FloatArray = np.sign(z) * np.abs(z) ** exponent
    return out


def large_home(series: int, days: int, seed: int) -> Household:
    h = generate(
        HouseholdSpec(
            archetype=ARCHETYPES[seed % len(ARCHETYPES)],
            n_series=series - COPIES,
            days=days,
            seed=seed,
        )
    )
    rng = np.random.default_rng([seed, days])
    values = h.grid.values
    measured = [j for j, s in enumerate(h.grid.series) if s.entity_id != h.outside_temp]
    copies = []
    for i, j in enumerate(rng.choice(measured, COPIES, replace=False)):
        noise = rng.uniform(0.2, 0.6) * np.nanstd(values[:, j]) * rng.normal(size=len(values))
        copies.append(values[:, j] + noise)
        copy = corr.Series(f"sensor.copy_{i}", "mean")
        h.parents[copy.key] = [Parent(h.grid.series[j].key, 0, 0.9)]
        h.grid.series.append(copy)
    values = np.column_stack([values, *copies])
    # Only series without any relation become spikes, so the truth stays the same.
    parents = {p.node for ps in h.parents.values() for p in ps}
    alone = [
        j
        for j in measured
        if not h.parents.get(h.grid.series[j].key) and h.grid.series[j].key not in parents
    ]
    spiky = set(rng.permutation(alone)[: int(SPIKY * values.shape[1])].tolist())
    for j, s in enumerate(h.grid.series):
        if j in spiky:
            values[:, j] = _spikes(len(values), rng)
        elif s.entity_id != h.outside_temp:
            values[:, j] = _heavier(values[:, j], rng.uniform(1, HEAVIEST))
    h.grid.values = values
    return h


def first_hundred(series: int, days: int, seed: int) -> Result:
    h = large_home(series, days, seed)
    params = corr.CorrelationParams(
        window_days=days, outside_temp=h.outside_temp, timezone=h.spec.timezone
    )
    top = analyse_grid(h.grid, params)
    key = {s.entity_id: s.key for s in h.grid.series}
    pairs = sorted(sorted((key[f["entity_id"]], key[f["related_entity_id"]])) for f in top)
    return {
        "seed": seed,
        "top": pairs,
        "true": [p for p in pairs if h.relation(*p) is not Relation.UNRELATED],
        "accepted": sorted(map(list, accepted(h.grid, params))),
    }


def judge_hundred(runs: list[Result], before: list[Result] | None, kept: float) -> Result:
    shown, true = (sum(len(r[k]) for r in runs) for k in ("top", "true"))
    out: Result = {"homes": len(runs), "shown": shown, "false": shown - true, "limit": kept}
    if before is None:
        return out | {"passed": None}
    now = {r["seed"]: r for r in runs}
    if [r["seed"] for r in before] != list(now):
        raise ValueError("the version before the change was measured on other homes")
    wanted = still = same = 0
    for old in before:
        new = now[old["seed"]]
        stay = {tuple(p) for p in new["accepted"]}
        wanted += len(old["true"])
        still += sum(tuple(p) in stay for p in old["true"])
        same += len({tuple(p) for p in old["top"]} & {tuple(p) for p in new["top"]})
    share = still / wanted if wanted else None
    return out | {
        "true_before": wanted,
        "true_before_kept": share,
        "same_shown": same,
        "passed": share is not None and share >= kept,
    }


# ---- command line ------------------------------------------------------------------------


def _seeds(c: dict[str, Any]) -> range:
    return range(c["first_seed"], c["first_seed"] + c["homes"])


def _runs[*A](jobs: int, work: Callable[[*A], Result], args: list[tuple[*A]]) -> list[Result]:
    with Pool(jobs) as pool:
        return pool.starmap(work, args, chunksize=1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m hacore.public.correlation_null")
    parser.add_argument("part", choices=["houses", "hundred"])
    parser.add_argument("--data", type=Path, help="directory with the IDEAL files (houses)")
    parser.add_argument("--criteria", type=Path, required=True)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--write", type=Path, help="keep the result of the version before")
    parser.add_argument("--against", type=Path, help="that result; fails when a limit is not met")
    args = parser.parse_args(argv)
    if args.part == "houses" and args.data is None:
        parser.error("houses needs --data")
    criteria = tomllib.loads(args.criteria.read_text(encoding="utf-8"))
    before = json.loads(args.against.read_text(encoding="utf-8")) if args.against else {}
    c = criteria["houses" if args.part == "houses" else "first_hundred"]
    # The limits, sizes and seeds go with the result: another set is no comparison.
    kept: dict[str, Any] = {"part": args.part, "criteria": c}
    if args.against:
        if any(before.get(k) != v for k, v in kept.items()):
            parser.error(f"{args.against} is not a result of {args.part} with these criteria")
        needed = [str(w["days"]) for w in c["windows"]] if args.part == "houses" else ["homes"]
        if missing := [k for k in needed if before.get(k) is None]:
            parser.error(f"{args.against} has no result to compare with: {', '.join(missing)}")
    failed = False
    if args.part == "houses":
        houses = load("ideal", args.data)
        for w in c["windows"]:
            jobs = [(houses, w["days"], c["channels"], s) for s in _seeds(w)]
            old = before[str(w["days"])] if args.against else None
            result = judge_houses(_runs(args.jobs, between_houses, jobs), c["limit"], old)
            kept[str(w["days"])] = result["share"]
            failed |= result["passed"] is False
            print(json.dumps({"days": w["days"], **result}), flush=True)
    else:
        runs = _runs(args.jobs, first_hundred, [(c["series"], c["days"], s) for s in _seeds(c)])
        kept["homes"] = runs
        result = judge_hundred(runs, before.get("homes"), c["kept"])
        failed = result["passed"] is False
        print(json.dumps(result), flush=True)
    if args.write:
        args.write.write_text(json.dumps(kept), encoding="utf-8")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
