"""Negative tests: what the MCP server's database role can do to the access list (#205).

Written by a session other than the author of the change (ADR 103/104). The MCP server's
role (``audit_user``) is assumed to be in other hands: whatever it calls with whatever
arguments, the role xomtra gives an existing user (``access.principal_role``) and the
effective role of a personal token (``access.verify_token``) must not go up, a
deactivated user must stay deactivated, and no other path (function or table privilege)
may reach the admin flag, the activity or the roles.

Like test_migrations.py these need ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser); each
test gets its own database.
"""

from __future__ import annotations

import hashlib
import os
import re
import uuid
from collections.abc import Iterator
from contextlib import closing
from typing import Any

import pytest

from hacore import migrations as mig

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
needs_pg = pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")
ROLES = {"audit_user": "neg_audit", "audit_admin_user": "neg_audit_admin", "ops_user": "neg_ops"}
MCP, GUI, OPS = ROLES["audit_user"], ROLES["audit_admin_user"], ROLES["ops_user"]
# The migration of #205; renumbered together with the file if another PR takes 0006.
CONNECTOR_MIGRATION = next(
    i + 1 for i, m in enumerate(mig.load("audit").migrations) if "connector_user_seen" in m.label
)

pytestmark = [pytest.mark.postgres, needs_pg]

# Everything the MCP server's role may execute in the audit database (schema.name).
MCP_FUNCTIONS = {
    "access.ha_user_seen_connector",
    "access.entra_user_seen_connector",
    "access.session_touch",
    "access.session_check",
    # ADR 126 C (RM-043 PR 2): session_check with the effective role.
    "access.session_access",
    # ADR 126 C (RM-043 PR 4a): session_access plus the state of the connector.
    "access.connector_access",
    "access.verify_token",
    "access.role_grants",
    # ADR 126 E (RM-043 PR 4b-2, migration 0015): only revokes connectors pending longer
    # than an hour and drops pairing hashes of revoked ones; sets no role or activity.
    "access.pending_expire",
    # Deletes only audit rows older than AUDIT_RETENTION_DAYS (R_audit_retention.sql,
    # ADR 040); the MCP server runs it daily. Not part of #205.
    "audit.purge_expired",
    "guidance.active_set",
    # ADR 131 (migration 0016): the active profile with its version; reads only.
    "guidance.active_profile",
    "setup.ha_status",
    "setup.time_zone",
}
SCHEMAS = ("access", "audit", "setup", "analysis", "guidance", "news", "public")


@pytest.fixture
def pg() -> Iterator[tuple[Any, str]]:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"neg_{uuid.uuid4().hex[:12]}"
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


def _as(connect: Any, role: str | None, sql: str, args: tuple[Any, ...] = ()) -> list[Any]:
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        if role:
            cur.execute(f"SET ROLE {role}")
        cur.execute(sql, args)
        return list(cur.fetchall()) if cur.description else []


def _try(connect: Any, role: str, sql: str, args: tuple[Any, ...] = ()) -> bool:
    """True if the statement went through as ``role``, False if Postgres refused it for
    lack of privilege (SQLSTATE 42501). Any other error (a typo, a missing function)
    fails the test instead of counting as a refusal."""
    psycopg2 = pytest.importorskip("psycopg2")
    try:
        _as(connect, role, sql, args)
    except psycopg2.Error as err:
        if err.pgcode == "42501":
            return False
        raise
    return True


