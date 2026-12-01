"""Independent negative tests of the connector session without HA's user directory
(ADR 098 O1, audit migration ``session_without_directory``).

Written by another session than the change (ADR 104), from ADR 098 O1, docs/security.md
section 12 and docs/setup/ha-login.md: a sign-in of the Claude connector with a Home
Assistant account lasts ``XOMTRA_SESSION_DAYS`` only while the admin GUI listed the
user in HA's user directory within the last day; otherwise it ends at the latest 30 days
after it started. The end is worked out at every check, the admin GUI shows the same
end, and an upgrade ends older sessions.

The tests run against the real migrations with the real roles: the MCP server's role
(``audit_user``) and the admin GUI's role (``audit_admin_user``) log in with their own
passwords, through :class:`PostgresAccessStore` as the services use it.

A test marked ``xfail(strict=True)`` records a finding of this review; once it is fixed
the test passes, the strict xfail turns red and the marker goes in the same pull request.

Needs ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser), like hacore's tests.
"""

from __future__ import annotations

import json
import os
import secrets
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import SecretStr

from hacore import migrations as mig
from xomtra_mcp import ha_auth
from xomtra_mcp.access import (
    DirectoryEntry,
    PostgresAccessStore,
    session_ends,
)
from xomtra_mcp.admin.app import AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.ha_auth import HomeAssistantTokenVerifier, RoleMap

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")

DAY = timedelta(days=1)
LABEL = "session_without_directory"


@dataclass
class Db:
    name: str
    roles: dict[str, str]  # audit_user (MCP server), audit_admin_user (admin GUI)
    password: str
    migrate: Callable[[bool], None]

    def dsn(self, key: str | None = None) -> str:
        import psycopg2.extensions

        assert DSN
        parts = psycopg2.extensions.parse_dsn(DSN)
        parts["dbname"] = self.name
        if key is not None:
            parts["user"], parts["password"] = self.roles[key], self.password
        return str(psycopg2.extensions.make_dsn(**parts))

    def rows(
        self, sql: str, args: tuple[Any, ...] = (), key: str | None = None
    ) -> list[tuple[Any, ...]]:
        import psycopg2

        with closing(psycopg2.connect(self.dsn(key))) as conn, conn, conn.cursor() as cur:
            cur.execute(sql, args)
            return list(cur.fetchall()) if cur.description else []

    def mcp(self) -> PostgresAccessStore:
        return PostgresAccessStore(self.dsn("audit_user"))

    def admin(self) -> PostgresAccessStore:
        return PostgresAccessStore(self.dsn("audit_admin_user"))

    def age(self, sid: str, days: float) -> None:
        """The session started ``days`` earlier (its stored end moves with it)."""
        self.rows(
            "UPDATE access.session SET created_at = created_at - %s,"
            " expires_at = expires_at - %s WHERE id = %s",
            (timedelta(days=days), timedelta(days=days), sid),
        )

    def listed(self, user: str, ago: timedelta | None) -> None:
        """When the admin GUI last listed the user (None: never)."""
        if ago is None:
            self.rows(
                "UPDATE access.ha_user SET directory_at = NULL WHERE ha_user_id = %s", (user,)
            )
        else:
            self.rows(
                "UPDATE access.ha_user SET directory_at = now() - %s WHERE ha_user_id = %s",
                (ago, user),
            )


@pytest.fixture
def db() -> Iterator[Db]:
    """An empty database with its own roles; ``migrate(before)`` applies the audit
    migrations, all of them or only those before this change (an older installation)."""
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    suffix = uuid.uuid4().hex[:10]
    roles = {
        "audit_user": f"negsd_mcp_{suffix}",
        "audit_admin_user": f"negsd_admin_{suffix}",
        "ops_user": f"negsd_ops_{suffix}",
    }
    password = secrets.token_hex(16)
    name = f"negsd_{suffix}"
    su = psycopg2.connect(DSN)
    su.autocommit = True
    with su.cursor() as cur:
        for role in roles.values():
            cur.execute(f"CREATE ROLE {role} LOGIN PASSWORD %s", (password,))
        cur.execute(f"CREATE DATABASE {name}")

    def migrate(before: bool = False) -> None:
        audit = mig.load("audit")
        if before:
            (step,) = [m for m in audit.migrations if m.label.endswith(LABEL)]
            older = tuple(m for m in audit.migrations if m.version < step.version)
            audit = mig.Component(audit.name, older, audit.repeatable)
        params = mig.Params({**roles, "audit_db": name}, {"audit_retention_days": 90})
        with closing(psycopg2.connect(DSN, dbname=name)) as conn:
            mig.migrate(conn, audit, params, lambda n: '"' + n.replace('"', '""') + '"', "test")

    try:
        yield Db(name, roles, password, migrate)
    finally:
        with su.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            for role in roles.values():
                cur.execute(f"DROP ROLE IF EXISTS {role}")
        su.close()


