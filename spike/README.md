# Spike: a second and a third data domain

An experiment (ADR 137): backup data (Commvault) and a CMDB as sources next to Home
Assistant, to learn what a general core needs. It is **not part of any release**: no
image, add-on or archive contains it and nothing of the product imports it
(`scripts/tests/test_spike_not_released.py`). It may change or go at any time.

- `synth/` makes a synthetic backup environment and CMDB (servers and the applications that
  need them, `synth/applications.py`) with known faults, and gives the backup tables
  through a fake of the REST API of the backup server (`synth/api.py`). `synth/testbed.py`
  invents a CMDB around the clients of a real test server; its files stay out of git.
- `common/contract.py` says what a dataset looks like and checks what a source sent.
- `common/signed.py` reads the signed list of approved reports.
- `commvault/client.py` reads the reports of a backup server, only with `GET`.
- `rdbms/client.py` reads tables of a PostgreSQL database, only with an account that cannot
  write. Its tests start a server of their own and need its programs (`initdb`).
- `common/store.py` keeps the rows in DuckLake: every pull, the history of each row, and
  deletes both when they are too old.
- `daily.py` is the run of a day: delete what is too old, then pull and store each dataset.
- `rehearsal.py` takes synthetic nights through all of this and compares what the server says
  with what was planted. CI runs it and keeps the report; it is not the gate of the spike.
- `modules/` calculates over the tables of a source, in DuckDB: runs of a bad state
  (`episodes.py`), success and RPO of backup jobs (`jobs.py`), links between clients and the
  CMDB and what differs (`links.py`), applications without a valid backup
  (`applications.py`), the columns of an unknown source and how its tables
  hang together (`profile.py`), hints which columns hold personal data or a secret
  (`sensitivity.py`).
- `server/` answers over MCP from the stored rows: views made from the contracts, one role
  for each source and one for both, every call audited. The roles are in `policy.yaml`,
  the guidelines for answers that every result with data carries in `guidelines.md`. An
  operator who has no active profile gives none (ADR 131); when it cannot be read, no data. The
  accuracy of answers for the gate of the spike was measured without them, on `faf516c`, and
  once more with them, on `58c892d` ([record](../docs/evaluation/llm-answers.md)).

Nothing here comes from a real installation: names are under `example.org`, addresses are
documentation ranges. Report definitions and the mapping to the tables of a vendor are not
kept in this repository. The threat model is in [SECURITY.md](SECURITY.md).

```bash
uv run python -m spike.synth --out /tmp/synth            # 200 clients, 35 days
uv run pytest -o pythonpath=. spike
uv run python -m spike.rehearsal --out rehearsal.json    # 14 nights, needs PostgreSQL
```
