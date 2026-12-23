"""K8: a result spans catalogs, a DuckDB transaction one. The writer therefore writes all
catalogs, then marks the run valid in one PostgreSQL transaction, with the snapshot of
every catalog. A reader opens the catalogs at the snapshots of the last valid run.

The writer is killed (SIGKILL) at random moments of the write and right before the mark."""

from __future__ import annotations

import random
import subprocess
import sys
import time

from b0lib import CTL, SETS_WIDE, Stand, catalogs_of, load_stand, open_session, open_writer, psql, result

ROWS = 20000
KILLS = 12


def prepare(stand: Stand) -> None:
    con = open_writer(stand, SETS_WIDE)
    for c in SETS_WIDE:
        con.execute(f"CREATE TABLE IF NOT EXISTS {c}.main.finding (run INTEGER, n INTEGER)")
    con.close()
    psql(stand, "CREATE TABLE IF NOT EXISTS lake.valid_run (run int, catalog text, snapshot bigint, PRIMARY KEY (run, catalog));", db=CTL)


def write(run: int, stop_before_mark: bool = False) -> None:
    stand = load_stand()
    con = open_writer(stand, SETS_WIDE)
    print("start", flush=True)
    snapshots = {}
    for c in SETS_WIDE:
        con.execute("BEGIN")
        con.execute(f"DELETE FROM {c}.main.finding")
        con.execute(f"INSERT INTO {c}.main.finding SELECT {run}, n FROM range({ROWS}) t(n)")
        con.execute("COMMIT")
        snapshots[c] = con.execute(f"FROM ducklake_current_snapshot('{c}')").fetchone()[0]  # type: ignore[index]
    if stop_before_mark:
        print("written", flush=True)
        time.sleep(60)
    values = ", ".join(f"({run}, '{c}', {s})" for c, s in snapshots.items())
    psql(stand, f"INSERT INTO lake.valid_run VALUES {values};", db=CTL)


def valid(stand: Stand) -> tuple[int, dict[str, int]]:
    rows = psql(stand, "SELECT run, catalog, snapshot FROM lake.valid_run WHERE run = (SELECT max(run) FROM lake.valid_run);", db=CTL)
    parsed = [r.split("|") for r in rows.splitlines()]
    return int(parsed[0][0]), {c: int(s) for _, c, s in parsed}


def read(stand: Stand, pinned: bool = True) -> set[tuple[int, int]]:
    """(run, rows) over the catalogs; a complete result is exactly one pair per run."""
    con = open_session(stand, "r_wide", snapshots=valid(stand)[1] if pinned else None)
    return {
        con.execute(f"SELECT coalesce(max(run), -1) * 1000 + count(DISTINCT run), count(*) FROM {c}.main.finding").fetchone()  # type: ignore[misc]
        for c in catalogs_of(stand, "r_wide")
    }


def main() -> int:
    from setup_env import grants

    stand = load_stand()
    prepare(stand)
    grants(stand)
    write(1)
    t = time.monotonic()
    write(2)
    whole = time.monotonic() - t
    rnd, good, mixed, last = random.Random(0), 0, 0, 2
    for k in range(KILLS):
        run = 10 + k
        p = subprocess.Popen([sys.executable, __file__, "write", str(run), "stop" if k == 0 else ""], stdout=subprocess.PIPE, text=True)
        assert p.stdout
        p.stdout.readline()
        if k == 0:
            p.stdout.readline()
        else:
            time.sleep(rnd.uniform(0.05, whole * 0.8))
        p.kill()
        p.wait()
        run_now, _ = valid(stand)
        if run_now != last:  # finished before the kill: a new valid run, not a crash
            last = run_now
        good += read(stand) == {(last * 1000 + 1, ROWS)}
        mixed += len(read(stand, pinned=False)) > 1
    write(99)
    after = read(stand) == {(99001, ROWS)}
    result("K8", passed=good == KILLS and after and mixed > 0, kills=KILLS, complete_previous_result=good,
           mixed_without_the_mark=mixed, next_run_after_crash=after, whole_write_seconds=round(whole, 1))
    return not (good == KILLS and after and mixed > 0)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        write(int(sys.argv[2]), sys.argv[3:] == ["stop"])
    else:
        sys.exit(main())
