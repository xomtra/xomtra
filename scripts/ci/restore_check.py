"""Whether a restored lake holds what was backed up; runs inside an ingest container.

    python - save < restore_check.py              # prints the state as JSON (last line)
    python - check '<that JSON>' < restore_check.py  # exit 1 unless the lake still has it

`save` notes the snapshot and, for every table, its rows and a hash of its content. `check`
reads the same snapshot again, so what the services wrote since then does not matter, and
then every table and view as it is now: a file the catalog names but the backup lacks
fails there.
"""

import json
import sys

from hacore import lake

con = lake.connect(lake.LakeSettings.from_env())


def content(table: str, at: str = "") -> list[str]:
    row = con.execute(
        f"SELECT count(*), coalesce(sum(hash(t)::HUGEINT), 0) FROM (SELECT * FROM lake.{table}{at}) t"  # noqa: E501, S608
    ).fetchone()
    return [str(v) for v in row or ()]


def names(*kinds: str) -> list[str]:
    found = con.execute(
        "SELECT table_schema, table_name, table_type FROM information_schema.tables "
        "WHERE table_catalog = 'lake' ORDER BY ALL"
    ).fetchall()
    return [f'"{schema}"."{table}"' for schema, table, kind in found if kind in kinds]


if sys.argv[1] == "save":
    con.execute("BEGIN")
    (snapshot,) = con.execute("SELECT max(snapshot_id) FROM lake.snapshots()").fetchone()
    tables = {t: content(t) for t in names("BASE TABLE")}
    print(json.dumps({"snapshot": snapshot, "tables": tables}))
    sys.exit()

saved = json.loads(sys.argv[2])
if not any(int(rows) for rows, _ in saved["tables"].values()):
    sys.exit("no table had rows before the backup: the test proves nothing")
problems = []
for table, before in saved["tables"].items():
    try:
        after = content(table, f" AT (VERSION => {int(saved['snapshot'])})")
    except Exception as err:
        problems.append(f"{table}: {err}")
        continue
    print(f"{table:50} {before[0]:>8} -> {after[0]:>8}")
    if after != before:
        problems.append(f"{table}: {before} before, {after} after")
now = names("BASE TABLE", "VIEW")
for table in now:
    try:
        content(table)
    except Exception as err:
        problems.append(f"{table} as it is now: {err}")
print(len(saved["tables"]), "tables compared,", len(now), "tables and views read")
for p in problems:
    print("::error::" + p.replace("\n", " "))
sys.exit(1 if problems else 0)
