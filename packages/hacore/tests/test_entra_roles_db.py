"""Migration 0010 (ADR 126 A2, RM-043 PR 2b): Entra users get no role from the app roles,
the last active xomtra.Admin keeps the role (one lock, also for two admins at once), and
only well-formed listings of HA's users stamp the directory's age.

Like test_migrations.py these need ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser).
"""

from __future__ import annotations

import os
import re
import threading
import uuid
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from hacore import migrations as mig

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
needs_pg = pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")
ROLES = {"audit_user": "ent_audit", "audit_admin_user": "ent_admin", "ops_user": "ent_ops"}
MCP, GUI = ROLES["audit_user"], ROLES["audit_admin_user"]
ADMIN, READER = "xomtra.Admin", "xomtra.Reader"

pytestmark = [pytest.mark.postgres, needs_pg]


@pytest.fixture
def pg() -> Iterator[Any]:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"ent_{uuid.uuid4().hex[:12]}"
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


def _set(connect: Any, p: str, role: str | None) -> str:
    return _as(connect, GUI, SET_ROLE, _role_args(p, role))[0][0]


def _seen(connect: Any, p: str, app_role: str | None) -> Any:
    return _as(connect, GUI, "SELECT access.entra_user_seen(%s, 'N', 'n', %s)", (p, app_role))[0][0]


def test_app_roles_give_no_role(pg: Any) -> None:
    assert _seen(pg, "entra:t:a", ADMIN) is None
    assert _seen(pg, "entra:t:a", ADMIN) is None  # nor at a later sign-in
    assert _as(pg, GUI, "SELECT access.principal_role('entra:t:a')") == [(None,)]
    assert _set(pg, "entra:t:a", ADMIN) == "ok"
    assert _seen(pg, "entra:t:a", READER) == ADMIN  # the role stays xomtra's
    # A connector-first user is not seeded at the GUI sign-in either.
    _as(pg, MCP, "SELECT access.entra_user_seen_connector('entra:t:c', 'C', 'c')")
    assert _seen(pg, "entra:t:c", ADMIN) is None


def test_the_last_active_admin_keeps_the_role(pg: Any) -> None:
    for p in ("entra:t:a", "entra:t:b"):
        _seen(pg, p, None)
    assert _set(pg, "entra:t:a", ADMIN) == "ok"
    for role in (READER, None):
        assert _set(pg, "entra:t:a", role) == "last_admin"
    assert _set(pg, "entra:t:nobody", READER) == "unknown"
    assert _set(pg, "entra:t:b", ADMIN) == "ok"
    assert _set(pg, "entra:t:a", READER) == "ok"
    assert _set(pg, "entra:t:b", None) == "last_admin"
    # An inactive admin does not count as the other admin.
    _set(pg, "entra:t:a", ADMIN)
    _as(pg, None, "UPDATE access.entra_user SET is_active = false WHERE principal = 'entra:t:a'")
    assert _set(pg, "entra:t:b", READER) == "last_admin"
    assert _as(pg, None, "SELECT principal, role FROM access.entra_user ORDER BY 1") == [
        ("entra:t:a", ADMIN),
        ("entra:t:b", ADMIN),
    ]


def test_two_admins_demoting_each_other_at_once(pg: Any) -> None:
    """One lock for every change: of two concurrent demotions one is refused."""
    for p in ("entra:t:a", "entra:t:b"):
        _seen(pg, p, None)
        _set(pg, p, ADMIN)
    results: dict[str, str] = {}
    first = pg()
    try:
        cur = first.cursor()
        cur.execute(f"SET ROLE {GUI}")
        cur.execute(
            "SELECT access.set_entra_user_role('entra:t:a', %s, 'b', 'entra:t:a')", (READER,)
        )
        results["a"] = cur.fetchone()[0]

        def other() -> None:
            results["b"] = _set(pg, "entra:t:b", READER)

        thread = threading.Thread(target=other)
        thread.start()
        thread.join(timeout=1)
        assert thread.is_alive()  # waits for the first transaction's lock
        first.commit()
        thread.join(timeout=10)
    finally:
        first.close()
    assert results == {"a": "ok", "b": "last_admin"}
    admins = _as(pg, None, "SELECT count(*) FROM access.entra_user WHERE role = %s", (ADMIN,))
    assert admins == [(1,)]


def psycopg2_errors() -> Any:
    return pytest.importorskip("psycopg2.errors")


def _set_by(connect: Any, p: str, role: str | None, by: str | None) -> str:
    sql = "SELECT access.set_entra_user_role(%s, %s, 'adm', %s)"
    return _as(connect, GUI, sql, (p, role, by))[0][0]


