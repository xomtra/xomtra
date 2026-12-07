"""Independent negative tests of audit migration 0010 (ADR 126 A2, RM-043 PR 2b).

Written by another session than the change (ADR 104), from ADR 126 (A2a, A2b, O12, O13)
and docs/security.md section 3:

* A2a: Entra only says who a user is. An app role (``xomtra.Admin`` above all) gives no
  role in xomtra, for a new user, a user the connector recorded first, a user without a
  role and an inactive user; only the page Users (``access.set_entra_user_role``) does.
* A2b: the last active ``xomtra.Admin`` keeps the role, whatever the new value, and also
  when two or three admins demote each other at the same time (real concurrent
  transactions against Postgres, repeated).
* Only ``access.set_entra_user_role`` changes an Entra user's role: no table privilege of
  the admin GUI's or the MCP server's role reaches ``access.entra_user``.
* A listing of HA's users in the wrong shape renews neither the directory's age nor the
  users' flags.

Since review round 3 of #268 every role change names an admin caller: the fixtures
(``SET_ROLE``, ``_race``) pass one, and ``set_entra_user_role`` has four arguments. This
session reviewed those changes of #268's author and keeps them: the assertions are the
same, and the targeted breaks still fail a test.

Needs ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser), like test_migrations.py.
"""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Iterator
from contextlib import closing, suppress
from typing import Any

import pytest

from hacore import migrations as mig

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
needs_pg = pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")
ROLES = {"audit_user": "nla_audit", "audit_admin_user": "nla_admin", "ops_user": "nla_ops"}
MCP, GUI = ROLES["audit_user"], ROLES["audit_admin_user"]
ADMIN, READER = "xomtra.Admin", "xomtra.Reader"

pytestmark = [pytest.mark.postgres, needs_pg]


@pytest.fixture
def pg() -> Iterator[Any]:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"nla_{uuid.uuid4().hex[:12]}"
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


def _seen(connect: Any, p: str, app_role: str | None) -> Any:
    return _as(connect, GUI, "SELECT access.entra_user_seen(%s, 'N', 'n', %s)", (p, app_role))[0][0]


def _set(connect: Any, p: str, role: str | None) -> str:
    return str(_as(connect, GUI, SET_ROLE, _role_args(p, role))[0][0])


def _admins(connect: Any) -> int:
    rows = _as(
        connect,
        None,
        "SELECT count(*) FROM access.entra_user WHERE role = %s AND is_active",
        (ADMIN,),
    )
    return int(rows[0][0])


def _role(connect: Any, p: str) -> Any:
    return _as(connect, GUI, "SELECT access.principal_role(%s)", (p,))[0][0]


# ---- A2a: app roles give no role ---------------------------------------------------

APP_ROLES = [ADMIN, READER, "xomtra.admin", " xomtra.Admin", "Admin", "", None]


@pytest.mark.parametrize("app_role", APP_ROLES)
def test_a_new_entra_user_gets_no_role_from_any_app_role(pg: Any, app_role: Any) -> None:
    assert _seen(pg, "entra:t:new", app_role) is None
    assert _seen(pg, "entra:t:new", ADMIN) is None  # nor at the next sign-in
    assert _role(pg, "entra:t:new") is None
    row = _as(pg, None, "SELECT role, changed_at FROM access.entra_user")
    assert row == [(None, None)]
    assert _as(pg, None, "SELECT access.owner_role('entra:t:new')") == [(None,)]


def test_a_connector_first_user_is_not_seeded_at_the_gui_sign_in(pg: Any) -> None:
    """Before 0010 a row the connector recorded (role_seeded false, no change by an admin)
    took the app role at the first admin GUI sign-in; that was the last seeding path."""
    assert _as(pg, MCP, "SELECT access.entra_user_seen_connector('entra:t:c', 'C', 'c')") == [
        (None,)
    ]
    assert _as(pg, None, "SELECT role_seeded, changed_at FROM access.entra_user") == [(False, None)]
    assert _seen(pg, "entra:t:c", ADMIN) is None
    assert _role(pg, "entra:t:c") is None
    # The connector after that still sees no role.
    assert _as(pg, MCP, "SELECT access.entra_user_seen_connector('entra:t:c', 'C', 'c')") == [
        (None,)
    ]