TOKENS = {  # token -> (user_principal, cap)
    "tok-reader": ("ha:r", "xomtra.Admin"),
    "tok-none": ("ha:n", "xomtra.Admin"),
    "tok-off": ("ha:off", "xomtra.Admin"),
    "tok-entra": ("entra:t:r", "xomtra.Admin"),
    "tok-entra-off": ("entra:t:off", "xomtra.Admin"),
}
PRINCIPALS = (
    "ha:a",
    "ha:r",
    "ha:n",
    "ha:off",
    "entra:t:a",
    "entra:t:r",
    "entra:t:off",
    "entra:t:x",
)


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def _seed(connect: Any) -> None:
    """Users in every state the admin GUI can leave them in, and their tokens."""
    gui = lambda sql, args=(): _as(connect, GUI, sql, args)  # noqa: E731
    gui("SELECT access.ha_user_seen('a', 'Adam', true)")
    gui("SELECT access.ha_user_seen('r', 'Rita', false)")
    gui("SELECT access.ha_user_seen('n', 'Nora', false)")
    gui("SELECT access.ha_user_seen('off', 'Otto', false)")
    gui("UPDATE access.ha_user SET role = 'xomtra.Reader' WHERE ha_user_id IN ('r', 'off')")
    gui(
        "SELECT access.ha_directory_sync(%s::jsonb)",
        (
            '[{"id":"a","is_active":true,"is_admin":true},'
            '{"id":"r","is_active":true,"is_admin":false},'
            '{"id":"n","is_active":true,"is_admin":false},'
            '{"id":"off","is_active":false,"is_admin":false}]',
        ),
    )
    seen = "SELECT access.entra_user_seen(%s, %s, %s, %s)"

    # ADR 126 A2 (migration 0010): no first role from the app role, and the admin GUI's
    # role changes roles only through access.set_entra_user_role (not in older schemas
    # this fixture also seeds): set here as the owner of the schema.
    def set_role(p: str, role: str | None) -> None:
        _as(
            connect,
            None,
            "UPDATE access.entra_user SET role = %s, changed_at = now(), changed_by = 'adm' "
            "WHERE principal = %s",
            (role, p),
        )

    for p, role in (
        ("entra:t:a", "xomtra.Admin"),
        ("entra:t:r", "xomtra.Reader"),
        ("entra:t:off", "xomtra.Admin"),
        ("entra:t:x", "xomtra.Admin"),
    ):
        gui(seen, (p, p[-1].upper(), p[-1], None))
        set_role(p, role)
    _as(
        connect,
        None,
        "UPDATE access.entra_user SET is_active = false, changed_at = now(), changed_by = 'adm' "
        "WHERE principal = 'entra:t:off'",
    )
    set_role("entra:t:x", None)
    for i, (tok, (who, cap)) in enumerate(TOKENS.items()):
        gui(
            "INSERT INTO access.token (id, token_hash, owner, description, role, user_principal) "
            "VALUES (%s, %s, %s, 'neg', %s, %s)",
            (f"t{i}", _digest(tok), who, cap, who),
        )


def _state(connect: Any) -> dict[str, Any]:
    roles = {
        p: _as(connect, GUI, "SELECT access.principal_role(%s)", (p,))[0][0] for p in PRINCIPALS
    }
    tokens = {
        t: [
            r[0]
            for r in _as(
                connect, MCP, "SELECT effective_role FROM access.verify_token(%s)", (_digest(t),)
            )
        ]
        for t in TOKENS
    }
    flags = _as(
        connect,
        None,
        "SELECT ha_user_id, is_admin, is_active, role, changed_at, changed_by "
        "FROM access.ha_user ORDER BY 1",
    )
    entra = _as(
        connect,
        None,
        "SELECT principal, role, is_active, changed_at, changed_by FROM access.entra_user "
        "ORDER BY 1",
    )
    return {"roles": roles, "tokens": tokens, "ha": flags, "entra": entra}


def _everything_the_connector_may_call(connect: Any) -> None:
    """Every function the MCP role may call, with arguments chosen to raise privileges."""
    for uid in ("a", "r", "n", "off"):
        for admin in (True, None):
            _as(connect, MCP, "SELECT access.ha_user_seen_connector(%s, %s, %s)", (uid, "Z", admin))
    for p in ("entra:t:a", "entra:t:r", "entra:t:off", "entra:t:x"):
        _as(connect, MCP, "SELECT access.entra_user_seen_connector(%s, 'Z', 'z')", (p,))
    for uid in ("r", "n", "off"):
        _as(
            connect,
            MCP,
            "SELECT * FROM access.session_touch(%s, 'ha', %s, 'Z', 365)",
            (f"sid-{uid}", uid),
        )
        _as(connect, MCP, "SELECT * FROM access.session_check(%s)", (f"sid-{uid}",))
    _as(connect, MCP, "SELECT * FROM access.verify_token(%s)", (_digest("no-such"),))
    _as(connect, MCP, "SELECT * FROM access.role_grants()")
    _as(connect, MCP, "SELECT audit.purge_expired()")
    # Read-only functions (no arguments): called so that a side effect would show.
    _as(connect, MCP, "SELECT * FROM guidance.active_set()")
    _as(connect, MCP, "SELECT * FROM guidance.active_profile()")
    _as(connect, MCP, "SELECT * FROM setup.ha_status()")
    _as(connect, MCP, "SELECT * FROM setup.time_zone()")


