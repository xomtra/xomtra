"""Independent negative tests of the condition of a cell (one archetype and season, ADR 163
points 1 to 5), written by another session than the code: every pair of small counts against
the words of the decision in fractions, and the whole way to the result and its warnings."""

from __future__ import annotations

import copy
import hashlib
import json
import sys
import tomllib
from fractions import Fraction
from itertools import product
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))

import evaluation_measure as measure

ev = measure.ev
MEASURE = tomllib.loads(ev.CRITERIA.read_text(encoding="utf-8"))["measure"]
LIMITS = MEASURE["anomalies"]
CELL = "house_heat_pump-20250707"
type Counts = tuple[float, float]


def decided(base: Counts, head: Counts) -> tuple[bool, bool]:
    """Point 1 word for word: holds, and is a warning."""
    before, after = (Fraction(100 * int(f), int(w)) for f, w in (base, head))
    fails = after > 3 or (after > 2 and (after > before or head[0] > base[0]))
    return not fails, after > 2 and not fails


def test_every_small_cell_is_judged_by_the_words_of_the_decision() -> None:
    weeks = (99, 100, 150, 1999, 2000, 2001)
    seen = set()
    for wb, wh in product(weeks, weeks):
        near = sorted({round(wh * r / 100) + d for r in (2, 3) for d in (-1, 0, 1, 2)})
        for fb, fh in product(sorted({0, *near, near[-1] + 5}), near):
            base, head = (float(fb), float(wb)), (float(fh), float(wh))
            line = measure._judge_cell(base, head, LIMITS)
            assert (line["ok"], line["warning"]) == decided(base, head), (base, head)
            seen.add((line["ok"], line["warning"]))
    assert seen == {(True, False), (True, True), (False, False)}


def test_the_limit_is_not_rounded() -> None:
    """2.0000001 and 3.0000001 are above, as counts of many weeks."""
    many = 10_000_000.0
    assert not measure._judge_cell((0, many), (200_001, many), LIMITS)["ok"]
    assert measure._judge_cell((0, many), (200_000, many), LIMITS)["ok"]
    assert not measure._judge_cell((400_000, many), (300_001, many), LIMITS)["ok"]
    assert measure._judge_cell((400_000, many), (300_000, many), LIMITS)["warning"]


# ---- all households -----------------------------------------------------------------


def everything(first: int = 1000) -> dict[str, Any]:
    """A result of the whole plan without a false anomaly, 50 series-weeks each."""
    out: dict[str, Any] = {}
    names = ("fdr_strict", *MEASURE["correlations"]["base"])
    for name, _ in measure.plan(first, MEASURE["correlation_seeds"], MEASURE["anomaly_seeds"]):
        kind = name.split("-")[0]
        one: Any = {"false": [0, 100.0]} if kind == "null" else {"spike >=6": [9, 10]}
        sides = ("base", "head")
        if kind == "correlations":
            one = {str(w): {m: [0, 50] for m in names} for w in MEASURE["windows"]}
            sides = ("base", "head", "reference")
        out[name] = {v: copy.deepcopy(one) for v in sides}
    # the households of the public data, once the plan has them
    public = MEASURE.get("public", {"households": 0})
    for i in range(public["households"]):
        one = {str(w): {m: [0, 50] for m in public["limits"]} for w in MEASURE["windows"]}
        out[f"public-{i}"] = {v: copy.deepcopy(one) for v in ("base", "head")}
    return out


def put(result: dict[str, Any], cell: str, base: int, head: int, seed: int = 1000) -> None:
    """False anomalies of a cell of 2000 series-weeks, all in one household."""
    for side, count in (("base", base), ("head", head)):
        result[f"null-{cell}-{seed}"][side]["false"][0] = count


def judged(tmp_path: Path, result: dict[str, Any], *args: str) -> tuple[int, dict[str, Any]]:
    (tmp_path / "s.json").write_text(json.dumps(result), encoding="utf-8")
    out = tmp_path / "r.json"
    code = measure.main(["judge", str(tmp_path / "s.json"), "--out", str(out), *args])
    return code, json.loads(out.read_text(encoding="utf-8"))


