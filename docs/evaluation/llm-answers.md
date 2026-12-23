# Evaluation of the answers of a language model

Status: **criteria open, nothing measured yet.** ADR 138 (accepted 2026-12-23) decides the
method and the thresholds. The criteria are in
[`llm-answers-criteria.yaml`](llm-answers-criteria.yaml), the code is in
`spike/evaluation/` and is part of no release. This page explains both and will hold the
record of every run. It is not the evaluation of the [analyses](../analysis-evaluation.md)
nor the rating of the [usefulness of findings](usefulness-prereg.md).

## What is measured

A question in plain language goes to a model that may call the read only MCP tools of
xomtra. Its answer is compared with an answer a person verified in the primary source.

| Set | Data | Test questions | Branches |
|---|---|---|---|
| E-HA | Home Assistant | 35 | A0, A2 |
| E-CV | backup server (Commvault) | 35 | A3 |
| E-CMDB | CMDB | 35 | A3 |

A branch is a role on the server, that is a list of tools and of views: A0 raw data,
A1 adds the catalog, A2 adds the findings, A3 is everything a reader has. The difference
A2 − A0 on the same questions is the benefit of what xomtra computes in advance. The
limits of this version: nothing is said about the benefit of the catalog, of the interface,
or of computed results for the new sources, and a result holds only for the measured model.

## Questions

- Each test set has at least 5 questions of each of seven types: count or sum, value at a
  time, comparison of periods, highest or lowest, existence, why, and "the data do not
  say". Questions the role may not answer come on top.
- A development set of 14 questions for each source is synthetic and public. It serves to
  build the harness and to measure the price of an answer. It never counts to a result.
- Test questions come from the maintainer, never from a query an AI wrote. They are not in
  this repository and no AI session has them. Before the first run their fingerprints are
  published here: SHA-256 over a secret salt and the canonical form (UTF-8 JSON, sorted
  keys, no spaces, LF), one for the set and one for each verified answer. The salt
  comes from a random generator (`openssl rand -hex 32`), never from a phrase.
- A machine grades: a number with unit and tolerance, a category, a set of identifiers,
  yes or no, a cause (what, which event, when), or "cannot". Free text is not graded, so
  the quality of an explanation is not measured.
- A timeout, an error of the model, an answer of another shape and a used up limit
  (15 tool calls, 100 000 tokens of context) count as a wrong answer.

## Interval

A result comes with a 95 % interval, and a threshold on the "lower bound" is about that
interval. Repetitions of a question are averaged first. Questions about the same client or
event are one cluster, because they go right or wrong together; the clusters are the unit.

ADR 138 asks for a percentile bootstrap over the clusters, and for a paired Bayesian method
if a simulation shows that the bootstrap does not hold its 95 %. It does not. With four
questions for each client it holds the truth in about 90 % of the cases, and a source whose
accuracy is exactly the threshold of 60 % would pass in about 6 % of the cases instead of
2.5 %. `cluster_posterior` is therefore the method: the credible interval of the mean under
a normal model of the clusters with the reference prior; its numbers are those of the t
interval. For two branches it works on the differences on the same questions. The bootstrap
is reported next to it.

35 questions, 20 000 simulated evaluations a row, assumed spread of the difficulty 1.5 on the
logit scale, half of it shared inside a cluster (`python -m spike.evaluation.coverage --runs
20000`; the bootstrap there takes 1000 resamples instead of 10 000). "Too high" is
the share whose lower bound lies above the truth; 2.5 % is meant.

| Accuracy | Cluster | Repetitions | Posterior | too high | Bootstrap | too high |
|---|---|---|---|---|---|---|
| 60% | 1 | 1 | 96.0% | 2.7% | 95.8% | 2.7% |
| 60% | 1 | 3 | 95.1% | 3.1% | 94.6% | 3.2% |
| 60% | 4 | 1 | 94.4% | 3.7% | 90.6% | 5.7% |
| 60% | 4 | 3 | 94.7% | 3.5% | 90.2% | 5.7% |
| 75% | 1 | 1 | 94.1% | 4.4% | 93.2% | 4.3% |
| 75% | 1 | 3 | 94.3% | 4.4% | 93.0% | 5.1% |
| 75% | 4 | 1 | 93.9% | 4.9% | 89.9% | 7.6% |
| 75% | 4 | 3 | 93.4% | 5.5% | 89.1% | 8.1% |
| 90% | 1 | 1 | 87.3% | 12.1% | 86.7% | 12.1% |
| 90% | 1 | 3 | 92.4% | 6.9% | 91.4% | 7.0% |
| 90% | 4 | 1 | 84.9% | 14.6% | 83.6% | 14.6% |
| 90% | 4 | 3 | 90.6% | 9.0% | 86.3% | 11.6% |

Both methods are too optimistic near 100 %: at a true accuracy of 90 % the lower bound is
too high in 7 to 15 % of the cases. The threshold of these results is 60 %, where the method
holds 94 to 96 %; an interval near 100 % must be read with care. The spread is an assumption: the simulation runs again with
the values of the pilot before the criteria are frozen. Precision and recall of links between
sources are shares of independent cases and get the exact (Clopper-Pearson) interval.

## Order of the steps

1. **Open** (now): harness with a fake model, development questions, no cost.
2. **Pilot:** the 14 development questions in A0, A2 and A3, once each, at most 1 USD. The
   average price of an answer sets the number of repetitions: the highest of 3, 2 and 1
   whose 140 answers for each repetition cost no more than 3.50 USD. If not even one fits,
   the runs do not start.
3. **Frozen:** the number and the price are merged with `state: frozen`, before real data
   is read and before the first test question. After that neither the criteria, nor the
   prompt, nor the descriptions of the tools change.
4. **Test runs**, only with the consent of the maintainer for each source. All paid runs
   together stop at 5 USD.

Until a script compares the results with the thresholds of the base branch, the maintainer
does it by hand and writes it here. A threshold is never moved after a measurement without
a new decision.

## Record of runs

None yet. Every run is listed, also an invalid, stopped or repeated one: date, commit of the
harness, model, set, branches, number of answers, result with its interval, tool calls, time,
price, and for a repetition the reason that was written down before it.
