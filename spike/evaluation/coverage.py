"""How often the intervals hold the truth, by simulation (ADR 138, part E).

``python -m spike.evaluation.coverage`` prints the table of ``docs/evaluation/llm-answers.md``.
Before the criteria are frozen it runs again with the spread the pilot shows.
"""

import argparse
from concurrent.futures import ProcessPoolExecutor
from itertools import product
from math import sqrt
from typing import NamedTuple

import numpy as np

from spike.evaluation.intervals import cluster_bootstrap, cluster_posterior

METHODS = ("cluster_posterior", "cluster_bootstrap")


class Coverage(NamedTuple):
    covered: float  # share of simulated evaluations whose interval holds the truth
    too_high: float  # share whose lower bound lies above the truth (a wrong pass)


def simulate(
    method: str,
    *,
    accuracy: float,
    cluster_size: int,
    repetitions: int,
    spread: float = 1.5,
    questions: int = 35,
    runs: int = 2000,
    seed: int = 138,
) -> Coverage:
    """How often an interval holds the truth when the truth is known.

    ``spread``: standard deviation of the difficulty between questions, on the logit scale.
    Questions of one cluster have half of that variance in common.
    """
    if method not in METHODS:
        raise ValueError(f"unknown method {method}")
    rng = np.random.default_rng(seed)
    groups = np.arange(questions) // cluster_size
    alike = 0.5 if cluster_size > 1 else 0.0
    # The middle of the logits whose average chance is the wanted accuracy.
    middles = np.linspace(-15, 15, 3001)
    sample = spread * rng.normal(size=20_000)
    chances = np.array([(1 / (1 + np.exp(-m - sample))).mean() for m in middles])
    middle = np.interp(accuracy, chances, middles)
    shared = rng.normal(size=(runs, questions))[:, groups]
    own = rng.normal(size=(runs, questions))
    logits = middle + spread * (sqrt(alike) * shared + sqrt(1 - alike) * own)
    answers = rng.binomial(repetitions, 1 / (1 + np.exp(-logits))) / repetitions
    names, covered, too_high = [str(g) for g in groups], 0, 0
    for row in answers.tolist():
        if method == "cluster_posterior":
            found = cluster_posterior(row, names)
        else:
            found = cluster_bootstrap(row, names, resamples=1000, seed=seed)
        covered += found.low <= accuracy <= found.high
        too_high += found.low > accuracy
    return Coverage(covered / runs, too_high / runs)


def _row(case: tuple[float, int, int, float, int]) -> str:
    accuracy, size, repetitions, spread, runs = case
    cells = [f"{accuracy:.0%}", str(size), str(repetitions)]
    for method in METHODS:
        found = simulate(
            method,
            accuracy=accuracy,
            cluster_size=size,
            repetitions=repetitions,
            spread=spread,
            runs=runs,
        )
        cells += [f"{share:.1%}" for share in found]
    return f"| {' | '.join(cells)} |"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spread", type=float, default=1.5)
    parser.add_argument("--runs", type=int, default=4000)
    args = parser.parse_args()
    cases = [(*c, args.spread, args.runs) for c in product((0.6, 0.75, 0.9), (1, 4), (1, 3))]
    print("| Accuracy | Cluster | Repetitions | Posterior | too high | Bootstrap | too high |")
    print("|---|---|---|---|---|---|---|")
    with ProcessPoolExecutor() as pool:
        print(*pool.map(_row, cases), sep="\n")


if __name__ == "__main__":
    main()
