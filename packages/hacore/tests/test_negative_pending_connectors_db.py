"""Independent negative tests of audit migration 0013 (ADR 126 C, E; RM-043 PR 4a-1,
xomtra#279): pending connectors without a role, the callback of the sign-in and the
hash of the pairing code.

Written by another session than the change (ADR 104), from ADR 126 C/E, the description
of #279 and the conditions of the reviews of #272/#274. They attack the database alone,
with the roles of the services (``SET ROLE``):

* only the MCP role records connectors and reads ``connector_access``; every function of
  0013 is SECURITY DEFINER with a pinned ``search_path`` and nothing for PUBLIC;
* the old five-argument ``session_touch`` (servers before 4a-1 during an upgrade) never
  yields a connector that any code, role or caller can confirm;
* a malformed code hash or callback never records a row (no ``$``-before-newline, no
  case, no length games), the stored callback keeps its platform even when cut to 2000
  characters, and the lifetime is clamped to 1-365 days;
* a second sign-in with the same session id neither revives a revoked or expired
  connector nor resets its code, counter, callback or role;
* the MCP role cannot write the state, role, callback or code hash of a session itself;
* connectors confirmed before 0013 stay confirmed with their role.

Like test_migrations.py these need ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser).
"""

from __future__ import annotations

import hashlib
import os
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing
from typing import Any

import pytest

from hacore import migrations as mig

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)"),
]

ROLES = {"audit_user": "neg279_mcp", "audit_admin_user": "neg279_gui", "ops_user": "neg279_ops"}
MCP, GUI, OPS = ROLES["audit_user"], ROLES["audit_admin_user"], ROLES["ops_user"]
ADMIN, READER = "xomtra.Admin", "xomtra.Reader"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
CODE = "123456"
TOUCH7 = "SELECT id FROM access.session_touch(%s, 'ha', %s, 'x', %s, %s, %s)"
TOUCH5 = "SELECT id FROM access.session_touch(%s, 'ha', %s, 'x', %s)"
CONFIRM = "SELECT access.session_confirm(%s, %s, %s, 'by', %s)"
SIGNATURES = (
    "access.session_touch(text, text, text, text, integer, text, text)",
    "access.session_touch(text, text, text, text, integer)",
    "access.connector_access(text)",
)

Sql = Callable[..., list[Any]]


def code_hash(sid: str, code: str = CODE) -> str:
    return hashlib.sha256(f"{sid}:{code}".encode()).hexdigest()


def _database(upto: int | None = None) -> Iterator[tuple[Sql, Callable[[], None]]]:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"neg279_{uuid.uuid4().hex[:12]}"
    su = psycopg2.connect(DSN)
    su.autocommit = True
    with su.cursor() as cur:
        for role in ROLES.values():
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if not cur.fetchone():
                cur.execute(f"CREATE ROLE {role}")
        cur.execute(f"CREATE DATABASE {name}")
    params = mig.Params({**ROLES, "audit_db": name}, {"audit_retention_days": 90})
    full = mig.load("audit")

    def migrate(component: mig.Component) -> None:
        with closing(psycopg2.connect(DSN, dbname=name)) as conn:
            mig.migrate(conn, component, params, lambda n: '"' + n.replace('"', '""') + '"', "t")

    migrate(full if upto is None else mig.Component(full.name, full.migrations[:upto], ()))

    def sql(role: str | None, query: str, args: tuple[Any, ...] = ()) -> list[Any]:
        with closing(psycopg2.connect(DSN, dbname=name)) as conn, conn, conn.cursor() as cur:
            if role:
                cur.execute(f"SET ROLE {role}")
            cur.execute(query, args)
            return list(cur.fetchall()) if cur.description else []

    try:
        yield sql, lambda: migrate(full)
    finally:
        with su.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        su.close()


def _users(sql: Sql) -> None:
    """u1 an HA admin (Admin), u2 a Reader; HA's user directory is fresh."""
    sql(None, "SELECT access.ha_user_seen('u1', 'Jana', true)")
    sql(None, "SELECT access.ha_user_seen('u2', 'Petr', false)")
    sql(None, "UPDATE access.ha_user SET role = %s WHERE ha_user_id = 'u2'", (READER,))
    sql(None, "UPDATE access.ha_user SET directory_at = now()")
    sql(None, "UPDATE access.ha_directory SET listed_at = now()")


@pytest.fixture
def pg() -> Iterator[Sql]:
    for sql, _ in _database():
        _users(sql)
        yield sql


def _row(sql: Sql, sid: str) -> dict[str, Any]:
    rows = sql(
        None,
        "SELECT state, role, callback, pairing_hash, pairing_failures, revoked_at, created_at,"
        " kind FROM access.session WHERE id = %s",
        (sid,),
    )
    assert rows, sid
    keys = ("state", "role", "callback", "hash", "failures", "revoked_at", "created_at", "kind")
    return dict(zip(keys, rows[0], strict=True))


