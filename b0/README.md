# Trial B0: DuckDB and DuckLake with one catalog per set of scopes

Not part of any release and never merged: a measurement on a branch, with synthetic data
only. It decides whether DuckDB can stay the query engine when users may read only some
of the sources.

| File | What |
|---|---|
| `b0lib.py` | the stand (`stand.json`) and `open_session(stand, role, hardened=True)`, the connection a query process gets |
| `stand.sh`, `setup_env.py` | PostgreSQL 17 and SeaweedFS 4.54, roles, databases, S3 identities |
| `data.py` | synthetic data: 15,000 clients, 365 days of jobs, 20,000 CMDB records, 20,000 files in 20 catalogs |
| `k1_rights.py` … `k8_valid_run.py` | criteria K1 and K3 to K8, one line of JSON per result |
| `ask()` in `b0lib.py` | foreign SQL: every function on a list, then only as the argument of `query()`, a single SELECT |
| `ab_first.py` | the first query with the old and the new code in turns on one machine |
| `netguard.py`, `net_check.sh`, `forward.py` | the query process on an internal Docker network, stops when it can reach more |
| `egress.sh`, `egress_check.py` | the user of the query process reaches PostgreSQL and the object store only |
| `negative/` | K2, independent negative tests, written by somebody else |

Criteria: K1 rights, K2 leaks, K3 five queries within 5 s at 20 catalogs and 20,000 files
(first query of a process 10 s), K4 clusters of 15,000 entities within 5 s, K5 change of
the catalog format of 100 catalogs, also when killed half way, K6 maintenance within 1 h
and physical erasure, K7 storage, K8 a reader sees the whole previous result after a
crash of the writer. The limits were fixed before the first run and do not change.
