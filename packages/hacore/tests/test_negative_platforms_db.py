"""Independent negative tests of migration audit 0011 (ADR 126 E, O14; RM-043 PR 3a,
xomtra#272): the allowed platforms of OAuth connectors.

Written by another session than the change (ADR 104), from ADR 126 O14 and the
description of xomtra#272, against a real Postgres:

* A host that is not in the list, or is switched off, is not allowed; hosts that only
  look like an allowed one (other letters, subdomains, upper case, trailing dot, ports,
  schemes, wildcards, IP addresses, other Unicode letters) are never allowed.
* ``loopback`` is off by default, stands only for 127.0.0.1 and [::1] (no other form of
  a local address, not the name itself) and cannot be removed by any means.
* Only host names are stored, whatever the caller passes to the function.
* The roles of the MCP server, of ops and any other role get 42501 on the table and on
  every function; the admin GUI's role changes the table only through the functions.

Like test_migrations.py these need ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser).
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
ROLES = {"audit_user": "negplat_mcp", "audit_admin_user": "negplat_gui", "ops_user": "negplat_ops"}
MCP, GUI, OPS = ROLES["audit_user"], ROLES["audit_admin_user"], ROLES["ops_user"]
STRANGER = "negplat_stranger"  # a role without any grant (what PUBLIC gets)
DEFAULT_ON = ("claude.ai", "claude.com", "grok.com", "chatgpt.com", "deepseek.com")
FUNCTIONS = (
    "access.set_platform(text, boolean, text)",
    "access.remove_platform(text)",
    "access.platform_allowed(text)",
)

pytestmark = [pytest.mark.postgres, needs_pg]


class Pg:
    def __init__(self, name: str) -> None:
        self.name = name

    def connect(self) -> Any:
        import psycopg2

        return psycopg2.connect(DSN, dbname=self.name)

    def migrate(self) -> None:
        params = mig.Params({**ROLES, "audit_db": self.name}, {"audit_retention_days": 90})
        with closing(self.connect()) as conn:
            mig.migrate(
                conn, mig.load("audit"), params, lambda n: '"' + n.replace('"', '""') + '"', "t"
            )

    def run(self, role: str | None, sql: str, args: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        with closing(self.connect()) as conn, conn, conn.cursor() as cur:
            if role:
                cur.execute(f"SET ROLE {role}")
            cur.execute(sql, args)
            return [tuple(r) for r in cur.fetchall()] if cur.description else []

    def table(self) -> dict[str, bool]:
        return dict(self.run(None, "SELECT host, enabled FROM access.platform"))

    def allowed(self, host: str | None) -> bool:
        return self.run(GUI, "SELECT access.platform_allowed(%s)", (host,))[0][0] is True

    def set(self, host: str | None, on: bool | None = True) -> str:
        return str(self.run(GUI, "SELECT access.set_platform(%s, %s, 'neg')", (host, on))[0][0])

    def remove(self, host: str | None) -> str:
        return str(self.run(GUI, "SELECT access.remove_platform(%s)", (host,))[0][0])


@pytest.fixture
def pg() -> Iterator[Pg]:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"negplat_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        for role in (*ROLES.values(), STRANGER):
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if not cur.fetchone():
                cur.execute(f"CREATE ROLE {role}")
        cur.execute(f"CREATE DATABASE {name}")
    db = Pg(name)
    db.migrate()
    try:
        yield db
    finally:
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


# ---- what is allowed ------------------------------------------------------------------

LOOK_ALIKES = (
    "c1aude.ai",
    "claude.al",
    "claude.ai.evil.example",
    "evil-claude.ai",
    "claudeai",
    "claude-ai",
    "claude_ai",
    "sub.claude.ai",
    "www.claude.ai",
    ".claude.ai",
    "CLAUDE.AI",
    "Claude.ai",
    "claude.ai.",
    "CLAUDE.AI.",
    "claude.ai..",
    " claude.ai",
    "claude.ai ",
    "claude.ai\n",
    "\tclaude.ai",
    "claude.ai:443",
    "claude.ai:8443",
    "https://claude.ai",
    "https://claude.ai/",
    "claude.ai/api/mcp/auth_callback",
    "user@claude.ai",
    "*.claude.ai",
    "*",
    "%",
    "%.ai",
    "claude.%",
    "_",
    "\u0441laude.ai",  # Cyrillic es
    "cl\u0430ude.ai",  # Cyrillic a
    "\uff43\uff4c\uff41\uff55\uff44\uff45.ai",  # fullwidth
    "claude.ai\u200b",  # zero width space
    "xn--claude-xxa.ai",
    "grok.com.",
    "GROK.COM",
    "x.grok.com",
    "chatgpt.co",
    "chat.openai.com",
    "deepseek.com:80",
    "",
)


def test_look_alike_hosts_are_not_allowed(pg: Pg) -> None:
    for host in DEFAULT_ON:
        assert pg.allowed(host), host
    for host in LOOK_ALIKES:
        assert not pg.allowed(host), repr(host)
    assert not pg.allowed(None)


def test_unknown_and_switched_off_hosts_are_not_allowed(pg: Pg) -> None:
    for host in ("example.org", "evil.example", "anthropic.com", "x.ai", "openai.com"):
        assert not pg.allowed(host), host
    for host in DEFAULT_ON:
        assert pg.set(host, False) == "ok"
        assert not pg.allowed(host), host
    assert pg.remove("claude.ai") == "ok"
    assert not pg.allowed("claude.ai")
    # switching one host on does not switch on another
    assert pg.set("grok.com", True) == "ok"
    assert pg.allowed("grok.com")
    assert not pg.allowed("claude.com")


def test_a_host_added_switched_off_is_not_allowed(pg: Pg) -> None:
    assert pg.set("example.org", False) == "ok"
    assert not pg.allowed("example.org")
    assert pg.table()["example.org"] is False


@pytest.mark.parametrize("enabled", [False, True])
def test_local_addresses_other_than_loopback_are_never_allowed(pg: Pg, enabled: bool) -> None:
    assert pg.set("loopback", enabled) == "ok"
    for host in (
        "localhost",
        "localhost.",
        "LOCALHOST",
        "127.0.0.2",
        "127.1",
        "127.0.1",
        "2130706433",
        "0x7f.0.0.1",
        "0x7f000001",
        "0177.0.0.1",
        "127.000.000.001",
        " 127.0.0.1",
        "127.0.0.1 ",
        "127.0.0.1.",
        "127.0.0.1:8080",
        "[::1]:8080",
        "[::1",
        "::1]",
        "[0:0:0:0:0:0:0:1]",
        "0:0:0:0:0:0:0:1",
        "::ffff:127.0.0.1",
        "[::ffff:127.0.0.1]",
        "::",
        "0.0.0.0",
        "10.0.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "LOOPBACK",
        "loopback.",
    ):
        assert not pg.allowed(host), (enabled, host)
    for host in ("127.0.0.1", "[::1]", "::1"):
        assert pg.allowed(host) is enabled, (enabled, host)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "N272-2: platform_allowed('loopback') is true once local apps are on: the name "
        "of the entry passes as a callback host (http://loopback/ is a LAN name)"
    ),
)
def test_the_name_loopback_is_not_a_callback_host(pg: Pg) -> None:
    assert not pg.allowed("loopback")
    assert pg.set("loopback", True) == "ok"
    assert not pg.allowed("loopback")


def test_loopback_is_off_after_the_migration_and_after_a_second_run(pg: Pg) -> None:
    assert pg.table()["loopback"] is False
    assert not pg.allowed("127.0.0.1")
    assert not pg.allowed("[::1]")
    assert not pg.allowed("::1")
    # an admin's choices survive the migrations running again (restart, upgrade)
    assert pg.set("grok.com", False) == "ok"
    assert pg.remove("claude.com") == "ok"
    assert pg.set("loopback", True) == "ok"
    pg.migrate()
    table = pg.table()
    assert table["grok.com"] is False
    assert "claude.com" not in table
    assert table["loopback"] is True


def test_the_prefill_is_exactly_the_five_platforms_and_loopback(pg: Pg) -> None:
    assert pg.table() == {**dict.fromkeys(DEFAULT_ON, True), "loopback": False}


# ---- what is stored -------------------------------------------------------------------

NOT_HOSTS = (
    "CLAUDE.AI",
    "claude.ai.",
    ".claude.ai",
    "claude..ai",
    " claude.ai",
    "claude.ai ",
    "claude.ai\n",
    "\nclaude.ai",
    "claude.ai\nevil.example",
    "claude.ai:443",
    "[::1]",
    "::1",
    "https://claude.ai",
    "claude.ai/x",
    "claude.ai?x",
    "claude.ai#x",
    "user@claude.ai",
    "*.claude.ai",
    "*",
    "%",
    "claude.%",
    "_x.example",
    "\u0441laude.ai",
    "\uff43\uff4c\uff41\uff55\uff44\uff45.ai",
    "claude.ai\u200b",
    "x-.example",
    "-x.example",
    "x" * 64 + ".example",
    ("a" * 63 + ".") * 4 + "com",  # 259 characters
    "localhost",
    "LOOPBACK",
    "loopback.",
    "",
)


def test_only_host_names_are_stored(pg: Pg) -> None:
    before = pg.table()
    for host in NOT_HOSTS:
        assert pg.set(host) == "invalid", repr(host)
    assert pg.set(None) == "invalid"
    assert pg.set("example.org", None) == "invalid"
    assert pg.set("claude.ai", None) == "invalid"
    assert pg.table() == before


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "N272-1: the CHECK of access.platform takes IPv4 addresses (all labels digits), "
        "contrary to 'no IPs' in ADR 126 O14 and #272; platform_allowed then allows them"
    ),
)
@pytest.mark.parametrize("ip", ["192.0.2.1", "10.0.0.1", "169.254.169.254", "127.0.0.2"])
def test_ip_addresses_are_not_stored(pg: Pg, ip: str) -> None:
    assert pg.set(ip) == "invalid"
    assert not pg.allowed(ip)


def test_a_switch_changes_only_its_host(pg: Pg) -> None:
    before = pg.table()
    assert pg.set("grok.com", False) == "ok"
    assert pg.table() == {**before, "grok.com": False}


# ---- loopback stays -------------------------------------------------------------------


def test_loopback_cannot_be_removed(pg: Pg) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    assert pg.remove("loopback") == "fixed"
    for value in ("LOOPBACK", " loopback", "loopback ", "loopback.", "%", "*", "_oopback"):
        assert pg.remove(value) == "unknown", value
        assert pg.table()["loopback"] is False, value
    assert pg.remove("loopback") == "fixed"
    assert pg.remove(None) == "unknown"
    for sql in (
        "DELETE FROM access.platform WHERE host = 'loopback'",
        "DELETE FROM access.platform",
        "TRUNCATE access.platform",
        "UPDATE access.platform SET host = 'x.example' WHERE host = 'loopback'",
    ):
        with pytest.raises(psycopg2.Error) as err:
            pg.run(GUI, sql)
        assert err.value.pgcode == "42501", sql
    for host in DEFAULT_ON:
        assert pg.remove(host) == "ok"
    assert pg.table() == {"loopback": False}
    assert pg.set("loopback", True) == "ok"
    assert pg.set("loopback", False) == "ok"
    assert pg.table() == {"loopback": False}


# ---- privileges -----------------------------------------------------------------------

TABLE_SQL = (
    "SELECT host FROM access.platform",
    "INSERT INTO access.platform (host) VALUES ('example.org')",
    "UPDATE access.platform SET enabled = true WHERE host = 'loopback'",
    "DELETE FROM access.platform WHERE host = 'claude.ai'",
    "TRUNCATE access.platform",
)
FUNCTION_SQL = (
    "SELECT access.set_platform('loopback', true, 'x')",
    "SELECT access.set_platform('example.org', true, 'x')",
    "SELECT access.remove_platform('claude.ai')",
    "SELECT access.platform_allowed('claude.ai')",
)


@pytest.mark.parametrize("role", [MCP, OPS, STRANGER])
def test_other_roles_get_42501_on_the_table_and_the_functions(pg: Pg, role: str) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    before = pg.table()
    for sql in (*TABLE_SQL, *FUNCTION_SQL):
        with pytest.raises(psycopg2.Error) as err:
            pg.run(role, sql)
        assert err.value.pgcode == "42501", (role, sql)
    assert pg.table() == before


def test_the_admin_gui_writes_only_through_the_functions(pg: Pg) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    for sql in TABLE_SQL[1:]:
        with pytest.raises(psycopg2.Error) as err:
            pg.run(GUI, sql)
        assert err.value.pgcode == "42501", sql
    for sql in (
        "ALTER TABLE access.platform DROP CONSTRAINT platform_host_check",
        "ALTER TABLE access.platform DISABLE TRIGGER ALL",
        "CREATE OR REPLACE FUNCTION access.platform_allowed(h text) RETURNS boolean "
        "LANGUAGE sql AS 'SELECT true'",
    ):
        with pytest.raises(psycopg2.Error) as err:
            pg.run(GUI, sql)
        assert err.value.pgcode == "42501", sql


def test_no_function_is_executable_by_public(pg: Pg) -> None:
    for fn in FUNCTIONS:
        acl = pg.run(None, "SELECT proacl::text FROM pg_proc WHERE oid = %s::regprocedure", (fn,))
        assert acl, fn
        assert acl[0][0], fn
        grantees = [item.split("=")[0] for item in acl[0][0].strip("{}").split(",")]
        assert "" not in grantees, (fn, acl)  # an empty grantee is PUBLIC
        for role in (MCP, OPS, STRANGER):
            rows = pg.run(None, "SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, fn))
            assert rows == [(False,)], (role, fn)
    rows = pg.run(None, "SELECT has_table_privilege('public', 'access.platform', 'SELECT')")
    assert rows == [(False,)]


def test_the_functions_run_with_a_fixed_search_path_and_another_owner(pg: Pg) -> None:
    for fn in FUNCTIONS:
        rows = pg.run(
            None,
            "SELECT prosecdef, proconfig, pg_get_userbyid(proowner) FROM pg_proc "
            "WHERE oid = %s::regprocedure",
            (fn,),
        )
        secdef, config, owner = rows[0]
        assert secdef is True, fn
        assert config, fn
        assert any(c.startswith("search_path=pg_catalog") for c in config), fn
        assert owner not in {MCP, GUI, OPS, STRANGER}, (fn, owner)
    owner = pg.run(None, "SELECT tableowner FROM pg_tables WHERE tablename = 'platform'")
    assert owner
    assert owner[0][0] not in {MCP, GUI, OPS, STRANGER}


def test_a_shadowing_object_in_the_callers_path_changes_nothing(pg: Pg) -> None:
    """The functions name access.platform with its schema and pin search_path: a table
    named platform earlier in the caller's search_path does not take its place."""
    pg.run(None, f"CREATE SCHEMA neg AUTHORIZATION {GUI}")
    pg.run(GUI, "CREATE TABLE neg.platform (host text, enabled boolean)")
    pg.run(GUI, "INSERT INTO neg.platform VALUES ('evil.example', true)")
    with closing(pg.connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(f"SET ROLE {GUI}")
        cur.execute("SET search_path = neg, access, public")
        cur.execute("SELECT access.platform_allowed('evil.example')")
        assert cur.fetchone() == (False,)
        cur.execute("SELECT access.set_platform('evil2.example', true, 'x')")
        assert cur.fetchone() == ("ok",)
    assert "evil2.example" in pg.table()
