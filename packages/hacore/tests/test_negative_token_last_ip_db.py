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


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "N296-2: the admin role has INSERT on the whole row of access.token (0001), so it "
        "can write last_ip and last_used_at into a token it issues: the address would "
        "then have a second writer besides verify_token. Fix in 0014: REVOKE INSERT ON "
        "access.token and GRANT INSERT on the issued columns only."
    ),
)
@pytest.mark.parametrize("column", ["last_ip", "last_used_at"])
def test_n296_2_the_admin_role_cannot_insert_a_used_token(pg: Any, column: str) -> None:
    """Only verify_token writes the last use; the admin role issues tokens unused."""
    psycopg2 = pytest.importorskip("psycopg2")
    value = "'203.0.113.9'" if column == "last_ip" else "now() - interval '1 day'"
    code = None
    try:
        _as(
            pg,
            GUI,
            f"INSERT INTO access.token (id, token_hash, owner, description, role, {column}) "
            f"VALUES ('forged-{column}', '\\x00', 'o', 'd', 'xomtra.Reader', {value})",
        )
    except psycopg2.Error as err:
        if err.pgcode != "42501":  # any other error is a broken test, not the finding
            raise RuntimeError(f"unexpected error {err.pgcode}") from err
        code = err.pgcode
    assert code == "42501"  # refused for missing privilege


def test_the_admin_role_still_issues_a_token(pg: Any) -> None:
    """Control for N296-2: the columns the GUI writes when it issues a token."""
    _as(
        pg,
        GUI,
        "INSERT INTO access.token (id, token_hash, owner, description, role, created_by, "
        "expires_at, user_principal) VALUES ('issued', '\\x01', 'o', 'd', 'xomtra.Reader', "
        "'ha:u1', now() + interval '1 day', 'ha:u1')",
    )
    assert _as(pg, None, "SELECT last_ip, last_used_at FROM access.token WHERE id = 'issued'") == [
        (None, None)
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


def test_the_writers_of_the_last_use_are_pinned(pg: Any) -> None:
    """Every writer of last_ip and last_used_at: no service role may UPDATE them; only
    the admin role may INSERT them (N296-2, to be removed by its fix); the only
    SECURITY DEFINER functions that write them are the two forms of verify_token. A new
    writer fails here. (The migration owner is the superuser that owns the schema.)"""
    updaters, inserters = set(), set()
    for role in (MCP, GUI, OPS, STRANGER, "public"):
        for column in ("last_ip", "last_used_at"):
            [(upd, ins)] = _as(
                pg,
                None,
                "SELECT has_column_privilege(%s, 'access.token', %s, 'UPDATE'),"
                " has_column_privilege(%s, 'access.token', %s, 'INSERT')",
                (role, column, role, column),
            )
            if upd:
                updaters.add((role, column))
            if ins:
                inserters.add((role, column))
    assert updaters == set()
    assert inserters == {(GUI, "last_ip"), (GUI, "last_used_at")}  # N296-2
    definers = {
        sig
        for (sig,) in _as(
            pg,
            None,
            "SELECT p.oid::regprocedure::text FROM pg_proc p"
            " JOIN pg_namespace n ON n.oid = p.pronamespace"
            " WHERE p.prosecdef AND n.nspname NOT IN ('pg_catalog', 'information_schema')"
            # UPDATE or INSERT INTO access.token, quoted or not, naming either column.
            ' AND p.prosrc ~* \'(update|insert\\s+into)\\s+"?access"?\\."?token"?[\\s(]\''
            " AND p.prosrc ~* '\"?(last_ip|last_used_at)\"?'",
        )
    }
    assert definers == {"access.verify_token(bytea)", "access.verify_token(bytea,inet)"}
