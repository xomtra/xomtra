"""Independent negative tests of the effective role (ADR 126 C, O13; RM-043 PR 2a, audit
migration ``effective_role``).

Written by another session than the change (ADR 104), from ADR 126 (C, D, O13, O17)
and docs/security.md section 3: one effective role for every access, worked out only in
the audit database; HA roles expire with an old user directory (Admin after 7 days
becomes Reader, other roles after 30 days end); tokens without an owner end 30 days
after the upgrade at the latest; the MCP server's role reads the effective role only
through ``verify_token`` and ``session_access``.

The attacks: lifting a role through the stored role or the state of an access, through
a spoofed principal or through the MCP server's own functions; moving the directory's
clock (rerun of the migrations, a lost row, odd listings, writes by the admin GUI's role);
keeping or issuing tokens without an owner past the 30 days.

Needs ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser); each test gets its own database.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import uuid
from collections.abc import Iterator
from contextlib import closing
from typing import Any

import pytest

from hacore import migrations as mig

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)"),
]

ROLES = {"audit_user": "neg264_mcp", "audit_admin_user": "neg264_gui", "ops_user": "neg264_ops"}
MCP, GUI, OPS = ROLES["audit_user"], ROLES["audit_admin_user"], ROLES["ops_user"]
ADMIN, READER = "xomtra.Admin", "xomtra.Reader"
DENIED = "42501"
LABEL = "effective_role"


@pytest.fixture
def pg() -> Iterator[Any]:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"neg264_{uuid.uuid4().hex[:12]}"
    root = psycopg2.connect(DSN)
    root.autocommit = True
    with root.cursor() as cur:
        for role in ROLES.values():
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if not cur.fetchone():
                cur.execute(f"CREATE ROLE {role}")
        cur.execute(f"CREATE DATABASE {name}")
    try:
        yield (lambda: psycopg2.connect(DSN, dbname=name)), name
    finally:
        with root.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        root.close()


def migrate(pg: Any, *, before: bool = False) -> None:
    """All audit migrations, or only those before ``effective_role`` (an old install)."""
    connect, db = pg
    audit = mig.load("audit")
    if before:
        upto = next(i for i, m in enumerate(audit.migrations) if LABEL in m.label)
        audit = mig.Component(audit.name, audit.migrations[:upto], audit.repeatable)
    params = mig.Params({**ROLES, "audit_db": db}, {"audit_retention_days": 90})
    with closing(connect()) as conn:
        mig.migrate(conn, audit, params, lambda n: '"' + n.replace('"', '""') + '"', version="t")


def rerun_effective_role_sql(pg: Any) -> None:
    """Execute the SQL of migration ``effective_role`` once more, directly (the migration
    runner skips an applied versioned migration, so ``migrate`` alone proves nothing)."""
    connect, db = pg
    (step,) = [m for m in mig.load("audit").migrations if LABEL in m.label]
    params = mig.Params({**ROLES, "audit_db": db}, {"audit_retention_days": 90})
    sql = params.render(step.sql, lambda n: '"' + n.replace('"', '""') + '"')
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(sql)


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


def run(pg: Any, role: str | None, sql: str, args: tuple[Any, ...] = ()) -> list[Any]:
    connect, _ = pg
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        if role:
            cur.execute(f"SET ROLE {role}")
        cur.execute(sql, args)
        return list(cur.fetchall()) if cur.description else []


def one(pg: Any, role: str | None, sql: str, args: tuple[Any, ...] = ()) -> Any:
    rows = run(pg, role, sql, args)
    return rows[0][0] if rows else None


def refused(pg: Any, role: str, sql: str, args: tuple[Any, ...] = ()) -> None:
    import psycopg2

    with pytest.raises(psycopg2.Error) as err:
        run(pg, role, sql, args)
    assert err.value.pgcode == DENIED, (role, sql, err.value.pgcode)


def effective(pg: Any, p: str, stored: str | None, state: str | None = "confirmed") -> Any:
    return one(pg, GUI, "SELECT access.effective_role(%s, %s, %s)", (p, stored, state))


def owner(pg: Any, p: str) -> Any:
    return one(pg, GUI, "SELECT access.owner_role(%s)", (p,))


def directory_age(pg: Any, days: float) -> None:
    run(
        pg,
        None,
        "UPDATE access.ha_directory SET listed_at = now() - %s * interval '1 day'",
        (days,),
    )


def people(pg: Any) -> None:
    """HA: Alena (admin), Radek (Reader), Petra (no role); Entra: Ema (Reader)."""
    for uid, name, admin in (("a", "Alena", True), ("r", "Radek", False), ("p", "Petra", False)):
        run(pg, GUI, "SELECT access.ha_user_seen(%s, %s, %s)", (uid, name, admin))
    run(pg, GUI, "UPDATE access.ha_user SET role = %s WHERE ha_user_id = 'r'", (READER,))
    run(
        pg,
        GUI,
        "SELECT access.ha_directory_sync(%s::jsonb)",
        (
            '[{"id":"a","is_active":true,"is_admin":true},{"id":"r","is_active":true,"is_admin":false},{"id":"p","is_active":true,"is_admin":false}]',
        ),
    )
    run(pg, GUI, "SELECT access.entra_user_seen('entra:t:m', 'Ema', 'm', NULL)")
    # ADR 126 A2 (migration 0010): the role only through access.set_entra_user_role.
    run(pg, GUI, SET_ROLE, _role_args("entra:t:m", READER))


def digest(name: str) -> bytes:
    return hashlib.sha256(name.encode()).digest()


def token_role(pg: Any, name: str) -> Any:
    rows = run(pg, MCP, "SELECT effective_role FROM access.verify_token(%s)", (digest(name),))
    return rows[0][0] if rows else "refused"


# ---- lifting a role ------------------------------------------------------------------


def test_the_stored_role_never_lifts_an_owner(pg: Any) -> None:
    """A stored xomtra.Admin (default of every connector session until PR 3) gives an
    owner who is not Admin only the owner's role; none for an owner without a role."""
    migrate(pg)
    people(pg)
    for stored in (ADMIN, READER, "", "xomtra.admin", "xomtra.Admin "):
        assert effective(pg, "ha:r", stored) == READER, stored
        assert effective(pg, "entra:t:m", stored) == READER, stored
        assert effective(pg, "ha:p", stored) is None, stored


