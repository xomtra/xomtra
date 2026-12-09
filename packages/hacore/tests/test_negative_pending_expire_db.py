"""Independent negative tests of migration 0015 (``access.pending_expire``; ADR 126 E,
limits table; RM-043 PR 4b-2, xomtra#301).

Written by another session than the change (ADR 104). What must hold:

* only the MCP role runs the function; no other role, not even a fresh login role, and
  the MCP role cannot replace it with its own body;
* the function ends only connectors pending longer than an hour: never one at exactly an
  hour (the confirmation still accepts it), never a confirmed or admin session, never a
  pending connector of another kind; a revoked connector loses only its pairing hash;
* two servers running it at once end each connector once (the count is not doubled);
* the MCP role cannot reach the pairing hashes or revoke a session itself.

Like test_migrations.py these need ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser).
"""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Iterator
from contextlib import closing
from typing import Any

import pytest

from hacore import migrations as mig

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
needs_pg = pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")
ROLES = {"audit_user": "npx_audit", "audit_admin_user": "npx_admin", "ops_user": "npx_ops"}
MCP, GUI, OPS = ROLES["audit_user"], ROLES["audit_admin_user"], ROLES["ops_user"]
NOBODY = "npx_nobody"
HASH = "c" * 64

pytestmark = [pytest.mark.postgres, needs_pg]


@pytest.fixture
def pg() -> Iterator[Any]:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"npx_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        for role in (*ROLES.values(), NOBODY):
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


INSERT = (
    "INSERT INTO access.session (id, idp, subject, created_at, expires_at, kind, state,"
    " pairing_hash) VALUES (%s, 'ha', 'u1', now() - %s::interval, now() + interval '30 days',"
    " %s, %s, %s)"
)


def _session(
    connect: Any, sid: str, age: str, state: str = "pending", kind: str = "connector"
) -> None:
    _as(connect, None, INSERT, (sid, age, kind, state, HASH))


def _row(connect: Any, sid: str) -> tuple[Any, ...]:
    [row] = _as(
        connect,
        None,
        "SELECT revoked_at IS NOT NULL, revoked_by, pairing_hash, state"
        " FROM access.session WHERE id = %s",
        (sid,),
    )
    return tuple(row)


def test_a_fresh_role_cannot_end_pending_connectors(pg: Any) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    _session(pg, "old", "2 hours")
    for role in (NOBODY, GUI, OPS):
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            _as(pg, role, "SELECT access.pending_expire()")
    assert _row(pg, "old") == (False, None, HASH, "pending")


def test_the_mcp_role_cannot_replace_the_function(pg: Any) -> None:
    """A SECURITY DEFINER function the MCP role could rewrite would run anything as its
    owner: the MCP role is neither its owner nor allowed to create in ``access``."""
    psycopg2 = pytest.importorskip("psycopg2")
    [(owner,)] = _as(
        pg,
        None,
        "SELECT pg_get_userbyid(proowner) FROM pg_proc"
        " WHERE oid = 'access.pending_expire()'::regprocedure",
    )
    assert owner not in (MCP, GUI, OPS)
    body = (
        "CREATE OR REPLACE FUNCTION access.pending_expire() RETURNS integer"
        " LANGUAGE sql SECURITY DEFINER AS $$ UPDATE access.session SET revoked_at = now()"
        " RETURNING 1 $$"
    )
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        _as(pg, MCP, body)
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        _as(pg, MCP, "ALTER FUNCTION access.pending_expire() RESET search_path")


def test_the_mcp_role_cannot_do_by_hand_what_the_function_does(pg: Any) -> None:
    """The function is the only way: the MCP role neither reads pairing hashes nor
    revokes a session with its own UPDATE."""
    psycopg2 = pytest.importorskip("psycopg2")
    _session(pg, "fresh", "5 minutes")
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        _as(pg, MCP, "SELECT pairing_hash FROM access.session")
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        _as(pg, MCP, "UPDATE access.session SET revoked_at = now() WHERE id = 'fresh'")
    assert _row(pg, "fresh") == (False, None, HASH, "pending")


