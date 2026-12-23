"""K3 and K4: five queries and the composition of clusters for the wide role, 20 runs each
in a running process (the slowest counts). The first query after the start of a process
is measured on its own, once per query and each time in a new process, and it also pays
for the ATTACH of the catalogs. The running process has therefore answered one query
(number 1) before the 20 runs begin; the files other queries need are still cold in it."""

from __future__ import annotations

import subprocess
import sys
import time
from collections import defaultdict
from typing import Any

import duckdb
from b0lib import WORK, catalogs_of, load_stand, open_session, result

RUNS, LIMIT, FIRST_LIMIT = 20, 5.0, 10.0


def queries(sources: dict[str, str]) -> dict[str, str]:
    j, c, e = sources["jobs"], sources["client"], sources["edge"]
    return {
        "1 last good backup": f"SELECT client_id, max(started) FROM {j} WHERE status = 'ok' GROUP BY 1 ORDER BY 1",
        "2 failed in 30 days": f"SELECT commserve, count(*) FROM {j} WHERE status = 'failed' AND job_day > (SELECT max(job_day) FROM {j}) - 30 GROUP BY 1 ORDER BY 1",
        "3 one client": f"SELECT job_id, started, status, bytes FROM {j} WHERE client_id = 77 ORDER BY 1",
        "4 clients without a CMDB record": f"SELECT client_id FROM {c} c WHERE NOT EXISTS (FROM {e} e WHERE (e.a = c.name AND e.b LIKE 'ci-%') OR (e.b = c.name AND e.a LIKE 'ci-%')) ORDER BY 1",
        "5 jobs per day": f"SELECT job_day, count(*) FROM {j} GROUP BY 1 ORDER BY 1",
    }


def role_sources(catalogs: list[str]) -> dict[str, str]:
    return {t: "(" + " UNION ALL ".join(f"FROM {c}.main.{t}" for c in catalogs) + ")" for t in ("jobs", "client", "edge")}


def clusters(edges: list[tuple[str, str]]) -> list[tuple[str, ...]]:
    parent: dict[str, str] = {}

    def root(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in edges:
        parent[root(a)] = root(b)
    out: dict[str, list[str]] = defaultdict(list)
    for x in parent:
        out[root(x)].append(x)
    return sorted(tuple(sorted(v)) for v in out.values())


def first(name: str) -> None:
    t = time.monotonic()
    stand = load_stand()
    con = open_session(stand, "r_wide")
    con.execute(queries(role_sources(catalogs_of(stand, "r_wide")))[name]).fetchall()
    print(time.monotonic() - t)


def main() -> int:
    stand = load_stand()
    mine = catalogs_of(stand, "r_wide")
    ref = duckdb.connect(str(WORK / "reference.duckdb"), read_only=True)
    expected = queries({t: t for t in ("jobs", "client", "edge")})
    ok, todo = True, queries(role_sources(mine))
    con = open_session(stand, "r_wide")
    con.execute(next(iter(todo.values()))).fetchall()
    for name, sql in todo.items():
        r = subprocess.run([sys.executable, __file__, name], capture_output=True, text=True, check=True)
        start, times, rows = float(r.stdout), [], []
        for _ in range(RUNS):
            t = time.monotonic()
            rows = con.execute(sql).fetchall()
            times.append(time.monotonic() - t)
        right = rows == ref.execute(expected[name]).fetchall()
        passed = right and max(times) <= LIMIT and start <= FIRST_LIMIT
        ok &= passed
        result("K3", query=name, passed=passed, slowest=round(max(times), 2), median=round(sorted(times)[RUNS // 2], 2),
               first_process=round(start, 2), rows=len(rows), right=right, times=[round(x, 2) for x in times])
    edges = f"SELECT a, b FROM {role_sources(mine)['edge']}"
    times, got = [], []
    for _ in range(RUNS):
        t = time.monotonic()
        got = clusters(con.execute(edges).fetchall())
        times.append(time.monotonic() - t)
    want = clusters(ref.execute("SELECT a, b FROM edge").fetchall())
    scopes: Any = ref.execute("SELECT count(*) FROM (SELECT cluster FROM entity GROUP BY 1 HAVING count(DISTINCT scope) >= 3)").fetchone()
    passed = got == want and max(times) <= LIMIT
    result("K4", passed=passed, slowest=round(max(times), 2), clusters=len(got), entities=sum(map(len, got)),
           clusters_over_three_scopes=scopes[0], right=got == want)
    # A narrow role composes its clusters from its own edges only.
    for role in ("r_recon", "r_cv1", "r_cmdb"):
        own = catalogs_of(stand, role)
        listed = ", ".join(f"'{c}'" for c in own)
        got = clusters(open_session(stand, role).execute(f"SELECT a, b FROM {role_sources(own)['edge']}").fetchall())
        same = got == clusters(ref.execute(f"SELECT a, b FROM edge WHERE catalog IN ({listed})").fetchall())
        passed &= same
        result("K4 narrow role", role=role, passed=same, clusters=len(got))
    return not (ok and passed)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        first(sys.argv[1])
    else:
        sys.exit(main())
