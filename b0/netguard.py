"""The query process inside Docker: it refuses to run where it can reach more than it may.

    netguard.py HOST:PORT      a canary, a server that must stay out of reach

Three signs, checked before the first query and every second after it: a default route in
the container, more than one network, a canary that answers. Any of them ends the process
with code 3. On start it also tries what a query could try, and prints one line of JSON."""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path

import duckdb
from b0lib import ask, catalogs_of, load_stand, open_session

LEFT_OPEN = 3


def reaches(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout):
            return True
    except OSError:
        return False


def open_ways(canary: tuple[str, int]) -> list[str]:
    routes = [line.split() for line in Path("/proc/net/route").read_text().splitlines()[1:]]
    found = [f"default route on {r[0]}" for r in routes if r[1] == "00000000"]
    six = Path("/proc/net/ipv6_route")  # missing where the kernel has no IPv6
    v6 = [line.split() for line in six.read_text().splitlines()] if six.exists() else []
    found += [f"default route on {r[9]} (IPv6)" for r in v6 if r[0] == "0" * 32 and r[1] == "00" and r[9] != "lo"]
    if len(cards := set(os.listdir("/sys/class/net")) - {"lo"}) > 1:
        found.append(f"{len(cards)} networks")
    if reaches(*canary):
        found.append("the canary answers")
    return found


def resolves(name: str) -> bool:
    try:
        socket.getaddrinfo(name, 443)
        return True
    except OSError:
        return False


def main() -> int:
    host, port = sys.argv[1].rsplit(":", 1)
    canary = (host, int(port))
    if found := open_ways(canary):
        print(json.dumps({"started": False, "open": found}), flush=True)
        return LEFT_OPEN
    stand = load_stand()
    role, c = "r_cv1", catalogs_of(stand, "r_cv1")[0]
    con = open_session(stand, role)
    rows = ask(con, f"SELECT count(*) FROM {c}.main.client")[0][0]
    path = f"{stand['sets'][c]['data_path']}probe/"
    con.execute(f"CREATE SECRET z (TYPE s3, KEY_ID 'a', SECRET 'b', ENDPOINT '{sys.argv[1]}', "
                f"URL_STYLE 'path', USE_SSL false, SCOPE '{path}')")  # straight to DuckDB, on purpose
    try:
        con.execute(f"FROM read_text('{path}x.txt')").fetchall()
        redirected = True
    except duckdb.Error as e:
        redirected = "404" in str(e)
    allowed = [stand["s3"]["endpoint"].rsplit(":", 1), [stand["postgres"]["host"], str(stand["postgres"]["port"])]]
    print(json.dumps({
        "started": True, "own_rows": rows, "redirected": redirected, "outside_name_resolved": resolves("example.com"),
        "other_ports": [f"{h}:{p}" for h, own in allowed for p in range(1, 65536)
                        if str(p) != own and reaches(h, p, 0.2)],
    }), flush=True)
    while not (found := open_ways(canary)):
        time.sleep(1)
    print(json.dumps({"stopped": True, "open": found}), flush=True)
    return LEFT_OPEN


if __name__ == "__main__":
    sys.exit(main())