def test_an_app_role_changes_no_role_given_in_xomtra(pg: Any) -> None:
    _seen(pg, "entra:t:boss", None)  # review of #268: a role is given by an admin
    _set(pg, "entra:t:boss", ADMIN)
    _seen(pg, "entra:t:r", None)
    assert _set(pg, "entra:t:r", READER) == "ok"
    assert _seen(pg, "entra:t:r", ADMIN) == READER
    assert _role(pg, "entra:t:r") == READER
    assert _set(pg, "entra:t:r", None) == "ok"  # removed by an admin
    assert _seen(pg, "entra:t:r", ADMIN) is None
    assert _role(pg, "entra:t:r") is None


def test_an_inactive_user_gets_nothing_from_an_app_role(pg: Any) -> None:
    _seen(pg, "entra:t:a", None)
    _set(pg, "entra:t:a", ADMIN)
    _seen(pg, "entra:t:i", None)
    _set(pg, "entra:t:i", READER)
    _as(pg, None, "UPDATE access.entra_user SET is_active = false WHERE principal = 'entra:t:i'")
    assert _seen(pg, "entra:t:i", ADMIN) is None
    assert _role(pg, "entra:t:i") is None
    assert _as(pg, None, "SELECT role FROM access.entra_user WHERE principal = 'entra:t:i'") == [
        (READER,)
    ]


def test_seen_takes_the_app_role_argument_from_nobody(pg: Any) -> None:
    """The MCP server's role cannot call the GUI's sign-in function, PUBLIC neither."""
    psycopg2 = pytest.importorskip("psycopg2")
    for role in (MCP, ROLES["ops_user"]):
        with pytest.raises(psycopg2.Error) as err:
            _as(pg, role, "SELECT access.entra_user_seen('entra:t:x', 'X', 'x', %s)", (ADMIN,))
        assert err.value.pgcode == "42501", role
    public = _as(
        pg,
        None,
        "SELECT has_function_privilege('public', "
        "'access.entra_user_seen(text, text, text, text)'::regprocedure, 'EXECUTE')",
    )
    assert public == [(False,)]


# ---- A2b: the last active admin ------------------------------------------------------


@pytest.mark.parametrize(
    "new_role", [READER, None, "x.Energy", "", "xomtra.admin", " xomtra.Admin", "xomtra.Admin "]
)
def test_the_last_admin_keeps_the_role_whatever_the_new_value(pg: Any, new_role: Any) -> None:
    _seen(pg, "entra:t:a", None)
    assert _set(pg, "entra:t:a", ADMIN) == "ok"
    assert _set(pg, "entra:t:a", new_role) == "last_admin"
    assert _role(pg, "entra:t:a") == ADMIN
    assert _as(pg, None, "SELECT changed_by FROM access.entra_user") == [("adm",)]


def test_setting_admin_again_on_the_last_admin_is_allowed(pg: Any) -> None:
    _seen(pg, "entra:t:a", None)
    _set(pg, "entra:t:a", ADMIN)
    assert _set(pg, "entra:t:a", ADMIN) == "ok"
    assert _admins(pg) == 1


def test_lookalike_admin_roles_do_not_count_as_another_admin(pg: Any) -> None:
    """Only exactly ``xomtra.Admin`` and active counts as the other admin."""
    _seen(pg, "entra:t:a", None)
    _set(pg, "entra:t:a", ADMIN)
    for i, fake in enumerate(["xomtra.admin", " xomtra.Admin", "xomtra.Admin ", "Admin"]):
        _seen(pg, f"entra:t:f{i}", None)
        _as(
            pg,
            None,
            "UPDATE access.entra_user SET role = %s WHERE principal = %s",
            (fake, f"entra:t:f{i}"),
        )
    _seen(pg, "entra:t:off", None)
    _set(pg, "entra:t:off", ADMIN)
    _as(pg, None, "UPDATE access.entra_user SET is_active = false WHERE principal = 'entra:t:off'")
    assert _set(pg, "entra:t:a", READER) == "last_admin"
    assert _role(pg, "entra:t:a") == ADMIN


