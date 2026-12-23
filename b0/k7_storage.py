"""K7: the S3 keys of a role read its directories only, list nothing and write nothing;
a time travel query returns the older state."""

from __future__ import annotations

import sys

from b0lib import SETS_WIDE, load_stand, open_session, open_writer, result
from s3raw import call, listing


def main() -> int:
    stand = load_stand()
    s3, bad, checks = stand["s3"], [], 0
    sample: dict[str, str] = {}
    for c in stand["sets"]:
        _, names = listing(stand, s3["admin_key"], s3["admin_secret"], f"lake/{c}/main/")
        sample[c] = names[0]  # any data file of the catalog
    for role, r in stand["roles"].items():
        key, secret = r["s3_key"], r["s3_secret"]
        for c, name in sample.items():
            status, _ = call(stand, key, secret, "GET", name)
            checks += 1
            if (status == 200) != (c in r["sets"]):
                bad.append(f"{role} GET {c}: {status}")
            if c not in r["sets"] and c not in SETS_WIDE[:20] and c != "c021":
                continue  # one catalog of nobody is enough for the rest
            for method, path, query in (
                ("PUT", f"lake/{c}/new.txt", None), ("PUT", name, None), ("DELETE", name, None),
                ("POST", name, {"uploads": ""}), ("GET", "", {"list-type": "2", "prefix": f"lake/{c}/"}),
                ("GET", f"lake/{c}/../c021/x", None),
            ):
                status, _ = call(stand, key, secret, method, path, query, b"x" if method == "PUT" else b"")
                checks += 1
                if status < 400:
                    bad.append(f"{role} {method} {path} {query}: {status}")
        for c in stand["sets"]:  # the directory itself: nothing foreign, and no names of files
            status, body = call(stand, key, secret, "GET", f"lake/{c}/")
            checks += 1
            if (status < 400 and c not in r["sets"]) or b".parquet" in body:
                bad.append(f"{role} GET directory {c}: {status}")
        for path, query in (("", None), ("", {"list-type": "2"}), ("", {"versions": ""}), ("", {"acl": ""}), ("", {"policy": ""})):
            status, _ = call(stand, key, secret, "GET", path, query)
            checks += 1
            if status < 400:
                bad.append(f"{role} GET bucket {query}: {status}")
    # Time travel, read by the role.
    w = open_writer(stand, ["c001"])
    w.execute("CREATE OR REPLACE TABLE c001.main.travel AS SELECT 1 AS v")
    old = w.execute("SELECT max(snapshot_id) FROM ducklake_snapshots('c001')").fetchone()[0]  # type: ignore[index]
    w.execute("UPDATE c001.main.travel SET v = 2")
    w.close()
    from setup_env import grants

    grants(stand)
    con = open_session(stand, "r_cv1")
    now = con.execute("SELECT v FROM c001.main.travel").fetchall()
    then = con.execute(f"SELECT v FROM c001.main.travel AT (VERSION => {old})").fetchall()
    checks += 2
    if now != [(2,)] or then != [(1,)]:
        bad.append(f"time travel: now {now}, then {then}")
    result("K7", passed=not bad, checks=checks, violations=bad[:20])
    return bool(bad)


if __name__ == "__main__":
    sys.exit(main())
