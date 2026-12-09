"""Independent negative tests of audit migration 0014 (ADR 126 O16; RM-043 PR 4a-3b,
xomtra#296): ``access.token.last_ip`` and ``access.verify_token(bytea, inet)``.

Written by another session than the change (ADR 104). What must hold: only the MCP
role runs the new form, and nobody but the function writes the address (not the
admin role, whose page shows it); an expired, revoked or unknown token records
nothing and touches no other token; the MCP role cannot hijack the function with an
overload of its own; the old form records no address.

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
ROLES = {"audit_user": "n296d_audit", "audit_admin_user": "n296d_admin", "ops_user": "n296d_ops"}
MCP, GUI, OPS = ROLES["audit_user"], ROLES["audit_admin_user"], ROLES["ops_user"]
STRANGER = "n296d_stranger"
VERIFY = "SELECT id FROM access.verify_token(%s, %s::inet)"

pytestmark = [pytest.mark.postgres, needs_pg]


@pytest.fixture
def pg() -> Iterator[Any]:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"n296d_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        for role in (*ROLES.values(), STRANGER):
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


def _token(connect: Any, expires: str = "1 day") -> bytes:
    digest = hashlib.sha256(uuid.uuid4().bytes).digest()
    _as(
        connect,
        None,
        "INSERT INTO access.token (id, token_hash, owner, description, role, user_principal,"
        " expires_at) VALUES (%s, %s, 'o', 'd', 'xomtra.Reader', NULL, now() + %s::interval)",
        (f"t{uuid.uuid4().hex[:8]}", digest, expires),
    )
    return digest


def _row(connect: Any, digest: bytes) -> tuple[Any, Any]:
    [(ip, used)] = _as(
        connect,
        None,
        "SELECT host(last_ip), last_used_at FROM access.token WHERE token_hash = %s",
        (digest,),
    )
    return ip, used


@pytest.mark.parametrize("role", [GUI, OPS, STRANGER])
def test_only_the_mcp_role_runs_the_new_form(pg: Any, role: str) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    digest = _token(pg)
    with pytest.raises(psycopg2.Error):
        _as(pg, role, VERIFY, (digest, "192.0.2.1"))
    assert _row(pg, digest) == (None, None)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE access.token SET last_ip = '203.0.113.9'",
        "UPDATE access.token SET last_used_at = now() - interval '1 year'",
    ],
)
def test_the_admin_role_cannot_write_the_address(pg: Any, sql: str) -> None:
    """The admin GUI shows the address; it must not be able to forge or wipe it."""
    psycopg2 = pytest.importorskip("psycopg2")
    _token(pg)
    with pytest.raises(psycopg2.Error):
        _as(pg, GUI, sql)
    assert _as(pg, None, "SELECT count(*) FROM access.token WHERE last_ip IS NOT NULL") == [(0,)]


def test_pin_the_admin_role_may_insert_a_token_with_an_address(pg: Any) -> None:
    """Pin (O296-3): the admin role issues tokens with INSERT on the whole row (0001), so
    it could write last_ip / last_used_at into a new token. The GUI never does; a forged
    value on a token nobody has used grants nothing."""
    _as(
        pg,
        GUI,
        "INSERT INTO access.token (id, token_hash, owner, description, role, last_ip) "
        "VALUES ('forged', '\\x00', 'o', 'd', 'xomtra.Reader', '203.0.113.9')",
    )
    assert _as(pg, None, "SELECT host(last_ip) FROM access.token WHERE id = 'forged'") == [
        ("203.0.113.9",)
    ]


def test_the_admin_role_reads_the_address(pg: Any) -> None:
    """Control: the listing of the page MCP tokens reads the column as the admin role."""
    digest = _token(pg)
    assert _as(pg, MCP, VERIFY, (digest, "192.0.2.7"))
    rows = _as(pg, GUI, "SELECT host(last_ip) FROM access.token WHERE token_hash = %s", (digest,))
    assert rows == [("192.0.2.7",)]


def test_an_expired_token_records_nothing(pg: Any) -> None:
    digest = _token(pg, "-1 minute")
    assert _as(pg, MCP, VERIFY, (digest, "192.0.2.1")) == []
    assert _row(pg, digest) == (None, None)


def test_a_token_revoked_after_use_keeps_its_last_address(pg: Any) -> None:
    digest = _token(pg)
    assert _as(pg, MCP, VERIFY, (digest, "192.0.2.1"))
    _as(pg, None, "UPDATE access.token SET revoked_at = now() WHERE token_hash = %s", (digest,))
    assert _as(pg, MCP, VERIFY, (digest, "203.0.113.50")) == []
    assert _row(pg, digest)[0] == "192.0.2.1"


def test_an_unknown_digest_touches_no_token(pg: Any) -> None:
    mine, other = _token(pg), _token(pg)
    assert _as(pg, MCP, VERIFY, (mine, "192.0.2.1"))
    before = _row(pg, mine), _row(pg, other)
    for probe in (hashlib.sha256(b"guess").digest(), b"", mine[:-1]):
        assert _as(pg, MCP, VERIFY, (probe, "203.0.113.50")) == []
    assert (_row(pg, mine), _row(pg, other)) == before
    assert before[1] == (None, None)


def test_the_old_form_records_no_address(pg: Any) -> None:
    digest = _token(pg)
    assert _as(pg, MCP, VERIFY, (digest, "192.0.2.1"))
    assert _as(pg, MCP, "SELECT id FROM access.verify_token(%s)", (digest,))
    assert _row(pg, digest)[0] == "192.0.2.1"


def test_a_network_is_stored_as_given_not_as_a_host(pg: Any) -> None:
    """Pin: the inet parameter takes a prefix too; the MCP server passes only a host
    (valid_ip), so nothing but host addresses reaches the column from it."""
    digest = _token(pg)
    assert _as(pg, MCP, VERIFY, (digest, "192.0.2.0/24"))
    [(text,)] = _as(
        pg, None, "SELECT last_ip::text FROM access.token WHERE token_hash = %s", (digest,)
    )
    assert text == "192.0.2.0/24"


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE FUNCTION access.verify_token(digest bytea, client_ip text) RETURNS SETOF "
        "access.token LANGUAGE sql AS 'SELECT * FROM access.token'",
        "CREATE OR REPLACE FUNCTION access.verify_token(digest bytea, client_ip inet) "
        "RETURNS SETOF text LANGUAGE sql AS 'SELECT 1::text'",
        "CREATE FUNCTION public.verify_token(digest bytea, client_ip inet) RETURNS SETOF "
        "text LANGUAGE sql AS 'SELECT 1::text'",
        "ALTER FUNCTION access.verify_token(bytea, inet) RESET search_path",
    ],
)
def test_the_mcp_role_cannot_replace_or_shadow_the_function(pg: Any, sql: str) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    with pytest.raises(psycopg2.Error):
        _as(pg, MCP, sql)


def test_the_new_form_is_owned_by_no_service_role(pg: Any) -> None:
    [(owner,)] = _as(
        pg,
        None,
        "SELECT pg_get_userbyid(p.proowner) FROM pg_proc p "
        "WHERE p.oid = 'access.verify_token(bytea, inet)'::regprocedure",
    )
    assert owner not in ROLES.values()
    privileges = {
        role: _as(
            pg,
            None,
            "SELECT has_function_privilege(%s, 'access.verify_token(bytea, inet)', 'EXECUTE')",
            (role,),
        )[0][0]
        for role in (MCP, GUI, OPS, STRANGER)
    }
    assert privileges == {MCP: True, GUI: False, OPS: False, STRANGER: False}
