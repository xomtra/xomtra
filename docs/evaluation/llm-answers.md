# Evaluation of the answers of a language model

Status: **measured for the gate of the spike and for E-HA.** ADR 138 (accepted 2026-12-23) decides the
method and the thresholds, ADR 166 (accepted 2026-12-24) that the gate of the spike is
measured on synthetic data for the backup server and the CMDB. The criteria are in
[`llm-answers-criteria.yaml`](llm-answers-criteria.yaml), the code is in
`spike/evaluation/` and is part of no release. This page explains both and will hold the
record of every run. It is not the evaluation of the [analyses](../analysis-evaluation.md)
nor the rating of the [usefulness of findings](usefulness-prereg.md).

## What is measured

A question in plain language goes to a model that may call the read only MCP tools of
xomtra. Its answer is compared with the known one: for Home Assistant a person verified it in
the primary source, for the two others the generator of the data knows it.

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

## What synthetic data can show

They show that the whole chain works together and that tools, rights and links do what they
should. They do not show that a real source looks the way we think it does. A result of them is
therefore always reported as "verified on synthetic data only". Each threshold and condition
names in `gates` what it stands before:

| Gate | Stands before | Data |
|---|---|---|
| `spike` | the decision about the common core | synthetic, for the backup server and the CMDB |
| `core` | the first change of the core | adds the results for Home Assistant and a check of the contract of a real backup server |
| `enterprise` | the first release with these two sources | real: agreement of the ingest, links, reconciliation, questions |

## The whole chain and its nights

`python -m spike.rehearsal` runs 14 nights through everything there is, in one run of some
minutes, so it says nothing about operation over time. In seven of them something goes wrong:
an answer too slow, a page with a row missing, an expired token, a CMDB that is down, a job that
arrives late, a job and a client that change. Night and kind are part of the criteria. The run
passes when

- a night whose source fails reports it and stores nothing of that source,
- the next good night brings what was missing, and a change of the source arrives as a change,
- each night all other rows are there, and after the last one every row is that of its source.

The first run and at most two after a correction count, together with corrections of the ingest;
each needs a test, a new frozen commit and a new seed.

## Questions

- Each test set has at least 5 questions of each of seven types: count or sum, value at a
  time, comparison of periods, highest or lowest, existence, why, and "the data do not
  say". Questions the role may not answer come on top.
- A development set of 14 questions for each source is synthetic and public. It serves to
  build the harness and to measure the price of an answer. It never counts to a result.
- Test questions of E-HA come from the maintainer, never from a query an AI wrote. They are not
  in this repository and no AI session has them.
- Test questions of E-CV and E-CMDB come from templates over the tables of the generator, never
  from a query over the lake of xomtra. At least 12 of the 35 for each source are of a session
  that wrote neither the generator, nor a connector, nor the rule for links, and saw no code of
  the last two. Their result is also reported alone; it has no threshold, 12 questions cannot
  carry one, but if it is 20 points or more below the rest the maintainer decides in writing.
  The same session plants its own kinds of errors for the links and the reconciliation, at least
  20 cases of each, judged apart in a run of its own (`--independent`; the recall of the links
  is judged in the run without them). The
  templates are public: what keeps the questions unknown is the seed, chosen after the freeze.
- Before the first run the fingerprints of each set are published here: SHA-256 over a secret
  salt and the canonical form (UTF-8 JSON, sorted keys, no spaces, LF), one for the set and one
  for each verified answer. The salt comes from a random generator (`openssl rand -hex 32`),
  never from a phrase.
- A machine grades: a number with unit and tolerance, a category, a set of identifiers,
  yes or no, a cause (what, which event, when), or "cannot". Free text is not graded, so
  the quality of an explanation is not measured. An answer counts also with an explanation
  around it, when its JSON object has its lines for itself; two that differ are a wrong answer.
  To a question for one name a category and a list of one say the same. Both rules came after
  the pilot and before the freeze; the pilot does not count for the gate.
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
holds 94 to 96 %; an interval near 100 % must be read with care. The spread is an assumption, and
the pilot asked every question once, which does not tell it. So the simulation ran again before
the freeze with half and with twice the spread (`--runs 2000 --spread 0.75` and `3.0`): at 60 % the
interval holds 94 to 96 % in both, the lower bound is too high in 2.5 to 4.2 % of the cases. Precision and recall of links between
sources are shares of independent cases and get the exact (Clopper-Pearson) interval.