def test_only_the_exact_confirmed_state_counts(pg: Any) -> None:
    migrate(pg)
    people(pg)
    for state in ("Confirmed", "CONFIRMED", "confirmed ", " confirmed", "pending", "", None):
        assert effective(pg, "ha:a", ADMIN, state) is None, repr(state)


def test_a_spoofed_principal_has_no_role(pg: Any) -> None:
    """Deadlines apply to ``ha:`` principals only: another spelling must not reach the
    admin's role without them (nor with them)."""
    migrate(pg)
    people(pg)
    directory_age(pg, 20)  # Admin only as Reader now
    for p in ("HA:a", "Ha:a", " ha:a", "ha:a ", "ha:%", "ha:_", "ha-ingress:a", "entra:a", "a"):
        assert owner(pg, p) is None, p
        assert effective(pg, p, ADMIN) is None, p
    assert owner(pg, "ha:a") == READER


def test_a_deactivated_or_demoted_admin_gets_nothing_more(pg: Any) -> None:
    migrate(pg)
    people(pg)
    # HA lists Alena as deactivated: no role, whatever is stored and however fresh.
    run(
        pg,
        GUI,
        "SELECT access.ha_directory_sync(%s::jsonb)",
        (
            '[{"id":"a","is_active":false,"is_admin":true},{"id":"r","is_active":true,"is_admin":false}]',
        ),
    )
    assert owner(pg, "ha:a") is None
    assert effective(pg, "ha:a", ADMIN) is None
    # The connector cannot raise Radek's admin flag (it may only lower it).
    run(pg, MCP, "SELECT access.ha_user_seen_connector('r', 'Radek', true)")
    assert effective(pg, "ha:r", ADMIN) == READER