def cells(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    start = "false in "
    return {
        x["metric"].removeprefix(start): x
        for x in result["conditions"]
        if x["metric"].startswith(start)
    }


@pytest.mark.parametrize(
    ("base", "head", "passed", "warned"),
    [
        (47, 47, True, True),
        (47, 42, True, True),
        (47, 48, False, False),
        (39, 41, False, False),
        (20, 38, True, False),
        (62, 62, False, False),
        (62, 61, False, False),
        (62, 60, True, True),
        (0, 41, False, False),
        (41, 40, True, False),
    ],
)
def test_the_result_and_its_warning_follow_the_table(  # noqa: PLR0917
    tmp_path: Path, capsys: pytest.CaptureFixture[str], base: int, head: int, passed: bool,
    warned: bool,
) -> None:  # fmt: skip
    scores = everything()
    put(scores, CELL, base, head)
    code, result = judged(tmp_path, scores, "--note", "head=h", "--note", "base=b")
    assert (code, result["passed"]) == ((0, True) if passed else (1, False))
    printed = capsys.readouterr().out.splitlines()
    warnings = [x for x in printed if x.startswith("::")]
    assert len(warnings) == warned
    for x in warnings:
        assert x.startswith("::warning::evaluation: ")
        assert CELL in x
        assert f"{head / 20:.2f}" in x
        assert f"({base / 20:.2f})" in x
    line = cells(result)[CELL]
    assert (line["false"], line["warning"]) == ([base, head], warned)
    assert (line["base"], line["value"]) == pytest.approx((base / 20, head / 20))
    # both versions of the measurement and the criteria are in the record
    assert (result["head"], result["base"]) == ("h", "b")
    assert result["criteria"] == hashlib.sha256(ev.CRITERIA.read_bytes()).hexdigest()


def test_there_are_twenty_cells_and_each_one_decides() -> None:
    names = sorted(cells({"conditions": measure.judge(everything(), MEASURE, [365, 30], 20)}))
    assert len(names) == 20
    for name in names:
        scores = everything()
        put(scores, name, 40, 41)
        lines = measure.judge(scores, MEASURE, [365, 30], 20)
        bad = [x["metric"] for x in lines if not x["ok"] and x["metric"] != "its upper bound"]
        assert bad == [f"false in {name}"]


def test_a_better_cell_does_not_make_up_for_a_worse_one(tmp_path: Path) -> None:
    scores = everything()
    put(scores, CELL, 45, 46)
    put(scores, "power_user-20250407", 59, 0)
    code, result = judged(tmp_path, scores)
    assert code == 1
    assert [k for k, x in cells(result).items() if not x["ok"]] == [CELL]


def test_the_households_of_a_cell_count_together() -> None:
    """One got worse and another better by as much: the cell did not."""
    scores = everything()
    put(scores, CELL, 45, 25, seed=1000)
    put(scores, CELL, 0, 20, seed=1019)
    lines = cells({"conditions": measure.judge(scores, MEASURE, [365, 30], 20)})
    assert lines[CELL]["warning"]
    put(scores, CELL, 0, 21, seed=1019)
    lines = cells({"conditions": measure.judge(scores, MEASURE, [365, 30], 20)})
    assert not lines[CELL]["ok"]


def test_cells_that_did_not_get_worse_do_not_lift_the_other_limits() -> None:
    scores = everything()
    for name, one in scores.items():
        if name.startswith("null-"):
            one["base"]["false"] = one["head"]["false"] = [2, 100.0]  # 2 in every cell
        if name.startswith("planted-"):
            one["head"]["spike >=6"] = [8, 10]
    lines = measure.judge(scores, MEASURE, [365, 30], 20)
    assert [x["metric"] for x in lines if not x["ok"]] == [
        "false per 100 series-weeks",
        "recall of spike >=6 worse by",
    ]


def test_a_trial_is_judged_alike_and_says_what_it_is(tmp_path: Path) -> None:
    scores = everything(20)
    put(scores, CELL, 39, 41, seed=20)
    code, result = judged(tmp_path, scores, "--first-seed", "20")
    assert (code, result["trial"], result["passed"]) == (1, True, False)


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
@pytest.mark.parametrize("place", [0, 1])
def test_no_number_never_passes(bad: float, place: int) -> None:
    scores = everything()
    scores[f"null-{CELL}-1000"]["head"]["false"][place] = bad
    try:
        lines = measure.judge(scores, MEASURE, [365, 30], 20)
    except (ValueError, OverflowError):
        return  # no result is written
    assert not all(x["ok"] for x in lines)


@pytest.mark.parametrize("missing", ["cell", "cell_cap", "cell_worse"])
def test_criteria_without_a_part_of_the_condition_judge_nothing(missing: str) -> None:
    limits = {k: v for k, v in LIMITS.items() if k != missing}
    with pytest.raises(KeyError, match=missing):
        measure._judge_cell((47, 2000), (47, 2000), limits)
