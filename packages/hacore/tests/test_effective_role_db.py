"""Migration 0009 (ADR 126 C, RM-043 PR 2): one effective role for personal tokens and
connector sessions, the deadlines of HA's user directory (O13) and the end of tokens
without an owner.

Like test_migrations.py these need ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser); each
test gets its own database.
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
ROLES = {"audit_user": "eff_audit", "audit_admin_user": "eff_admin", "ops_user": "eff_ops"}
MCP, GUI = ROLES["audit_user"], ROLES["audit_admin_user"]
EFFECTIVE = next(
    i for i, m in enumerate(mig.load("audit").migrations) if "effective_role" in m.label
)
ADMIN, READER = "xomtra.Admin", "xomtra.Reader"

pytestmark = [pytest.mark.postgres, needs_pg]


@pytest.fixture
def pg() -> Iterator[tuple[Any, str]]:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"eff_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        for role in ROLES.values():
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if not cur.fetchone():
                cur.execute(f"CREATE ROLE {role}")
        cur.execute(f"CREATE DATABASE {name}")
    try:
        yield (lambda: psycopg2.connect(DSN, dbname=name)), name
    finally:
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


def _migrate(connect: Any, db: str, upto: int | None = None) -> None:
    audit = mig.load("audit")
    if upto is not None:
        audit = mig.Component(audit.name, audit.migrations[:upto], audit.repeatable)
    params = mig.Params({**ROLES, "audit_db": db}, {"audit_retention_days": 90})
    with closing(connect()) as conn:
        mig.migrate(conn, audit, params, lambda n: '"' + n.replace('"', '""') + '"', version="t")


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


def _as(connect: Any, role: str | None, sql: str, args: tuple[Any, ...] = ()) -> list[Any]:
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        if role:
            cur.execute(f"SET ROLE {role}")
        cur.execute(sql, args)
        return list(cur.fetchall()) if cur.description else []


def _one(connect: Any, role: str, sql: str, args: tuple[Any, ...] = ()) -> Any:
    return _as(connect, role, sql, args)[0][0]


def _users(connect: Any) -> None:
    """Adam (HA admin), Rita (Reader), Nora (no role), Otto (inactive Reader); Entra Eva
    (Admin) and Ema (Reader)."""
    gui = lambda sql, args=(): _as(connect, GUI, sql, args)  # noqa: E731
    for uid, name, admin in (("a", "Adam", True), ("r", "Rita", False), ("n", "Nora", False)):
        gui("SELECT access.ha_user_seen(%s, %s, %s)", (uid, name, admin))
    gui("SELECT access.ha_user_seen('off', 'Otto', false)")
    gui("UPDATE access.ha_user SET role = 'xomtra.Reader' WHERE ha_user_id IN ('r', 'off')")
    gui(
        "SELECT access.ha_directory_sync(%s::jsonb)",
        (
            '[{"id":"a","is_active":true,"is_admin":true},{"id":"r","is_active":true,"is_admin":false},{"id":"n","is_active":true,"is_admin":false},{"id":"off","is_active":false,"is_admin":false}]',
        ),
    )
    seen = "SELECT access.entra_user_seen(%s, %s, %s, %s)"
    for p, name, role in (("entra:t:e", "Eva", ADMIN), ("entra:t:m", "Ema", READER)):
        gui(seen, (p, name, name[0].lower(), None))  # ADR 126 A2: no seeding
        gui(SET_ROLE, _role_args(p, role))


def _directory_age(connect: Any, days: float) -> None:
    _as(
        connect,
        None,
        "UPDATE access.ha_directory SET listed_at = now() - %s * interval '1 day'",
        (days,),
    )


def _effective(connect: Any, p: str, stored: str | None, state: str = "confirmed") -> Any:
    return _one(connect, GUI, "SELECT access.effective_role(%s, %s, %s)", (p, stored, state))


def test_effective_role_table(pg: tuple[Any, str]) -> None:
    connect, db = pg
    _migrate(connect, db)
    _users(connect)
    # Owner Admin: the stored role.
    assert _effective(connect, "ha:a", ADMIN) == ADMIN
    assert _effective(connect, "ha:a", READER) == READER
    assert _effective(connect, "entra:t:e", READER) == READER
    # Any other owner role: that role, whatever is stored.
    assert _effective(connect, "ha:r", ADMIN) == READER
    assert _effective(connect, "entra:t:m", ADMIN) == READER
    # No access (whoami): owner without a role, inactive, unknown; nothing stored; pending.
    for p in ("ha:n", "ha:off", "ha:ghost", "entra:t:ghost", "token:x", ""):
        assert _effective(connect, p, ADMIN) is None, p
    assert _effective(connect, "ha:a", None) is None
    for state in ("pending", "", None):
        assert _effective(connect, "ha:a", ADMIN, state) is None


def test_deadlines_of_the_directory(pg: tuple[Any, str]) -> None:
    """O13, C2: Admin only with a directory younger than 7 days (then Reader), every
    role only younger than 30 days (then none, also a degraded admin); Entra users have
    no directory and no deadline."""
    connect, db = pg
    _migrate(connect, db)
    _users(connect)

    def owners() -> list[Any]:
        return [
            _one(connect, GUI, "SELECT access.owner_role(%s)", (p,))
            for p in ("ha:a", "ha:r", "entra:t:e", "entra:t:m")
        ]

    assert owners() == [ADMIN, READER, ADMIN, READER]
    _directory_age(connect, 6.9)
    assert owners() == [ADMIN, READER, ADMIN, READER]
    _directory_age(connect, 7)
    assert owners() == [READER, READER, ADMIN, READER]
    assert _effective(connect, "ha:a", ADMIN) == READER
    _directory_age(connect, 29.9)
    assert owners() == [READER, READER, ADMIN, READER]
    _directory_age(connect, 30)
    assert owners() == [None, None, ADMIN, READER]
    assert _effective(connect, "ha:a", ADMIN) is None
    # A new listing restores the roles; an empty one records nothing.
    _as(connect, None, "DELETE FROM access.ha_directory")  # also a lost row: no deadline met
    assert owners() == [None, None, ADMIN, READER]
    _as(
        connect,
        None,
        "INSERT INTO access.ha_directory (listed_at) VALUES (now() - '40 days'::interval)",
    )
    _as(connect, GUI, "SELECT access.ha_directory_sync('[]'::jsonb)")
    assert owners() == [None, None, ADMIN, READER]
    _as(
        connect,
        GUI,
        "SELECT access.ha_directory_sync(%s::jsonb)",
        (
            '[{"id":"a","is_active":true,"is_admin":true},{"id":"r","is_active":true,"is_admin":false}]',
        ),
    )
    assert owners() == [ADMIN, READER, ADMIN, READER]


def test_tokens_follow_the_effective_role(pg: tuple[Any, str]) -> None:
    connect, db = pg
    _migrate(connect, db)
    _users(connect)
    for i, (who, role) in enumerate(
        (("ha:a", ADMIN), ("ha:a", READER), ("ha:r", ADMIN), ("entra:t:e", ADMIN))
    ):
        _as(
            connect,
            GUI,
            "INSERT INTO access.token (id, token_hash, owner, description, role, user_principal)"
            " VALUES (%s, %s, %s, 'd', %s, %s)",
            (f"t{i}", hashlib.sha256(f"tok{i}".encode()).digest(), who, role, who),
        )

    def roles() -> list[Any]:
        return [
            _one(
                connect,
                MCP,
                "SELECT effective_role FROM access.verify_token(%s)",
                (hashlib.sha256(f"tok{i}".encode()).digest(),),
            )
            for i in range(4)
        ]

    assert roles() == [ADMIN, READER, READER, ADMIN]
    _directory_age(connect, 8)
    assert roles() == [READER, READER, READER, ADMIN]
    _directory_age(connect, 31)
    assert roles() == [None, None, None, ADMIN]


def test_old_directory_never_widens_a_stored_role(pg: tuple[Any, str]) -> None:
    """Review of #264 (M2): an Admin with a directory 7-30 days old acts as Reader on
    Admin accesses; an access with another stored role keeps that role."""
    connect, db = pg
    _migrate(connect, db)
    _users(connect)
    _directory_age(connect, 8)
    assert _effective(connect, "ha:a", ADMIN) == READER
    assert _effective(connect, "ha:a", READER) == READER
    assert _effective(connect, "ha:a", "x.Energy") == "x.Energy"
    # A non-admin keeps their own role, whatever is stored.
    assert _effective(connect, "ha:r", "x.Energy") == READER
    _directory_age(connect, 30)
    assert _effective(connect, "ha:a", "x.Energy") is None


def test_add_on_has_no_deadlines(pg: tuple[Any, str]) -> None:
    """HLD 9, review of #264 (M3): behind Ingress the admin GUI turns the deadlines off;
    only it may (not the MCP server)."""
    psycopg2 = pytest.importorskip("psycopg2")
    connect, db = pg
    _migrate(connect, db)
    _users(connect)
    _directory_age(connect, 40)
    assert _effective(connect, "ha:a", ADMIN) is None
    with pytest.raises(psycopg2.Error) as err:
        _as(connect, MCP, "SELECT access.ha_directory_deadlines(false)")
    assert err.value.pgcode == "42501"
    _as(connect, GUI, "SELECT access.ha_directory_deadlines(false)")
    assert _effective(connect, "ha:a", ADMIN) == ADMIN
    assert _effective(connect, "ha:r", ADMIN) == READER
    _as(connect, GUI, "SELECT access.ha_directory_deadlines(true)")
    assert _effective(connect, "ha:a", ADMIN) is None
    # Migrating again keeps the setting of the admin GUI.
    _as(connect, GUI, "SELECT access.ha_directory_deadlines(false)")
    _migrate(connect, db)
    assert _one(connect, GUI, "SELECT deadlines FROM access.ha_directory") is False


def test_upgrade_ends_tokens_without_an_owner(pg: tuple[Any, str]) -> None:
    """Tokens from before ADR 097 B keep their fixed role, at most 30 days from the
    upgrade; a shorter end, a revoked token and tokens with an owner stay as they were."""
    connect, db = pg
    _migrate(connect, db, EFFECTIVE)
    insert = (
        "INSERT INTO access.token (id, token_hash, owner, description, role, user_principal,"
        " expires_at, revoked_at) VALUES (%s, %s, 'x', 'd', %s, %s, now() + %s::interval, %s)"
    )
    rows = {
        "forever": (None, "100 years", None),
        "soon": (None, "5 days", None),
        "revoked": (None, "100 years", "2020-01-01"),
        "owned": ("ha:a", "100 years", None),
    }
    for tid, (who, ends, revoked) in rows.items():
        digest = hashlib.sha256(tid.encode()).digest()
        _as(connect, None, insert, (tid, digest, ADMIN, who, ends, revoked))
    _as(
        connect,
        None,
        "INSERT INTO access.token (id, token_hash, owner, description, role) "
        "VALUES ('never', %s, 'x', 'd', 'xomtra.Admin')",
        (hashlib.sha256(b"never").digest(),),
    )
    _migrate(connect, db)
    ends = dict(
        _as(
            connect,
            None,
            "SELECT id, expires_at - now() <= interval '30 days 1 minute' FROM access.token",
        )
    )
    assert ends == {"forever": True, "soon": True, "never": True, "revoked": False, "owned": False}
    soon = _one(
        connect,
        GUI,
        "SELECT expires_at - now() < interval '6 days' FROM access.token WHERE id = 'soon'",
    )
    assert soon
    # The fixed role holds until then (no owner to follow).
    assert (
        _one(
            connect,
            MCP,
            "SELECT effective_role FROM access.verify_token(%s)",
            (hashlib.sha256(b"never").digest(),),
        )
        == ADMIN
    )
    # Running the migrations again changes nothing.
    before = _as(connect, None, "SELECT id, expires_at FROM access.token ORDER BY id")
    _migrate(connect, db)
    assert _as(connect, None, "SELECT id, expires_at FROM access.token ORDER BY id") == before


def test_session_access_gives_the_effective_role(pg: tuple[Any, str]) -> None:
    connect, db = pg
    _migrate(connect, db)
    _users(connect)
    for sid, who in (("s-a", "a"), ("s-r", "r"), ("s-n", "n")):
        _as(connect, MCP, "SELECT * FROM access.session_touch(%s, 'ha', %s, 'x', 30)", (sid, who))
    # Since 0013 (RM-043 PR 4a-1) new connectors are pending; confirmed here as the
    # admin GUI would, with the stored role xomtra.Admin = the owner's own role.
    _as(
        connect,
        None,
        "UPDATE access.session SET state = 'confirmed', role = %s "
        "WHERE id IN ('s-a', 's-r', 's-n')",
        (ADMIN,),
    )
    # A row inserted without role and state (no such path today) is pending: no role.
    _as(
        connect,
        None,
        "INSERT INTO access.session (id, idp, subject, expires_at) "
        "VALUES ('raw', 'ha', 'a', now() + interval '30 days')",
    )
    _as(
        connect,
        None,
        "INSERT INTO access.session (id, idp, subject, expires_at, kind) "
        "VALUES ('adm', 'ha', 'a', now() + interval '1 day', 'admin')",
    )

    def role(sid: str) -> Any:
        rows = _as(connect, MCP, "SELECT effective_role FROM access.session_access(%s)", (sid,))
        return rows[0][0] if rows else "-"

    # Confirmed sessions with the stored xomtra.Admin = the owner's own role.
    assert [role(s) for s in ("s-a", "s-r", "s-n", "raw", "adm", "nope")] == [
        ADMIN,
        READER,
        None,
        None,
        "-",
        "-",
    ]
    session = "SELECT id, role, state FROM access.session WHERE id IN ('raw', 's-r') ORDER BY id"
    assert _as(connect, None, session) == [("raw", None, "pending"), ("s-r", ADMIN, "confirmed")]
    # Touching an existing session keeps its stored role and state.
    _as(connect, None, "UPDATE access.session SET role = %s WHERE id = 's-r'", (READER,))
    _as(connect, MCP, "SELECT * FROM access.session_touch('raw', 'ha', 'a', 'x', 30)")
    _as(connect, MCP, "SELECT * FROM access.session_touch('s-r', 'ha', 'r', 'x', 30)")
    assert _as(connect, None, session) == [("raw", None, "pending"), ("s-r", READER, "confirmed")]
    _as(connect, None, "UPDATE access.session SET role = %s WHERE id = 's-a'", (READER,))
    assert role("s-a") == READER
    _as(connect, None, "UPDATE access.session SET role = NULL WHERE id = 's-a'")
    assert role("s-a") is None
    _as(
        connect,
        None,
        "UPDATE access.session SET role = %s, state = 'pending' WHERE id = 's-a'",
        (ADMIN,),
    )
    assert role("s-a") is None
    _as(connect, None, "UPDATE access.session SET state = 'confirmed' WHERE id = 's-a'")
    _directory_age(connect, 8)
    assert [role(s) for s in ("s-a", "s-r")] == [READER, READER]
    # session_check stays for older servers, with the same session.
    old = _as(connect, MCP, "SELECT id, expires_at FROM access.session_check('s-r')")
    new = _as(connect, MCP, "SELECT id, expires_at FROM access.session_access('s-r')")
    assert old == new


def test_upgrade_confirms_existing_sessions(pg: tuple[Any, str]) -> None:
    """Sessions from before 0009 keep working: confirmed, with the owner's own role."""
    connect, db = pg
    _migrate(connect, db, EFFECTIVE)
    _as(connect, MCP, "SELECT * FROM access.session_touch('old', 'ha', 'a', 'x', 30)")
    _migrate(connect, db)
    assert _as(connect, None, "SELECT role, state FROM access.session") == [(ADMIN, "confirmed")]
    _migrate(connect, db)  # again: nothing changes, new rows stay fail-closed
    _as(
        connect,
        None,
        "INSERT INTO access.session (id, idp, subject, expires_at) "
        "VALUES ('raw', 'ha', 'a', now())",
    )
    assert _as(connect, None, "SELECT id, role, state FROM access.session ORDER BY id") == [
        ("old", ADMIN, "confirmed"),
        ("raw", None, "pending"),
    ]


def test_new_functions_are_not_public(pg: tuple[Any, str]) -> None:
    """The MCP role reads the effective role only through verify_token and
    session_access; it may neither ask for another principal's role nor write the
    directory's age or the stored role and state of a session."""
    psycopg2 = pytest.importorskip("psycopg2")
    connect, db = pg
    _migrate(connect, db)
    refused = (
        "SELECT access.owner_role('ha:a')",
        "SELECT access.effective_role('ha:a', 'xomtra.Admin', 'confirmed')",
        "UPDATE access.ha_directory SET listed_at = now()",
        "SELECT * FROM access.ha_directory",
        "UPDATE access.session SET role = 'xomtra.Admin', state = 'confirmed'",
    )
    for sql in refused:
        with pytest.raises(psycopg2.Error) as err:
            _as(connect, MCP, sql)
        assert err.value.pgcode == "42501", sql
    for sql in refused[2:3] + refused[4:]:
        with pytest.raises(psycopg2.Error) as err:
            _as(connect, GUI, sql)
        assert err.value.pgcode == "42501", sql