def test_the_mcp_server_cannot_raise_a_session(pg: Any) -> None:
    """The MCP server creates sessions only through session_touch: an existing session
    keeps its owner, stored role and state, and the MCP role cannot write them."""
    migrate(pg)
    people(pg)
    touch = "SELECT id FROM access.session_touch(%s, 'ha', %s, %s, 180)"
    run(pg, MCP, touch, ("s-r", "r", "Radek"))
    run(pg, None, "UPDATE access.session SET state = 'pending' WHERE id = 's-r'")
    # The same session id again, now claiming the admin's subject.
    run(pg, MCP, touch, ("s-r", "a", "Alena"))
    assert run(pg, None, "SELECT subject, state FROM access.session WHERE id = 's-r'") == [
        ("r", "pending")
    ]
    assert run(pg, MCP, "SELECT effective_role FROM access.session_access('s-r')") == [(None,)]
    for sql in (
        "UPDATE access.session SET state = 'confirmed', role = 'xomtra.Admin'",
        "UPDATE access.session SET subject = 'a'",
        "INSERT INTO access.session (id, idp, subject, expires_at, role, state) "
        "VALUES ('x', 'ha', 'a', now() + interval '1 day', 'xomtra.Admin', 'confirmed')",
        "SELECT role, state FROM access.session",
        "DELETE FROM access.session",
    ):
        refused(pg, MCP, sql)
    # Nor can the admin GUI's role change a stored role or state in place.
    refused(pg, GUI, "UPDATE access.session SET state = 'confirmed' WHERE id = 's-r'")


def test_the_mcp_role_reads_no_role_and_writes_no_directory(pg: Any) -> None:
    migrate(pg)
    people(pg)
    for sql in (
        "SELECT access.owner_role('ha:a')",
        "SELECT access.effective_role('ha:a', 'xomtra.Admin', 'confirmed')",
        "SELECT access.principal_role('ha:a')",
        'SELECT access.ha_directory_sync(\'[{"id":"a","is_admin":true}]\'::jsonb)',
        "SELECT listed_at FROM access.ha_directory",
        "UPDATE access.ha_directory SET listed_at = now()",
        "SELECT access.ha_directory_deadlines(false)",
        "UPDATE access.ha_directory SET deadlines = false",
        "INSERT INTO access.ha_directory (singleton, listed_at) VALUES (true, now())",
        "DELETE FROM access.ha_directory",
        "TRUNCATE access.ha_directory",
        "SELECT * FROM access.ha_user",
        "UPDATE access.ha_user SET is_admin = true",
        "SELECT * FROM access.token",
    ):
        refused(pg, MCP, sql)
    for sql in (
        "SELECT * FROM access.session_access('x')",
        "SELECT * FROM access.verify_token('\\x00'::bytea)",
        "SELECT access.owner_role('ha:a')",
        "SELECT access.effective_role('ha:a', 'xomtra.Admin', 'confirmed')",
        "SELECT listed_at FROM access.ha_directory",
        "SELECT access.ha_directory_deadlines(false)",
    ):
        refused(pg, OPS, sql)


def test_privileges_of_the_new_objects(pg: Any) -> None:
    """Exactly who may use what; no PUBLIC; every SECURITY DEFINER function of the
    schema access pins its search_path."""
    migrate(pg)
    acl = (
        "SELECT coalesce(array_agg(DISTINCT g ORDER BY g), '{}') FROM ("
        "SELECT CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END g "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace, "
        "aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a "
        "WHERE n.nspname = 'access' AND p.proname = %s AND a.grantee <> p.proowner) s"
    )
    expected = {
        "owner_role": [GUI],
        "effective_role": [GUI],
        "principal_role": [GUI],
        "ha_directory_sync": [GUI],
        "ha_directory_deadlines": [GUI],
        "token_without_owner": [],
        "session_access": [MCP],
        "verify_token": [MCP],
    }
    for fn, who in expected.items():
        assert one(pg, None, acl, (fn,)) == who, fn
    table = (
        "SELECT coalesce(array_agg(DISTINCT g ORDER BY g), '{}') FROM ("
        "SELECT CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END "
        "|| ':' || a.privilege_type g "
        "FROM pg_class c, aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a "
        "WHERE c.oid = 'access.ha_directory'::regclass AND a.grantee <> c.relowner) s"
    )
    assert one(pg, None, table) == [f"{GUI}:SELECT"]
    unpinned = run(
        pg,
        None,
        "SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'access' AND p.prosecdef "
        "AND NOT coalesce(p.proconfig, '{}') && ARRAY["
        "'search_path=pg_catalog, pg_temp', 'search_path=pg_catalog,pg_temp']",
    )
    assert unpinned == []
    # Columns of a session that decide its role: the admin GUI's role reads but does not
    # write them (writes come with the confirmation, RM-043 PR 3/4a).
    cols = run(
        pg,
        None,
        "SELECT column_name, has_column_privilege(%s, 'access.session', column_name, 'UPDATE')"
        " FROM information_schema.columns WHERE table_schema = 'access' "
        "AND table_name = 'session' AND column_name IN ('role', 'state', 'subject', 'idp')"
        " ORDER BY 1",
        (GUI,),
    )
    assert cols == [("idp", False), ("role", False), ("state", False), ("subject", False)]


