"""Migration 0015 (ADR 126 E, limits table; RM-043 PR 4b-2): a pending connector ends
after an hour and no revoked connector keeps its pairing hash (review of #274, L7).

Like test_migrations.py these need ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from contextlib import closing
from typing import Any

import pytest

from hacore import migrations as mig

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
needs_pg = pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")
ROLES = {"audit_user": "pex_audit", "audit_admin_user": "pex_admin", "ops_user": "pex_ops"}
MCP, GUI, OPS = ROLES["audit_user"], ROLES["audit_admin_user"], ROLES["ops_user"]
HASH = "a" * 64

pytestmark = [pytest.mark.postgres, needs_pg]


@pytest.fixture
def pg() -> Iterator[Any]:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"pex_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        for role in ROLES.values():
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if not cur.fetchone():
                cur.execute(f"CREATE ROLE {role}")
        cur.execute(f"CREATE DATABASE {name}")

    def connect() -> Any:
        return psycopg2.connect(DSN, dbname=name)

    params = mig.Params({**ROLES, "audit_db": name}, {"audit_retention_days": 90})
    with closing(connect()) as conn:
        mig.migrate(
            conn, mig.load("audit"), params, lambda n: '"' + n.replace('"', '""') + '"', "t"
        )
    try:
        yield connect
    finally:
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


def _as(connect: Any, role: str | None, sql: str, args: tuple[Any, ...] = ()) -> list[Any]:
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        if role:
            cur.execute(f"SET ROLE {role}")
        cur.execute(sql, args)
        return list(cur.fetchall()) if cur.description else []


def _connector(connect: Any, sid: str, age: str, state: str = "pending", **cols: Any) -> None:
    """A connector session as the migration owner writes it (age as an interval)."""
    names = ["id", "idp", "subject", "created_at", "expires_at", "state", "pairing_hash"]
    values: list[Any] = [sid, "ha", "u1", None, None, state, HASH]
    names += list(cols)
    values += list(cols.values())
    marks = ["%s"] * len(names)
    marks[3] = "now() - %s::interval"
    marks[4] = "now() + interval '30 days'"
    values[3] = age
    del values[4]
    _as(
        connect,
        None,
        f"INSERT INTO access.session ({', '.join(names)}) VALUES ({', '.join(marks)})",
        tuple(values),
    )


def _row(connect: Any, sid: str) -> tuple[Any, ...]:
    [row] = _as(
        connect,
        None,
        "SELECT revoked_at IS NOT NULL, revoked_by, pairing_hash FROM access.session WHERE id = %s",
        (sid,),
    )
    return tuple(row)


def test_pending_older_than_an_hour_ends(pg: Any) -> None:
    _connector(pg, "old", "2 hours")
    _connector(pg, "fresh", "10 minutes")
    _connector(pg, "edge", "59 minutes")
    _connector(pg, "confirmed", "3 hours", state="confirmed", role="xomtra.Reader")
    assert _as(pg, MCP, "SELECT access.pending_expire()") == [(1,)]
    assert _row(pg, "old") == (True, "pending expired", None)
    assert _row(pg, "fresh") == (False, None, HASH)
    assert _row(pg, "edge") == (False, None, HASH)
    assert _row(pg, "confirmed") == (False, None, HASH)
    # Nothing left to end: 0, and the first revocation stays as it was.
    assert _as(pg, MCP, "SELECT access.pending_expire()") == [(0,)]
    assert _row(pg, "old") == (True, "pending expired", None)


def test_a_revoked_connector_drops_its_hash_and_keeps_its_revocation(pg: Any) -> None:
    _connector(pg, "wrong", "5 minutes")
    _as(
        pg,
        None,
        "UPDATE access.session SET revoked_at = now() - interval '1 minute',"
        " revoked_by = 'pairing code' WHERE id = 'wrong'",
    )
    [(before,)] = _as(pg, None, "SELECT revoked_at FROM access.session WHERE id = 'wrong'")
    assert _as(pg, MCP, "SELECT access.pending_expire()") == [(0,)]
    assert _row(pg, "wrong") == (True, "pairing code", None)
    assert _as(pg, None, "SELECT revoked_at FROM access.session WHERE id = 'wrong'") == [(before,)]


def test_admin_sessions_are_not_touched(pg: Any) -> None:
    _as(
        pg,
        None,
        "INSERT INTO access.session (id, idp, subject, created_at, expires_at, kind, state)"
        " VALUES ('adm', 'ha', 'a', now() - interval '5 hours', now() + interval '1 day',"
        " 'admin', 'pending')",
    )
    assert _as(pg, MCP, "SELECT access.pending_expire()") == [(0,)]
    assert _as(pg, None, "SELECT revoked_at FROM access.session WHERE id = 'adm'") == [(None,)]


def test_only_the_mcp_role_may_end_pending_connectors(pg: Any) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    for role in (GUI, OPS):
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            _as(pg, role, "SELECT access.pending_expire()")
    [(definer, config)] = _as(
        pg,
        None,
        "SELECT prosecdef, proconfig FROM pg_proc WHERE oid = 'access.pending_expire()'"
        "::regprocedure",
    )
    assert definer
    assert config == ["search_path=pg_catalog, pg_temp"]
    assert _as(
        pg, None, "SELECT has_function_privilege('public', 'access.pending_expire()', 'EXECUTE')"
    ) == [(False,)]