def test_an_ha_admin_is_no_other_admin_for_entra(pg: Any) -> None:
    """HA's administrators are xomtra.Admin with the HA sign-in; in access.entra_user
    only Entra admins count (mode entra has no HA sign-in)."""
    _as(pg, GUI, "SELECT access.ha_user_seen('h', 'H', true)")
    _seen(pg, "entra:t:a", None)
    _set(pg, "entra:t:a", ADMIN)
    assert _set(pg, "entra:t:a", READER) == "last_admin"


def test_the_last_admin_rule_also_holds_for_unknown_and_inactive_targets(pg: Any) -> None:
    _seen(pg, "entra:t:a", None)
    _set(pg, "entra:t:a", ADMIN)
    assert _set(pg, "entra:t:nobody", ADMIN) == "unknown"
    assert _as(pg, None, "SELECT count(*) FROM access.entra_user") == [(1,)]
    # An inactive admin may lose the role: the active one stays.
    _seen(pg, "entra:t:off", None)
    _set(pg, "entra:t:off", ADMIN)
    _as(pg, None, "UPDATE access.entra_user SET is_active = false WHERE principal = 'entra:t:off'")
    assert _set(pg, "entra:t:off", READER) == "ok"
    assert _admins(pg) == 1


def _race(pg: Any, changes: list[tuple[str, Any]], isolation: str) -> list[Any]:
    """Runs every change in its own connection, all released at the same moment."""
    barrier = threading.Barrier(len(changes))
    results: list[Any] = [None] * len(changes)

    def run(i: int, p: str, role: Any) -> None:
        with closing(pg()) as conn:
            conn.set_session(isolation_level=isolation)
            try:
                with conn.cursor() as cur:
                    cur.execute(f"SET ROLE {GUI}")
                    barrier.wait(timeout=10)
                    cur.execute(
                        "SELECT access.set_entra_user_role(%s, %s, 'race', %s)", (p, role, p)
                    )
                    results[i] = cur.fetchone()[0]
                conn.commit()
            except Exception as err:
                conn.rollback()
                results[i] = type(err).__name__

    threads = [
        threading.Thread(target=run, args=(i, p, role)) for i, (p, role) in enumerate(changes)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return results


@pytest.mark.parametrize("admins", [2, 3])
def test_admins_demoting_each_other_at_once_leave_one_admin(pg: Any, admins: int) -> None:
    people = [f"entra:t:{i}" for i in range(admins)]
    for p in people:
        _seen(pg, p, None)
    for _ in range(15):
        for p in people:
            _as(pg, None, "UPDATE access.entra_user SET role = %s WHERE principal = %s", (ADMIN, p))
        results = _race(pg, [(p, READER) for p in people], "READ COMMITTED")
        assert results.count("ok") == admins - 1, results
        assert results.count("last_admin") == 1, results
        assert _admins(pg) == 1


def test_two_admins_with_mixed_new_roles_at_once(pg: Any) -> None:
    _seen(pg, "entra:t:a", None)
    _seen(pg, "entra:t:b", None)
    for _ in range(15):
        for p in ("entra:t:a", "entra:t:b"):
            _as(pg, None, "UPDATE access.entra_user SET role = %s WHERE principal = %s", (ADMIN, p))
        # Known new roles: one demotion goes through, the other meets the last admin.
        results = _race(pg, [("entra:t:a", None), ("entra:t:b", READER)], "READ COMMITTED")
        assert sorted(results) == ["last_admin", "ok"], results
        assert _admins(pg) == 1


def test_two_admins_racing_with_an_unknown_role_keep_one_admin(pg: Any) -> None:
    """An unknown role (refused since review L2 of #268) in the race changes nothing
    about the invariant: one admin always stays, and the only answers are a change, the
    last-admin refusal or the unknown-role refusal, whichever check meets it first."""
    _seen(pg, "entra:t:a", None)
    _seen(pg, "entra:t:b", None)
    seen: set[str] = set()
    for _ in range(15):
        for p in ("entra:t:a", "entra:t:b"):
            _as(pg, None, "UPDATE access.entra_user SET role = %s WHERE principal = %s", (ADMIN, p))
        results = _race(pg, [("entra:t:a", None), ("entra:t:b", "x.Energy")], "READ COMMITTED")
        assert set(results) <= {"ok", "last_admin", "unknown_role"}, results
        assert results.count("ok") <= 1, results
        assert _admins(pg) >= 1, results
        roles = _as(pg, None, "SELECT role FROM access.entra_user ORDER BY principal")
        assert ("x.Energy",) not in roles, roles
        seen.update(results)
    assert "ok" in seen  # the known change really happens in the race


@pytest.mark.parametrize(
    "isolation",
    [
        # N268-2 fixed in 0010: the admins' rows are locked FOR UPDATE.
        "REPEATABLE READ",
        "SERIALIZABLE",
    ],
)
def test_concurrent_demotions_keep_an_admin_at_any_isolation(pg: Any, isolation: str) -> None:
    """The function is the guarantee, not the caller's settings: a connection with a
    stricter isolation (a pool, a default_transaction_isolation of the server) must not
    let both demotions through. A database error for one of them is a refusal too."""
    _seen(pg, "entra:t:a", None)
    _seen(pg, "entra:t:b", None)
    for _ in range(10):
        for p in ("entra:t:a", "entra:t:b"):
            _as(pg, None, "UPDATE access.entra_user SET role = %s WHERE principal = %s", (ADMIN, p))
        results = _race(pg, [("entra:t:a", READER), ("entra:t:b", READER)], isolation)
        assert results.count("ok") <= 1, results
        assert _admins(pg) >= 1, results


# ---- only set_entra_user_role changes a role ----------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE access.entra_user SET role = 'xomtra.Admin'",
        "UPDATE access.entra_user SET changed_by = 'x'",
        "INSERT INTO access.entra_user (principal, role) VALUES ('entra:t:z', 'xomtra.Admin')",
        "DELETE FROM access.entra_user",
        "TRUNCATE access.entra_user",
        "DELETE FROM access.role WHERE name = 'xomtra.Admin'",
        "UPDATE access.role SET name = 'x' WHERE name = 'xomtra.Admin'",
    ],
)
def test_no_table_privilege_reaches_entra_users(pg: Any, sql: str) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    _seen(pg, "entra:t:a", None)
    _set(pg, "entra:t:a", ADMIN)
    for role in (GUI, MCP, ROLES["ops_user"]):
        with pytest.raises(psycopg2.Error) as err:
            _as(pg, role, sql)
        assert err.value.pgcode == "42501", (role, sql)
    assert _admins(pg) == 1