def test_exactly_an_hour_old_is_not_ended(pg: Any) -> None:
    """The confirmation refuses only ``created_at < now() - 1 hour`` (0012): a connector
    it still accepts is not ended under it. One transaction, so now() is one instant."""
    psycopg2 = pytest.importorskip("psycopg2")
    with closing(psycopg2.connect(DSN, dbname=pg().info.dbname)) as conn, conn.cursor() as cur:
        cur.execute(INSERT, ("edge", "1 hour", "connector", "pending", HASH))
        cur.execute(INSERT, ("past", "1 hour 1 second", "connector", "pending", HASH))
        cur.execute(f"SET LOCAL ROLE {MCP}")
        cur.execute("SELECT access.pending_expire()")
        assert cur.fetchone() == (1,)
        cur.execute("RESET ROLE")
        cur.execute("SELECT id, revoked_at IS NOT NULL FROM access.session ORDER BY id")
        assert cur.fetchall() == [("edge", False), ("past", True)]
        conn.rollback()


@pytest.mark.parametrize("state", ["confirmed", "active", "disabled"])
def test_only_the_pending_state_ends(pg: Any, state: str) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    try:
        _session(pg, "other", "5 hours", state=state)
    except psycopg2.errors.CheckViolation:
        pytest.skip(f"state {state!r} does not exist")
    assert _as(pg, MCP, "SELECT access.pending_expire()") == [(0,)]
    assert _row(pg, "other") == (False, None, HASH, state)


def test_a_pending_admin_session_keeps_everything(pg: Any) -> None:
    _session(pg, "adm", "5 hours", kind="admin")
    _as(pg, None, "UPDATE access.session SET revoked_at = now() WHERE id = 'adm'")
    assert _as(pg, MCP, "SELECT access.pending_expire()") == [(0,)]
    # Not a connector: neither revoked by it nor stripped of anything.
    [(revoked_by, _pairing)] = _as(
        pg, None, "SELECT revoked_by, pairing_hash FROM access.session WHERE id = 'adm'"
    )
    assert revoked_by is None


def test_an_ended_connector_cannot_be_confirmed(pg: Any) -> None:
    _session(pg, "old", "2 hours")
    assert _as(pg, MCP, "SELECT access.pending_expire()") == [(1,)]
    [(answer,)] = _as(
        pg,
        None,
        "SELECT access.session_confirm('old', '123456', 'xomtra.Reader', 'u1', 'ha:u1')",
    )
    assert answer == "unknown"
    assert _row(pg, "old") == (True, "pending expired", None, "pending")


def test_concurrent_runs_end_each_connector_once(pg: Any) -> None:
    """Two MCP processes (or a restart) run it at the same moment: the counts add up to
    the connectors ended, and the first revocation time stays."""
    for i in range(30):
        _session(pg, f"old{i}", "2 hours")
    counts: list[int] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(4)

    def run() -> None:
        try:
            barrier.wait()
            [(n,)] = _as(pg, MCP, "SELECT access.pending_expire()")
            counts.append(n)
        except BaseException as err:
            errors.append(err)

    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors
    assert sorted(counts, reverse=True)[0] >= 1
    assert sum(counts) == 30
    assert _as(
        pg,
        None,
        "SELECT count(*) FROM access.session WHERE revoked_by = 'pending expired'"
        " AND pairing_hash IS NULL",
    ) == [(30,)]


def test_the_function_has_no_arguments_to_abuse(pg: Any) -> None:
    """The MCP role cannot point it at a session, an age or a reason of its choice."""
    [(args,)] = _as(
        pg,
        None,
        "SELECT pg_get_function_identity_arguments('access.pending_expire()'::regprocedure)",
    )
    assert args == ""
    assert _as(
        pg,
        None,
        "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace"
        " WHERE n.nspname = 'access' AND p.proname = 'pending_expire'",
    ) == [(1,)]