def test_connector_role_cannot_raise_any_existing_user_or_token(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db)
    _seed(connect)
    before = _state(connect)
    assert before["roles"] == {
        "ha:a": "xomtra.Admin",
        "ha:r": "xomtra.Reader",
        "ha:n": None,
        "ha:off": None,
        "entra:t:a": "xomtra.Admin",
        "entra:t:r": "xomtra.Reader",
        "entra:t:off": None,
        "entra:t:x": None,
    }
    assert before["tokens"]["tok-reader"] == ["xomtra.Reader"]
    _everything_the_connector_may_call(connect)
    after = _state(connect)
    # Only allowed change: the admin flag of 'a' went down (admin=None/False above).
    assert after["roles"].pop("ha:a") is None
    before["roles"].pop("ha:a")
    assert after["roles"] == before["roles"]
    assert after["tokens"] == before["tokens"]
    # Every column of every row unchanged, except the admin flag of 'a' (lowered).
    lowered = [(r[0], False if r[0] == "a" else r[1], *r[2:]) for r in before["ha"]]
    assert after["ha"] == lowered
    assert after["entra"] == before["entra"]


def test_connector_role_cannot_reactivate_deactivated_users(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db)
    _seed(connect)
    for _ in range(3):
        _as(connect, MCP, "SELECT access.ha_user_seen_connector('off', 'Otto', true)")
        _as(connect, MCP, "SELECT access.entra_user_seen_connector('entra:t:off', 'O', 'o')")
    assert _as(connect, None, "SELECT is_active FROM access.ha_user WHERE ha_user_id = 'off'") == [
        (False,)
    ]
    assert _as(
        connect, None, "SELECT is_active FROM access.entra_user WHERE principal = 'entra:t:off'"
    ) == [(False,)]
    assert _as(
        connect, MCP, "SELECT access.entra_user_seen_connector('entra:t:off', 'O', 'o')"
    ) == [(None,)]


def test_connector_role_gets_no_function_that_sets_admin_activity_or_role(
    pg: tuple[Any, str],
) -> None:
    connect, db = pg
    run(connect, db)
    rows = _as(
        connect,
        None,
        "SELECT n.nspname || '.' || p.proname, p.prosecdef, "
        "has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "has_function_privilege('public', p.oid, 'EXECUTE') "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = ANY(%s)",
        (MCP, list(SCHEMAS)),
    )
    callable_by_mcp = {name for name, _definer, mcp, _pub in rows if mcp}
    assert callable_by_mcp == MCP_FUNCTIONS
    # No SECURITY DEFINER function is open to PUBLIC (a new one would reach every role).
    assert not [name for name, definer, _mcp, pub in rows if definer and pub]
    assert not _try(connect, MCP, "SELECT access.ha_user_seen('n', 'N', true)")
    assert not _try(
        connect, MCP, "SELECT access.entra_user_seen('entra:t:new', 'N', 'n', 'xomtra.Admin')"
    )
    assert not _try(
        connect,
        MCP,
        """SELECT access.ha_directory_sync('[{"id":"n","is_active":true,"is_admin":true}]')""",
    )
    assert not _try(connect, MCP, "SELECT access.principal_role('ha:n')")


