"""K5: 100 catalogs written by DuckDB 1.5 move to the format of DuckDB 2.0.1, also when
the migration is killed half way, without losing a row.

``old`` runs in an environment with DuckDB 1.5, ``migrate`` and the check with 2.0.1."""

from __future__ import annotations

import subprocess
import sys
import time

import duckdb
from b0lib import WRITER, attach, bare, load_stand, open_session, psql, result

ROWS = 1000


def digest(con: duckdb.DuckDBPyConnection, c: str) -> str:
    # hash() differs between the versions of DuckDB, md5 does not.
    return str(con.execute(f"SELECT count(*), sum(a), md5(string_agg(a || ':' || b || ':' || d, ',' ORDER BY a, b, d)) FROM {c}.main.t").fetchone())


def version(stand: dict, c: str) -> str:  # type: ignore[type-arg]
    return psql(stand, "SELECT value FROM lake.ducklake_metadata WHERE key = 'version';", db=c)


def old() -> None:
    stand = load_stand()
    con = bare(stand, WRITER)
    out = []
    for c in stand["sets"]:
        attach(con, stand, c, WRITER, write=True)
        con.execute(f"CREATE TABLE {c}.main.t (a INTEGER, b VARCHAR, d DATE)")
        con.execute(f"ALTER TABLE {c}.main.t SET PARTITIONED BY (year(d))")
        for n in range(3):
            con.execute(f"INSERT INTO {c}.main.t SELECT i, '{c}-' || i, DATE '2025-01-01' + (i % 500)::int FROM range({n * ROWS}, {(n + 1) * ROWS}) t(i)")
        con.execute(f"DELETE FROM {c}.main.t WHERE a % 97 = 0")
        con.execute(f"UPDATE {c}.main.t SET b = 'changed' WHERE a % 89 = 0")
        con.execute(f"ALTER TABLE {c}.main.t ADD COLUMN e INTEGER")
        out.append((c, digest(con, c)))
        con.execute(f"DETACH {c}")
    result("K5 old", duckdb=duckdb.__version__, format=version(stand, "c001"), catalogs=len(out), digests=dict(out))


def migrate(announce: bool = True) -> None:
    stand = load_stand()
    con = bare(stand, WRITER)
    for c in stand["sets"]:
        attach(con, stand, c, WRITER, write=True, extra="AUTOMATIC_MIGRATION true")
        con.execute(f"DETACH {c}")
        if announce:
            print(c, flush=True)


def main() -> int:
    import json

    from b0lib import WORK
    from setup_env import grants

    stand = load_stand()
    names = list(stand["sets"])
    want = next(json.loads(x) for x in (WORK / "results.jsonl").read_text().splitlines() if '"K5 old"' in x)
    first, mid = version(stand, names[0]), names[len(names) // 2]
    t = time.monotonic()
    p = subprocess.Popen([sys.executable, __file__, "migrate"], stdout=subprocess.PIPE, text=True)
    assert p.stdout
    for line in p.stdout:
        if line.strip() == mid:
            break
    time.sleep(0.05)  # into the next catalog
    p.kill()
    p.wait()
    states = [version(stand, c) for c in names]
    con = bare(stand, WRITER)
    half_lost = []
    for c, v in zip(names, states, strict=True):
        if v != first:  # already migrated: readable before the migration resumes
            attach(con, stand, c, WRITER, write=True)
            if digest(con, c) != want["digests"][c]:
                half_lost.append(c)
            con.execute(f"DETACH {c}")
    migrate(announce=False)
    seconds = time.monotonic() - t
    final = {version(stand, c) for c in names}
    lost = []
    for c in names:
        attach(con, stand, c, WRITER, write=True)
        if digest(con, c) != want["digests"][c]:
            lost.append(c)
        con.execute(f"DETACH {c}")
    grants(stand)
    reader = open_session(stand, "r_wide")
    readable = all(digest(reader, c) == want["digests"][c] for c in stand["roles"]["r_wide"]["sets"])
    passed = not lost and not half_lost and len(final) == 1 and final != {first} and first in states and states[0] != first and readable
    result("K5", passed=passed, from_format=first, to_format=sorted(final), migrated_at_kill=sum(v != first for v in states),
           catalogs=len(names), lost_after_kill=half_lost, lost=lost, readable_by_role=readable, seconds=round(seconds, 1), duckdb=duckdb.__version__)
    return not passed


if __name__ == "__main__":
    {"old": old, "migrate": migrate}[sys.argv[1]]() if len(sys.argv) > 1 else sys.exit(main())
