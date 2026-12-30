# Evaluation of the answers of a language model

ADR 138, part of the [spike](../README.md) and of no release. What is measured and by which
rules: [docs/evaluation/llm-answers.md](../../docs/evaluation/llm-answers.md).

- `criteria.py` reads the criteria, refuses a damaged file and applies the thresholds.
- `questions.py`: questions with a verified answer, how a reply is graded, fingerprints of a set.
- `development.py`: 14 questions for the backup server and 14 for the CMDB with its
  applications, over the synthetic data; only for debugging and for the price of an answer.
- `exam.py`: 23 of the 35 test questions for the backup server and for the CMDB, for any seed of
  the synthetic data (ADR 166). A session that has not seen them writes the other 12; `assemble`
  puts both parts together and refuses a set that breaks the rules.
- `home.py`: a synthetic home with the nightly analyses done; `home_questions.py`: 14 questions
  about it, for the branches with and without the findings.
- `backups.py`: the synthetic backup server and CMDB behind the server of the spike, for the
  branch A3 of both: what the role `xomtra.Reader-both` gets.
- `intervals.py`: the intervals of the results; `coverage.py` simulates how often they are right.
- `harness.py`: asks a model one question with the tools of one branch; `branches.yaml` holds
  the branches as roles of the server, `prompt.txt` the instructions for the model.
- `runner.py`: asks a whole development set in a random order and makes the record of the run.
- `anthropic_api.py`: the client of the paid API, Claude Haiku only. Its tests use answers
  written by hand; a real call takes a key with a limit and the word of the maintainer.
- `pilot.py`: the command that starts the pilot. Without `--pay` it sends nothing.
- `budget.py`: the price of every request, booked before it is sent, and the stop at the limit.

Everything here runs on synthetic data; no test and no CI job calls a paid API.

## Test runs

They count for the gate, and only synthetic data are used (ADR 166). `trial.py` gives the runner
the whole set of a source: the author's part and the one of another session, for a seed that a
third session chose after the freeze. A run is refused unless the criteria are frozen and the
salted fingerprints of the set are those that were published before it.

The questions are asked of the lake that the whole chain filled, with the troubles of the
criteria; every row of it has to be one of the generator. `E-HA` runs elsewhere, from its
own part of the limit (see below). The record says whether the source meets its threshold and
how each part went. Only `trial.public` of it may be shown before the last measurement: the seeds
are few, so even a fingerprint of the data would tell which one it was.

## Paid runs in GitHub Actions

The workflow *LLM measurement* starts one run by hand from `main` (ADR 166, ADR 167). It needs the
environment `llm-measurement`: only the branch `main`, the owner as the required reviewer, no
bypass for administrators, and three secrets of the environment, never of the repository:

| Secret | What |
|---|---|
| `MEASUREMENT_API_KEY` | the key of a workspace that only this measurement uses, with a limit of 5 USD |
| `MEASUREMENT_PASSPHRASE` | at least 32 random characters; without it the record is lost |
| `MEASUREMENT_TRIAL` | the file `measure draw` wrote for this attempt; not needed for a pilot |

Do it in this order: the environment with its rules, a run without `pay`, and only then the
secrets. GitHub makes a missing environment by itself and without a rule; the run therefore ends
when nobody approved it.

Without `pay` the run only shows its plan, has no key and still waits for the approval. The limit of the
workspace starts again every month: do the pilot and the test runs in one month and revoke the key
after them. Before a new key in another month, set the limit to what is left of the 5 USD.

After the freeze another session draws the seed once with
`python -m spike.evaluation.measure draw --out FILE`. It publishes what the command shows as
`docs/evaluation/llm-answers-fingerprints.json`; the file goes into the secret and nowhere else.

The log is public, so it has only totals. The record is an encrypted artifact, kept for 90 days:

```bash
openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 -in measurement.tar.enc
```

It asks for the passphrase and gives a `tar` with `record.json`, `log.txt` with what the libraries
said, and, one JSON a line, `answers.jsonl`, which is there after a stopped run too.

## The test run of E-HA

It asks about a copy of real data, so it runs on the computer of its owner and never in a CI
(ADR 138, parts B and D). No file of it may lie in a git repository, and each needs the mode 0600.
The copy is made without the consent, which is for sending: it leaves the computer only with `run`.
The owner writes 35 questions,
at least 5 of each type 1 to 7, with answers read in Home Assistant and with absolute dates.

1. `python -m spike.evaluation.real_run snapshot --out FILE` copies what the server reads of the
   lake, without the columns and the entities every branch hides. It opens the lake only to read, with the settings
   of the instance in the environment. The run and its plan refuse every `XOMTRA_*` variable: use
   another shell for them.
   With compose the lake is not reachable from outside, so it runs in a container of the service
   `mcp`, which only reads: put the source without `.git` into `src` and make a folder `out` that
   belongs to the user 10003, both next to each other, and run in `deploy/compose`

   ```bash
   docker compose run --rm --no-deps -e PYTHONPATH=/src -e PYTHONDONTWRITEBYTECODE=1 \
     -v "$DIR/src:/src:ro" -v "$DIR/out:/out" --entrypoint python mcp \
     -m spike.evaluation.real_run snapshot --out /out/copy.duckdb
   ```
2. `... seal --questions FILE --snapshot FILE --salt FILE` checks the set, makes the salt and shows
   the fingerprints of the set and of the copy. They go to
   `docs/evaluation/llm-answers-fingerprints.json` before the run. With another copy than this one
   nothing starts: after a new `snapshot` seal the set again, with a new salt.
3. `... run` with these files, `--consent`, `--key`, `--folder` (a new one) and `--seed` shows its
   plan, and asks the paid API with `--pay`.

The consent is a JSON file of the owner: `source`, `installation` (true), `provider`, `model`,
`retention`, `categories` and `given` (a day). Without it nothing starts. The branches are A0 and
A2 in one run. The result is their difference; it has no threshold, only a signal at zero or
below, after which the maintainer decides in writing. Only what the command shows may be
published; the folder and the copy hold real data.

## The pilot

Only the maintainer runs it, on their own computer: it takes the key, and the client uses no
proxy. No `XOMTRA_*` may be in the environment, no change in the repository, and all files lie
outside of any git repository. Put the ledger and its mark into two folders on a local disk and never copy them
back from a backup. The key is one of a workspace of its own with a limit of 5 USD.
That limit is for a month and starts again with the next one: only the ledger holds the total, so
revoke the key when the measurement is done.

```bash
uv run python -m spike.evaluation.pilot create --ledger ~/llm/ledger --mark ~/llm-mark/mark
uv run python -m spike.evaluation.pilot run --ledger ~/llm/ledger --mark ~/llm-mark/mark \
  --key ~/llm-key --record ~/llm/run-1.json --branch A0 --branch A2 --branch A3 \
  --seed 1 --price 0.01
```

The second command shows the number of answers and what is spent. With `--pay` it asks the paid
API and writes the record, which holds the text of the source.

Until the record is written, each answer lies in `run-1.json.partial` beside it. After a crash or
a full disk this file is what the money bought: keep it, a new run never writes over it.