def _count(sql: Sql) -> int:
    return int(sql(None, "SELECT count(*) FROM access.session")[0][0])


# ---- rights ----------------------------------------------------------------------------


@pytest.mark.parametrize("signature", SIGNATURES)
def test_functions_of_0013_are_definer_with_a_pinned_search_path(pg: Sql, signature: str) -> None:
    ((definer, config),) = pg(
        None,
        "SELECT prosecdef, proconfig FROM pg_proc WHERE oid = %s::regprocedure",
        (signature,),
    )
    assert definer is True
    assert any(c.startswith("search_path=pg_catalog") for c in config or [])
    # Nothing for PUBLIC (grantee 0); only the owner and the MCP role.
    grantees = {
        r[0]
        for r in pg(
            None,
            "SELECT coalesce(g.rolname, 'PUBLIC') FROM pg_proc p,"
            " aclexplode(p.proacl) a LEFT JOIN pg_roles g ON g.oid = a.grantee"
            " WHERE p.oid = %s::regprocedure AND a.grantee <> p.proowner",
            (signature,),
        )
    }
    assert grantees == {MCP}


@pytest.mark.parametrize("role", [GUI, OPS, "PUBLIC"])
@pytest.mark.parametrize("signature", SIGNATURES)
def test_only_the_mcp_role_executes_them(pg: Sql, role: str, signature: str) -> None:
    ((allowed,),) = pg(
        None,
        "SELECT has_function_privilege(%s, %s, 'EXECUTE')",
        ("public" if role == "PUBLIC" else role, signature),
    )
    assert allowed is False
    ((mcp,),) = pg(None, "SELECT has_function_privilege(%s, %s, 'EXECUTE')", (MCP, signature))
    assert mcp is True


@pytest.mark.parametrize(
    ("statement", "args"),
    [
        ("UPDATE access.session SET state = 'confirmed' WHERE id = 's'", ()),
        ("UPDATE access.session SET role = 'xomtra.Admin' WHERE id = 's'", ()),
        ("UPDATE access.session SET callback = 'https://claude.ai/x' WHERE id = 's'", ()),
        ("UPDATE access.session SET pairing_hash = %s WHERE id = 's'", (code_hash("s", "000000"),)),
        ("UPDATE access.session SET created_at = now() WHERE id = 's'", ()),
        ("UPDATE access.session SET pairing_failures = 0 WHERE id = 's'", ()),
        (
            "INSERT INTO access.session (id, idp, subject, expires_at, kind, state, role)"
            " VALUES ('x', 'ha', 'u2', now() + interval '1 day', 'connector', 'confirmed',"
            " 'xomtra.Admin')",
            (),
        ),
        ("DELETE FROM access.session WHERE id = 's'", ()),
    ],
)
def test_the_mcp_role_cannot_write_a_session_itself(
    pg: Sql, statement: str, args: tuple[Any, ...]
) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    pg(MCP, TOUCH7, ("s", "u2", 30, CALLBACK, code_hash("s")))
    before = _row(pg, "s")
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        pg(MCP, statement, args)
    assert _row(pg, "s") == before
    assert _count(pg) == 1


# ---- the old form during an upgrade ------------------------------------------------------


@pytest.mark.parametrize(
    "code", [CODE, "000000", "", None, "12345", "1234567", "      ", "%", ".*"]
)
@pytest.mark.parametrize("by", ["ha:u1", "ha:u2"])
def test_the_old_form_is_never_confirmable(pg: Sql, code: str | None, by: str) -> None:
    pg(MCP, TOUCH5, ("old", "u2", 30))
    row = _row(pg, "old")
    assert (row["state"], row["role"], row["callback"], row["hash"]) == (
        "pending",
        None,
        None,
        None,
    )
    for role in (READER, ADMIN):
        assert pg(GUI, CONFIRM, ("old", code, role, by))[0][0] != "ok"
    assert _row(pg, "old")["state"] == "pending"
    for fn in ("session_access", "connector_access"):
        ((effective,),) = pg(MCP, f"SELECT effective_role FROM access.{fn}('old')")
        assert effective is None


def test_the_old_form_ends_after_five_attempts_like_any_pending_connector(pg: Sql) -> None:
    pg(MCP, TOUCH5, ("old", "u2", 30))
    answers = [pg(GUI, CONFIRM, ("old", CODE, READER, "ha:u2"))[0][0] for _ in range(6)]
    assert answers == ["wrong_code"] * 4 + ["revoked", "unknown"]
    assert _row(pg, "old")["revoked_at"] is not None


