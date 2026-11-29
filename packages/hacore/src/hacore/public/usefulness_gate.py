"""Gate for using AI ratings (preregistration ``docs/evaluation/usefulness-prereg.md``,
section 4): agreement of the human panel, of the AI consensus with the panel's
consensus, and non-inferiority of the AI against a single human.

Inputs are the files of the rating kit (``hacore.public.rating_kit``): the sample, the
three filled forms of the panel (any language of the rubric), ``adjudication.csv`` with
the panel's revotes and the parsed AI ratings. Only the human sample (validation and
test) counts. All three conditions must hold:

1. humans among themselves (independent first ratings): Krippendorff's alpha (ordinal)
   >= 0.667, point estimate;
2. AI consensus (median of the roles) vs. human consensus (adjudicated): alpha, lower
   bound of the 95 % cluster-bootstrap interval >= 0.60;
3. non-inferiority: alpha(AI, consensus) - mean over humans of alpha(human, median of
   the other two) >= -0.10, point estimate.

Intervals resample whole households (2,000 resamples). Reported besides: alpha of the
trivial answer and of the category (nominal), alpha among the AI roles and of every
role, quadratic-weighted kappa. The decision is ``incomplete`` while a rating, a revote
or an AI role is missing or an answer breaks the rubric; the numbers are still shown.

    python -m hacore.public.usefulness_gate --sample sample.csv --forms <dir> \
        --adjudication adjudication.csv --ai ai-ratings.csv --out gate.json

Nothing of a user's home is read: the findings come from public datasets.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
import warnings
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import numpy.typing as npt

from hacore.public import rating_kit as rk
from hacore.public import ratings as rt

HUMAN_ALPHA = 0.667
AI_ALPHA_LOWER = 0.60
NONINFERIORITY = -0.10
N_BOOT = 2000
SEED = 20261125
RATERS = 3

type Answer = tuple[int, bool, str]


@dataclass(slots=True)
class Panel:
    """Ratings of the human sample, by finding."""

    ids: list[str]
    houses: list[str]
    splits: list[str]
    raters: list[str]
    human: dict[str, dict[str, Answer]] = field(default_factory=dict)
    ai: dict[str, dict[str, Answer]] = field(default_factory=dict)
    revote: dict[str, list[int]] = field(default_factory=dict)
    reason: dict[str, str] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


def normalise_any(usefulness: str, trivial: str, category: str) -> Answer:
    """An answer in any language of the rubric -> (1-4, trivial, category code)."""
    for lang in rk.LANGS:
        try:
            return rk.load_rubric(lang).normalise(usefulness, trivial, category)
        except ValueError:
            continue
    raise ValueError(f"answer {usefulness!r} {trivial!r} {category!r} outside the rubric")


def parse_revote(text: str) -> list[int] | None:
    """``3 3 2`` (or ``3,3,2`` / ``3;3;2``) in the order of the rater codes."""
    parts = [p for p in re.split(r"[\s,;/]+", text.strip()) if p]
    if not parts:
        return None
    votes = [int(p) for p in parts]
    if len(votes) != RATERS or any(v not in rt.SCALE for v in votes):
        raise ValueError(f"revote {text!r}")
    return votes


def load(
    sample: Sequence[Mapping[str, str]],
    forms: Mapping[str, Sequence[Mapping[str, str]]],
    adjudication: Sequence[Mapping[str, str]] = (),
    ai: Sequence[Mapping[str, str]] = (),
) -> Panel:
    rows = [r for r in sample if str(r.get("human", "")).lower() in {"true", "1"}]
    rows.sort(key=lambda r: r["sample_id"])
    panel = Panel(
        ids=[r["sample_id"] for r in rows],
        houses=[f"{r.get('dataset', '')}:{r['house']}" for r in rows],
        splits=[r.get("split", "") for r in rows],
        raters=sorted(forms),
    )
    if len(panel.raters) != RATERS:
        panel.errors.append(f"{len(panel.raters)} forms, {RATERS} needed")
    _load_forms(panel, forms)
    _load_adjudication(panel, adjudication)
    _load_ai(panel, ai)
    return panel


def _load_forms(panel: Panel, forms: Mapping[str, Sequence[Mapping[str, str]]]) -> None:
    known = set(panel.ids)
    for rater in panel.raters:
        for r in forms[rater]:
            sid = r.get("sample_id", "")
            answered = any((r.get(k) or "").strip() for k in ("usefulness", "trivial", "category"))
            if sid not in known or not answered:
                continue
            try:
                answer = normalise_any(r["usefulness"], r["trivial"], r["category"])
            except (ValueError, KeyError) as e:
                panel.errors.append(f"{rater} {sid}: {e}")
                continue
            panel.human.setdefault(sid, {})[rater] = answer


def _load_adjudication(panel: Panel, adjudication: Sequence[Mapping[str, str]]) -> None:
    known = set(panel.ids)
    for r in adjudication:
        sid = r.get("sample_id", "")
        if sid not in known:
            continue
        try:
            votes = parse_revote(r.get("revote") or "")
        except ValueError as e:
            panel.errors.append(f"adjudication {sid}: {e}")
            continue
        if votes is not None:
            panel.revote[sid] = votes
            panel.reason[sid] = (r.get("reason") or "").strip()


def _load_ai(panel: Panel, ai: Sequence[Mapping[str, str]]) -> None:
    known = set(panel.ids)
    for r in ai:
        sid = r.get("sample_id", "")
        if sid not in known:
            continue
        try:
            answer = (
                int(r["usefulness"]),
                str(r["trivial"]).strip().lower() == "true",
                str(r["category"]).strip(),
            )
        except (ValueError, KeyError) as e:
            panel.errors.append(f"ai {sid}: {e}")
            continue
        panel.ai.setdefault(sid, {})[r["rater"]] = answer


def _majority(values: Sequence[Any]) -> Any:
    if not values:
        return None
    value, count = Counter(values).most_common(1)[0]
    return value if count * 2 > len(values) else None


@dataclass(frozen=True, slots=True)
class Matrices:
    """Columns per finding (rows in ``Panel.ids`` order); NaN where missing."""

    first: npt.NDArray[np.float64]  # n x raters, usefulness
    consensus: npt.NDArray[np.float64]  # adjudicated usefulness
    rules: list[str]
    ai_roles: npt.NDArray[np.float64]  # n x roles
    ai: npt.NDArray[np.float64]  # median of the roles
    trivial: npt.NDArray[np.float64]  # n x raters, 0/1
    trivial_consensus: npt.NDArray[np.float64]
    trivial_ai: npt.NDArray[np.float64]
    category: npt.NDArray[np.float64]  # n x raters, index in CATEGORIES
    category_consensus: npt.NDArray[np.float64]
    category_ai: npt.NDArray[np.float64]
    roles: list[str]


def matrices(panel: Panel) -> Matrices:
    n, nan = len(panel.ids), math.nan
    roles = sorted({role for got in panel.ai.values() for role in got}) or [
        f"ai:{r}" for r in rk.load_rubric().roles
    ]
    code = {c: float(i) for i, c in enumerate(rk.CATEGORIES)}
    first = np.full((n, len(panel.raters)), nan)
    trivial, category = first.copy(), first.copy()
    ai_roles = np.full((n, len(roles)), nan)
    consensus, ai = np.full(n, nan), np.full(n, nan)
    t_cons, t_ai, c_cons, c_ai = (np.full(n, nan) for _ in range(4))
    rules: list[str] = []
    for i, sid in enumerate(panel.ids):
        got = panel.human.get(sid, {})
        for j, rater in enumerate(panel.raters):
            if rater in got:
                u, t, c = got[rater]
                first[i, j], trivial[i, j], category[i, j] = u, float(t), code.get(c, nan)
        if len(got) == RATERS == len(panel.raters):
            a = rk.adjudicate([got[r][0] for r in panel.raters], panel.revote.get(sid))
            rules.append(a.rule)
            if a.result is not None:
                consensus[i] = a.result
            t = _majority([got[r][1] for r in panel.raters])
            c = _majority([got[r][2] for r in panel.raters])
            t_cons[i] = nan if t is None else float(t)
            c_cons[i] = nan if c is None else code.get(c, nan)
        else:
            rules.append("missing")
        mine = panel.ai.get(sid, {})
        for j, role in enumerate(roles):
            if role in mine:
                ai_roles[i, j] = mine[role][0]
        if all(role in mine for role in roles):
            ai[i] = statistics.median(mine[r][0] for r in roles)
            t = _majority([mine[r][1] for r in roles])
            c = _majority([mine[r][2] for r in roles])
            t_ai[i] = nan if t is None else float(t)
            c_ai[i] = nan if c is None else code.get(c, nan)
    return Matrices(
        first, consensus, rules, ai_roles, ai, trivial, t_cons, t_ai, category, c_cons, c_ai, roles
    )


# Medians of two ratings are half points: every ordinal alpha runs on the doubled scale,
# which leaves alpha of whole ratings unchanged (the ordinal metric counts ranks).
DOUBLE = tuple(range(2, 9))


def _alpha(*columns: npt.NDArray[np.float64]) -> float:
    return rt.krippendorff_alpha_ordinal(np.column_stack(columns) * 2, DOUBLE)


def _median_of_others(first: npt.NDArray[np.float64], j: int) -> npt.NDArray[np.float64]:
    others = np.delete(first, j, axis=1)
    out = np.nanmedian(np.where(np.isnan(others).any(axis=1, keepdims=True), np.nan, others), 1)
    return np.asarray(out, dtype=float)


def noninferiority(m: Matrices, idx: npt.NDArray[np.int64]) -> float:
    ai = _alpha(m.ai[idx], m.consensus[idx])
    single = [
        _alpha(m.first[idx, j], _median_of_others(m.first[idx], j)) for j in range(m.first.shape[1])
    ]
    if math.isnan(ai) or not single or any(math.isnan(s) for s in single):
        return math.nan
    return ai - float(np.mean(single))


def _interval(
    houses: Sequence[str], stat: Callable[[npt.NDArray[np.int64]], float], n_boot: int, seed: int
) -> dict[str, float | None]:
    point, lo, hi = rt.cluster_bootstrap(houses, stat, n_boot=n_boot, seed=seed)

    def clean(x: float) -> float | None:
        return None if math.isnan(x) else round(x, 4)

    return {"estimate": clean(point), "lower": clean(lo), "upper": clean(hi)}


def _with_errstate[T](f: Callable[[], T]) -> T:
    with np.errstate(all="ignore"), warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        return f()


def evaluate(panel: Panel, n_boot: int = N_BOOT, seed: int = SEED) -> dict[str, Any]:
    return _with_errstate(lambda: _evaluate(panel, n_boot, seed))


def _evaluate(panel: Panel, n_boot: int, seed: int) -> dict[str, Any]:
    m = matrices(panel)
    houses = panel.houses
    n = len(panel.ids)

    def iv(stat: Callable[[npt.NDArray[np.int64]], float]) -> dict[str, float | None]:
        return _interval(houses, stat, n_boot, seed)

    humans = iv(lambda i: _alpha(*(m.first[i, j] for j in range(m.first.shape[1]))))
    ai_vs = iv(lambda i: _alpha(m.ai[i], m.consensus[i]))
    nonin = iv(lambda i: noninferiority(m, i))

    def ge(x: float | None, limit: float) -> bool | None:
        return None if x is None else bool(x >= limit)

    conditions = [
        {
            "name": "alpha_humans",
            "rule": f"estimate >= {HUMAN_ALPHA}",
            **humans,
            "pass": ge(humans["estimate"], HUMAN_ALPHA),
        },
        {
            "name": "alpha_ai_vs_humans",
            "rule": f"lower >= {AI_ALPHA_LOWER}",
            **ai_vs,
            "pass": ge(ai_vs["lower"], AI_ALPHA_LOWER),
        },
        {
            "name": "noninferiority",
            "rule": f"estimate >= {NONINFERIORITY}",
            **nonin,
            "pass": ge(nonin["estimate"], NONINFERIORITY),
        },
    ]
    rated = {r: sum(r in panel.human.get(s, {}) for s in panel.ids) for r in panel.raters}
    rules = Counter(m.rules)
    pending = [s for s, rule in zip(panel.ids, m.rules, strict=True) if rule == "discuss"]
    no_reason = [s for s in panel.revote if not panel.reason.get(s)]
    ai_missing = int(np.isnan(m.ai).sum())
    complete = (
        not panel.errors
        and len(panel.raters) == RATERS
        and all(v == n for v in rated.values())
        and not pending
        and ai_missing == 0
        and n > 0
    )
    if not complete:
        decision = "incomplete"
    elif all(c["pass"] for c in conditions):
        decision = "pass"
    else:
        decision = "fail"

    def nominal(*cols: npt.NDArray[np.float64]) -> float | None:
        a = rt.krippendorff_alpha_nominal(np.column_stack(cols))
        return None if math.isnan(a) else round(a, 4)

    def r4(x: float) -> float | None:
        return None if math.isnan(x) else round(x, 4)

    every = np.arange(n)
    secondary = {
        "weighted_kappa_ai_vs_humans": r4(rt.weighted_kappa(m.ai, m.consensus)),
        "alpha_among_ai_roles": r4(_alpha(*(m.ai_roles[:, j] for j in range(len(m.roles))))),
        "alpha_role_vs_humans": {
            role: r4(_alpha(m.ai_roles[:, j], m.consensus)) for j, role in enumerate(m.roles)
        },
        "trivial": {
            "alpha_humans": nominal(*(m.trivial[:, j] for j in range(m.trivial.shape[1]))),
            "alpha_ai_vs_humans": nominal(m.trivial_ai, m.trivial_consensus),
        },
        "category": {
            "alpha_humans": nominal(*(m.category[:, j] for j in range(m.category.shape[1]))),
            "alpha_ai_vs_humans": nominal(m.category_ai, m.category_consensus),
        },
        "alpha_ai_vs_humans_by_split": {
            split: r4(_alpha(m.ai[idx], m.consensus[idx]))
            for split, idx in _splits(panel, every).items()
        },
    }
    return {
        "preregistration": "docs/evaluation/usefulness-prereg.md, version 2, section 4",
        "rubric": rk.load_rubric().version,
        "decision": decision,
        "conditions": conditions,
        "secondary": secondary,
        "counts": {
            "findings": n,
            "households": len(set(houses)),
            "raters": panel.raters,
            "rated": rated,
            "adjudication": dict(sorted(rules.items())),
            "pending_discussion": pending,
            "revote_without_reason": sorted(no_reason),
            "ai_roles": m.roles,
            "ai_missing": ai_missing,
            "errors": panel.errors,
        },
        "bootstrap": {"resamples": n_boot, "seed": seed, "cluster": "household"},
    }


def _splits(panel: Panel, every: npt.NDArray[np.int64]) -> dict[str, npt.NDArray[np.int64]]:
    labels = np.asarray(panel.splits)
    return {s: every[labels == s] for s in sorted(set(panel.splits))}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m hacore.public.usefulness_gate")
    parser.add_argument("--sample", type=Path, required=True)
    parser.add_argument("--forms", type=Path, required=True, help="directory of form-<rater>.csv")
    parser.add_argument("--adjudication", type=Path, help="adjudication.csv with the revotes")
    parser.add_argument("--ai", type=Path, help="AI ratings (rating_kit parse)")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--resamples", type=int, default=N_BOOT)
    args = parser.parse_args(argv)
    sample = rk.read_csv(args.sample)
    forms = {
        p.stem.removeprefix("form-"): rk.read_csv(p) for p in sorted(args.forms.glob("form-*.csv"))
    }
    panel = load(
        sample,
        forms,
        rk.read_csv(args.adjudication) if args.adjudication else (),
        rk.read_csv(args.ai) if args.ai else (),
    )
    report = evaluate(panel, args.resamples)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if report["decision"] != "fail" else 1


if __name__ == "__main__":
    sys.exit(main())