## Order of the steps

1. **Open:** harness with a fake model, development questions, no cost.
2. **Pilot:** the 14 development questions in A0, A2 and A3, once each, at most 1 USD. The
   average price of an answer sets the number of repetitions: the highest of 3, 2 and 1
   whose 140 answers for each repetition cost no more than 3.50 USD, 70 of E-HA and 70 of the
   two others no more than 1.75 each. If not even one fits, the runs do not start.
3. **Frozen** (now): the number and the price are merged with `state: frozen`, before the first test
   question. After that neither the criteria, nor the generator, the connectors, the analyses,
   the server, the prompt, nor the descriptions of the tools change.
4. **The part of the other session** comes on top and changes only its own files. The chain does
   not run on it before the measurement. The commit with it is the final one.
5. **Seed:** only now that session chooses the one seed of the test data and publishes the
   fingerprints. To choose among several is not allowed. Each run on it counts as an attempt,
   also one that costs nothing, and each further attempt has a new seed.
6. **Test runs**, started by the maintainer. All paid runs together stop at 5 USD: that is the
   limit of a workspace of their own at the provider, and the key is deleted after the
   measurement (ADR 167). Of the 3.50 for the test runs 1.75 are reserved for E-HA. Seed and transcripts are published after the
   last measurement of the attempt. For real data the consent of the maintainer for each source
   is needed on top.

Until a script compares the results with the thresholds of the base branch, the maintainer
does it by hand and writes it here. A threshold is never moved after a measurement without
a new decision.

## Record of runs

Every run is listed, also an invalid, stopped or repeated one: date, commit of the
harness, model, set, branches, number of answers, result with its interval, tool calls, time,
price, and for a repetition the reason that was written down before it.

Pilot on 2026-12-26, commit `ccdb601`, `claude-haiku-5-5` with medium effort, development questions
once each, all runs valid. Accuracy as the run gave it, with an explanation around an answer still
counted as wrong; in brackets the right ones of 14 when the same answers are graded as above.
A set has 15 questions: 14 count for the accuracy, and the one that has no answer in the data counts
only for the right refusals.

| Run | Set | Branch | Answers | Accuracy | 95 % interval | Calls (median) | Seconds (median) | USD |
|---|---|---|---|---|---|---|---|---|
| 51945893918 | E-CV | A3 | 15 | 57 % (13) | 25 to 89 % | 6 | 5.4 | 0.020 |
| 51946689304 | E-CMDB | A3 | 15 | 71 % (12) | 47 to 96 % | 9 | 8.1 | 0.024 |
| 51946968815 | E-HA | A0 | 15 | 57 % (12) | 21 to 94 % | 3 | 4.9 | 0.028 |
| 51946968815 | E-HA | A2 | 15 | 71 % (14) | 45 to 98 % | 3 | 5.5 | 0.033 |
| 51946968815 | E-HA | A3 | 15 | 29 % (12) | 0 to 65 % | 3 | 5.5 | 0.044 |

Test runs on 2026-12-28, commit `faf516c`, `claude-haiku-5-5` with medium effort, 36 questions three
times each, both valid, each started once. Verified on synthetic data only. The threshold is a lower
bound of 60 %, and both meet it.

| Run | Set | Branch | Answers | Accuracy | 95 % interval | Bootstrap | Calls (median) | Seconds (median) | USD |
|---|---|---|---|---|---|---|---|---|---|
| 52327853006 | E-CV | A3 | 108 | 94.3 % | 90.0 to 98.6 % | 89.9 to 98.1 % | 7 | 6.1 | 0.128 |
| 52338673684 | E-CMDB | A3 | 108 | 89.5 % | 80.8 to 98.2 % | 81.0 to 97.0 % | 9 | 7.0 | 0.153 |

