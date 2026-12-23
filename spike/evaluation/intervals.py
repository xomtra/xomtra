"""Intervals for the results of the evaluation (ADR 138, part E).

Questions about the same client or event go right or wrong together, so the unit is the
cluster, not the question. ``values`` holds one number per question: the mean over its
repetitions, or the difference of two branches on the same question.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache
from math import exp, lgamma, log, log1p, sqrt, tan

import numpy as np
from numpy.typing import NDArray

type Numbers = NDArray[np.float64]


@dataclass(frozen=True)
class Interval:
    estimate: float
    low: float
    high: float


def _clusters(values: Sequence[float], clusters: Sequence[str]) -> tuple[Numbers, Numbers]:
    """Per cluster: the sum of its values and the number of its questions."""
    data = np.asarray(values, dtype=np.float64)
    if len(data) != len(clusters) or not np.isfinite(data).all():
        raise ValueError("one finite value and one cluster for every question")
    names, index = np.unique(np.asarray(clusters), return_inverse=True)
    if len(names) < 2:
        raise ValueError("an interval needs at least two clusters")
    return np.bincount(index, weights=data), np.bincount(index).astype(np.float64)


@cache
def t_quantile(degrees: int, level: float = 0.95) -> float:
    """The t with ``level`` of the Student distribution between -t and t."""
    # With t = sqrt(degrees) * tan(angle) the density is cos(angle) ** (degrees - 1).
    angles = np.linspace(0, np.pi / 2, 200_001)
    density = np.cos(angles) ** (degrees - 1)
    share = np.concatenate(([0.0], np.cumsum(density[1:] + density[:-1])))
    return sqrt(degrees) * tan(float(np.interp(level, share / share[-1], angles)))


def cluster_posterior(
    values: Sequence[float], clusters: Sequence[str], level: float = 0.95
) -> Interval:
    """Credible interval of the mean: normal model of the clusters, reference prior.

    The posterior is a Student distribution with one degree of freedom less than clusters,
    so the numbers are those of the t interval.
    For a difference of branches this is the paired Bayesian method of ADR 138.
    """
    sums, sizes = _clusters(values, clusters)
    count, total = len(sums), float(sizes.sum())
    mean = float(sums.sum()) / total
    error = sqrt(float(((sums - mean * sizes) ** 2).sum()) * count / (count - 1)) / total
    half = t_quantile(count - 1, level) * error
    return Interval(mean, mean - half, mean + half)


def cluster_bootstrap(
    values: Sequence[float],
    clusters: Sequence[str],
    *,
    resamples: int,
    seed: int,
    level: float = 0.95,
) -> Interval:
    """Percentile interval over resampled clusters."""
    sums, sizes = _clusters(values, clusters)
    count = len(sums)
    drawn = np.random.default_rng(seed).multinomial(count, np.full(count, 1 / count), resamples)
    means = (drawn @ sums) / (drawn @ sizes)
    tail = (1 - level) / 2
    low, high = np.quantile(means, [tail, 1 - tail])
    return Interval(float(sums.sum() / sizes.sum()), float(low), float(high))


def exact_share(hits: int, total: int, level: float = 0.95) -> Interval:
    """Clopper-Pearson interval of a share of independent cases (precision, recall)."""
    if not 0 <= hits <= total or total < 1:
        raise ValueError("hits must be between 0 and total, total at least 1")
    tail = (1 - level) / 2

    def at_least(share: float, least: int) -> float:
        # By logarithms: the number of ways does not fit a float above about 1000 cases.
        ways = lgamma(total + 1)
        return sum(
            exp(
                ways
                - lgamma(k + 1)
                - lgamma(total - k + 1)
                + k * log(share)
                + (total - k) * log1p(-share)
            )
            for k in range(least, total + 1)
        )

    def solve(least: int, target: float) -> float:
        low, high = 0.0, 1.0
        for _ in range(60):
            middle = (low + high) / 2
            low, high = (middle, high) if at_least(middle, least) < target else (low, middle)
        return low

    return Interval(
        hits / total,
        solve(hits, tail) if hits else 0.0,
        solve(hits + 1, 1 - tail) if hits < total else 1.0,
    )