@pytest.fixture
def migrated(db: Db) -> Db:
    db.migrate(False)
    return db


def _sign_in(db: Db, sid: str = "rt-1", user: str = "u1", admin: bool = True) -> None:
    """What the MCP server records at a connector sign-in (ha_auth.checked_claims)."""
    store = db.mcp()
    store.ha_user_seen(user, "Jana", admin)
    store.session_touch(sid, ha_auth.IDP, user, "Jana", 180)


def _length(db: Db, sid: str = "rt-1") -> timedelta:
    state = db.mcp().session_check(sid)
    assert state is not None
    return state.session.expires_at - state.session.created_at


def _verifier(db: Db) -> HomeAssistantTokenVerifier:
    return HomeAssistantTokenVerifier(
        ha_url="http://ha.invalid",
        role_map=RoleMap(),
        store=db.mcp(),
        require_mfa=True,
        session_days=180,
        cache_seconds=0,
        audit=MemoryAuditSink(),
    )


# ---- a removed HA user without the directory ---------------------------------------------


async def test_removed_user_without_directory_has_no_session_after_30_days(migrated: Db) -> None:
    """Without the directory nothing tells xomtra the user is gone (is_active stays true):
    the 30 days are the only bound, checked on every renewal of the connector."""
    db = migrated
    _sign_in(db)
    assert _length(db) == 30 * DAY
    db.age("rt-1", 29)
    state = db.mcp().session_check("rt-1")
    assert state is not None
    assert state.is_active
    assert state.session.active()
    assert (await _verifier(db).session_claims(state))["sid"] == "rt-1"
    db.age("rt-1", 1 + 1 / 1440)  # 30 days and a minute
    state = db.mcp().session_check("rt-1")
    assert state is not None
    assert state.is_active  # nothing knows the user was removed in HA ...
    assert not state.session.active()  # ... still the sign-in has ended
    with pytest.raises(ha_auth.RefusedError, match="has ended"):
        await _verifier(db).session_claims(state)


def test_session_without_a_user_row_is_short(migrated: Db) -> None:
    """A session whose HA user has no row (never listed, never recorded) gets no 180 days."""
    db = migrated
    db.mcp().session_touch("rt-x", ha_auth.IDP, "nobody", "X", 180)
    assert _length(db, "rt-x") == 30 * DAY
    db.age("rt-x", 31)
    state = db.mcp().session_check("rt-x")
    assert state is not None
    assert not state.session.active()


def test_repeated_writes_of_the_mcp_role_do_not_lengthen(migrated: Db) -> None:
    """Writes the MCP server's role may make again (a repeated session record with any
    length, the user seen again as an administrator) neither move the start of a
    sign-in nor make the directory count."""
    db = migrated
    _sign_in(db)
    db.age("rt-1", 31)
    ((started, stored),) = db.rows("SELECT created_at, expires_at FROM access.session")
    store = db.mcp()
    for _ in range(3):
        store.ha_user_seen("u1", "Jana", True)
        row = store.session_touch("rt-1", ha_auth.IDP, "u1", "Jana", 365)
        assert not row.active()
    assert db.rows("SELECT created_at, expires_at FROM access.session") == [(started, stored)]
    assert db.rows("SELECT directory_at FROM access.ha_user") == [(None,)]
    state = store.session_check("rt-1")
    assert state is not None
    assert not state.session.active()


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE access.ha_user SET directory_at = now()",
        "UPDATE access.session SET created_at = now()",
        "UPDATE access.session SET expires_at = now() + interval '180 days'",
        "INSERT INTO access.session (id, idp, subject, expires_at) VALUES ('x', 'ha', 'u1', now())",
        'SELECT access.ha_directory_sync(\'[{"id": "u1"}]\'::jsonb)',
        "SELECT access.session_ends('ha', now(), now(), now())",
    ],
)
def test_mcp_role_cannot_write_what_decides_the_end(migrated: Db, sql: str) -> None:
    import psycopg2

    _sign_in(migrated)
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        migrated.rows(sql, (), "audit_user")


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE access.ha_user SET directory_at = now()",
        "UPDATE access.session SET created_at = now()",
        "UPDATE access.session SET expires_at = now() + interval '180 days'",
    ],
)
def test_admin_role_sets_the_directory_only_by_listing(migrated: Db, sql: str) -> None:
    """The admin GUI's role reaches directory_at only through access.ha_directory_sync."""
    import psycopg2

    _sign_in(migrated)
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        migrated.rows(sql, (), "audit_admin_user")