def test_set_entra_user_role_is_the_gui_s_alone(pg: Any) -> None:
    rows = _as(
        pg,
        None,
        "SELECT p.prosecdef, p.proconfig, "
        "has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "has_function_privilege('public', p.oid, 'EXECUTE') "
        "FROM pg_proc p "
        "WHERE p.oid = 'access.set_entra_user_role(text, text, text, text)'::regprocedure",
        (GUI, MCP, ROLES["ops_user"]),
    )
    assert rows == [(True, ["search_path=pg_catalog, pg_temp"], True, False, False, False)]
    # No column privilege of UPDATE is left from 0001 either.
    cols = _as(
        pg,
        None,
        "SELECT grantee, privilege_type FROM information_schema.column_privileges "
        "WHERE table_schema = 'access' AND table_name = 'entra_user' "
        "AND privilege_type <> 'SELECT' AND grantee <> current_user",
    )
    assert cols == []


# ---- HA's user directory: the wrong shape renews nothing -----------------------------

WRONG_SHAPES = [
    "null",
    "{}",
    '{"id": "a"}',
    '"a"',
    "1",
    "true",
    "[]",
    "[null]",
    "[[]]",
    '[["a"]]',
    '[{"id": ["a"]}]',
    '[{"id": {"a": 1}}]',
    '[{"id": true}]',
    '[{"ID": "a"}]',
    '[{"id": "a"}, {"name": "x"}]',
    '[{"id": "a"}, null]',
    '[{"id": "a"}, "b"]',
]


def _stale(pg: Any) -> None:
    _as(pg, GUI, "SELECT access.ha_user_seen('a', 'A', true)")
    _as(pg, GUI, "SELECT access.ha_user_seen('b', 'B', false)")
    _as(
        pg,
        None,
        "UPDATE access.ha_directory SET listed_at = now() - interval '20 days'; "
        "UPDATE access.ha_user SET directory_at = now() - interval '20 days'",
    )


