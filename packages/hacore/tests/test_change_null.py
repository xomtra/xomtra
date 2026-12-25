"""The measurement of false change points on real levels without a change (ADR 165)."""

from __future__ import annotations

import tomllib
from pathlib import Path

import numpy as np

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


def test_the_same_seed_gives_the_same_count() -> None:
    levels = [np.random.default_rng(j).normal(size=200) for j in range(20)]
    assert cn.false_change_points(levels, 60, 30, 3) == cn.false_change_points(levels, 60, 30, 3)


def test_the_criteria_file_is_complete() -> None:
    c = tomllib.loads(CRITERIA.read_text())
    assert [h["days"] for h in c["history"] if "limit" in h] == [90]
    assert c["homes"] * c["series"] > 0
    assert not 1000 <= c["first_seed"] < 1040  # the households of the check `evaluation`
