"""The measurement of a changed result (scripts/evaluation_measure.py)."""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parents[1]))

import evaluation_measure as measure

from hacore.public.houses import House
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


def test_the_limits_are_those_of_the_decisions() -> None:
    """ADR 145 points 14 and 15, ADR 157 point 4, ADR 163. A new ADR changes this test with them."""
    assert CRITERIA["reference"] == "8b4a28431299cb2202b9f4538941cd9fc047e685"
    assert WINDOWS == [365, 30]
    assert CRITERIA["correlations"] == {
        "fdr_strict": 0.015,
        "base": {
            "fdr_gate": 0.005,
            "recall_strong": 0.01,
            "recall": 0.02,
            "direct_overflagged": 0.01,
            "score_error": 0.005,
            "lag_error": 0.01,
        },
        "reference": {
            "fdr_gate": 0.01,
            "recall_strong": 0.01,
            "recall": 0.04,
            "direct_overflagged": 0.01,
            "score_error": 0.005,
            "lag_error": 0.01,
        },
    }
    assert CRITERIA["anomalies"] == {
        "pooled": 1.5,
        "upper": 2.0,
        "cell": 2.0,
        "cell_worse": ["rate", "count"],
        "cell_cap": 3.0,
        "recall_loss": 0.05,
    }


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
    for i in range(CRITERIA["public"]["households"]):
        mixed = {"fdr_strict": [0, 40], "fdr_gate": [0, 30], "cross_context": [0, 1]}
        out[f"public-{i}"] = {v: {str(w): dict(mixed) for w in WINDOWS} for v in ("base", "head")}
    return out


def failed(result: dict[str, Any]) -> list[str]:
    lines = measure.judge(result, CRITERIA, WINDOWS, 200)
    return [f"{x['where']}: {x['metric']}" for x in lines if not x["ok"]]


def test_equal_versions_pass() -> None:
    lines = measure.judge(scores(), CRITERIA, WINDOWS, 200)
    assert all(x["ok"] for x in lines)
    # 1 + 6 + 6 conditions for each window; rate, upper bound, 20 cells and one event size;
    # 3 on public data for each window
    assert len(lines) == 2 * 13 + 2 + 20 + 1 + 2 * 3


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


Counts = list[float]


def cell(base: Counts, head: Counts) -> dict[str, Any]:
    """The line of one cell of two households, half of the counts in each."""
    result = scores()
    for name, one in result.items():
        if name.startswith("null-"):
            one["base"]["false"] = one["head"]["false"] = [0, 1000.0]
        if name.startswith("null-minimalist-20250707-"):
            first = name.endswith("-1000")
            for side, (false, weeks) in (("base", base), ("head", head)):
                one[side]["false"] = [false if first else 0, weeks / 2]
    lines = measure.judge(result, CRITERIA, WINDOWS, 200)
    # the limits of all households hold: only the cell decides
    assert all(x["ok"] for x in lines if x["metric"] != "false in minimalist-20250707")
    (line,) = [x for x in lines if x["metric"] == "false in minimalist-20250707"]
    return line


@pytest.mark.parametrize(
    ("base", "head", "ok", "warning"),
    [  # the table of ADR 163 point 1
        ([47, 2000], [47, 2000], True, True),
        ([47, 2000], [42, 2000], True, True),
        ([47, 2000], [48, 2000], False, False),
        ([47, 2000], [55, 2400], False, False),  # a lower rate, but more false findings
        ([47, 2000], [46, 1900], False, False),  # fewer false findings, but a higher rate
        ([39, 2000], [41, 2000], False, False),
        ([20, 2000], [38, 2000], True, False),
        ([20, 2000], [40, 2000], True, False),  # exactly the limit
        ([60, 2000], [60, 2000], True, True),  # exactly the cap
        ([62, 2000], [62, 2000], False, False),
        ([70, 2000], [62, 2000], False, False),  # better, but still above the cap
    ],
)
def test_a_cell_fails_when_it_got_worse_or_is_above_the_cap(
    base: Counts, head: Counts, ok: bool, warning: bool
) -> None:
    line = cell(base, head)
    assert (line["ok"], line["warning"]) == (ok, warning)
    assert line["false"] == [base[0], head[0]]
    assert line["base"] == pytest.approx(100 * base[0] / base[1])


