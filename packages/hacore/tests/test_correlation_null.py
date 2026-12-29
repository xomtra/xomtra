"""The criteria of the corrected correlations and their measurement (ADR 165, part B)."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from hacore import correlations as corr
from hacore.public import correlation_null as cn
from hacore.public.houses import House
from hacore.synthetic.evaluate import analyse_grid
from hacore.synthetic.generator import Relation

CRITERIA = Path(__file__).parents[3] / "docs/evaluation/correlations-criteria.toml"


def _houses(shared: bool) -> list[House]:
    """Three houses of six channels, each half a year apart; ``shared``: one driver in all."""
    driver = np.random.default_rng(99).normal(size=60 * 24)
    out = []
    for i in range(3):
        rng = np.random.default_rng(i)
        values = rng.normal(size=(60 * 24, 6))
        values[:, 1] = values[:, 0] + 0.3 * rng.normal(size=60 * 24)  # true, inside the house
        if shared:
            values[:, 2] = driver + 0.3 * values[:, 2]
        start = np.datetime64("2018-01-01T00", "h") + np.timedelta64(i * 182 * 24, "h")
        hours = start + np.arange(60 * 24)
        out.append(House(f"h{i}", hours, [f"C{j}" for j in range(6)], values))
    return out


def test_a_pair_between_houses_is_false_and_one_inside_is_not() -> None:
    result = cn.between_houses(_houses(shared=False), 56, 6, 1)
    assert result["accepted"] >= 3
    assert result["false"] == 0
    # the same driver on the same common calendar: only a leak of the measurement does that
    shared = cn.between_houses(_houses(shared=True), 56, 6, 1)
    assert shared["false"] >= 1


def _run(accepted: int, false: int) -> dict[str, int]:
    return {"seed": 0, "accepted": accepted, "false": false}


@pytest.mark.parametrize(
    ("false", "before", "passed"),
    [
        (2, 0.02, True),
        (2, 0.05, True),
        (2, 0.01, False),  # under the limit, but worse than before
        (3, 0.05, False),  # better than before, but above the limit
        (2, None, None),  # the version before the change is only measured
    ],
)
def test_the_share_must_meet_the_limit_and_the_share_before(
    false: int, before: float | None, passed: bool | None
) -> None:
    result = cn.judge_houses([_run(60, false), _run(40, 0)], 0.02, before)
    assert result["share"] == false / 100
    assert result["passed"] is passed


def test_nothing_accepted_does_not_pass() -> None:
    assert cn.judge_houses([_run(0, 0)], 0.02, 0.01)["passed"] is False
    empty = {"seed": 1, "top": [], "true": [], "accepted": []}
    assert cn.judge_hundred([empty], [empty], 0.9)["passed"] is False


def test_the_true_relations_shown_before_must_stay_accepted() -> None:
    old = [{"seed": 1, "top": [["a", "b"], ["a", "c"]], "true": [["a", "b"]], "accepted": []}]
    lost = [{"seed": 1, "top": [["a", "c"]], "true": [], "accepted": [["a", "c"]]}]
    kept = [{"seed": 1, "top": [["a", "c"]], "true": [], "accepted": [["a", "b"], ["a", "c"]]}]
    assert cn.judge_hundred(lost, old, 0.9)["passed"] is False
    result = cn.judge_hundred(kept, old, 0.9)
    assert result["passed"] is True
    assert (result["true_before_kept"], result["same_shown"], result["false"]) == (1.0, 1, 1)
    with pytest.raises(ValueError, match="other homes"):
        cn.judge_hundred([{**kept[0], "seed": 2}], old, 0.9)


def test_a_large_home_has_spikes_copies_and_a_known_truth() -> None:
    h = cn.large_home(160, 30, 3)
    keys = [s.key for s in h.grid.series]
    assert len(keys) == h.grid.values.shape[1] == len(set(keys))
    assert sum(k.startswith("sensor.copy_") for k in keys) == cn.COPIES
    assert h.relation("sensor.copy_0", h.parents["sensor.copy_0"][0].node) is Relation.DIRECT
    idle = [np.nanmedian(np.abs(v)) < 0.01 < np.nanmax(v) for v in h.grid.values.T]
    assert sum(idle) >= 5
    again = cn.large_home(160, 30, 3)
    np.testing.assert_array_equal(h.grid.values, again.grid.values)


def test_a_grid_without_series_gives_no_finding() -> None:
    grid = cn.large_home(160, 30, 3).grid
    grid.values[:] = np.nan
    assert analyse_grid(grid, corr.CorrelationParams(window_days=30)) == []


@pytest.fixture
def criteria(tmp_path: Path) -> Path:
    path = tmp_path / "criteria.toml"
    path.write_text(
        "[first_hundred]\nhomes = 1\nseries = 160\ndays = 30\nfirst_seed = 3\nkept = 0.9\n"
        "[houses]\nchannels = 6\nlimit = 0.02\n"
        "[[houses.windows]]\ndays = 56\nhomes = 1\nfirst_seed = 1\n"
    )
    return path


@pytest.mark.parametrize("part", ["houses", "hundred"])
def test_the_same_version_meets_its_own_result(
    part: str,
    criteria: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cn, "load", lambda *_: _houses(shared=False))
    result = str(tmp_path / "before.json")
    base = [part, "--criteria", str(criteria), "--data", str(tmp_path), "--jobs", "1"]
    assert cn.main([*base, "--write", result]) == 0
    assert cn.main([*base, "--against", result]) == 0
    first, second = map(json.loads, capsys.readouterr().out.splitlines())
    assert first["passed"] is None
    assert second["passed"] is True
    other = "hundred" if part == "houses" else "houses"
    with pytest.raises(SystemExit):
        cn.main([other, *base[1:], "--against", result])


def test_a_worse_version_fails(
    criteria: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cn, "load", lambda *_: _houses(shared=True))
    before = tmp_path / "before.json"
    houses = tomllib.loads(criteria.read_text())["houses"]
    before.write_text(json.dumps({"part": "houses", "criteria": houses, "56": 0.0}))
    args = ["houses", "--criteria", str(criteria), "--data", str(tmp_path), "--jobs", "1"]
    assert cn.main([*args, "--against", str(before)]) == 1


@pytest.mark.parametrize("part", ["houses", "hundred"])
@pytest.mark.parametrize("change", ["missing", "null", "criteria"])
def test_a_result_that_cannot_be_compared_is_refused(
    part: str,
    change: str,
    *,
    criteria: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cn, "load", lambda *_: pytest.fail("measured before the check"))
    monkeypatch.setattr(cn, "first_hundred", lambda *_: pytest.fail("measured before the check"))
    c = tomllib.loads(criteria.read_text())["houses" if part == "houses" else "first_hundred"]
    key = "56" if part == "houses" else "homes"
    before: dict[str, Any] = {"part": part, "criteria": c, key: 0.01}
    if change == "missing":
        del before[key]
    elif change == "null":
        before[key] = None
    else:
        before["criteria"] = c | {"limit" if part == "houses" else "kept": 0.5}
    path = tmp_path / "before.json"
    path.write_text(json.dumps(before))
    with pytest.raises(SystemExit) as stopped:
        cn.main(
            [part, "--criteria", str(criteria), "--data", str(tmp_path), "--against", str(path)]
        )
    assert stopped.value.code == 2
    assert ("these criteria" if change == "criteria" else key) in capsys.readouterr().err


def test_houses_that_give_no_mix_are_an_error() -> None:
    with pytest.raises(ValueError, match="no mix"):
        cn.between_houses(_houses(shared=False)[:1], 56, 6, 1)


def test_the_criteria_are_those_of_the_decision() -> None:
    c: dict[str, Any] = tomllib.loads(CRITERIA.read_text())
    assert c["houses"]["limit"] == 0.02
    assert [w["days"] for w in c["houses"]["windows"]] == [30, 90]
    assert c["first_hundred"]["kept"] == 0.9
    assert c["performance"] == {"seconds": 300, "step_mib": 1024, "short_window_step_mib": 512}
    used: set[int] = set()
    for part in (*c["houses"]["windows"], c["first_hundred"]):
        seeds = set(range(part["first_seed"], part["first_seed"] + part["homes"]))
        assert not seeds & (used | set(range(5000)))  # below 5000: already used, or reserved
        used |= seeds