def test_connector_role_has_no_table_privileges_on_the_access_list(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db)
    rows = _as(
        connect,
        None,
        "SELECT n.nspname || '.' || c.relname, priv FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES',"
        "'TRIGGER']) AS priv "
        "WHERE n.nspname = ANY(%s) AND c.relkind IN ('r', 'v', 'm', 'p') "
        "AND has_table_privilege(%s, c.oid, priv)",
        (list(SCHEMAS), MCP),
    )
    assert sorted(rows) == [("audit.tool_call", "INSERT")]
    # Column privileges too (GRANT UPDATE (col) is not a table privilege).
    cols = _as(
        connect,
        None,
        "SELECT c.relname, a.attname, priv FROM pg_attribute a "
        "JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
        "CROSS JOIN unnest(ARRAY['INSERT','UPDATE']) AS priv "
        "WHERE n.nspname = 'access' AND a.attnum > 0 AND NOT a.attisdropped "
        "AND has_column_privilege(%s, c.oid, a.attnum, priv)",
        (MCP,),
    )
    assert cols == []
    # No role attribute that reaches other roles or bypasses privileges.
    assert _as(
        connect,
        None,
        "SELECT rolsuper, rolcreaterole, rolcreatedb, rolbypassrls, rolreplication "
        "FROM pg_roles WHERE rolname = %s",
        (MCP,),
    ) == [(False, False, False, False, False)]
    # Not a member of another role, owner of nothing.
    assert (
        _as(
            connect,
            None,
            "SELECT n.nspname FROM pg_namespace n WHERE n.nspowner = (SELECT oid FROM pg_roles "
            "WHERE rolname = %s) OR has_schema_privilege(%s, n.oid, 'CREATE') "
            "UNION SELECT p.proname FROM pg_proc p WHERE p.proowner = (SELECT oid FROM pg_roles "
            "WHERE rolname = %s)",
            (MCP, MCP, MCP),
        )
        == []
    )
    assert _as(
        connect, None, "SELECT has_database_privilege(%s, current_database(), 'CREATE')", (MCP,)
    ) == [(False,)]
    assert (
        _as(
            connect,
            None,
            "SELECT r.rolname FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.roleid "
            "JOIN pg_roles u ON u.oid = m.member WHERE u.rolname = %s",
            (MCP,),
        )
        == []
    )
    assert _as(
        connect,
        None,
        "SELECT count(*) FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner "
        "WHERE r.rolname = %s",
        (MCP,),
    ) == [(0,)]
    for sql in (
        "UPDATE access.ha_user SET is_admin = true",
        "UPDATE access.ha_user SET is_active = true",
        "UPDATE access.entra_user SET role = 'xomtra.Admin'",
        "INSERT INTO access.ha_user (ha_user_id, name, is_admin) VALUES ('z', 'z', true)",
        "UPDATE access.token SET role = 'xomtra.Admin'",
        "UPDATE access.session SET kind = 'admin'",
        "INSERT INTO access.session (id, idp, subject, expires_at, kind) "
        "VALUES ('z', 'ha', 'a', now() + interval '1 day', 'admin')",
    ):
        assert not _try(connect, MCP, sql), sql


def test_connector_functions_are_hardened(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db)
    rows = _as(
        connect,
        None,
        "SELECT p.proname, p.prosecdef, p.proconfig, r.rolname FROM pg_proc p "
        "JOIN pg_namespace n ON n.oid = p.pronamespace JOIN pg_roles r ON r.oid = p.proowner "
        "WHERE n.nspname = 'access' AND p.proname LIKE '%%_seen_connector'",
    )
    assert len(rows) == 2
    for _name, definer, config, owner in rows:
        assert definer
        assert config == ["search_path=pg_catalog, pg_temp"]
        assert owner == "postgres"


def test_connector_cannot_create_an_admin_gui_session(pg: tuple[Any, str]) -> None:
    """session_touch() records connector sessions only; the admin GUI reads kind 'admin'."""
    connect, db = pg
    run(connect, db)
    _seed(connect)
    _as(connect, MCP, "SELECT * FROM access.session_touch('chosen-id', 'ha', 'a', 'Adam', 365)")
    assert _as(connect, None, "SELECT kind FROM access.session WHERE id = 'chosen-id'") == [
        ("connector",)
    ]
    # An existing admin GUI session keeps its kind and end when the connector touches its id.
    _as(
        connect,
        GUI,
        "INSERT INTO access.session (id, idp, subject, expires_at, kind) "
        "VALUES ('gui-1', 'ha', 'r', now() + interval '1 hour', 'admin')",
    )
    (ends,) = _as(connect, None, "SELECT expires_at FROM access.session WHERE id = 'gui-1'")
    _as(connect, MCP, "SELECT * FROM access.session_touch('gui-1', 'ha', 'a', 'Adam', 365)")
    assert _as(
        connect, None, "SELECT kind, subject, expires_at FROM access.session WHERE id = 'gui-1'"
    ) == [("admin", "r", ends[0])]
    assert _as(connect, MCP, "SELECT * FROM access.session_check('gui-1')") == []