def _state(pg: Any) -> list[Any]:
    return _as(
        pg,
        None,
        "SELECT (SELECT now() - listed_at > interval '19 days' FROM access.ha_directory), "
        "u.ha_user_id, u.is_active, u.is_admin, now() - u.directory_at > interval '19 days' "
        "FROM access.ha_user u ORDER BY 2",
    )


STALE = [(True, "a", True, True, True), (True, "b", True, False, True)]


@pytest.mark.parametrize("listing", WRONG_SHAPES)
def test_a_listing_in_the_wrong_shape_renews_nothing(pg: Any, listing: str) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    _stale(pg)
    with suppress(psycopg2.Error):  # refused by the database: nothing changed either
        _as(pg, GUI, "SELECT access.ha_directory_sync(%s::jsonb)", (listing,))
    assert _state(pg) == STALE
    # The deadlines still bite: after 20 days the HA admin acts as xomtra.Reader.
    assert _as(pg, None, "SELECT access.owner_role('ha:a')") == [(READER,)]


def test_a_sql_null_listing_renews_nothing(pg: Any) -> None:
    _stale(pg)
    _as(pg, GUI, "SELECT access.ha_directory_sync(NULL)")
    assert _state(pg) == STALE


def test_the_mcp_role_cannot_renew_the_directory(pg: Any) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    _stale(pg)
    for sql in (
        'SELECT access.ha_directory_sync(\'[{"id": "a"}]\'::jsonb)',
        "UPDATE access.ha_directory SET listed_at = now()",
    ):
        with pytest.raises(psycopg2.Error) as err:
            _as(pg, MCP, sql)
        assert err.value.pgcode == "42501", sql
    assert _state(pg) == STALE


def test_a_well_formed_listing_still_renews(pg: Any) -> None:
    """Control: the shape check does not stop real listings (HA's own fields)."""
    _stale(pg)
    _as(
        pg,
        GUI,
        "SELECT access.ha_directory_sync(%s::jsonb)",
        ('[{"id": "a", "is_active": true, "is_admin": false}]',),
    )
    assert _state(pg) == [
        (False, "a", True, False, False),
        (False, "b", False, False, False),
    ]


@pytest.mark.parametrize(
    "listing",
    [
        '[{"id": "a", "is_active": true, "is_admin": 1}]',
        '[{"id": "a", "is_active": "t", "is_admin": true}]',
        '[{"id": "a", "is_active": true, "is_admin": null}]',
        '[{"id": "a", "is_active": 0, "is_admin": false}]',
        '[{"id": "a", "is_active": true, "is_admin": "false"}]',
        # N268-3 (rest) fixed in 0010: both flags are required.
        '[{"id": "a", "is_active": true}]',
        '[{"id": "a", "is_admin": true}]',
    ],
)
def test_flags_that_are_no_json_booleans_are_the_wrong_shape(pg: Any, listing: str) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    _stale(pg)
    with suppress(psycopg2.Error):
        _as(pg, GUI, "SELECT access.ha_directory_sync(%s::jsonb)", (listing,))
    assert _state(pg) == STALE


# ---- the caller of a role change (review round 3 of #268) -------------------------------


def _by(pg: Any, p: str, role: str | None, caller: str | None) -> str:
    return str(
        _as(
            pg,
            GUI,
            "SELECT access.set_entra_user_role(%s, %s, 'x', %s)",
            (p, role, caller),
        )[0][0]
    )


def test_only_one_signature_of_set_entra_user_role(pg: Any) -> None:
    """No overload without a caller is left that the fixtures could hide."""
    rows = _as(
        pg,
        None,
        "SELECT pg_get_function_identity_arguments(p.oid) FROM pg_proc p "
        "JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'access' AND p.proname = 'set_entra_user_role'",
    )
    assert rows == [("p text, new_role text, by_user text, by_principal text",)]


