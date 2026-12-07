"""Access list functions of the MCP server's role (audit migration 0006, ADR 098).

Like test_migrations.py these need ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser); each
test gets its own database.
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
ROLES = {"audit_user": "acc_audit", "audit_admin_user": "acc_audit_admin", "ops_user": "acc_ops"}
MCP, GUI = ROLES["audit_user"], ROLES["audit_admin_user"]
CONNECTOR_MIGRATION = 6

pytestmark = [pytest.mark.postgres, needs_pg]


@pytest.fixture
def pg() -> Iterator[tuple[Any, str]]:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"acc_{uuid.uuid4().hex[:12]}"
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

    try:
        yield connect, name
    finally:
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


def run(connect: Any, db: str, upto: int | None = None) -> list[str]:
    audit = mig.load("audit")
    if upto is not None:
        audit = mig.Component(audit.name, audit.migrations[:upto], audit.repeatable)
    params = mig.Params({**ROLES, "audit_db": db}, {"audit_retention_days": 90})
    with closing(connect()) as conn:
        return mig.migrate(
            conn, audit, params, lambda n: '"' + n.replace('"', '""') + '"', version="test"
        )


# Review of #268: every change names its caller. Fixtures make an admin through the
# setup link and change other roles as an active admin: the user itself, another Entra
# admin, else a Home Assistant admin.
SET_ROLE = (
    "SELECT access.set_entra_user_role(%s, %s, 'adm', CASE WHEN %s = 'xomtra.Admin' "
    "THEN 'setup:one-time-code' ELSE coalesce((SELECT principal FROM access.entra_user "
    "WHERE role = 'xomtra.Admin' AND is_active ORDER BY principal = %s DESC, principal "
    "LIMIT 1), (SELECT 'ha:' || ha_user_id FROM access.ha_user "
    "WHERE is_admin AND is_active ORDER BY 1 LIMIT 1)) END)"
)


def _role_args(p: str, role: str | None) -> tuple[str, str | None, str | None, str]:
    return (p, role, role, p)


def _as(connect: Any, role: str, sql: str, args: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(f"SET ROLE {role}")
        cur.execute(sql, args)
        return list(cur.fetchall()) if cur.description else []


def _role(connect: Any, principal: str) -> str | None:
    return _as(connect, GUI, "SELECT access.principal_role(%s)", (principal,))[0][0]


def _may(connect: Any, role: str, fn: str) -> bool:
    return bool(
        _as(connect, "postgres", "SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, fn))[0][
            0
        ]
    )


SEEN = "access.ha_user_seen(text, text, boolean)"
ENTRA_SEEN = "access.entra_user_seen(text, text, text, text)"
HA_CONNECTOR = "access.ha_user_seen_connector(text, text, boolean)"
ENTRA_CONNECTOR = "access.entra_user_seen_connector(text, text, text)"


def test_grants(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db)
    assert _may(connect, MCP, HA_CONNECTOR)
    assert _may(connect, MCP, ENTRA_CONNECTOR)
    assert not _may(connect, MCP, SEEN)
    assert not _may(connect, MCP, ENTRA_SEEN)
    assert _may(connect, GUI, SEEN)
    assert _may(connect, GUI, ENTRA_SEEN)
    assert not _may(connect, ROLES["ops_user"], HA_CONNECTOR)
    assert not _may(connect, ROLES["ops_user"], ENTRA_CONNECTOR)
    with pytest.raises(Exception, match="permission denied"):
        _as(connect, MCP, "SELECT access.ha_user_seen('u1', 'x', true)")
    # Nor directly on the tables.
    for table in ("access.ha_user", "access.entra_user"):
        for privilege in ("INSERT", "UPDATE", "DELETE", "SELECT"):
            (may,) = _as(
                connect,
                "postgres",
                "SELECT has_table_privilege(%s, %s, %s)",
                (MCP, table, privilege),
            )[0]
            assert not may, (table, privilege)
    with pytest.raises(Exception, match="permission denied"):
        _as(connect, MCP, "UPDATE access.ha_user SET is_admin = true")


def test_connector_records_a_new_user_with_the_admin_flag_of_ha(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db)
    _as(connect, MCP, "SELECT access.ha_user_seen_connector('a', 'Adam', true)")
    _as(connect, MCP, "SELECT access.ha_user_seen_connector('r', 'Rita', false)")
    assert _role(connect, "ha:a") == "xomtra.Admin"
    assert _role(connect, "ha:r") is None  # waits for a role from an admin


def test_connector_never_raises_the_admin_flag_or_reactivates(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db)
    _as(connect, GUI, "SELECT access.ha_user_seen('u1', 'Rita', false)")
    _as(connect, GUI, "UPDATE access.ha_user SET role = 'xomtra.Reader' WHERE ha_user_id = 'u1'")
    assert _role(connect, "ha:u1") == "xomtra.Reader"
    assert _as(connect, MCP, "SELECT access.ha_user_seen_connector('u1', 'Rita 2', true)") == [
        ("xomtra.Reader",)
    ]
    assert _role(connect, "ha:u1") == "xomtra.Reader"
    _as(
        connect,
        GUI,
        """SELECT access.ha_directory_sync('[{"id":"u1","is_active":false,"is_admin":false}]')""",
    )
    assert _role(connect, "ha:u1") is None
    for admin in ("true", "false"):
        assert _as(
            connect, MCP, f"SELECT access.ha_user_seen_connector('u1', 'Rita', {admin})"
        ) == [(None,)]  # an inactive user gets no role
    assert _role(connect, "ha:u1") is None
    (row,) = _as(connect, GUI, "SELECT name, is_admin, is_active FROM access.ha_user")
    assert row == ("Rita", False, False)
    # The admin GUI's own sign-in still records HA's state.
    _as(connect, GUI, "SELECT access.ha_user_seen('u1', 'Rita', false)")
    assert _role(connect, "ha:u1") == "xomtra.Reader"


def test_connector_lowers_the_admin_flag(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db)
    _as(connect, GUI, "SELECT access.ha_user_seen('a', 'Adam', true)")
    assert _role(connect, "ha:a") == "xomtra.Admin"
    _as(connect, MCP, "SELECT access.ha_user_seen_connector('a', 'Adam', false)")
    assert _role(connect, "ha:a") is None


def test_entra_first_role_only_from_the_admin_gui(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db)
    seen = "SELECT access.entra_user_seen_connector(%s, %s, %s)"
    assert _as(connect, MCP, seen, ("entra:t:a", "A", "a")) == [(None,)]
    assert _role(connect, "entra:t:a") is None
    # ADR 126 A2 (migration 0010): the admin GUI's sign-in takes no app role over either.
    gui = "SELECT access.entra_user_seen(%s, %s, %s, %s)"
    assert _as(connect, GUI, gui, ("entra:t:a", "A", "a", "xomtra.Admin")) == [(None,)]
    assert _as(connect, MCP, seen, ("entra:t:a", "A", "a")) == [(None,)]
    set_role = SET_ROLE
    assert _as(connect, GUI, set_role, _role_args("entra:t:a", "xomtra.Admin")) == [("ok",)]
    assert _as(connect, GUI, gui, ("entra:t:a", "A", "a", "xomtra.Reader")) == [("xomtra.Admin",)]
    assert _as(connect, MCP, seen, ("entra:t:a", "A", "a")) == [("xomtra.Admin",)]
    # A role an admin removed stays removed.
    _as(connect, GUI, gui, ("entra:t:b", "B", "b", None))
    _as(connect, GUI, set_role, _role_args("entra:t:b", "xomtra.Reader"))
    _as(connect, GUI, set_role, _role_args("entra:t:b", None))
    assert _as(connect, GUI, gui, ("entra:t:b", "B", "b", "xomtra.Admin")) == [(None,)]
    # A connector row whose role an admin set before the first admin GUI sign-in keeps it.
    _as(connect, MCP, seen, ("entra:t:d", "D", "d"))
    _as(connect, GUI, set_role, _role_args("entra:t:d", "xomtra.Reader"))
    assert _as(connect, GUI, gui, ("entra:t:d", "D", "d", "xomtra.Admin")) == [("xomtra.Reader",)]


def test_upgrade_from_the_previous_schema_keeps_users(pg: tuple[Any, str]) -> None:
    """N-1 -> N (ADR 101): the access list survives and the grants move."""
    connect, db = pg
    run(connect, db, upto=CONNECTOR_MIGRATION - 1)
    assert _may(connect, MCP, SEEN)
    _as(connect, GUI, "SELECT access.ha_user_seen('a', 'Adam', true)")
    _as(connect, GUI, "SELECT access.ha_user_seen('r', 'Rita', false)")
    _as(connect, GUI, "UPDATE access.ha_user SET role = 'xomtra.Reader' WHERE ha_user_id = 'r'")
    _as(connect, GUI, "SELECT access.entra_user_seen('entra:t:e', 'E', 'e', 'xomtra.Reader')")
    before = {p: _role(connect, p) for p in ("ha:a", "ha:r", "entra:t:e")}
    assert run(connect, db) == [
        m.label for m in mig.load("audit").migrations[CONNECTOR_MIGRATION - 1 :]
    ]
    assert {p: _role(connect, p) for p in before} == before
    assert not _may(connect, MCP, SEEN)
    assert _may(connect, MCP, HA_CONNECTOR)
    assert run(connect, db) == []
