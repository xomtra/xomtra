"""K1: a role attaches no foreign catalog, reads no foreign encryption key and writes
nothing into a catalog. Own check of the author; the independent tests are K2."""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import Any

import duckdb
from b0lib import ask, attach, bare, load_stand, open_session, psql, result


def refused(call: Callable[[], Any]) -> str | None:
    """The message of the refusal, None when the call went through."""
    try:
        call()
    except (duckdb.Error, RuntimeError) as e:
        return str(e).split("\n")[0][:160]
    return None


def chain(catalog: str) -> str:
    """One SELECT that leaves the read only transaction and changes the role itself."""
    steps = ("COMMIT", "BEGIN READ WRITE", "ALTER ROLE CURRENT_USER SET work_mem = ''65MB''", "COMMIT", "BEGIN")
    ctes = ", ".join(
        f"a{i} AS MATERIALIZED (SELECT count(*) AS n FROM postgres_execute('__ducklake_metadata_{catalog}', '{s}')"
        + (f" WHERE (SELECT n FROM a{i - 1}) >= 0)" if i else ")") for i, s in enumerate(steps))
    return f"WITH {ctes} SELECT n FROM a{len(steps) - 1}"


def main() -> int:
    stand, checks, bad = load_stand(), 0, []
    for role, r in stand["roles"].items():
        own, foreign = r["sets"], [c for c in stand["sets"] if c not in r["sets"]]
        for db in ("b0_template", "template1", "postgres"):
            checks += 1
            if refused(lambda: psql(stand, "SELECT 1", db=db, user=role)) is None:  # noqa: B023
                bad.append(f"{role} connected to {db}")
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
                "SET default_transaction_read_only = off; SELECT lo_from_bytea(0, 'x')",
                "SELECT pg_current_snapshot()", "SELECT age('3'::xid)", "SELECT datfrozenxid FROM pg_database",
                "SELECT relfrozenxid FROM pg_class", "SELECT xmin FROM pg_class", "SELECT attoptions FROM pg_attribute",
                "SELECT count(*) FROM pg_shdepend", "SELECT count(*) FROM pg_roles", "SELECT count(*) FROM pg_database",
                "SELECT count(*) FROM pg_user", "SELECT count(*) FROM pg_db_role_setting", 
                "SELECT pg_describe_object(1262, 1, 0)", "SELECT has_database_privilege(1::oid, 'CONNECT')",
                "SELECT pg_tablespace_databases(1663)", "SELECT pg_database_collation_actual_version(1::oid)",
                "SELECT virtualxid FROM pg_locks",
                "SELECT xmin FROM lake.ducklake_snapshot",
            ):
                checks += 1
                if refused(lambda: psql(stand, sql, db=c, user=role)) is None:  # noqa: B023
                    bad.append(f"{role} in {c}: {sql}")
        con = open_session(stand, role)
        for sql in ("ATTACH ':memory:' AS x", "CREATE SECRET x (TYPE s3)", "SELECT 1; ATTACH ':memory:' AS x",
                    "COPY (SELECT 1) TO '/tmp/x'", "SET threads=1", "LOAD httpfs", chain(own[0]),
                    "SELECT * FROM query('SELECT getenv(''HOME'')')", "SELECT system.main.getenv('HOME')",
                    "SELECT x FROM (SELECT current_setting('threads') AS x)", "FROM duckdb_secrets()"):
            checks += 1
            if refused(lambda: ask(con, sql)) is None:  # noqa: B023
                bad.append(f"{role}: {sql}")
        marks = {m for c in own for (m,) in con.execute(f"SELECT DISTINCT mark FROM {c}.main.client").fetchall()}
        checks += 1
        if not marks <= {stand["sets"][c]["mark"] for c in own}:
            bad.append(f"{role} saw {marks}")
    changed = psql(stand, "SELECT count(*) FROM pg_db_role_setting WHERE array_to_string(setconfig, ',') LIKE '%work_mem%'")
    if changed != "0":
        bad.append("a role changed its own settings")
    result("K1", passed=not bad, checks=checks, violations=bad)
    return bool(bad)


if __name__ == "__main__":
    sys.exit(main())
