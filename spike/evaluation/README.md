# Evaluation of the answers of a language model

ADR 138, part of the [spike](../README.md) and of no release. What is measured and by which
rules: [docs/evaluation/llm-answers.md](../../docs/evaluation/llm-answers.md).

- `criteria.py` reads the criteria, refuses a damaged file and applies the thresholds.
- `questions.py`: questions with a verified answer, how a reply is graded, fingerprints of a set.
- `intervals.py`: the intervals of the results; `coverage.py` simulates how often they are right.

Everything here runs on synthetic data and calls no paid API.