# ---- moving the directory's clock ------------------------------------------------------


def test_effective_role_is_a_versioned_step() -> None:
    """Applied once: not a repeatable step that would run at every start."""
    audit = mig.load("audit")
    (step,) = [m for m in audit.migrations if LABEL in m.label]
    assert step.version > 0
    assert not [m for m in audit.repeatable if LABEL in m.label]


def test_a_rerun_of_the_migrations_does_not_renew_the_directory(pg: Any) -> None:
    migrate(pg)
    people(pg)
    directory_age(pg, 40)
    migrate(pg)
    assert (owner(pg, "ha:a"), owner(pg, "ha:r")) == (None, None)  # C2: whoami
    # Even the step's own SQL run again (e.g. a repaired schema) keeps the old age.
    rerun_effective_role_sql(pg)
    assert (owner(pg, "ha:a"), owner(pg, "ha:r")) == (None, None)  # C2: whoami
    # A lost row stays lost: no deadline is met, also after another run.
    run(pg, None, "DELETE FROM access.ha_directory")
    migrate(pg)
    assert (owner(pg, "ha:a"), owner(pg, "ha:r")) == (None, None)  # C2: whoami


def test_odd_listings_do_not_renew_the_directory(pg: Any) -> None:
    import psycopg2

    migrate(pg)
    people(pg)
    directory_age(pg, 40)
    for listing in ("[]", "null", "{}", '"x"', "1", '{"id":"a","is_admin":true}'):
        # Refusing the listing is fine, stamping it is not.
        with contextlib.suppress(psycopg2.Error):
            run(pg, GUI, "SELECT access.ha_directory_sync(%s::jsonb)", (listing,))
        assert owner(pg, "ha:a") is None, listing  # C2: whoami after 30 days
        assert owner(pg, "ha:r") is None, listing


def test_the_admin_gui_cannot_set_the_directory_clock(pg: Any) -> None:
    migrate(pg)
    people(pg)
    directory_age(pg, 40)
    for sql in (
        "UPDATE access.ha_directory SET listed_at = now() + interval '1 year'",
        "INSERT INTO access.ha_directory (singleton, listed_at) VALUES (true, now())",
        "DELETE FROM access.ha_directory",
        "TRUNCATE access.ha_directory",
        "UPDATE access.ha_user SET directory_at = now(), is_admin = true",
    ):
        refused(pg, GUI, sql)
    assert (owner(pg, "ha:a"), owner(pg, "ha:r")) == (None, None)  # C2: whoami


def test_tokens_and_sessions_of_one_owner_expire_together(pg: Any) -> None:
    """A token cannot outlive the deadline its owner's session has (same rule)."""
    migrate(pg)
    people(pg)
    for name, who, role in (("t-a", "ha:a", ADMIN), ("t-r", "ha:r", ADMIN)):
        run(
            pg,
            GUI,
            "INSERT INTO access.token (id, token_hash, owner, description, role, user_principal)"
            " VALUES (%s, %s, 'x', 'd', %s, %s)",
            (name, digest(name), role, who),
        )
    for sid, sub in (("s-a", "a"), ("s-r", "r")):
        run(pg, MCP, "SELECT id FROM access.session_touch(%s, 'ha', %s, 'x', 180)", (sid, sub))
    # RM-043 PR 4a (0013): new connectors are pending until the owner confirms them.
    run(pg, None, "UPDATE access.session SET state = 'confirmed', role = %s", (ADMIN,))

    def both() -> list[Any]:
        sessions = [
            one(pg, MCP, "SELECT effective_role FROM access.session_access(%s)", (s,))
            for s in ("s-a", "s-r")
        ]
        return [*sessions, token_role(pg, "t-a"), token_role(pg, "t-r")]

    assert both() == [ADMIN, READER, ADMIN, READER]
    directory_age(pg, 7.01)
    assert both() == [READER, READER, READER, READER]
    directory_age(pg, 30.01)
    assert both() == [None, None, None, None]  # C2: whoami after 30 days


