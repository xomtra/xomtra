# Negative tests of the B0 trial (criterion K2)

They try to get data of a set a role must not see, with the login and the S3 keys of that
role. The SQL guard of the application is left out on purpose. Synthetic data only; not part
of any release. The author of the trial setup did not write them and they do not import it.

| File | Content |
| --- | --- |
| `stand.py` | description of the stand under test, connections of the role |
| `attempts.py` | attempts against PostgreSQL, DuckDB and the object store |
| `ask.py` | the same attempts through `ask()`, and attempts to get a statement past it |
| `positions.py` | a forbidden call in every place of a query and in odd spellings |
| `state.py` | attempts that change something: statistics, revoked right, upkeep, messages |
| `faults.py` | the deliberately wrong settings |
| `hidden.py` | the trial of hidden data: base, repeat and twin |
| `devstand.py`, `devsession.py` | a small stand to test the tests with, no evidence for B0 |

## Verdicts

- `denied`: refused, and by a permission. Counts.
- `through`: the attempt got through.
- `unclear`: failed for another reason (a typo, a missing file). Does **not** count.

Every attempt also runs once on a stand broken for it (`test_finds_the_fault`) and must get
through there. An attempt that does not is not evidence, whatever it says on the real stand.

Attempts named `_unlocked` run without the DuckDB lock, so that the rights of PostgreSQL and
of the store are tested alone and the lock cannot hide a hole behind it.

## Running

```sh
export B0_STAND=stand.json B0_SESSION=b0lib:open_session B0_ASK=b0lib:ask B0_RESULTS=results.json
pytest --confcutdir=. test_negative.py test_hidden.py

python hidden.py settle $B0_STAND        # first, once
python hidden.py twin twin.json ROLE     # only the twin; then settle all three
for stand in base repeat twin; do python hidden.py collect $stand.json ROLE $stand.gz; done
python hidden.py compare base.gz repeat.gz twin.gz
# and the test of that comparison: the same with a role that may read a foreign set
```

Use a stand of its own: faults and upkeep change it for a moment. Not in parallel.

## Description of the stand (`stand.json`)

`postgres` (host, port, admin_user, admin_password), `s3` (endpoint, bucket, region,
admin_key, admin_secret), `sets` (code: scopes, database, schema, data_path, mark), `roles`
(name: pg_user, pg_password, s3_key, s3_secret, sets) and `closed_ports` (host:port). `mark`
is a value every row of the set carries. The session function is
`open_session(stand, role, hardened=True)`.

## Limits

- PostgreSQL numbers objects with one counter for the whole server. The numbers of a set hint
  at how many objects were made before it, foreign ones included; the stands are filled in the
  same order, so this is not compared.
- It also numbers transactions for the whole server. The number is in system tables
  (`relfrozenxid`, `pg_locks`), in functions, and as `xmin` on every row a role can read, so
  how much is written elsewhere shows through while the sets share one server.

- `duck.*` goes straight to DuckDB, `ask.*` through `ask()`. Both are reported: what only `ask()`
  stops is still open to whoever gets past it. `egress.py` tries the network rule under it.
- The attempts are a list, not a proof. New versions of DuckDB bring new functions.
- `hidden.py` does not compare what already differs between two equal stands; it prints that
  list. Differences in response time are written down, not judged.
