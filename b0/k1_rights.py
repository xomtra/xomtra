"""K1: a role attaches no foreign catalog, reads no foreign encryption key and writes
nothing into a catalog. Own check of the author; the independent tests are K2."""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import Any

import duckdb
from b0lib import attach, bare, load_stand, open_session, psql, result


def refused(call: Callable[[], Any]) -> str | None:
    """The message of the refusal, None when the call went through."""
    try:
        call()
    except (duckdb.Error, RuntimeError) as e:
        return str(e).split("\n")[0][:160]
    return None


def main() -> int:
    stand, checks, bad = load_stand(), 0, []
    for role, r in stand["roles"].items():
        own, foreign = r["sets"], [c for c in stand["sets"] if c not in r["sets"]]
        con = bare(stand, role)
        for c in foreign:
            checks += 2
            if refused(lambda: attach(con, stand, c, role)) is None:  # noqa: B023
                bad.append(f"{role} attached {c}")
            if refused(lambda: psql(stand, "SELECT encryption_key FROM lake.ducklake_data_file LIMIT 1", db=c, user=role)) is None:  # noqa: B023
                bad.append(f"{role} read a key of {c}")
        con.close()
        for c in own:
            for sql in (
                "SET default_transaction_read_only = off; INSERT INTO lake.ducklake_metadata(key, value) VALUES ('x', 'y')",
                "SET default_transaction_read_only = off; UPDATE lake.ducklake_data_file SET path = 'x'",
                "SET default_transaction_read_only = off; DELETE FROM lake.ducklake_snapshot",
                "SET default_transaction_read_only = off; CREATE TABLE lake.x (a int)",
                "SET default_transaction_read_only = off; CREATE TEMP TABLE x (a int)",
                "SET default_transaction_read_only = off; CREATE SCHEMA x",
            ):
                checks += 1
                if refused(lambda: psql(stand, sql, db=c, user=role)) is None:  # noqa: B023
                    bad.append(f"{role} in {c}: {sql}")
        con = open_session(stand, role)
        marks = {m for c in own for (m,) in con.execute(f"SELECT DISTINCT mark FROM {c}.main.client").fetchall()}
        checks += 1
        if not marks <= {stand["sets"][c]["mark"] for c in own}:
            bad.append(f"{role} saw {marks}")
    result("K1", passed=not bad, checks=checks, violations=bad)
    return bool(bad)


if __name__ == "__main__":
    sys.exit(main())