# ---- tokens without an owner -----------------------------------------------------------


def _ownerless(pg: Any, name: str, ends: str | None) -> None:
    run(
        pg,
        None,
        "INSERT INTO access.token (id, token_hash, owner, description, role, expires_at) "
        "VALUES (%s, %s, 'old', 'd', %s, now() + %s::interval)",
        (name, digest(name), ADMIN, ends),
    )


def test_tokens_without_an_owner_end_within_30_days(pg: Any) -> None:
    migrate(pg, before=True)
    _ownerless(pg, "never", None)  # NULL interval: no end at all
    _ownerless(pg, "decade", "10 years")
    migrate(pg)
    left = run(
        pg,
        None,
        "SELECT id, expires_at - now() FROM access.token WHERE id IN ('never', 'decade')",
    )
    for tid, rest in left:
        assert rest is not None, tid
        assert rest.days in (29, 30), (tid, rest)
        assert rest.total_seconds() <= 30 * 86400 + 60, (tid, rest)
    # Until then the fixed role, afterwards nothing (the end is enforced at every use).
    assert token_role(pg, "never") == ADMIN
    run(pg, None, "UPDATE access.token SET expires_at = expires_at - interval '30 days'")
    assert token_role(pg, "never") == "refused"
    assert token_role(pg, "decade") == "refused"


def test_nobody_extends_or_adopts_a_token_without_an_owner(pg: Any) -> None:
    migrate(pg, before=True)
    _ownerless(pg, "old", None)
    migrate(pg)
    for sql in (
        "UPDATE access.token SET expires_at = NULL",
        "UPDATE access.token SET expires_at = now() + interval '10 years'",
        "UPDATE access.token SET revoked_at = NULL, expires_at = NULL",
        "UPDATE access.token SET user_principal = 'ha:a'",
        "UPDATE access.token SET role = 'xomtra.Admin'",
        "DELETE FROM access.token",
    ):
        refused(pg, GUI, sql)
    # A second run (also of the step's own SQL) does not start the 30 days again.
    run(pg, None, "UPDATE access.token SET expires_at = now() + interval '2 days'")
    migrate(pg)
    rerun_effective_role_sql(pg)
    rest = one(pg, None, "SELECT expires_at - now() FROM access.token WHERE id = 'old'")
    assert rest.days < 3


def test_only_the_admin_gui_writes_tokens(pg: Any) -> None:
    """Evidence for N264-1: the admin GUI's role is the only writer of access.token
    besides the owner (INSERT; UPDATE only of the revocation), so the ownerless insert
    below is reachable only through it."""
    migrate(pg)
    rows = run(
        pg,
        None,
        "SELECT DISTINCT CASE WHEN a.grantee = 0 THEN 'PUBLIC' "
        "ELSE pg_get_userbyid(a.grantee) END, a.privilege_type "
        "FROM pg_class c, aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a "
        "WHERE c.oid = 'access.token'::regclass AND a.grantee <> c.relowner "
        "AND a.privilege_type IN ('INSERT', 'UPDATE', 'DELETE', 'TRUNCATE') ORDER BY 1, 2",
    )
    # PUBLIC included; INSERT and UPDATE only on the columns below (INSERT per column
    # since audit 0014, N296-2: the admin role issues tokens unused).
    assert rows == []
    cols = run(
        pg,
        None,
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'access' "
        "AND table_name = 'token' "
        "AND has_column_privilege(%s, 'access.token', column_name, 'UPDATE') ORDER BY 1",
        (GUI,),
    )
    assert cols == [("revoked_at",), ("revoked_by",)]
    # Column grants (attacl) of every grantee, PUBLIC included (review round 2 of #265).
    columns = run(
        pg,
        None,
        "SELECT DISTINCT CASE WHEN a.grantee = 0 THEN 'PUBLIC' "
        "ELSE pg_get_userbyid(a.grantee) END, a.privilege_type, t.attname "
        "FROM pg_attribute t, aclexplode(t.attacl) a "
        "WHERE t.attrelid = 'access.token'::regclass AND t.attacl IS NOT NULL "
        "AND a.privilege_type IN ('INSERT', 'UPDATE', 'REFERENCES') ORDER BY 1, 2, 3",
    )
    issued = ("created_by", "description", "expires_at", "id", "owner", "role")
    issued += ("token_hash", "user_principal")
    assert columns == [(GUI, "INSERT", c) for c in issued] + [
        (GUI, "UPDATE", "revoked_at"),
        (GUI, "UPDATE", "revoked_by"),
    ]
    for role in (MCP, OPS):
        refused(
            pg,
            role,
            "INSERT INTO access.token (id, token_hash, owner, description, role) "
            "VALUES ('x', %s, 'x', 'd', 'xomtra.Admin')",
            (digest("x"),),
        )
        refused(pg, role, "UPDATE access.token SET revoked_at = NULL")