def test_the_old_form_never_confirms_an_existing_pending_connector(pg: Sql) -> None:
    """An older server touching a session that 4a-1 recorded changes nothing of it."""
    pg(MCP, TOUCH7, ("s", "u2", 30, CALLBACK, code_hash("s")))
    before = _row(pg, "s")
    pg(MCP, TOUCH5, ("s", "u2", 30))
    after = _row(pg, "s")
    assert {k: after[k] for k in ("state", "role", "callback", "hash")} == {
        k: before[k] for k in ("state", "role", "callback", "hash")
    }


# ---- what a new connector must carry ---------------------------------------------------


@pytest.mark.parametrize(
    "pairing",
    [
        code_hash("s") + "\n",
        "\n" + code_hash("s"),
        " " + code_hash("s"),
        code_hash("s")[:63],
        code_hash("s") + "a",
        code_hash("s").upper(),
        code_hash("s")[:63] + "G",
        "",
        CODE,
        code_hash("s")[:32] + "\u0661" + code_hash("s")[33:],  # Arabic-Indic one,
    ],
)
def test_a_malformed_code_hash_records_nothing(pg: Sql, pairing: str) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    with pytest.raises(psycopg2.errors.CheckViolation):
        pg(MCP, TOUCH7, ("s", "u2", 30, CALLBACK, pairing))
    assert _count(pg) == 0


@pytest.mark.parametrize(
    "callback",
    [
        "",
        " ",
        "https://",
        "https:///cb",
        "https://claude.ai:0/cb",
        "https://claude.ai:65536/cb",
        "http://claude.ai/cb",
        "http://localhost/cb",
        "http://127.0.0.2/cb",
        "http://[::2]/cb",
        "https://loopback/cb",
        "https://[::1]/cb",
        "https://user@claude.ai/cb",
        "https://claude.ai@evil.example/cb",
        "javascript://claude.ai/%0aalert(1)",
        "data:text/html,https://claude.ai",
        "//claude.ai/cb",
        "claude.ai/cb",
        "\nhttps://claude.ai/cb",
        " https://claude.ai/cb",
        "https://claude.ai\\@evil.example/cb",
        "https://cl\u0430ude.ai/cb",  # Cyrillic a,
    ],
)
def test_no_connector_with_an_unsupported_callback(pg: Sql, callback: str) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    with pytest.raises(psycopg2.errors.CheckViolation):
        pg(MCP, TOUCH7, ("s", "u2", 30, callback, code_hash("s")))
    assert _count(pg) == 0


def test_a_long_callback_keeps_its_platform_when_cut(pg: Sql) -> None:
    long = "https://claude.ai/" + "a" * 2500
    pg(MCP, TOUCH7, ("s", "u2", 30, long, code_hash("s")))
    stored = _row(pg, "s")["callback"]
    assert len(stored) <= 2000
    ((original, kept),) = pg(
        None, "SELECT access.callback_platform(%s), access.callback_platform(%s)", (long, stored)
    )
    assert original == kept == "claude.ai"
    # And a host past the cut is never made: no row cut inside its host.
    host = "a" * 60 + "." + ".".join(["b" * 60] * 3) + ".example"
    try:
        pg(MCP, TOUCH7, ("t", "u2", 30, f"https://{host}/", code_hash("t")))
    except Exception:
        return
    ((platform,),) = pg(
        None, "SELECT access.callback_platform(callback) FROM access.session WHERE id = 't'"
    )
    assert platform == host


@pytest.mark.parametrize(("days", "low", "high"), [(0, 1, 1), (-30, 1, 1), (100000, 365, 365)])
def test_the_lifetime_is_clamped(pg: Sql, days: int, low: int, high: int) -> None:
    pg(MCP, TOUCH7, ("s", "u2", days, CALLBACK, code_hash("s")))
    ((lifetime,),) = pg(
        None,
        "SELECT extract(epoch FROM expires_at - created_at) / 86400 FROM access.session"
        " WHERE id = 's'",
    )
    assert low - 0.01 <= float(lifetime) <= high + 0.01


# ---- a second sign-in with the same session ---------------------------------------------


def test_a_second_touch_does_not_revive_a_revoked_connector(pg: Sql) -> None:
    pg(MCP, TOUCH7, ("s", "u2", 30, CALLBACK, code_hash("s")))
    for _ in range(5):
        pg(GUI, CONFIRM, ("s", "000000", READER, "ha:u2"))
    revoked = _row(pg, "s")
    assert revoked["revoked_at"] is not None
    pg(MCP, TOUCH7, ("s", "u2", 30, "https://grok.com/cb", code_hash("s", "000000")))
    after = _row(pg, "s")
    for key in ("state", "role", "callback", "hash", "failures", "revoked_at", "created_at"):
        assert after[key] == revoked[key], key
    assert pg(GUI, CONFIRM, ("s", "000000", READER, "ha:u2"))[0][0] == "unknown"
    ((effective,),) = pg(MCP, "SELECT effective_role FROM access.connector_access('s')")
    assert effective is None


