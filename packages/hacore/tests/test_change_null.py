"""The measurement of false change points on real levels without a change (ADR 165)."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import numpy as np
import pytest

from hacore import anomalies as an
from hacore.public import change_null as cn
from hacore.public.houses import House

CRITERIA = Path(__file__).parents[3] / "docs/evaluation/change-points-criteria.toml"


def _house(values: np.ndarray) -> House:
    hours = np.datetime64("2020-01-01T00", "h") + np.arange(len(values))
    return House("h1", hours, [f"C{j}" for j in range(values.shape[1])], values)


def test_daily_levels_keep_channels_with_enough_known_days() -> None:
    days = np.repeat(np.arange(160.0), 24)
    values = np.column_stack([days, days, np.ones(160 * 24)])
    values[:24, 0] = np.nan  # one unknown day is left out, 159 stay
    values[: 20 * 24, 1] = np.nan  # 140 known days are too few; the third is constant
    levels = cn.daily_levels([_house(values)])
    assert len(levels) == 1
    assert levels[0].tolist() == list(range(1, 160))


def test_a_home_has_whole_weeks_of_the_channel_in_another_order() -> None:
    grid = cn.home([np.arange(150.0)], 63, 3, np.random.default_rng(1))
    daily = grid.values[::24]
    assert daily.shape == (63, 3)
    weeks = daily[:, 0].reshape(9, 7)
    assert (np.diff(weeks, axis=1) == 1).all()
    assert (np.diff(weeks[:, 0]) != 7).any()
    assert len(set(daily[:, 0])) == 63


def test_the_limit_is_on_the_mean_of_the_homes() -> None:
    assert cn.summarise([(2, 10), (0, 10)], 1.0)["passed"] is True
    assert cn.summarise([(2, 10), (1, 10)], 1.0)["passed"] is False
    assert cn.summarise([(9, 10)], None)["passed"] is None
    assert cn.summarise([(0, 0)], 1.0)["passed"] is False  # nothing was tested


def test_the_same_seed_gives_the_same_count() -> None:
    levels = [np.random.default_rng(j).normal(size=200) for j in range(20)]
    assert cn.false_change_points(levels, 60, 30, 3) == cn.false_change_points(levels, 60, 30, 3)


def test_more_days_than_the_shuffled_weeks_are_refused() -> None:
    levels = [np.arange(150.0)]
    assert cn.home(levels, 147, 1, np.random.default_rng(1)).values.shape == (147 * 24, 1)
    with pytest.raises(ValueError, match="1 to 147"):
        cn.home(levels, 148, 1, np.random.default_rng(1))


def test_a_planted_change_is_found() -> None:
    """The positive control: a calculation that finds nothing would meet every limit."""
    levels = [np.random.default_rng(j).normal(size=200) for j in range(20)]
    grid = cn.home(levels, 90, 30, np.random.default_rng(1))
    params = an.AnomalyParams(timezone="UTC", top=30, seed=1)
    before, _ = an.detect_change_points_v2(grid, params)
    assert "sensor.s4" not in {f["entity_id"] for f in before}
    grid.values[-30 * 24 :, 4] += 10
    after, _ = an.detect_change_points_v2(grid, params)
    assert "sensor.s4" in {f["entity_id"] for f in after}


@pytest.mark.parametrize(
    ("limit", "flags", "status"), [(-1.0, ["--check"], 1), (-1.0, [], 0), (100.0, ["--check"], 0)]
)
def test_check_fails_only_above_the_limit(
    limit: float,
    flags: list[str],
    status: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    values = np.repeat(np.random.default_rng(1).normal(size=(160, 5)), 24, axis=0)
    printed: list[str] = []
    monkeypatch.setattr("builtins.print", lambda line, **_: printed.append(line))
    monkeypatch.setattr(cn, "load", lambda dataset, data: [_house(values)])
    criteria = tmp_path / "criteria.toml"
    criteria.write_text(
        f"series = 5\nhomes = 2\nfirst_seed = 1\n[[history]]\ndays = 60\nlimit = {limit}\n"
        "[[history]]\ndays = 45\n"
    )
    argv = ["--data", str(tmp_path), "--criteria", str(criteria), "--jobs", "1"]
    assert cn.main(argv + flags) == status
    rows = [json.loads(line) for line in printed]
    assert [(r["days"], r["homes"], r["passed"]) for r in rows] == [
        (60, 2, limit > 0),
        (45, 2, None),
    ]


def test_the_criteria_do_not_move_unnoticed() -> None:
    """A change of the limit or of the homes needs a decision, not only an edit."""
    c = tomllib.loads(CRITERIA.read_text())
    assert c == {
        "series": 455,
        "homes": 40,
        "first_seed": 4000,
        "history": [{"days": 90, "limit": 2.0}, {"days": 60}, {"days": 45}],
    }
    seeds = range(c["first_seed"], c["first_seed"] + c["homes"])
    assert not set(seeds) & set(range(1000, 1040))  # the households of the check `evaluation`
    assert not set(seeds) & set(range(3000, 3040))  # the measurement that moved the limit