def test_no_new_token_without_an_owner_after_the_upgrade(pg: Any) -> None:
    """ADR 126 C: tokens without an owner (from before ADR 097 B) end 30 days after the
    upgrade. A token without an owner issued later (an old admin GUI during a rolling
    upgrade, a bug, a stolen GUI role) must not escape that: refused at the insert, or
    ended no later than the old ones."""

    migrate(pg)
    # The fix of #264 (trigger access.token_without_owner) lets the insert through and
    # caps its end; every check below always runs.
    run(
        pg,
        GUI,
        "INSERT INTO access.token (id, token_hash, owner, description, role) "
        "VALUES ('late', %s, 'x', 'd', 'xomtra.Admin')",
        (digest("late"),),
    )
    rest = one(pg, None, "SELECT expires_at - now() FROM access.token WHERE id = 'late'")
    assert rest is not None
    assert rest.total_seconds() <= 30 * 86400 + 60
    # Nor with an end of its own far in the future.
    run(
        pg,
        GUI,
        "INSERT INTO access.token (id, token_hash, owner, description, role, expires_at) "
        "VALUES ('late2', %s, 'x', 'd', 'xomtra.Admin', now() + interval '10 years')",
        (digest("late2"),),
    )
    rest = one(pg, None, "SELECT expires_at - now() FROM access.token WHERE id = 'late2'")
    assert rest.total_seconds() <= 30 * 86400 + 60
    # A token with an owner keeps the end it was issued with.
    run(
        pg,
        GUI,
        "INSERT INTO access.token (id, token_hash, owner, description, role, expires_at, "
        "user_principal) VALUES ('owned', %s, 'x', 'd', 'xomtra.Admin', "
        "now() + interval '365 days', 'ha:a')",
        (digest("owned"),),
    )
    rest = one(pg, None, "SELECT expires_at - now() FROM access.token WHERE id = 'owned'")
    assert rest.days >= 364


def test_deadlines_off_only_through_the_admin_gui(pg: Any) -> None:
    """The add-on switch (ADR 126, HLD 9) is the admin GUI's alone and returns on: with
    deadlines on again an old directory takes the roles away at once."""
    migrate(pg)
    people(pg)
    directory_age(pg, 40)
    for role in (MCP, OPS):
        refused(pg, role, "SELECT access.ha_directory_deadlines(false)")
    assert (owner(pg, "ha:a"), owner(pg, "ha:r")) == (None, None)
    run(pg, GUI, "SELECT access.ha_directory_deadlines(false)")
    assert (owner(pg, "ha:a"), owner(pg, "ha:r")) == (ADMIN, READER)
    run(pg, GUI, "SELECT access.ha_directory_deadlines(true)")
    assert (owner(pg, "ha:a"), owner(pg, "ha:r")) == (None, None)
    # The switch never touches Entra users, nor raises a role HA does not give.
    assert owner(pg, "entra:t:m") == READER
    assert owner(pg, "ha:p") is None