def test_the_limits_of_all_households_apply_when_no_cell_got_worse() -> None:
    result = scores()
    for name, one in result.items():
        if name.startswith("null-"):
            one["base"]["false"] = one["head"]["false"] = [47, 2000.0]
    assert failed(result) == [
        "anomalies: false per 100 series-weeks",
        "anomalies: its upper bound",
    ]


def test_a_cell_without_scanned_weeks_fails() -> None:
    assert measure._judge_cell([1, 100], [0, 0], CRITERIA["anomalies"])["ok"] is False
    assert measure._judge_cell([0, 0], [3, 100], CRITERIA["anomalies"])["ok"] is False


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
@pytest.mark.parametrize("place", range(4))
def test_a_count_that_is_no_number_fails_the_cell_on_either_side(place: int, bad: float) -> None:
    counts = [60.0, 2000.0, 47.0, 2000.0]  # above the limit and better than the base branch
    assert measure._judge_cell(counts[:2], counts[2:], CRITERIA["anomalies"])["warning"]
    counts[place] = bad
    line = measure._judge_cell(counts[:2], counts[2:], CRITERIA["anomalies"])
    assert (line["ok"], line["warning"]) == (False, False)


def test_the_condition_of_a_cell_is_in_the_criteria() -> None:
    limits = CRITERIA["anomalies"] | {"cell_worse": ["rate"]}
    assert measure._judge_cell([47, 2000], [55, 2400], limits)["ok"]
    limits = CRITERIA["anomalies"] | {"cell_cap": 4.0}
    assert measure._judge_cell([62, 2000], [62, 2000], limits)["warning"]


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

    result = scores()
    for name, one in result.items():  # smaller events are reported, not limited
        if name.startswith("planted-"):
            one["base"]["spike <6"], one["head"]["spike <6"] = [5, 10], [0, 10]
    lines = measure.judge(result, CRITERIA, WINDOWS, 200)
    assert [x["value"] for x in lines if x["metric"] == "recall of spike <6 worse by"] == [0.5]
    assert all(x["ok"] for x in lines)


@pytest.mark.parametrize(
    ("metric", "value"),
    [("fdr_strict", [13, 40]), ("fdr_gate", [10, 30]), ("cross_context", [1, 1])],
)
def test_public_data_decide_only_for_the_windows_named(metric: str, value: list[float]) -> None:
    result = scores()
    for window in WINDOWS:
        result["public-3"]["head"][str(window)][metric] = value  # 13 of 800 findings: 1.6 %
    assert CRITERIA["public"]["windows"] == []
    assert failed(result) == []
    limits = copy.deepcopy(CRITERIA)
    limits["public"]["windows"] = [30]
    lines = measure.judge(result, limits, WINDOWS, 200)
    assert [(x["where"], x["metric"]) for x in lines if not x["ok"]] == [
        ("public data, 30 days", metric)
    ]


def homes(count: int) -> list[House]:
    """Unrelated homes; two sensors of one room follow each other."""
    out = []
    for i in range(count):
        rng = np.random.default_rng(i)
        noise = rng.normal(size=(24 * 100, 3)).cumsum(axis=0) * 0.05 + rng.normal(size=(2400, 3))
        noise[:, 1] = noise[:, 0] + 0.2 * noise[:, 1]
        hours = np.datetime64("2017-01-02T00", "h") + (np.arange(2400) + 2400 * i).astype(
            "timedelta64[h]"
        )
        channels = ["kitchen1_temperature", "kitchen1_humidity", "hall1_light"]
        rooms = {"kitchen1_temperature": "kitchen1", "kitchen1_humidity": "kitchen1"}
        out.append(House(f"home{i:03d}", hours, channels, noise, rooms))
    return out


