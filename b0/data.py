"""Synthetic data of the trial: 15,000 clients of three CommServe instances, 365 days of
jobs, 20,000 CMDB records, links between 15,000 entities. Deterministic (hash of the ids).

20 catalogs of the wide role hold 20,000 data files; the other 80 are small.
``B0_SCALE`` shrinks clients and records for development, not the files."""

from __future__ import annotations

import multiprocessing as mp
import os
import sys
import time
from typing import Any

import duckdb
from b0lib import SETS_WIDE, Stand, load_stand, open_writer, result

SCALE = float(os.environ.get("B0_SCALE", "1"))
DAYS = int(os.environ.get("B0_DAYS", "365"))
CLIENTS, CIS, ENTITIES = int(15000 * SCALE), int(20000 * SCALE), int(15000 * SCALE)
FIRST_DAY = "DATE '2025-12-01'"
PARTS = 3
CI_DAYS = 154  # 17 catalogs x 365 x 3 + 3 catalogs x 154 x 3 = 20,001 files


def job_catalogs(stand: Stand, commserve: int) -> list[str]:
    return [c for c in SETS_WIDE if f"cv{commserve}" in stand["sets"][c]["scopes"]]


def ci_catalogs(stand: Stand) -> list[str]:
    return [c for c in SETS_WIDE if all(s.startswith("cmdb") for s in stand["sets"][c]["scopes"])]


def _case(column: str, options: list[str]) -> str:
    return f"[{', '.join(repr(o) for o in options)}][(hash({column}, 7) % {len(options)})::int + 1]"


def reference(stand: Stand) -> duckdb.DuckDBPyConnection:
    """All data in one plain database, with the catalog every row belongs to."""
    con = duckdb.connect()
    con.execute("SET TimeZone='UTC'")
    marks = ", ".join(f"('{c}', '{s['mark']}')" for c, s in stand["sets"].items())
    con.execute(f"CREATE TABLE marks AS FROM (VALUES {marks}) t(catalog, mark)")
    home = " ".join(f"WHEN {k} THEN {_case('i', job_catalogs(stand, k))}" for k in (1, 2, 3))
    con.execute(
        f"CREATE TABLE client AS SELECT i::int AS client_id, 'client-' || i AS name, 'cv' || (i % 3 + 1) AS commserve, "
        f"CASE i % 3 + 1 {home} END AS catalog, 'note ' || hash(i, 3) AS note FROM range(1, {CLIENTS + 1}) t(i)"
    )
    con.execute(
        f"CREATE TABLE jobs AS SELECT client_id, (client_id::bigint * 1000 + d) AS job_id, commserve, "
        f"({FIRST_DAY} + d::int)::timestamp + to_minutes((hash(client_id, d) % 1440)::int) AS started, "
        f"({FIRST_DAY} + d::int) AS job_day, ((client_id // 3) % {PARTS})::int AS part, "
        f"CASE WHEN hash(client_id, d, 1) % 50 = 0 THEN 'failed' ELSE 'ok' END AS status, "
        f"(hash(client_id, d, 2) % 1000000000)::bigint AS bytes, catalog FROM client, range({DAYS}) r(d)"
    )
    con.execute(
        f"CREATE TABLE ci AS SELECT i::int AS ci_id, 'ci-' || i AS name, 'owner-' || (hash(i, 5) % 40) AS owner, "
        f"{_case('i', ci_catalogs(stand))} AS catalog FROM range(1, {CIS + 1}) t(i)"
    )
    con.execute(
        f"CREATE TABLE ci_history AS SELECT ci_id, ({FIRST_DAY} + d::int) AS day, (ci_id % {PARTS})::int AS part, owner, catalog "
        f"FROM ci, range({min(CI_DAYS, DAYS)}) r(d) WHERE ci_id <= {int(3000 * SCALE)}"
    )
    # Chains of 2 to 6 entities, alternately a client and a CMDB record; the scopes of an
    # edge are the scopes of its two ends.
    con.execute(
        f"CREATE TABLE entity AS WITH e AS (SELECT i, i // 12 AS block, i % 12 AS pos FROM range({ENTITIES}) t(i)) "
        "SELECT i, block * 4 + CASE WHEN pos < 2 THEN 0 WHEN pos < 5 THEN 1 WHEN pos < 6 THEN 2 ELSE 3 END AS cluster, "
        "CASE WHEN i % 2 = 0 THEN 'client-' || (i // 2 + 1) ELSE 'ci-' || (i // 2 + 1) END AS id, "
        "CASE WHEN i % 2 = 0 THEN 'cv' || ((i // 2 + 1) % 3 + 1) WHEN (i // 2) % 2 = 0 THEN 'cmdb_a' ELSE 'cmdb_b' END AS scope FROM e"
    )
    pairs = ", ".join(
        f"('{s['scopes'][0]}', '{s['scopes'][-1]}', '{c}')" for c, s in stand["sets"].items() if c in SETS_WIDE and len(s["scopes"]) <= 2
    )
    con.execute(
        f"CREATE TABLE edge AS SELECT a.id AS a, b.id AS b, 'name' AS rule, p.c AS catalog FROM entity a JOIN entity b "
        f"ON a.cluster = b.cluster AND b.i = a.i + 1 JOIN (VALUES {pairs}) p(x, y, c) "
        f"ON p.x = least(a.scope, b.scope) AND p.y = greatest(a.scope, b.scope)"
    )
    return con


