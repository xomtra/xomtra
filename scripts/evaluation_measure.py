#!/usr/bin/env python3
"""The measurement for a changed result of the nightly analyses (ADR 145 part B, ADR 157).

    python scripts/evaluation_measure.py build --shard 1/4 --out inputs
    python scripts/evaluation_run.py run --inputs inputs --table finding --out base.json
    python scripts/evaluation_measure.py score --out shard-1.json base.json head.json reference.json
    python scripts/evaluation_measure.py judge --out result.json shard-*.json

``build`` writes synthetic households with known truth as inputs of the nightly job; both
versions run on them; ``score`` compares what each version stored with the truth, by
household; ``judge`` pools the households and holds them against ``[measure]`` of the
criteria. Each part is built and run in a directory of its own. All of it is the code of the
base branch; only the run in the middle is not.

Correlations, 200 households, for each default window on its own (paired: the interval of
the difference resamples whole households, within their archetype), against the base
branch and, so that small losses do not add up, against the reference commit:

``fdr_strict``          findings between unrelated series, in all findings
``fdr_gate``            the same with unflagged indirect and hidden-common relations, in the
                        findings no context flag explains
``recall_strong``       planted direct relations of |r| >= 0.5 found, mean over households
``recall``              all planted direct relations found, mean over households
``direct_overflagged``  found planted direct relations with a structure flag, mean
``score_error``         mean distance of the score from the planted strength
``lag_error``           planted relations reported more than an hour off

Anomalies and change points, 400 households in four seasons, without and with planted
events: the conditions of ADR 145 point 14, counted as ``hacore.synthetic.anomaly_eval``
does, from the stored findings.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tomllib
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import evaluation as ev
import evaluation_run as runner
import numpy as np

from hacore import anomalies as an
from hacore import correlations as corr
from hacore.synthetic import anomaly_eval as ae
from hacore.synthetic import evaluate as ce
from hacore.synthetic.generator import ARCHETYPES, Household, HouseholdSpec, generate

type Row = dict[str, Any]
type Pair = list[float]  # numerator, denominator of one household

SERIES, DAYS = 100, 90
SIDES = ("base", "head")
SHARE = ("recall_strong", "recall", "direct_overflagged")  # a mean over the households


def plan(first: int, correlation_seeds: int, anomaly_seeds: int) -> Iterator[tuple[str, Any]]:
    """Name -> household, the same in every step."""
    for spec in ce.specs([SERIES], first + correlation_seeds, DAYS):
        if spec.seed >= first:
            yield f"correlations-{spec.archetype}-{spec.seed}", spec
    days = an.AnomalyParams().window_days + 1
    for start in ae.STARTS:
        for archetype in ARCHETYPES:
            for seed in range(first, first + anomaly_seeds):
                for kind in ("null", "planted"):
                    name = f"{kind}-{archetype}-{start:%Y%m%d}-{seed}"
                    yield name, HouseholdSpec(
                        archetype, SERIES, days=days, seed=seed, start=start,
                        events=kind == "planted",
                    )  # fmt: skip


def shard(names: list[str], part: str) -> list[str]:
    """``2/4``: the second of four parts; a household without events stays with its copy
    with events, whose score needs it."""
    index, count = (int(x) for x in part.split("/"))
    if not 1 <= index <= count:
        raise ValueError(f"no part {part}")
    group = {n: i for i, n in enumerate(sorted({_twin(n) for n in names}))}
    return [n for n in names if group[_twin(n)] % count == index - 1]


def _twin(name: str) -> str:
    return name.replace("planted-", "null-", 1)


def build(specs: Mapping[str, HouseholdSpec], out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    index = {n: runner.write_lake(out / f"{n}.duckdb", generate(s)) for n, s in specs.items()}
    (out / "index.json").write_text(json.dumps(index, indent=2), encoding="utf-8")


# ---- one household ------------------------------------------------------------------


def correlations(h: Household, rows: list[Row]) -> dict[str, Pair]:
    """Numerator and denominator of every metric on the findings of one window."""
    m = ce.score(h, rows, 0.0)
    truth = {frozenset((a, b)): (abs(r), lag) for a, b, r, lag in h.direct_pairs()}
    off, late, found = 0.0, 0, 0
    for f in rows:
        pair = frozenset(
            (
                ce._key(f["entity_id"], f["state"]),
                ce._key(f["related_entity_id"], f["related_state"]),
            )
        )
        if pair in truth:
            strength, lag = truth[pair]
            found += 1
            off += abs(abs(f["score"]) - strength)
            late += abs(f["lag_hours"] - lag) > 1
    out: dict[str, Pair] = {
        "fdr_strict": [m.false_strict, m.findings],
        "fdr_gate": [m.false, m.gate_findings],
        "score_error": [off, found],
        "lag_error": [late, found],
    }
    for name in SHARE:
        value = getattr(m, name)
        out[name] = [0.0, 0] if value is None else [value, 1]
    return out


def _events(rows: list[Row], h: Household) -> tuple[list[Row], list[Row]]:
    """Reported anomalies and change points of the counted series, as ``ae.detect``."""
    params = ae.params_of(h)
    end = corr._to_dt(h.grid.hours[-1]) + timedelta(hours=1)
    first, first_cp = ae.reported_from(end, params)
    out: dict[str, list[Row]] = {"anomaly": [], "change_point": []}
    for r in rows:
        if r["finding_type"] in out and r["entity_id"] != h.outside_temp:
            times = {k: datetime.fromisoformat(r[k]) for k in ("period_start", "period_end")}
            out[r["finding_type"]].append({**r, **times})
    return (
        [f for f in out["anomaly"] if f["period_end"] > first],
        [f for f in out["change_point"] if f["period_start"] >= first_cp],
    )


def _counted(h: Household) -> set[str]:
    params = ae.params_of(h)
    grid = corr.clean(h.grid, params.min_coverage, params.outside_temp)
    return {s.entity_id for s in grid.series if s.entity_id != h.outside_temp}


def null(h: Household, rows: list[Row]) -> Pair:
    """False anomalies and scanned series-weeks."""
    params = ae.params_of(h)
    grid = corr.clean(h.grid, params.min_coverage, params.outside_temp)
    series = sum(s.entity_id != h.outside_temp for s in grid.series)
    return [len(_events(rows, h)[0]), series * params.recent_days / 7]


def planted(h: Household, rows: list[Row], without: list[Row]) -> dict[str, Pair]:
    """Found and planted events by kind and size; ``without``: the findings of the same
    household without events, whose change points find no event."""
    params, kept = ae.params_of(h), _counted(h)
    anomalies, shifts = _events(rows, h)
    unrelated = [(f["entity_id"], f["period_start"]) for f in _events(without, h)[1]]
    hours = [corr._to_dt(x) for x in h.grid.hours]
    entity = {s.key: s.entity_id for s in h.grid.series}
    found: Counter[str] = Counter()
    all_: Counter[str] = Counter()
    for event in h.events:
        if ae.scanned(event, len(hours), params):
            size, e = ae.size_bin(event), entity.get(event.key)
            all_[size] += 1
            found[size] += e in kept and ae.found_event(
                event, str(e), hours, anomalies, shifts,
                unrelated=unrelated, direction=ae.event_direction(event, h),
            )  # fmt: skip
    return {k: [found[k], n] for k, n in all_.items()}


def score(
    specs: Mapping[str, HouseholdSpec], outputs: Mapping[str, dict[str, Any]], windows: list[int]
) -> dict[str, Any]:
    """Name -> version (``base``, ``head`` and, for the correlations, ``reference``) ->
    metrics."""
    names = set(outputs["base"])
    expected = {
        "base": names,
        "head": names,
        "reference": {n for n in names if n.startswith("correlations-")},
    }
    if {v: set(o) for v, o in outputs.items()} != expected or not names <= specs.keys():
        raise ev.OutputError("the outputs hold other households")
    out: dict[str, Any] = {}
    for name in sorted(names):
        h = generate(specs[name])
        out[name] = {
            version: _score_one(name, h, output, windows)
            for version, output in outputs.items()
            if name in output
        }
    return out


def _score_one(name: str, h: Household, output: dict[str, Any], windows: list[int]) -> Any:
    rows = output[name]["finding"]
    if name.startswith("null-"):
        return {"false": null(h, rows)}
    if name.startswith("planted-"):
        return planted(h, rows, output[_twin(name)]["finding"])
    found = [r for r in rows if r["finding_type"] == "correlation"]
    return {str(w): correlations(h, [r for r in found if r["window_days"] == w]) for w in windows}


# ---- all households -----------------------------------------------------------------


def _resamples(groups: list[str], count: int) -> Any:
    """How often each household counts: once, then ``count`` samples with repetition
    within its group."""
    rng, of = np.random.default_rng(0), np.array(groups)
    parts = [np.flatnonzero(of == g) for g in sorted(set(groups))]
    drawn = [
        np.bincount(np.concatenate([rng.choice(p, len(p)) for p in parts]), minlength=len(of))
        for _ in range(count)
    ]
    return np.vstack([np.ones(len(of)), *drawn])


def _rates(weights: Any, pairs: list[Pair]) -> Any:
    """Without anything to count there is no rate, and what is not a number fails."""
    a = np.array(pairs, dtype=np.float64)
    total = weights @ a[:, 1]
    return np.divide(weights @ a[:, 0], total, out=np.full(len(total), np.nan), where=total > 0)


def _interval(values: Any) -> list[float]:
    return [float(x) for x in np.percentile(values[1:], [2.5, 97.5])]


def judge(
    scores: Mapping[str, Any], limits: Mapping[str, Any], windows: list[int], resamples: int
) -> list[Row]:
    """One line per condition: what was measured, its limit and whether it holds."""
    out: list[Row] = []

    def line(where: str, metric: str, value: float, limit: float, **more: Any) -> None:
        good = bool(np.isfinite(value)) and value <= limit
        row = {"where": where, "metric": metric, "value": value, "limit": limit, "ok": good}
        out.append(row | more)

    names = [n for n in scores if n.startswith("correlations-")]
    weights = _resamples([n.split("-")[1] for n in names], resamples)
    correlation = limits["correlations"]
    for window in windows:
        where = f"correlations, {window} days"

        def rates(version: str, metric: str, window: str = str(window)) -> Any:
            return _rates(weights, [scores[n][version][window][metric] for n in names])

        strict = [float(rates(v, "fdr_strict")[0]) for v in ("base", "head")]
        line(where, "fdr_strict", strict[1], correlation["fdr_strict"], base=strict[0])
        for before in ("base", "reference"):
            for metric, limit in correlation[before].items():
                old, new = rates(before, metric), rates("head", metric)
                low, high = _interval(old - new if metric.startswith("recall") else new - old)
                line(
                    where, f"{metric} worse than {before} by", high, limit,
                    before=float(old[0]), head=float(new[0]), interval=[low, high],
                )  # fmt: skip
    _anomalies(scores, limits["anomalies"], resamples, line)
    return out


def _judge_cell(base: Any, head: Any, limits: Mapping[str, Any]) -> dict[str, Any]:
    """ADR 163 points 1 to 3: a cell above the limit fails when the head made it worse, above
    the cap always; otherwise it is a warning. The counts are compared, nothing is rounded."""
    (base_false, base_weeks), (false, weeks) = base, head
    worse = {
        # without scanned weeks in the base branch there is nothing to be as good as
        "rate": not base_weeks or false * base_weeks > base_false * weeks,
        "count": false > base_false,
    }
    above = not 100 * false <= limits["cell"] * weeks
    capped = not 100 * false <= limits["cell_cap"] * weeks
    # a comparison with NaN is false, so no number would be no worse
    known = bool(np.all(np.isfinite([base_false, base_weeks, false, weeks]))) and bool(weeks)
    fails = not known or capped or (above and any(worse[by] for by in limits["cell_worse"]))
    return {
        "value": 100 * float(false / weeks) if weeks else float("nan"),
        "limit": limits["cell"],
        "ok": not fails,
        "warning": bool(above) and not fails,
        "base": 100 * float(base_false / base_weeks) if base_weeks else None,
        "false": [float(base_false), float(false)],
    }


def _anomalies(
    scores: Mapping[str, Any],
    limits: Mapping[str, Any],
    resamples: int,
    line: Callable[..., None],
) -> None:
    where = "anomalies"
    names = [n for n in scores if n.startswith("null-")]
    cells = ["-".join(n.split("-")[1:3]) for n in names]
    pairs = [[scores[n][side]["false"] for n in names] for side in SIDES]
    weights = _resamples(["all"] * len(names), resamples)
    base, head = (100 * _rates(weights, p) for p in pairs)
    line(where, "false per 100 series-weeks", float(head[0]), limits["pooled"], base=float(base[0]))
    line(where, "its upper bound", _interval(head)[1], limits["upper"], interval=_interval(head))
    for cell in sorted(set(cells)):
        base_cell, head_cell = (
            np.sum([x for x, c in zip(p, cells, strict=True) if c == cell], 0) for p in pairs
        )
        line(where, f"false in {cell}", **_judge_cell(base_cell, head_cell, limits))
    found = {side: Counter[str]() for side in SIDES}
    all_: Counter[str] = Counter()
    for name in (n for n in scores if n.startswith("planted-")):
        for side in SIDES:
            for size, (hits, _) in scores[name][side].items():
                found[side][size] += hits
        all_.update({size: n for size, (_, n) in scores[name]["base"].items()})
    # the events no rule may lose (ADR 079); the smaller ones are reported
    if not any(size.endswith(">=6") for size in all_):
        raise ev.OutputError("no planted event of at least 6 deviations was measured")
    for size in sorted(all_):
        rate = [found[side][size] / all_[size] for side in SIDES]
        limit = limits["recall_loss"] if size.endswith(">=6") else 1.0
        line(where, f"recall of {size} worse by", rate[0] - rate[1], limit, base=rate[0])


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("command", choices=["build", "score", "judge"])
    parser.add_argument("files", type=Path, nargs="*")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--shard", default="1/1")
    parser.add_argument("--first-seed", type=int, help="a trial: other households")
    parser.add_argument("--note", action="append", default=[], help="name=value for the result")
    args = parser.parse_args(argv)
    measure = tomllib.loads(ev.CRITERIA.read_text(encoding="utf-8"))["measure"]
    first = measure["first_seed"] if args.first_seed is None else args.first_seed
    specs = dict(plan(first, measure["correlation_seeds"], measure["anomaly_seeds"]))
    if args.command == "build":
        build({n: specs[n] for n in shard(list(specs), args.shard)}, args.out)
        return 0
    if args.command == "score":
        outputs = dict(zip(("base", "head", "reference"), map(ev.load, args.files), strict=True))
        scores = score(specs, outputs, measure["windows"])
        args.out.write_text(json.dumps(scores), encoding="utf-8")
        return 0
    merged: dict[str, Any] = {}
    for f in args.files:
        part = ev.load(f)
        if twice := merged.keys() & part.keys():
            print(f"::error::evaluation: {len(twice)} households are in two parts")
            return 2
        merged |= part
    if other := merged.keys() - specs.keys():
        print(f"::error::evaluation: {len(other)} households are not in the plan")
        return 2
    if missing := specs.keys() - merged.keys():
        print(f"::error::evaluation: {len(missing)} households were not measured")
        return 2
    lines = judge(merged, measure, measure["windows"], measure["resamples"])
    result = {
        **dict(n.split("=", 1) for n in args.note),
        "criteria": hashlib.sha256(ev.CRITERIA.read_bytes()).hexdigest(),
        "reference": measure["reference"],
        "first_seed": first,
        "trial": first != measure["first_seed"],
        "households": len(merged),
        "passed": all(x["ok"] for x in lines),
        "conditions": lines,
    }
    args.out.write_text(json.dumps(result, indent=1), encoding="utf-8")
    for x in lines:
        state = "ok  " if x["ok"] else "FAIL"
        print(f"{state} {x['where']}: {x['metric']} {x['value']:.4f} (limit {x['limit']})")
        if x.get("warning"):
            print(
                f"::warning::evaluation: {x['metric']} is {x['value']:.2f} per 100 series-weeks, "
                f"above {x['limit']} but not worse than the base branch ({x['base']:.2f}): name it "
                "with the results of the change (ADR 163)"
            )
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
