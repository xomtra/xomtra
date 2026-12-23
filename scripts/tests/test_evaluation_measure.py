"""The measurement of a changed result (scripts/evaluation_measure.py)."""

from __future__ import annotations

import copy
import json
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))

import evaluation_measure as measure

from hacore.synthetic import anomaly_eval as ae
from hacore.synthetic import evaluate as ce
from hacore.synthetic.generator import generate

ev = measure.ev
CRITERIA = tomllib.loads(ev.CRITERIA.read_text(encoding="utf-8"))["measure"]
WINDOWS = CRITERIA["windows"]


def specs() -> dict[str, Any]:
    return dict(measure.plan(1000, 40, 20))


def test_the_plan_is_the_one_of_the_decision() -> None:
    names = list(specs())
    kinds = [n.split("-")[0] for n in names]
    assert {k: kinds.count(k) for k in set(kinds)} == {
        "correlations": 200,
        "null": 400,
        "planted": 400,
    }
    assert (CRITERIA["first_seed"], CRITERIA["correlation_seeds"]) == (1000, 40)
    assert CRITERIA["anomaly_seeds"] == 20
    assert {s.seed for s in specs().values()} == set(range(1000, 1040))


def test_shards_hold_every_household_once_and_keep_twins_together() -> None:
    names = list(specs())
    parts = [measure.shard(names, f"{i}/7") for i in range(1, 8)]
    assert sorted(n for p in parts for n in p) == sorted(names)
    for part in parts:
        assert {measure._twin(n) for n in part if n.startswith("planted-")} == {
            n for n in part if n.startswith("null-")
        }
    for wrong in ("0/7", "8/7"):
        with pytest.raises(ValueError, match="no part"):
            measure.shard(names, wrong)