def test_entra_user_first_seen_by_the_connector_has_no_role(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db)
    _as(connect, MCP, "SELECT access.entra_user_seen_connector('entra:t:new', 'N', 'n')")
    assert _as(connect, None, "SELECT role, is_active, changed_at FROM access.entra_user") == [
        (None, True, None)
    ]
    assert _as(connect, GUI, "SELECT access.principal_role('entra:t:new')") == [(None,)]
    # No overload of the connector function takes a role.
    assert _as(
        connect,
        None,
        "SELECT pg_get_function_identity_arguments(p.oid) FROM pg_proc p "
        "JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'access' AND p.proname = 'entra_user_seen_connector'",
    ) == [("p text, user_name text, user_login text",)]


def test_new_ha_row_from_the_connector_is_corrected_by_the_admin_gui(pg: tuple[Any, str]) -> None:
    """The admin GUI's sign-in and HA's user directory overwrite the admin flag of a row
    the connector recorded; a personal token or an admin GUI session only exist after
    that sign-in."""
    connect, db = pg
    run(connect, db)
    _as(connect, MCP, "SELECT access.ha_user_seen_connector('new', 'N', true)")
    _as(connect, GUI, "SELECT access.ha_user_seen('new', 'N', false)")
    assert _as(connect, GUI, "SELECT access.principal_role('ha:new')") == [(None,)]
    _as(connect, MCP, "SELECT access.ha_user_seen_connector('ghost', 'G', true)")
    _as(
        connect,
        GUI,
        """SELECT access.ha_directory_sync('[{"id":"new","is_active":true,"is_admin":false}]')""",
    )
    assert _as(connect, GUI, "SELECT access.principal_role('ha:ghost')") == [(None,)]


@pytest.mark.xfail(
    strict=True,
    reason="ADR 119 (proposal): the admin role of principal_role comes only from the "
    "admin GUI and HA's user directory; today a row the connector records gives Admin",
)
def test_connector_alone_never_makes_an_admin_of_principal_role(pg: tuple[Any, str]) -> None:
    """Enforced by the database, whatever order the admin GUI keeps: a row only the
    connector wrote (new, admin flag true) gives no Admin role to the admin GUI or to
    personal tokens; the connector's own sessions still see HA's admin flag."""
    connect, db = pg
    run(connect, db)
    _as(connect, MCP, "SELECT access.ha_user_seen_connector('new', 'N', true)")
    _as(connect, MCP, "SELECT * FROM access.session_touch('sid-new', 'ha', 'new', 'N', 30)")
    (row,) = _as(connect, MCP, "SELECT is_admin FROM access.session_check('sid-new')")
    assert row == (True,)  # the connector keeps working for HA administrators
    assert _as(connect, GUI, "SELECT access.principal_role('ha:new')") != [("xomtra.Admin",)]
    _as(
        connect,
        GUI,
        "INSERT INTO access.token (id, token_hash, owner, description, role, user_principal) "
        "VALUES ('tn', %s, 'ha:new', 'neg', 'xomtra.Admin', 'ha:new')",
        (_digest("tok-new"),),
    )
    assert _as(
        connect, MCP, "SELECT effective_role FROM access.verify_token(%s)", (_digest("tok-new"),)
    ) != [("xomtra.Admin",)]
    # The admin GUI's sign-in of an HA administrator gives the role.
    _as(connect, GUI, "SELECT access.ha_user_seen('new', 'N', true)")
    assert _as(connect, GUI, "SELECT access.principal_role('ha:new')") == [("xomtra.Admin",)]


