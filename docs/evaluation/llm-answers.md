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
  keys, LF), one for the set and one for each verified answer.
- A machine grades: a number with unit and tolerance, a category, a set of identifiers,
  yes or no, a cause (what, which event, when), or "cannot". Free text is not graded, so
  the quality of an explanation is not measured.
- A timeout, an error of the model, an answer of another shape and a used up limit
  (15 tool calls, 100 000 tokens of context) count as a wrong answer.

## Interval

A result comes with a 95 % interval, and a threshold on the "lower bound" is about that
interval. Repetitions of a question are averaged first. Questions about the same client or
event are one cluster, because they go right or wrong together; the clusters are the unit.

The interval is a percentile bootstrap over the clusters (10 000 resamples, fixed seed). ADR
138 asks for a paired Bayesian method instead if a simulation shows that the bootstrap does
not hold its 95 %. That simulation and the grading follow in the next pull request; the
method is settled before the criteria are frozen.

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