def stored(rows: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    """Findings as the runner stores them."""
    return [
        {**r, "finding_type": kind}
        | {k: r[k].isoformat() for k in ("period_start", "period_end") if k in r}
        for r in rows
    ]


def test_anomalies_are_counted_as_the_module_of_the_gate_counts_them() -> None:
    all_ = dict(measure.plan(20, 1, 1))
    hits = planted_n = false = 0
    for name in ("null-apartment-20250106-20", "null-power_user-20250106-20"):
        rows = {}
        for n in (name, name.replace("null", "planted")):
            h = generate(all_[n])
            _, found, shifts = ae.detect(h, ae.params_of(h))
            rows[n] = stored(found, "anomaly") + stored(shifts, "change_point")
        clean = generate(all_[name])
        direct = ae.score_null(clean)
        assert measure.null(clean, rows[name]) == [direct.anomalies, direct.weeks_scanned]
        false += direct.anomalies
        twin = name.replace("null", "planted")
        expected = ae.score_planted(generate(all_[twin]), 0, direct.change_points_at)
        got = measure.planted(generate(all_[twin]), rows[twin], rows[name])
        assert {k: v[1] for k, v in got.items()} == dict(expected.planted_size)
        assert {k: v[0] for k, v in got.items()} == {k: expected.found_size[k] for k in got}
        hits += sum(v[0] for v in got.values())
        planted_n += sum(v[1] for v in got.values())
    assert false
    assert 0 < hits < planted_n  # the set has something to count


def test_correlation_metrics_see_a_wrong_score_and_lag() -> None:
    h = generate(dict(measure.plan(20, 1, 1))["correlations-apartment-20"])
    rows = [
        {
            "entity_id": a.split("=")[0],
            "state": a.partition("=")[2] or None,
            "related_entity_id": b.split("=")[0],
            "related_state": b.partition("=")[2] or None,
            "score": r,
            "lag_hours": lag,
            "flags": [],
            "q_value": 0.0,
        }
        for a, b, r, lag in h.direct_pairs()
    ]
    good = measure.correlations(h, rows)
    n = len(rows)
    assert good["score_error"] == [pytest.approx(0), n]
    assert good["lag_error"] == [0, n]
    assert good["recall"] == [1.0, 1]
    assert good["fdr_strict"] == [0, n]
    late = measure.correlations(h, [r | {"lag_hours": r["lag_hours"] + 2} for r in rows])
    assert late["lag_error"] == [n, n]
    near = measure.correlations(h, [r | {"lag_hours": r["lag_hours"] + 1} for r in rows])
    assert near["lag_error"] == [0, n]
    weak = measure.correlations(h, [r | {"score": r["score"] * 0.5} for r in rows])
    assert weak["score_error"][0] > 0.05 * n
    assert ce.score(h, rows, 0.0).findings == n


def test_other_households_are_refused() -> None:
    all_ = dict(measure.plan(20, 1, 1))
    empty: dict[str, Any] = {"correlations-apartment-20": {"finding": []}}
    more = empty | {"correlations-minimalist-20": {"finding": []}}
    unknown: dict[str, Any] = {"correlations-apartment-77": {"finding": []}}
    for base, head, reference in (
        (empty, more, empty),
        (more, empty, more),
        (empty, empty, more),
        (empty, empty, {}),
        (unknown, unknown, unknown),
    ):
        with pytest.raises(ev.OutputError):
            measure.score(all_, {"base": base, "head": head, "reference": reference}, WINDOWS)


# ---- the conditions -----------------------------------------------------------------

GOOD = {
    "fdr_strict": [0.0, 50],
    "fdr_gate": [5.0, 50],
    "score_error": [0.5, 10],
    "lag_error": [0, 10],
    "recall_strong": [0.9, 1],
    "recall": [0.8, 1],
    "direct_overflagged": [0.05, 1],
}


def scores() -> dict[str, Any]:
    """The same good result in every version, on fewer households."""
    out: dict[str, Any] = {}
    for name in measure.plan(1000, 4, 2):
        kind = name[0].split("-")[0]
        if kind == "correlations":
            one: Any = {str(w): dict(GOOD) for w in WINDOWS}
        else:
            one = {"false": [1, 100.0]} if kind == "null" else {"spike >=6": [9, 10]}
        versions = ("base", "head", "reference") if kind == "correlations" else ("base", "head")
        out[name[0]] = {v: copy.deepcopy(one) for v in versions}
    return out


def failed(result: dict[str, Any]) -> list[str]:
    lines = measure.judge(result, CRITERIA, WINDOWS, 200)
    return [f"{x['where']}: {x['metric']}" for x in lines if not x["ok"]]


def test_equal_versions_pass() -> None:
    lines = measure.judge(scores(), CRITERIA, WINDOWS, 200)
    assert all(x["ok"] for x in lines)
    # 1 + 6 + 6 conditions for each window; rate, upper bound, 20 cells and one event size
    assert len(lines) == 2 * 13 + 2 + 20 + 1


@pytest.mark.parametrize("window", WINDOWS)
@pytest.mark.parametrize(
    ("metric", "value"),
    [
        ("fdr_strict", [0.8, 50]),  # 1.6 %
        ("fdr_gate", [5.3, 50]),  # 0.6 points worse
        ("score_error", [0.56, 10]),
        ("lag_error", [0.11, 10]),
        ("recall_strong", [0.889, 1]),
        ("recall", [0.779, 1]),
        ("direct_overflagged", [0.061, 1]),
    ],
)
def test_a_metric_over_its_limit_in_one_window_fails(
    window: int, metric: str, value: list[float]
) -> None:
    result = scores()
    for one in result.values():
        if "reference" in one:
            one["head"][str(window)][metric] = value
    found = failed(result)
    assert found
    assert all(f.startswith(f"correlations, {window} days: {metric}") for f in found)


@pytest.mark.parametrize(("metric", "value"), [("fdr_gate", [4.4, 50]), ("recall", [0.845, 1])])
def test_small_losses_do_not_add_up(metric: str, value: list[float]) -> None:
    result = scores()
    for one in result.values():
        if "reference" in one:
            for window in WINDOWS:
                one["reference"][str(window)][metric] = value
    assert failed(result) == [
        f"correlations, {w} days: {metric} worse than reference by" for w in WINDOWS
    ]


def test_a_loss_in_few_households_counts_by_its_upper_bound() -> None:
    result = scores()
    names = [n for n in result if n.startswith("correlations-apartment-")]
    result[names[0]]["head"]["30"]["recall"] = [0.6, 1]  # mean loss 1 point, limit 2
    assert failed(result) == ["correlations, 30 days: recall worse than base by"]


def test_anomalies_over_their_limits_fail() -> None:
    result = scores()
    for name, one in result.items():
        if name.startswith("null-"):
            one["head"]["false"] = [1.6, 100.0]
    assert failed(result) == ["anomalies: false per 100 series-weeks"]

    result = scores()
    for name, one in result.items():
        if name.startswith("null-minimalist-20250707-"):
            one["head"]["false"] = [2.1, 100.0]
    assert failed(result) == ["anomalies: false in minimalist-20250707"]

    result = scores()
    nulls = [n for n in result if n.startswith("null-")]
    for i, name in enumerate(nulls):  # 1.4 on average, in a quarter of the households
        result[name]["head"]["false"] = [5.6 if i % 4 == 0 else 0, 100.0]
    assert "anomalies: its upper bound" in failed(result)

    result = scores()
    for name, one in result.items():
        if name.startswith("planted-"):
            one["head"]["spike >=6"] = [8.4, 10]
    assert failed(result) == ["anomalies: recall of spike >=6 worse by"]


def test_a_metric_that_is_not_a_number_fails() -> None:
    result = scores()
    for one in result.values():
        if "reference" in one:
            one["head"]["365"]["score_error"] = [float("nan"), 10]
    assert len(failed(result)) == 2


def test_judge_needs_every_household(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    part = tmp_path / "part.json"
    part.write_text(json.dumps(scores()), encoding="utf-8")
    assert measure.main(["judge", str(part), "--out", str(tmp_path / "r.json")]) == 2
    assert "were not measured" in capsys.readouterr().out
    assert not (tmp_path / "r.json").exists()


def test_the_result_names_what_was_measured(tmp_path: Path) -> None:
    full = {}
    small = scores()
    for name in specs():
        kind = name.split("-")[0]
        full[name] = next(v for n, v in small.items() if n.startswith(kind))
    part, out = tmp_path / "part.json", tmp_path / "r.json"
    part.write_text(json.dumps(full), encoding="utf-8")
    assert measure.main(["judge", str(part), "--out", str(out), "--note", "head=abc"]) == 0
    result = json.loads(out.read_text(encoding="utf-8"))
    assert (result["head"], result["households"], result["passed"]) == ("abc", 1000, True)
    assert len(result["criteria"]) == 64