# ---- the one-day window ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ago", "length"),
    [
        ("interval '1 day'", 180 * DAY),
        ("interval '1 day' + interval '1 microsecond'", 30 * DAY),
        ("interval '23 hours 59 minutes'", 180 * DAY),
        ("interval '-1 minute'", 180 * DAY),  # clock of the admin GUI ahead: still listed
    ],
)
def test_directory_window_boundary(migrated: Db, ago: str, length: timedelta) -> None:
    """now() is fixed within a transaction: the boundary is checked to the microsecond.
    Placing directory_at relative to that now() needs the owner in the same transaction,
    so the check runs under SET ROLE of the MCP role (its grants, not its login). The
    in-memory store's rule (Python ``session_ends``) must give the same instant."""
    db = migrated
    _sign_in(db)
    import psycopg2

    with closing(psycopg2.connect(db.dsn())) as conn, conn, conn.cursor() as cur:
        cur.execute(f"UPDATE access.ha_user SET directory_at = now() - ({ago})")
        cur.execute("SELECT now(), directory_at FROM access.ha_user")
        now, listed = cur.fetchone()
        cur.execute(f"SET ROLE {db.roles['audit_user']}")
        cur.execute("SELECT idp, created_at, expires_at FROM access.session_check('rt-1')")
        idp, created, ends = cur.fetchone()
    assert ends - created == length
    stored = db.rows("SELECT expires_at FROM access.session WHERE id = 'rt-1'")
    assert session_ends(idp, created, stored[0][0], listed, now) == ends


def test_python_rule_at_the_boundary() -> None:
    """The in-memory store's rule (Python ``session_ends``) on its own, without a clock."""
    now = datetime(2026, 12, 1, 3, tzinfo=UTC)
    start, full = now - 31 * DAY, now + 149 * DAY
    assert session_ends("ha", start, full, now - DAY, now) == full
    assert session_ends("ha", start, full, now - DAY - timedelta(microseconds=1), now) == (
        start + 30 * DAY
    )
    assert session_ends("ha", start, full, now + timedelta(minutes=1), now) == full


TIME_ZONES = ["UTC", "Europe/Prague", "America/New_York", "Pacific/Auckland"]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="N204-1 (low): interval '30 days' and '1 day' count calendar days in the "
    "session's TimeZone, so across a DST change the end moves by an hour with the "
    "TimeZone of the connection",
)
@pytest.mark.parametrize("zone", ["Europe/Prague", "America/New_York"])
def test_end_does_not_depend_on_the_connection_time_zone(migrated: Db, zone: str) -> None:
    """A sign-in on 2026-10-10 12:00 UTC: 30 days later crosses the end of summer time in
    Europe and the US. The end is an instant, the same for
    the MCP server and the admin GUI whatever TimeZone their connections have."""
    import psycopg2

    db = migrated
    _sign_in(db)
    db.rows(
        "UPDATE access.session SET created_at = '2026-10-10 12:00Z',"
        " expires_at = timestamptz '2026-10-10 12:00Z' + interval '4320 hours'"
    )
    ends = {}
    for tz in ("UTC", zone):
        with closing(psycopg2.connect(db.dsn("audit_user"))) as conn, conn.cursor() as cur:
            cur.execute("SELECT set_config('TimeZone', %s, false)", (tz,))
            cur.execute("SELECT expires_at FROM access.session_check('rt-1')")
            ends[tz] = cur.fetchone()[0]
    assert ends[zone] == ends["UTC"]


def test_window_does_not_depend_on_the_connection_time_zone(migrated: Db) -> None:
    """Listed 23 h 30 min ago, across no DST change in any zone checked here: listed."""
    import psycopg2

    db = migrated
    _sign_in(db)
    db.listed("u1", timedelta(hours=23, minutes=30))
    for tz in TIME_ZONES:
        with closing(psycopg2.connect(db.dsn("audit_user"))) as conn, conn.cursor() as cur:
            cur.execute("SELECT set_config('TimeZone', %s, false)", (tz,))
            cur.execute("SELECT expires_at - created_at FROM access.session_check('rt-1')")
            assert cur.fetchone() == (180 * DAY,), tz


# ---- the directory appears and goes away -------------------------------------------------


def test_lost_directory_shortens_and_a_removal_ends_at_once(migrated: Db) -> None:
    db = migrated
    _sign_in(db, "rt-old")
    _sign_in(db, "rt-new", "u2", admin=False)
    db.age("rt-old", 40)
    db.age("rt-new", 10)
    admin = db.admin()
    admin.ha_directory_sync([DirectoryEntry("u1", True, True), DirectoryEntry("u2", True, False)])
    assert _length(db, "rt-old") == 180 * DAY
    assert _length(db, "rt-new") == 180 * DAY
    # The token of HA loses its admin rights: the listing stops; a day later 30 days apply.
    db.listed("u1", 25 * timedelta(hours=1))
    db.listed("u2", 25 * timedelta(hours=1))
    old, new = db.mcp().session_check("rt-old"), db.mcp().session_check("rt-new")
    assert old is not None
    assert not old.session.active()
    assert new is not None
    assert new.session.active()
    assert new.session.expires_at - new.session.created_at == 30 * DAY
    # With the directory a removal ends the sign-in at once, whatever its age.
    admin.ha_directory_sync([DirectoryEntry("u1", True, True)])
    new = db.mcp().session_check("rt-new")
    assert new is not None
    assert new.is_active is False


