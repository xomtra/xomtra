"""Migration 0014 (ADR 126 O16; RM-043 PR 4a-3b): the MCP server records the client
address of a personal token's last use; a use from another address is recorded at once.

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
ROLES = {"audit_user": "lip_audit", "audit_admin_user": "lip_admin", "ops_user": "lip_ops"}
MCP, GUI = ROLES["audit_user"], ROLES["audit_admin_user"]
VERIFY = "SELECT id, effective_role FROM access.verify_token(%s, %s::inet)"

pytestmark = [pytest.mark.postgres, needs_pg]


@pytest.fixture
def pg() -> Iterator[Any]:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"lip_{uuid.uuid4().hex[:12]}"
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


def _token(connect: Any, seed: str = "s") -> bytes:
    digest = hashlib.sha256(seed.encode()).digest()
    _as(
        connect,
        GUI,
        "INSERT INTO access.token (id, token_hash, owner, description, role, user_principal,"
        " expires_at) VALUES (%s, %s, 'o', 'd', 'xomtra.Reader', NULL, now() + interval '1 day')",
        (f"t{uuid.uuid4().hex[:8]}", digest),
    )
    return digest


def _last(connect: Any, digest: bytes) -> tuple[Any, Any]:
    [(ip, used)] = _as(
        connect,
        None,
        "SELECT host(last_ip), last_used_at FROM access.token WHERE token_hash = %s",
        (digest,),
    )
    return ip, used


def test_the_last_address_is_recorded_and_kept_without_one(pg: Any) -> None:
    digest = _token(pg)
    assert _as(pg, MCP, VERIFY, (digest, "192.0.2.10"))
    assert _last(pg, digest)[0] == "192.0.2.10"
    # No address (no request): the last one stays.
    assert _as(pg, MCP, VERIFY, (digest, None))
    assert _last(pg, digest)[0] == "192.0.2.10"
    assert _as(pg, MCP, VERIFY, (digest, "2001:db8::1"))
    assert _last(pg, digest)[0] == "2001:db8::1"


def test_another_address_updates_the_time_at_once(pg: Any) -> None:
    digest = _token(pg)
    _as(pg, MCP, VERIFY, (digest, "192.0.2.10"))
    _as(pg, None, "UPDATE access.token SET last_used_at = now() - interval '2 minutes'")
    before = _last(pg, digest)[1]
    _as(pg, MCP, VERIFY, (digest, "192.0.2.10"))
    assert _last(pg, digest)[1] == before  # same address: within five minutes, unchanged
    _as(pg, MCP, VERIFY, (digest, "198.51.100.7"))
    assert _last(pg, digest)[1] > before


def test_a_revoked_token_records_nothing(pg: Any) -> None:
    digest = _token(pg)
    _as(pg, None, "UPDATE access.token SET revoked_at = now()")
    assert _as(pg, MCP, VERIFY, (digest, "192.0.2.10")) == []
    assert _last(pg, digest)[0] is None


def test_the_old_form_still_verifies(pg: Any) -> None:
    """An older MCP server during a rolling upgrade calls the one-argument form."""
    digest = _token(pg)
    assert _as(pg, MCP, "SELECT id FROM access.verify_token(%s)", (digest,))


def test_the_mcp_role_cannot_write_the_address_itself(pg: Any) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    digest = _token(pg)
    with pytest.raises(psycopg2.Error):
        _as(
            pg,
            MCP,
            "UPDATE access.token SET last_ip = '192.0.2.1' WHERE token_hash = %s",
            (digest,),
        )
    with pytest.raises(psycopg2.Error):
        _as(pg, MCP, "SELECT last_ip FROM access.token")


def test_the_new_form_is_definer_with_a_pinned_search_path(pg: Any) -> None:
    [(definer, config, public)] = _as(
        pg,
        None,
        "SELECT p.prosecdef, p.proconfig, has_function_privilege('public', p.oid, 'EXECUTE')"
        " FROM pg_proc p WHERE p.oid = 'access.verify_token(bytea, inet)'::regprocedure",
    )
    assert definer
    assert config == ["search_path=pg_catalog, pg_temp"]
    assert not public