def test_a_second_touch_does_not_reset_the_wrong_code_counter(pg: Sql) -> None:
    pg(MCP, TOUCH7, ("s", "u2", 30, CALLBACK, code_hash("s")))
    for _ in range(4):
        assert pg(GUI, CONFIRM, ("s", "000000", READER, "ha:u2"))[0][0] == "wrong_code"
    pg(MCP, TOUCH7, ("s", "u2", 30, CALLBACK, code_hash("s", "000000")))
    assert _row(pg, "s")["failures"] == 4
    assert pg(GUI, CONFIRM, ("s", "000000", READER, "ha:u2"))[0][0] == "revoked"


def test_a_second_touch_does_not_restart_the_hour(pg: Sql) -> None:
    pg(MCP, TOUCH7, ("s", "u2", 30, CALLBACK, code_hash("s")))
    pg(None, "UPDATE access.session SET created_at = now() - interval '61 minutes'")
    pg(MCP, TOUCH7, ("s", "u2", 30, CALLBACK, code_hash("s")))
    assert pg(GUI, CONFIRM, ("s", CODE, READER, "ha:u2"))[0][0] == "expired"
    assert _row(pg, "s")["state"] == "pending"


def test_a_second_touch_does_not_change_a_confirmed_connector(pg: Sql) -> None:
    pg(MCP, TOUCH7, ("s", "u1", 30, CALLBACK, code_hash("s")))
    assert pg(GUI, CONFIRM, ("s", CODE, READER, "ha:u1"))[0][0] == "ok"
    before = _row(pg, "s")
    pg(MCP, TOUCH7, ("s", "u1", 30, "https://grok.com/cb", code_hash("s", "999999")))
    pg(MCP, TOUCH5, ("s", "u1", 30))
    after = _row(pg, "s")
    for key in ("state", "role", "callback", "hash"):
        assert after[key] == before[key], key
    ((effective,),) = pg(MCP, "SELECT effective_role FROM access.connector_access('s')")
    assert effective == READER


def test_a_touch_never_turns_an_admin_session_into_a_connector(pg: Sql) -> None:
    pg(
        None,
        "INSERT INTO access.session (id, idp, subject, expires_at, kind)"
        " VALUES ('adm', 'ha', 'u1', now() + interval '1 day', 'admin')",
    )
    before = _row(pg, "adm")
    pg(MCP, TOUCH7, ("adm", "u1", 30, CALLBACK, code_hash("adm")))
    pg(MCP, TOUCH5, ("adm", "u1", 30))
    after = _row(pg, "adm")
    for key in ("kind", "state", "role", "callback", "hash"):
        assert after[key] == before[key], key
    assert pg(MCP, "SELECT * FROM access.connector_access('adm')") == []
    assert pg(GUI, CONFIRM, ("adm", CODE, ADMIN, "ha:u1"))[0][0] == "unknown"


def test_the_code_of_one_connector_never_confirms_another(pg: Sql) -> None:
    pg(MCP, TOUCH7, ("a", "u2", 30, CALLBACK, code_hash("a", "111111")))
    pg(MCP, TOUCH7, ("b", "u2", 30, CALLBACK, code_hash("b", "222222")))
    assert pg(GUI, CONFIRM, ("b", "111111", READER, "ha:u2"))[0][0] == "wrong_code"
    assert pg(GUI, CONFIRM, ("a", "222222", READER, "ha:u2"))[0][0] == "wrong_code"
    assert _row(pg, "a")["state"] == _row(pg, "b")["state"] == "pending"


def test_a_pending_connector_has_no_role_in_either_function(pg: Sql) -> None:
    pg(MCP, TOUCH7, ("s", "u1", 30, CALLBACK, code_hash("s")))
    ((old,),) = pg(MCP, "SELECT effective_role FROM access.session_access('s')")
    ((new, state),) = pg(MCP, "SELECT effective_role, state FROM access.connector_access('s')")
    assert (old, new, state) == (None, None, "pending")


# ---- the upgrade -------------------------------------------------------------------------


def test_connectors_confirmed_before_0013_stay_confirmed() -> None:
    for sql, upgrade in _database(upto=12):
        _users(sql)
        sql(MCP, TOUCH5, ("before", "u2", 30))  # 0009-0012: confirmed, stored role Admin
        assert _row(sql, "before")["state"] == "confirmed"
        upgrade()
        row = _row(sql, "before")
        assert (row["state"], row["role"]) == ("confirmed", ADMIN)
        ((effective,),) = sql(MCP, "SELECT effective_role FROM access.connector_access('before')")
        assert effective == READER  # the owner's role, as before
        # A new sign-in after the upgrade, even through the old form, is pending.
        sql(MCP, TOUCH5, ("after", "u2", 30))
        assert _row(sql, "after")["state"] == "pending"