TABLES = {
    "client": ("client_id INTEGER, name VARCHAR, commserve VARCHAR, note VARCHAR", None),
    "jobs": ("client_id INTEGER, job_id BIGINT, commserve VARCHAR, started TIMESTAMP, job_day DATE, part INTEGER, status VARCHAR, bytes BIGINT", "job_day, part"),
    "ci": ("ci_id INTEGER, name VARCHAR, owner VARCHAR", None),
    "ci_history": ("ci_id INTEGER, day DATE, part INTEGER, owner VARCHAR", "day, part"),
    "edge": ("a VARCHAR, b VARCHAR, rule VARCHAR", None),
}


def _columns(table: str) -> str:
    return ", ".join(c.split()[0] for c in TABLES[table][0].split(", "))


def load(args: tuple[Stand, list[str], str]) -> None:
    stand, catalogs, ref = args
    con = open_writer(stand, catalogs)
    con.execute("SET threads=1")  # one file per partition and insert
    con.execute(f"ATTACH '{ref}' AS ref (READ_ONLY)")
    for c in catalogs:
        mark = stand["sets"][c]["mark"]
        for table, (columns, partition) in TABLES.items():
            con.execute(f"CREATE TABLE {c}.main.{table} ({columns}, mark VARCHAR)")
            if partition:
                con.execute(f"ALTER TABLE {c}.main.{table} SET PARTITIONED BY ({partition})")
            where = f"catalog = '{c}'"
            if partition:
                day = partition.split(",")[0]
                months = con.execute(f"SELECT DISTINCT date_trunc('month', {day}) FROM ref.{table} WHERE {where} ORDER BY 1").fetchall()
                steps = [f"{where} AND date_trunc('month', {day}) = '{m[0]}'" for m in months]
            else:
                steps = [where]
            for step in steps:
                con.execute(f"INSERT INTO {c}.main.{table} SELECT {_columns(table)}, '{mark}' FROM ref.{table} WHERE {step}")
        if c not in SETS_WIDE:  # nobody's catalogs: a few small files each
            for n in range(5):
                con.execute(f"INSERT INTO {c}.main.client SELECT i, 'client-' || i, 'x', 'note ' || i, '{mark}' FROM range({n * 20}, {n * 20 + 20}) t(i)")
    con.close()


def load_all(stand: Stand, workers: int = 4) -> None:
    from b0lib import WORK

    ref = WORK / "reference.duckdb"
    t = time.monotonic()
    if not ref.exists():
        mem = reference(stand)
        mem.execute(f"ATTACH '{ref}' AS out; COPY FROM DATABASE memory TO out; DETACH out")
        mem.close()
    names = list(stand["sets"])
    chunks: list[Any] = [(stand, [c], str(ref)) for c in names if c in SETS_WIDE]
    rest = [c for c in names if c not in SETS_WIDE]
    chunks += [(stand, rest[i : i + 10], str(ref)) for i in range(0, len(rest), 10)]
    with mp.get_context("spawn").Pool(workers) as pool:
        for _ in pool.imap_unordered(load, chunks):
            pass
    con = open_writer(stand, SETS_WIDE)
    files = {c: sum(con.execute(f"SELECT count(*) FROM ducklake_list_files('{c}', '{t_}')").fetchone()[0] for t_ in TABLES) for c in SETS_WIDE}  # type: ignore[index]
    rows = sum(con.execute(f"SELECT count(*) FROM {c}.main.jobs").fetchone()[0] for c in SETS_WIDE)  # type: ignore[index]
    result("data", seconds=round(time.monotonic() - t, 1), files_wide=sum(files.values()), per_catalog=files, job_rows=rows, catalogs=len(names))


if __name__ == "__main__":
    load_all(load_stand(), int(sys.argv[1]) if len(sys.argv) > 1 else 4)
