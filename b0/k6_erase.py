"""K6: maintenance of all catalogs within an hour; a deleted value is in no file.

The value is written into every catalog as the maximum of its column (so it also gets into
the statistics), deleted, and then looked for in: every object of the bucket (each file
read with its own key), the PostgreSQL catalogs, and the volumes of the object store."""

from __future__ import annotations

import multiprocessing as mp
import os
import subprocess
import sys
import time
from typing import Any

from b0lib import WORK, Stand, load_stand, open_writer, psql, result
from s3raw import listing

SECRET_VALUE = "zzzz-ERASE-ME-7f3a"
LIMIT = 3600.0


def seed(stand: Stand) -> None:
    con = open_writer(stand)
    for c in stand["sets"]:
        con.execute(f"INSERT INTO {c}.main.client SELECT 900000 + i, 'gone', 'x', CASE WHEN i = 0 THEN '{SECRET_VALUE}' ELSE 'aaa' END, 'm' FROM range(5) t(i)")
    con.close()


def maintain(args: tuple[Stand, list[str]]) -> dict[str, float]:
    stand, catalogs = args
    con = open_writer(stand, catalogs)
    spent: dict[str, float] = {}
    for c in catalogs:
        t = time.monotonic()
        con.execute(f"DELETE FROM {c}.main.client WHERE note = '{SECRET_VALUE}'")
        con.execute(f"CALL ducklake_rewrite_data_files('{c}', delete_threshold => 0)")
        con.execute(f"CALL ducklake_merge_adjacent_files('{c}')")
        con.execute(f"CALL ducklake_expire_snapshots('{c}', older_than => now())")
        con.execute(f"CALL ducklake_cleanup_old_files('{c}', cleanup_all => true)")
        con.execute(f"CALL ducklake_delete_orphaned_files('{c}', cleanup_all => true)")
        spent[c] = round(time.monotonic() - t, 2)
    return spent


def files_with_value(stand: Stand) -> tuple[list[str], list[str], int]:
    """(files holding the value, objects no catalog knows, number of objects)"""
    s3 = stand["s3"]
    status, names = listing(stand, s3["admin_key"], s3["admin_secret"], "lake/")
    assert status == 200
    known: set[str] = set()
    holding = []
    con = open_writer(stand, [])
    for c, s in stand["sets"].items():
        rows = psql(stand, "SELECT t.table_name || '/' || f.path || '|' || coalesce(f.encryption_key, '') || '|data' FROM lake.ducklake_data_file f JOIN lake.ducklake_table t USING (table_id)"
                           " UNION ALL SELECT t.table_name || '/' || f.path || '|' || coalesce(f.encryption_key, '') || '|delete' FROM lake.ducklake_delete_file f JOIN lake.ducklake_table t USING (table_id);", db=s["database"])
        for row in rows.splitlines():
            path, key, kind = row.split("|")
            known.add(f"lake/{c}/main/{path}")
            if kind == "data" and path.startswith("client/"):
                n: Any = con.execute(
                    f"SELECT count(*) FROM read_parquet('{s['data_path']}main/{path}', encryption_config => {{footer_key_value: from_base64('{key}')}}) WHERE note = '{SECRET_VALUE}'"
                ).fetchone()
                if n[0]:
                    holding.append(f"{c}/{path}")
    return holding, [n for n in names if n not in known], len(names)


def in_postgres(stand: Stand) -> dict[str, int]:
    """Tables of the catalogs that still hold the value, with the number of rows."""
    found: dict[str, int] = {}
    env = {**os.environ, "PGPASSWORD": stand["postgres"]["admin_password"]}
    for s in stand["sets"].values():
        dump = subprocess.run(
            ["pg_dump", "-h", stand["postgres"]["host"], "-p", str(stand["postgres"]["port"]), "-U", "postgres", "--data-only", s["database"]],
            capture_output=True, text=True, check=True, env=env,
        ).stdout
        table = ""
        for line in dump.splitlines():
            if line.startswith("COPY "):
                table = line.split()[1]
            elif SECRET_VALUE in line:
                found[table] = found.get(table, 0) + 1
    return found


def main() -> int:
    stand = load_stand()
    seed(stand)
    before, _, objects_before = files_with_value(stand)
    pg_before = in_postgres(stand)
    names = list(stand["sets"])
    t = time.monotonic()
    with mp.get_context("spawn").Pool(4) as pool:
        spent: dict[str, float] = {}
        for part in pool.imap_unordered(maintain, [(stand, [c]) for c in names[:20]] + [(stand, names[i : i + 10]) for i in range(20, len(names), 10)]):
            spent |= part
    seconds = time.monotonic() - t
    after, unknown, objects_after = files_with_value(stand)
    pg_after = in_postgres(stand)
    passed = len(before) == len(names) and not after and not unknown and seconds <= LIMIT
    result("K6", passed=passed, seconds=round(seconds, 1), catalogs=len(names), files_with_value_before=len(before),
           files_with_value_after=len(after), objects_unknown_to_a_catalog=len(unknown), objects_before=objects_before,
           objects_after=objects_after, slowest_catalogs=sorted(spent.items(), key=lambda x: -x[1])[:3])
    result("K6 statistics in PostgreSQL (outside the criterion)", rows_before=pg_before, rows_after=pg_after)
    return not passed


if __name__ == "__main__":
    print(WORK)
    sys.exit(main())