def test_only_known_roles_and_admin_callers(pg: Any) -> None:
    """Review of #268: L2 an unknown or deleted role is refused; L1 the caller must be an
    active xomtra.Admin, checked under the same lock (NULL: the one-time setup code)."""
    for p in ("entra:t:a", "entra:t:b"):
        _seen(pg, p, None)
    assert _set(pg, "entra:t:a", ADMIN) == "ok"
    assert _set(pg, "entra:t:b", "x.Energy") == "unknown_role"
    _as(pg, None, "INSERT INTO access.role (name, deleted_at) VALUES ('x.Gone', now())")
    assert _set(pg, "entra:t:b", "x.Gone") == "unknown_role"
    assert _set_by(pg, "entra:t:b", READER, "entra:t:b") == "not_admin"
    # A missing caller is refused; the setup link may only make an admin.
    for role in (READER, None, ADMIN):
        assert _set_by(pg, "entra:t:b", role, None) == "not_admin"
    for role in (READER, None):
        assert _set_by(pg, "entra:t:a", role, "setup:one-time-code") == "not_admin"
    sql = "SELECT access.set_entra_user_role('entra:t:b', 'xomtra.Reader', 'adm')"
    with pytest.raises(psycopg2_errors().UndefinedFunction):  # no default caller
        _as(pg, GUI, sql)
    assert _set_by(pg, "entra:t:b", READER, "entra:t:nobody") == "not_admin"
    assert _set_by(pg, "entra:t:b", READER, "entra:t:a") == "ok"
    assert _as(pg, None, "SELECT role FROM access.entra_user WHERE principal = 'entra:t:b'") == [
        (READER,)
    ]


def test_a_caller_demoted_meanwhile_changes_nothing(pg: Any) -> None:
    """L1: admin b changes a role while admin a demotes b; b's change waits for the lock
    and is refused once b is no admin."""
    for p in ("entra:t:a", "entra:t:b", "entra:t:c"):
        _seen(pg, p, None)
    for p in ("entra:t:a", "entra:t:b"):
        _set(pg, p, ADMIN)
    results: dict[str, str] = {}
    first = pg()
    try:
        cur = first.cursor()
        cur.execute(f"SET ROLE {GUI}")
        cur.execute(
            "SELECT access.set_entra_user_role('entra:t:b', %s, 'a', 'entra:t:a')", (READER,)
        )
        results["a"] = cur.fetchone()[0]

        def other() -> None:
            results["b"] = _set_by(pg, "entra:t:c", ADMIN, "entra:t:b")

        thread = threading.Thread(target=other)
        thread.start()
        thread.join(timeout=1)
        assert thread.is_alive()  # waits for the first transaction's lock
        first.commit()
        thread.join(timeout=10)
    finally:
        first.close()
    assert results == {"a": "ok", "b": "not_admin"}
    rows = _as(pg, None, "SELECT principal, role FROM access.entra_user ORDER BY 1")
    assert rows == [("entra:t:a", ADMIN), ("entra:t:b", READER), ("entra:t:c", None)]


def test_no_direct_update_of_entra_users(pg: Any) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    _seen(pg, "entra:t:a", None)
    _set(pg, "entra:t:a", ADMIN)
    for role in (GUI, MCP):
        for sql in (
            "UPDATE access.entra_user SET role = NULL",
            "UPDATE access.entra_user SET is_active = false",
        ):
            with pytest.raises(psycopg2.Error) as err:
                _as(pg, role, sql)
            assert err.value.pgcode == "42501", (role, sql)
    with pytest.raises(psycopg2.Error) as err:
        _as(pg, MCP, "SELECT access.set_entra_user_role('entra:t:a', NULL, 'x', 'entra:t:a')")
    assert err.value.pgcode == "42501"


@pytest.mark.parametrize(
    "listing",
    [
        "[1]",
        "[{}]",
        '[{"id": 1}]',
        '[{"id": null}]',
        '[{"id":"a"}, 2]',
        '["a"]',
        '[{"id":"a","is_active":"yes"}]',
        '[{"id":"a","is_admin":1}]',
        '[{"id":"a","is_admin":true}]',  # N268-3: both flags are required
        # Not an array: changes nothing and raises no error (review of #268).
        '{"id":"a","is_active":true,"is_admin":true}',
        '"a"',
        "7",
        "null",
    ],
)
def test_malformed_listings_change_nothing(pg: Any, listing: str) -> None:
    _as(pg, GUI, "SELECT access.ha_user_seen('a', 'A', true)")
    _as(pg, None, "UPDATE access.ha_directory SET listed_at = now() - interval '20 days'")
    _as(pg, GUI, "SELECT access.ha_directory_sync(%s::jsonb)", (listing,))
    age = _as(pg, None, "SELECT now() - listed_at > interval '19 days' FROM access.ha_directory")
    assert age == [(True,)]
    assert _as(pg, None, "SELECT is_active, is_admin FROM access.ha_user") == [(True, True)]
    _as(
        pg,
        GUI,
        "SELECT access.ha_directory_sync(%s::jsonb)",
        ('[{"id":"a","is_active":true,"is_admin":true}]',),
    )
    assert _as(
        pg, None, "SELECT now() - listed_at < interval '1 minute' FROM access.ha_directory"
    ) == [(True,)]