def test_public_homes_through_the_nightly_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(measure.ideal, "load_dir", lambda _path: homes(4))
    assert measure.main(["build", "--public", "x", "--out", str(tmp_path / "all")]) == 0
    index = json.loads((tmp_path / "all" / "index.json").read_text(encoding="utf-8"))
    assert list(index) == [f"public-{i}" for i in range(20)]
    one = {"public-0": index["public-0"]}
    (tmp_path / "all" / "index.json").write_text(json.dumps(one), encoding="utf-8")
    runner = Path(measure.runner.__file__)
    subprocess.run(  # noqa: S603
        [sys.executable, str(runner), "run", "--inputs", str(tmp_path / "all"), "--table",
         "finding", "--out", str(tmp_path / "out.json")],
        check=True,
        timeout=300,
    )  # fmt: skip
    output = ev.load(tmp_path / "out.json")
    out = str(tmp_path / "out.json")
    assert measure.main(["score", out, out, "--out", str(tmp_path / "scores.json")]) == 0
    result = ev.load(tmp_path / "scores.json")
    for window in ("365", "30"):
        got = result["public-0"]["head"][window]
        assert got["fdr_strict"][1] >= 4  # the pair of every home
        assert got["fdr_strict"][0] <= 1
        assert got["fdr_gate"][1] < got["fdr_strict"][1]  # one room
        assert got["cross_context"] == [0, 1]
    rows = output["public-0"]["finding"]
    found = [r for r in rows if r["finding_type"] == "correlation" and r["window_days"] == 365]
    found[0]["entity_id"], found[0]["related_entity_id"] = "sensor.home001_a", "sensor.home002_b"
    found[0]["flags"] = ["same_area"]
    assert measure.public(found)["cross_context"] == [1, 1]
    assert measure.public(found)["fdr_strict"][0] >= 1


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


def full() -> dict[str, Any]:
    small = scores()
    return {
        name: next(v for n, v in small.items() if n.startswith(name.split("-")[0]))
        for name in specs()
    } | {n: v for n, v in small.items() if n.startswith("public-")}


def test_the_result_of_other_seeds_says_it_is_a_trial(tmp_path: Path) -> None:
    names = [n for n, _ in measure.plan(20, 40, 20)]
    names += [n for n in full() if n.startswith("public-")]
    part, out = tmp_path / "part.json", tmp_path / "r.json"
    part.write_text(json.dumps(dict(zip(names, full().values(), strict=True))), encoding="utf-8")
    assert measure.main(["judge", str(part), "--out", str(out), "--first-seed", "20"]) == 0
    trial = json.loads(out.read_text(encoding="utf-8"))
    assert (trial["first_seed"], trial["trial"]) == (20, True)


def judged(tmp_path: Path, *parts: dict[str, Any]) -> int:
    files = []
    for i, part in enumerate(parts):
        files.append(str(tmp_path / f"part-{i}.json"))
        Path(files[-1]).write_text(json.dumps(part), encoding="utf-8")
    return measure.main(["judge", *files, "--out", str(tmp_path / "r.json"), "--note", "head=abc"])


def test_the_result_names_what_was_measured(tmp_path: Path) -> None:
    assert judged(tmp_path, full()) == 0
    result = json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))
    assert (result["head"], result["households"], result["passed"]) == ("abc", 1020, True)
    assert len(result["criteria"]) == 64
    assert (result["reference"], result["trial"]) == (CRITERIA["reference"], False)


def test_a_condition_that_does_not_hold_is_red(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    result = copy.deepcopy(full())
    for name, one in result.items():
        if name.startswith("null-"):
            one["head"]["false"] = [1.6, 100.0]
    assert judged(tmp_path, result) == 1
    assert json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))["passed"] is False
    assert "FAIL anomalies: false per 100 series-weeks" in capsys.readouterr().out


def test_judge_takes_no_household_from_elsewhere_or_twice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = full()
    name = "null-apartment-20250106-1000"
    assert judged(tmp_path, good | {"null-apartment-20250106-20": good[name]}) == 2
    assert "not in the plan" in capsys.readouterr().out
    assert judged(tmp_path, good, {name: good[name]}) == 2
    assert "in two parts" in capsys.readouterr().out
    assert not (tmp_path / "r.json").exists()


def test_nothing_to_count_is_not_a_good_result() -> None:
    result = scores()
    for one in result.values():
        if "reference" in one:
            one["head"]["365"]["lag_error"] = [0, 0]
    assert failed(result) == [
        f"correlations, 365 days: lag_error worse than {v} by" for v in ("base", "reference")
    ]

    result = scores()
    for name, one in result.items():
        if name.startswith("planted-"):
            for version in one:
                one[version] = {"spike <6": [9, 10]}
    with pytest.raises(ev.OutputError, match="at least 6 deviations"):
        failed(result)