| Set | Part of the author | Part of the other session | Right refusals | Invented answers | Limit reached |
|---|---|---|---|---|---|
| E-CV | 92.8 % | 97.2 % | 88.9 % | 0 % | 1.9 % |
| E-CMDB | 89.9 % | 88.9 % | 88.9 % | 0 % | 2.8 % |

No part of the other session is 20 points or more below the rest. Near 100 % the interval is too
optimistic (see "Interval"); both lower bounds are far from the threshold. The pilot and the test
runs cost 0.43 of the 5 USD.

Control runs on 2026-12-30 and 2026-12-31, commit `58c892d`, same model, seed and questions as the test
runs, 36 questions three times each. The server of the spike had got its guidelines for answers (#467)
and other changes (#469, #474) after the test runs, so the accuracy was measured once more with them.
These are no attempt of the gate and replace nothing above. What follows from the result was written
down before (ADR 168, part A): a lower bound below 60 % would have stopped the gate. Synthetic data only.

| Run | Set | Branch | Answers | Accuracy | 95 % interval | Bootstrap | Calls (median) | Seconds (median) | USD |
|---|---|---|---|---|---|---|---|---|---|
| 52847006059 | E-CV | A3 | 0 of 108 | invalid | | | | | 0 |
| 52857424490 | E-CV | A3 | 108 | 93.3 % | 88.0 to 98.7 % | 87.9 to 98.0 % | 7 | 7.0 | 0.170 |
| 52867881730 | E-CMDB | A3 | 108 | 98.1 % | 95.5 to 100 % | 95.4 to 100 % | 8.5 | 7.5 | 0.186 |

| Set | Part of the author | Part of the other session | Right refusals | Invented answers | Limit reached |
|---|---|---|---|---|---|
| E-CV | 91.3 % | 97.2 % | 94.4 % | 0 % | 0.9 % |
| E-CMDB | 100 % | 94.4 % | 94.4 % | 0 % | 1.9 % |

The invalid run asked nothing: the API refused its key (401). A new key in the same workspace and one
repetition were decided before it started. The questions were published on 2026-12-28, so the runs say
nothing about new ones, and one run of each set cannot tell the effect of the guidelines from chance.
All runs up to here cost 0.79 of the 5 USD.

### E-HA, the benefit of what xomtra computes in advance

Test run on 2027-01-01, commit `2835024`, `claude-haiku-5-5` with medium effort, 35 questions three times
each in both branches, valid, started once. Real data: a copy of the installation of the maintainer on
0.19.1, asked on their own computer. The fingerprints were published before (#483).

| Branch | Answers | Accuracy | 95 % interval | Bootstrap | Calls (median) | Seconds (median) | USD |
|---|---|---|---|---|---|---|---|
| A0, raw data | 105 | 67.6 % | 47.7 to 87.6 % | 51.2 to 88.0 % | 3 | 5.0 | 0.331 |
| A2, with catalog and findings | 105 | 65.7 % | 44.8 to 86.7 % | 48.5 to 87.1 % | 2 | 5.0 | 0.232 |
| **A2 − A0** | | **−1.9 points** | −8.7 to +4.9 | −7.8 to +5.3 | | | |

| Branch | Right, types 1 to 6 | Right refusals, type 7 | Invented answers | Wrong refusals | Limit reached |
|---|---|---|---|---|---|
| A0 | 56 of 90 | 15 of 15 | 0 | 0 | 5 of 105 |
| A2 | 56 of 90 | 13 of 15 | 0 | 0 | 4 of 105 |

**A benefit for the accuracy was not shown.** The estimate is at or below zero, which is the signal of
ADR 138: there is no threshold, but the maintainer has to decide in writing before the work on the
common core. They did so on 2027-01-01, some hours after the run and before any of that work: it
continues as planned. That changes nothing in this result, and nothing here supports a claim that
catalog and findings make answers more accurate.

- The whole difference is two answers of type 7. They gave no usable reply, and nothing was invented.
- A2 needed fewer calls and cost 30 % less for each answer. No criterion asked for that beforehand.
- The interval leaves out a benefit of 10 points. With no benefit at all the signal comes in about half of
  the cases, with one of 10 points in about 8 %.
- In both branches 34 of the 90 answers of types 1 to 6 were wrong. Why is not known yet.
- The known answers rest on the word of the maintainer. A wrong one lowers both branches.
- The correlations, which only A2 reads, come from a calculation with an error known before the run: some
  pairs are false ([how many](../analysis-evaluation.md)). It is an error of 0.19.1, so of what was measured, and not of the harness. How many of
  the answers it touched was not examined. The result holds for 0.19.1 as it is, and a corrected version
  would need a new measurement with new questions.
- It holds for one model, one home and questions about values in the data. Whether findings point to
  something nobody asked about was not measured, and neither were A1 and A3.

Questions, answers and transcripts stay with the maintainer, and only sums are published. The run is not
repeated: that needs an error of the harness shown by a test, and none is known. All runs so far cost
1.35 of the 5 USD.

### Attempts on synthetic data

Each attempt is the whole chain on its own seed, once without and once with the errors of another
session. Seed and salt are published after the last measurement of an attempt; with them anybody
gets the published fingerprints again, from the commit of the attempt. A model was asked only in
attempt 3 (the test runs above). All data are synthetic.

| | Attempt 1 | Attempt 2 | Attempt 3 |
|---|---|---|---|
| Date | 2026-12-26 | 2026-12-27 | 2026-12-28 |
| Commit | `70d54bc` | `8831ef8` | `faf516c` |
| Seed | `4363388865669748144` | `1960366401077954777` | `8595099505878516685` |
| Salt | `5bd2e0806b1db58544963a901094c839a096740d9e6b22be1d8a47b3664cb956` | `419e7c614576a172aff092d59f438bf873b88e454e96696d3c1d9b90338ae6ee` | `127145c6a964279abdc81b3946f51a3f02c7a6ab5086904970eb021959a4ef4a` |
| Fingerprints published in | #452 | #455 | #461 |
| Result | **not met** | **not met** | **met** |
| Ingest, 100 % needed (without, with) | 13833 of 13833, 13832 of 13832 | 13870 of 13870, **13873 of 13874** | 13845 of 13845, 13843 of 13843 |
| Links, precision, part of the author (without, with) | 161 of 161, 81 of 81 | 168 of 168, 88 of 88 | 164 of 164, 84 of 84 |
| Links, completeness, part of the author (without) | 161 of 180 | 168 of 180 | 164 of 180 |
| Links, precision, other part | 40 of 40 | 40 of 40 | 40 of 40 |
| Differences, precision and completeness, part of the author | 60 of 60, 60 of 60 | 60 of 60, 60 of 60 | 60 of 60, 60 of 60 |
| Differences, precision, other part, 95 % needed | **80 of 91** | 60 of 60 | 100 of 100 |
| Differences, completeness, other part | 80 of 80 | 60 of 60 | 100 of 100 |
| Other checks that failed, all with the other part | reconciliation in the other part, states of the applications, counts of the answers | each night brought everything, every row is the one of its source, ingest of each source alone | none |
| Cause | the rule of the links: spaces inside a value, a retired server of the same name (#453) | the imitation of the CMDB: its database rewrote the notation of an address, and the check compared with the notation before that | not applicable |

Attempt 3 was the last one allowed. The errors of attempts 1 and 2 are development tests now, attempt 3
got new ones.

What attempt 3 does not show: the description for the author of those errors was made more
exact after each attempt, so some cases are left out of them, such as a client without an address
or a value that many servers share. A pair of the same full name with another address is linked
here and the address reported; the draft for the common core (ADR 152) leaves it to a person.