def test_token_without_owner_is_audited(pg: Any) -> None:
    """Review of #268: the end of a token without an owner is in the audit log, at the
    upgrade (once) and at a later insert."""
    _as(
        pg,
        GUI,
        "INSERT INTO access.token (id, token_hash, owner, description, role) "
        "VALUES ('late', 'x'::bytea, 'x', 'd', 'xomtra.Admin')",
    )
    rows = _as(
        pg,
        None,
        "SELECT arguments ->> 'token', arguments ->> 'source', "
        "(arguments ->> 'expires_at')::timestamptz <= now() + interval '30 days 1 minute' "
        "FROM audit.tool_call WHERE tool = 'access:token_without_owner'",
    )
    assert rows == [("late", "insert", True)]


def test_ownerless_tokens_are_audited_once_at_the_upgrade() -> None:
    """Review of #268: migration 0010 writes one audit row for every active token without
    an owner that exists before it; revoked and owned tokens, and tokens already in the
    audit, get none."""
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"ent_{uuid.uuid4().hex[:12]}"
    root = psycopg2.connect(DSN)
    root.autocommit = True
    with root.cursor() as cur:
        cur.execute(f"CREATE DATABASE {name}")

    def connect() -> Any:
        return psycopg2.connect(DSN, dbname=name)

    def upgrade(*, before: bool) -> None:
        audit = mig.load("audit")
        if before:
            upto = next(i for i, m in enumerate(audit.migrations) if "entra_roles" in m.label)
            audit = mig.Component(audit.name, audit.migrations[:upto], audit.repeatable)
        params = mig.Params({**ROLES, "audit_db": name}, {"audit_retention_days": 90})
        with closing(connect()) as conn:
            mig.migrate(conn, audit, params, lambda n: '"' + n.replace('"', '""') + '"', "t")

    try:
        upgrade(before=True)
        _as(
            connect,
            None,
            "INSERT INTO access.token (id, token_hash, owner, description, role, "
            "user_principal, revoked_at) VALUES "
            "('old', 'a'::bytea, 'x', 'd', 'xomtra.Admin', NULL, NULL), "
            "('gone', 'b'::bytea, 'x', 'd', 'xomtra.Admin', NULL, now()), "
            "('mine', 'c'::bytea, 'x', 'd', 'xomtra.Admin', 'ha:u', NULL), "
            "('seen', 'd'::bytea, 'x', 'd', 'xomtra.Admin', NULL, NULL)",
        )
        _as(
            connect,
            None,
            "INSERT INTO audit.tool_call (ts, tool, arguments, decision, outcome) VALUES "
            "(now(), 'access:token_without_owner', '{\"token\": \"seen\"}', 'allowed', 'ok')",
        )
        upgrade(before=False)
        upgrade(before=False)  # a second run changes nothing
        rows = _as(
            connect,
            None,
            "SELECT arguments ->> 'token', arguments ->> 'source' FROM audit.tool_call "
            "WHERE tool = 'access:token_without_owner' ORDER BY 1",
        )
        assert rows == [("old", "upgrade"), ("seen", None)]
    finally:
        with root.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        root.close()


def test_readers_of_the_audit_table_are_pinned() -> None:
    """Review of #268: audit.tool_call also holds events that are no tool call
    (``admin:*``, ``access:*``, docs/security.md section 5). Its readers list records or
    delete old ones; none counts decisions. A new reader is checked against that."""
    root = Path(__file__).resolve().parents[3]
    readers = sorted(
        str(path.relative_to(root))
        for base in ("packages/hacore/src", "services/mcp-server/src", "services/ingest")
        for path in (root / base).rglob("*")
        if path.suffix in {".py", ".sql"}
        and re.search(r"FROM\s+audit\.tool_call", path.read_text(), re.IGNORECASE)
    )
    assert readers == [
        "packages/hacore/src/hacore/migrations/audit/0003_time_zone_upgrade.sql",
        "packages/hacore/src/hacore/migrations/audit/0010_entra_roles_last_admin.sql",
        "packages/hacore/src/hacore/migrations/audit/R_audit_retention.sql",
        "services/mcp-server/src/xomtra_mcp/admin/app.py",
    ]
