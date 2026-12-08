"""Migration 0013 (ADR 126 C, E; RM-043 PR 4a-1): the MCP server records a connector
pending, without a role, with its callback and the hash of its pairing code; the old
form of access.session_touch never creates a confirmed connector any more.

Like test_migrations.py these need ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser).
"""

from __future__ import annotations

import hashlib
import os
import uuid
from collections.abc import Iterator
from contextlib import closing
from typing import Any

import pytest

from hacore import migrations as mig

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
needs_pg = pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")
ROLES = {"audit_user": "pend_audit", "audit_admin_user": "pend_admin", "ops_user": "pend_ops"}
MCP, GUI, OPS = ROLES["audit_user"], ROLES["audit_admin_user"], ROLES["ops_user"]
ADMIN, READER = "xomtra.Admin", "xomtra.Reader"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
TOUCH = "SELECT id, idp, subject FROM access.session_touch(%s, 'ha', %s, 'x', 30, %s, %s)"

pytestmark = [pytest.mark.postgres, needs_pg]


@pytest.fixture
def pg() -> Iterator[Any]:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"pend_{uuid.uuid4().hex[:12]}"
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


def code_hash(sid: str, code: str) -> str:
    return hashlib.sha256(f"{sid}:{code}".encode()).hexdigest()


def _users(connect: Any) -> None:
    _as(connect, None, "SELECT access.ha_user_seen('u1', 'Jana', true)")
    _as(connect, None, "SELECT access.ha_user_seen('u2', 'Petr', false)")
    _as(connect, None, "UPDATE access.ha_user SET role = %s WHERE ha_user_id = 'u2'", (READER,))
    _as(connect, None, "UPDATE access.ha_user SET directory_at = now()")
    _as(connect, None, "UPDATE access.ha_directory SET listed_at = now()")


def _state(connect: Any, sid: str) -> tuple[Any, ...]:
    return tuple(
        _as(
            connect,
            None,
            "SELECT state, role, callback, pairing_hash FROM access.session WHERE id = %s",
            (sid,),
        )[0]
    )


def test_a_new_connector_is_pending_with_its_callback(pg: Any) -> None:
    _users(pg)
    _as(pg, MCP, TOUCH, ("s1", "u2", CALLBACK, code_hash("s1", "123456")))
    assert _state(pg, "s1") == ("pending", None, CALLBACK, code_hash("s1", "123456"))
    (row,) = _as(pg, MCP, "SELECT effective_role, state FROM access.connector_access('s1')")
    assert row == (None, "pending")
    # A second touch (a refresh) changes neither the callback, the code nor the state.
    _as(pg, MCP, TOUCH, ("s1", "u2", "https://grok.com/cb", code_hash("s1", "654321")))
    assert _state(pg, "s1") == ("pending", None, CALLBACK, code_hash("s1", "123456"))
    # Confirmed in the admin GUI with the code: the owner's role.
    assert _as(
        pg,
        GUI,
        "SELECT access.session_confirm('s1', '123456', %s, 'Petr', 'ha:u2')",
        (READER,),
    ) == [("ok",)]
    (row,) = _as(pg, MCP, "SELECT effective_role, state FROM access.connector_access('s1')")
    assert row == (READER, "confirmed")


@pytest.mark.parametrize(
    ("callback", "pairing"),
    [
        (None, code_hash("s", "123456")),
        ("http://claude.ai/cb", code_hash("s", "123456")),
        ("http://localhost/cb", code_hash("s", "123456")),
        ("myapp://cb", code_hash("s", "123456")),
        ("https://user@claude.ai/cb", code_hash("s", "123456")),
        (CALLBACK, None),
        (CALLBACK, "123456"),
        (CALLBACK, code_hash("s", "123456").upper()),
        (CALLBACK, code_hash("s", "123456") + "0"),
    ],
)
def test_no_connector_without_a_callback_or_code_hash(
    pg: Any, callback: str | None, pairing: str | None
) -> None:
    _users(pg)
    psycopg2 = pytest.importorskip("psycopg2")
    with pytest.raises(psycopg2.errors.CheckViolation):
        _as(pg, MCP, TOUCH, ("s", "u2", callback, pairing))
    assert _as(pg, None, "SELECT count(*) FROM access.session")[0][0] == 0


def test_the_old_form_never_creates_a_confirmed_connector(pg: Any) -> None:
    _users(pg)
    _as(pg, MCP, "SELECT * FROM access.session_touch('old', 'ha', 'u1', 'x', 30)")
    assert _state(pg, "old") == ("pending", None, None, None)
    (row,) = _as(pg, MCP, "SELECT effective_role FROM access.connector_access('old')")
    assert row == (None,)
    # Never confirmable: no callback, no code.
    assert _as(
        pg, GUI, "SELECT access.session_confirm('old', '123456', %s, 'J', 'ha:u1')", (ADMIN,)
    ) != [("ok",)]


@pytest.mark.parametrize("role", [GUI, OPS])
def test_only_the_mcp_role_records_connectors(pg: Any, role: str) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    for sql, args in (
        (TOUCH, ("s", "u2", CALLBACK, code_hash("s", "123456"))),
        ("SELECT * FROM access.connector_access('s')", ()),
    ):
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            _as(pg, role, sql, args)