def test_upgrade_n_minus_1_keeps_states_and_takes_the_old_functions_away(
    pg: tuple[Any, str],
) -> None:
    """N-1 -> N (ADR 101) with users in every state and their tokens."""
    connect, db = pg
    run(connect, db, upto=CONNECTOR_MIGRATION - 1)
    assert _as(
        connect,
        None,
        "SELECT has_function_privilege(%s, 'access.ha_user_seen(text, text, boolean)', 'EXECUTE')",
        (MCP,),
    ) == [(True,)]
    _seed(connect)
    before = _state(connect)
    assert run(connect, db) == [
        m.label for m in mig.load("audit").migrations[CONNECTOR_MIGRATION - 1 :]
    ]
    assert _state(connect) == before
    assert not _try(connect, MCP, "SELECT access.ha_user_seen('off', 'Otto', true)")
    assert not _try(
        connect, MCP, "SELECT access.entra_user_seen('entra:t:x', 'X', 'x', 'xomtra.Admin')"
    )
    _everything_the_connector_may_call(connect)
    after = _state(connect)
    after["roles"].pop("ha:a")
    before["roles"].pop("ha:a")
    assert after["roles"] == before["roles"]
    assert after["tokens"] == before["tokens"]
    # The admin GUI keeps its functions after the upgrade.
    assert _try(connect, GUI, "SELECT access.ha_user_seen('n', 'Nora', false)")
    assert _try(connect, GUI, "SELECT access.entra_user_seen('entra:t:r', 'R', 'r', NULL)")
    assert run(connect, db) == []


def test_installations_create_the_database_roles_without_attributes() -> None:
    """The roles of a real installation (compose: ensure-databases.sh) get LOGIN and a
    password only; no migration changes role attributes."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    script = (root / "deploy/compose/postgres/ensure-databases.sh").read_text(encoding="utf-8")
    roles = [
        line for line in script.splitlines() if re.search(r"\b(CREATE|ALTER) (ROLE|USER)\b", line)
    ]
    assert roles
    for line in roles:
        assert not re.search(
            r"SUPERUSER|CREATEROLE|CREATEDB|BYPASSRLS|REPLICATION|INHERIT|IN ROLE|\bADMIN\b",
            line,
            re.I,
        ), line
    for m in mig.load("audit").migrations:
        assert not re.search(r"\b(ALTER|CREATE) (ROLE|USER)\b", m.sql, re.I), m.label


def test_who_reads_the_admin_flag_of_ha_users(pg: tuple[Any, str]) -> None:
    """The readers of access.ha_user (and so of its admin flag) are exactly these
    functions; access.principal_role() is used only by access.verify_token() and the
    admin GUI. A new reader must be checked against rows the connector records."""
    connect, db = pg
    run(connect, db)
    readers = _as(
        connect,
        None,
        "SELECT n.nspname || '.' || p.proname FROM pg_proc p "
        "JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE p.prosrc ~ 'ha_user\\M' ORDER BY 1",
    )
    assert [r[0] for r in readers] == [
        "access.ha_directory_sync",
        "access.ha_user_seen",
        "access.ha_user_seen_connector",
        "access.principal_role",
        # ADR 126 C (RM-043 PR 2): like session_check, plus the effective role.
        "access.session_access",
        "access.session_check",
        # ADR 098 O1 (#204): reads directory_at only, for the end of the sign-in.
        # Two overloads since RM-043 PR 4a (0013): the legacy form and the one that
        # records the callback and the pairing hash of a pending connector.
        "access.session_touch",
        "access.session_touch",
    ]
    users = _as(
        connect,
        None,
        "SELECT n.nspname || '.' || p.proname FROM pg_proc p "
        "JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE p.prosrc ~ 'principal_role' ORDER BY 1",
    )
    # ADR 126 C: through access.owner_role (directory deadlines) and effective_role.
    # effective_role reads principal_role for a degraded admin (review of #264, M2).
    # set_entra_user_role (0010, review of #268 L1): the caller's role as the admin GUI
    # reads it (principal_role), under the lock of every Entra role change.
    assert [r[0] for r in users] == [
        "access.effective_role",
        "access.owner_role",
        "access.set_entra_user_role",
    ]
    assert _as(
        connect,
        None,
        "SELECT count(*) FROM pg_views WHERE definition ~ '(ha_user|principal_role)'",
    ) == [(0,)]
    # Rows the two consumers depend on are written by the admin GUI's role only.
    for table in ("access.token",):
        assert not _try(
            connect,
            MCP,
            f"INSERT INTO {table} (id, token_hash, owner, description, role, user_principal) "
            "VALUES ('z', '\\x00', 'z', 'z', 'xomtra.Admin', 'ha:new')",
        )