def test_empty_listing_does_not_count_as_a_directory(migrated: Db) -> None:
    """HA always lists its owner: an empty listing is no listing and makes nothing fresh."""
    db = migrated
    _sign_in(db)
    db.age("rt-1", 31)
    assert db.rows("SELECT access.ha_directory_sync('[]'::jsonb)", (), "audit_admin_user") == [(0,)]
    state = db.mcp().session_check("rt-1")
    assert state is not None
    assert not state.session.active()


# ---- the admin GUI shows the same end ----------------------------------------------------


def _admin_settings() -> AdminSettings:
    values: dict[str, Any] = {
        "auth_mode": "entra",
        "base_url": "https://mcp.example.org",
        "entra_tenant_id": "00000000-0000-0000-0000-000000000001",
        "entra_client_id": "00000000-0000-0000-0000-000000000002",
        "entra_client_secret": SecretStr("secret"),
        "admin_session_key": SecretStr("s" * 40),
    }
    return AdminSettings(**values)


@pytest.mark.parametrize("listed", [None, timedelta(minutes=5), 2 * DAY])
@pytest.mark.parametrize("age", [10, 31])
def test_admin_gui_shows_the_end_the_mcp_server_applies(
    migrated: Db, listed: timedelta | None, age: int
) -> None:
    db = migrated
    _sign_in(db)
    db.age("rt-1", age)
    db.listed("u1", listed)
    state = db.mcp().session_check("rt-1")
    assert state is not None
    (shown,) = db.admin().sessions()
    assert shown.expires_at == state.session.expires_at
    assert shown.active() == state.session.active()
    app = AdminApp(_admin_settings(), data=None, audit=MemoryAuditSink(), access=db.admin())
    html = app._connectors_section([shown])
    assert ("/access/disconnect" in html) is state.session.active()
    assert ("<td>ended</td>" in html) is not state.session.active()


# ---- the upgrade -------------------------------------------------------------------------


def test_upgrade_ends_old_sessions_without_the_directory(db: Db) -> None:
    """An installation before this change: sessions of 180 days. After the upgrade, those
    older than 30 days end where the directory does not list the user; the stored rows
    stay as they were (the directory can lengthen them again)."""
    db.migrate(True)
    for sid, user, age in (("rt-old", "u1", 40), ("rt-young", "u2", 10), ("rt-listed", "u3", 40)):
        db.rows("SELECT access.ha_user_seen(%s, 'X', false)", (user,), "audit_user")
        db.rows(
            "SELECT id FROM access.session_touch(%s, 'ha', %s, 'X', 180)", (sid, user), "audit_user"
        )
        db.age(sid, age)
    db.rows(
        "SELECT access.ha_directory_sync(%s::jsonb)",
        (json.dumps([{"id": u, "is_active": True} for u in ("u1", "u2", "u3")]),),
        "audit_admin_user",
    )
    db.listed("u1", 3 * DAY)
    db.listed("u2", None)
    before = db.rows("SELECT id, created_at, expires_at FROM access.session ORDER BY id")
    old = db.mcp().session_check("rt-old")
    assert old is not None
    assert old.session.active()
    db.migrate(False)
    assert db.rows("SELECT id, created_at, expires_at FROM access.session ORDER BY id") == before
    old, young, listed = (db.mcp().session_check(s) for s in ("rt-old", "rt-young", "rt-listed"))
    assert old is not None
    assert not old.session.active()
    assert young is not None
    assert young.session.active()
    assert young.session.expires_at - young.session.created_at == 30 * DAY
    assert listed is not None
    assert listed.session.active()
    assert listed.session.expires_at - listed.session.created_at == 180 * DAY


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="N204-2 (low): the page Users calls the directory current while any user was "
    "ever listed, the sessions count it only for a day",
)
async def test_users_page_says_the_directory_is_gone_when_sessions_are_short(
    migrated: Db,
) -> None:
    """The admin GUI says what the sessions apply: a listing older than a day is no
    directory, so the page asks the admin to disconnect removed users by hand."""
    db = migrated
    _sign_in(db)
    db.listed("u1", 2 * DAY)
    app = AdminApp(_admin_settings(), data=None, audit=MemoryAuditSink(), access=db.admin())
    html = await app._ha_users_section()
    assert _length(db) == 30 * DAY
    assert "does not see the users of Home Assistant" in html
