import pytest

from spike.evaluation.coverage import simulate
from spike.evaluation.intervals import (
    cluster_bootstrap,
    cluster_posterior,
    exact_share,
    t_quantile,
)


@pytest.mark.parametrize(
    ("degrees", "expected"), [(1, 12.7062), (2, 4.3027), (8, 2.3060), (34, 2.0322), (200, 1.9719)]
)
def test_t_quantile_as_in_the_tables(degrees: int, expected: float) -> None:
    assert t_quantile(degrees) == pytest.approx(expected, abs=2e-4)


def test_posterior_of_single_questions_is_the_t_interval() -> None:
    found = cluster_posterior([0, 1, 1, 1], ["a", "b", "c", "d"])
    # mean 0.75, standard error 0.25, t(3) = 3.1824
    assert found.estimate == 0.75
    assert found.low == pytest.approx(0.75 - 0.25 * 3.1824, abs=1e-4)
    assert found.high == pytest.approx(0.75 + 0.25 * 3.1824, abs=1e-4)


def test_questions_that_go_together_widen_the_interval() -> None:
    values = [1.0, 1.0, 0.0, 0.0] * 5
    alone = [str(n) for n in range(20)]
    pairs = [str(n // 2) for n in range(20)]
    for method in (
        cluster_posterior,
        lambda v, c: cluster_bootstrap(v, c, resamples=2000, seed=1),
    ):
        wide, narrow = method(values, pairs), method(values, alone)
        assert wide.high - wide.low > 1.2 * (narrow.high - narrow.low)


def test_bootstrap_is_repeatable() -> None:
    values, clusters = [1.0, 0.0, 1.0, 1.0, 0.0], list("abcde")
    first = cluster_bootstrap(values, clusters, resamples=500, seed=138)
    assert first == cluster_bootstrap(values, clusters, resamples=500, seed=138)
    assert first.low <= first.estimate <= first.high


@pytest.mark.parametrize(
    ("hits", "total", "low", "high"),
    [
        (10, 10, 0.6915, 1.0),
        (0, 10, 0.0, 0.3085),
        (8, 10, 0.4439, 0.9748),
        (180, 200, 0.8498, 0.9378),
    ],
)
def test_exact_share_as_in_the_tables(hits: int, total: int, low: float, high: float) -> None:
    found = exact_share(hits, total)
    assert (found.low, found.high) == pytest.approx((low, high), abs=2e-4)


def test_exact_share_of_many_cases() -> None:
    """Close to the normal interval, 0.9 +- 1.96 * sqrt(0.9 * 0.1 / 5000)."""
    found = exact_share(4500, 5000)
    assert (found.low, found.high) == pytest.approx((0.8917, 0.9083), abs=5e-4)


def test_a_difference_of_branches_is_paired() -> None:
    """The same questions in two branches: 0.75 and 0.25, better by 0.5 on average."""
    better, worse = [1, 1, 1, 0], [0, 1, 0, 0]
    found = cluster_posterior(
        [a - b for a, b in zip(better, worse, strict=True)], ["a", "b", "c", "d"]
    )
    # Deviation of 1, 0, 1, 0 is 0.57735, its error 0.288675, t with 3 degrees 3.18245.
    assert found.estimate == 0.5
    assert (found.low, found.high) == pytest.approx((-0.4187, 1.4187), abs=1e-3)


def test_what_gives_no_interval_is_refused() -> None:
    with pytest.raises(ValueError, match="two clusters"):
        cluster_posterior([1, 0], ["a", "a"])
    with pytest.raises(ValueError, match="finite"):
        cluster_posterior([1, float("nan")], ["a", "b"])
    with pytest.raises(ValueError, match="every question"):
        cluster_posterior([1, 0, 1], ["a", "b"])
    with pytest.raises(ValueError, match="hits"):
        exact_share(3, 2)


def test_the_bootstrap_passes_a_source_at_the_threshold_more_often() -> None:
    """Why ``cluster_posterior`` is the method (docs/evaluation/llm-answers.md)."""
    found = {
        method: simulate(method, accuracy=0.6, cluster_size=4, repetitions=3, runs=1500)
        for method in ("cluster_posterior", "cluster_bootstrap")
    }
    assert found["cluster_posterior"].covered > 0.92
    assert found["cluster_bootstrap"].covered < 0.92
    assert found["cluster_posterior"].too_high < found["cluster_bootstrap"].too_high