def test_from_the_household_to_the_score_through_the_nightly_job(tmp_path: Path) -> None:
    names = ("correlations-apartment-20", "null-apartment-20250106-20")
    names += (names[1].replace("null", "planted"),)
    some = {n: s for n, s in measure.plan(20, 1, 1) if n in names}
    measure.build(some, tmp_path / "in")
    for name in names:
        with duckdb.connect(str(tmp_path / "in" / f"{name}.duckdb"), read_only=True) as con:
            found = con.execute(
                "SELECT count(*) FROM silver.registry_current "
                "WHERE payload::VARCHAR LIKE '%xomtra_no_analysis%'"
            ).fetchone()
        assert found == (0,)  # every series of the truth is analysed

    measure.runner.run(tmp_path / "in", tmp_path / "all.json", ["finding"])
    measure.runner.run(tmp_path / "in", tmp_path / "some.json", ["finding"], "correlations-")
    output, reference = ev.load(tmp_path / "all.json"), ev.load(tmp_path / "some.json")
    assert {n: set(tables) for n, tables in output.items()} == {n: {"finding"} for n in names}
    assert reference == {names[0]: output[names[0]]}

    versions = {"base": output, "head": output, "reference": reference}
    result = measure.score(some, versions, WINDOWS)
    for window in WINDOWS:
        one = result[names[0]]["head"][str(window)]
        assert one == result[names[0]]["reference"][str(window)]
        assert one["recall_strong"][0] > 0.5
        assert one["score_error"][1] > 0
    direct = ae.score_null(generate(some[names[1]]))
    assert result[names[1]]["head"]["false"] == [direct.anomalies, direct.weeks_scanned]
    assert any(size.endswith(">=6") for size in result[names[2]]["head"])


def test_a_window_that_does_not_decide_is_only_informed_about(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    small = scores()
    result = {n: v for n, v in small.items() if n.startswith("public-")}
    for name, _ in measure.plan(1000, 40, 20):
        result[name] = next(v for n, v in small.items() if n.split("-")[0] == name.split("-")[0])
    for name, one in result.items():
        if name.startswith("public-"):
            one["head"]["365"]["fdr_strict"] = [1, 2]  # far over the limit
            one["head"]["30"]["fdr_gate"] = [0, 0]  # nothing to compute
    (tmp_path / "scores.json").write_text(json.dumps(result), encoding="utf-8")
    out = tmp_path / "result.json"
    assert measure.main(["judge", str(tmp_path / "scores.json"), "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert "info public data, 365 days: fdr_strict 0.5000" in printed
    assert "ok   public data" not in printed
    conditions = ev.load(out)["conditions"]  # refuses NaN
    assert [x["value"] for x in conditions if x["value"] is None] == [None]


def test_the_printed_result_is_the_file(tmp_path: Path) -> None:
    """The record can be taken from the log: its hash, then its bytes."""
    flow = Path(__file__).parents[2] / ".github/workflows/evaluation-measure.yml"
    steps = yaml.safe_load(flow.read_text(encoding="utf-8"))["jobs"]["judge"]["steps"]
    script = next(s["run"] for s in steps if s.get("name") == "The result, for the record")
    text = json.dumps({"passed": True, "conditions": [{"value": 0.1}]}, indent=1).encode()
    (tmp_path / "result.json").write_bytes(text)
    done = subprocess.run(  # noqa: S603 - the step of this repository's workflow
        ["bash", "-e", "-c", script],  # noqa: S607
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    digest, body = done.stdout.split(b"\n", 1)
    assert digest.split()[0].decode() == hashlib.sha256(text).hexdigest()
    assert body == text + b"\n"


@pytest.mark.parametrize("count", [1, 4])
def test_score_takes_two_or_three_outputs(tmp_path: Path, count: int) -> None:
    files = [str(tmp_path / "missing.json")] * count
    with pytest.raises(ev.OutputError, match="score needs"):
        measure.main(["score", *files, "--out", str(tmp_path / "scores.json")])