@pytest.mark.parametrize(
    "caller",
    [
        None,
        "",
        "entra:t:reader",
        "entra:t:off",
        "entra:t:fake",
        "entra:t:nobody",
        "ha:reader",
        "ha:nobody",
        "setup:one-time-code ",
        "SETUP:ONE-TIME-CODE",
        "setup:other",
    ],
)
@pytest.mark.parametrize(
    "change", [("entra:t:b", READER), ("entra:t:a", None), ("entra:t:b", ADMIN)]
)
def test_a_caller_who_is_no_admin_changes_nothing(
    pg: Any, caller: str | None, change: tuple[str, str | None]
) -> None:
    for p in ("entra:t:a", "entra:t:b", "entra:t:reader", "entra:t:off", "entra:t:fake"):
        _seen(pg, p, None)
    _set(pg, "entra:t:a", ADMIN)
    _set(pg, "entra:t:off", ADMIN)
    _set(pg, "entra:t:b", ADMIN)
    _set(pg, "entra:t:reader", READER)
    _as(pg, None, "UPDATE access.entra_user SET is_active = false WHERE principal = 'entra:t:off'")
    _as(
        pg,
        None,
        "UPDATE access.entra_user SET role = 'xomtra.admin' WHERE principal = 'entra:t:fake'",
    )
    _as(pg, GUI, "SELECT access.ha_user_seen('reader', 'R', false)")
    before = _as(pg, None, "SELECT principal, role, is_active FROM access.entra_user ORDER BY 1")
    p, role = change
    if role == ADMIN:
        _set(pg, "entra:t:b", READER)
        before = _as(
            pg, None, "SELECT principal, role, is_active FROM access.entra_user ORDER BY 1"
        )
    assert _by(pg, p, role, caller) == "not_admin"
    assert _as(pg, None, "SELECT principal, role, is_active FROM access.entra_user ORDER BY 1") == (
        before
    )


@pytest.mark.parametrize("role", [READER, None, "x.Energy"])
def test_the_setup_link_only_makes_an_admin(pg: Any, role: str | None) -> None:
    _seen(pg, "entra:t:a", None)
    _seen(pg, "entra:t:b", None)
    assert _by(pg, "entra:t:a", ADMIN, "setup:one-time-code") == "ok"
    _set(pg, "entra:t:b", ADMIN)
    assert _by(pg, "entra:t:b", role, "setup:one-time-code") == "not_admin"
    assert _role(pg, "entra:t:b") == ADMIN


def test_an_ha_admin_and_an_entra_admin_may_change_roles(pg: Any) -> None:
    """Control: the callers the fixtures use are really admins."""
    _as(pg, GUI, "SELECT access.ha_user_seen('h', 'H', true)")
    for p in ("entra:t:a", "entra:t:b"):
        _seen(pg, p, None)
    assert _by(pg, "entra:t:a", ADMIN, "ha:h") == "ok"
    assert _by(pg, "entra:t:b", READER, "entra:t:a") == "ok"
    assert _by(pg, "entra:t:b", None, "ha:h") == "ok"
    assert _role(pg, "entra:t:b") is None


def test_a_race_without_an_admin_caller_changes_nothing(pg: Any) -> None:
    """The same race as above, but the callers are missing or no admins: nothing changes,
    in any round, both admins stay."""
    for p in ("entra:t:a", "entra:t:b", "entra:t:r"):
        _seen(pg, p, None)
    _set(pg, "entra:t:a", ADMIN)
    _set(pg, "entra:t:b", ADMIN)
    _set(pg, "entra:t:r", READER)
    barrier = threading.Barrier(2)
    for _ in range(5):
        results: list[Any] = [None, None]

        def run(i: int, p: str, caller: str | None, results: list[Any] = results) -> None:
            with closing(pg()) as conn:
                with conn.cursor() as cur:
                    cur.execute(f"SET ROLE {GUI}")
                    barrier.wait(timeout=10)
                    cur.execute(
                        "SELECT access.set_entra_user_role(%s, NULL, 'race', %s)", (p, caller)
                    )
                    results[i] = cur.fetchone()[0]
                conn.commit()

        threads = [
            threading.Thread(target=run, args=(0, "entra:t:a", None)),
            threading.Thread(target=run, args=(1, "entra:t:b", "entra:t:r")),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert results == ["not_admin", "not_admin"]
        assert _admins(pg) == 2
