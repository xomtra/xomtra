"""Migration 0011 (ADR 126 O14, RM-043 PR 3a): the allowed platforms of OAuth
connectors. Prefilled, exact host names only, changed only through the functions of the
admin GUI's role; local apps (loopback) are off by default and cannot be removed.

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
ROLES = {"audit_user": "plat_audit", "audit_admin_user": "plat_admin", "ops_user": "plat_ops"}
MCP, GUI = ROLES["audit_user"], ROLES["audit_admin_user"]
ADMIN, READER = "xomtra.Admin", "xomtra.Reader"

pytestmark = [pytest.mark.postgres, needs_pg]


@pytest.fixture
def pg() -> Iterator[Any]:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"plat_{uuid.uuid4().hex[:12]}"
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


def _platforms(connect: Any) -> list[tuple[Any, ...]]:
    return [
        tuple(r) for r in _as(connect, GUI, "SELECT host, enabled FROM access.platform ORDER BY 1")
    ]


def _allowed(connect: Any, host: str) -> bool:
    return bool(_as(connect, GUI, "SELECT access.platform_allowed(%s)", (host,))[0][0])


def test_the_platforms_are_prefilled(pg: Any) -> None:
    assert _platforms(pg) == [
        ("chatgpt.com", True),
        ("claude.ai", True),
        ("claude.com", True),
        ("deepseek.com", True),
        ("grok.com", True),
        ("loopback", False),
    ]


def test_hosts_match_exactly(pg: Any) -> None:
    for host in ("claude.ai", "claude.com", "grok.com", "chatgpt.com", "deepseek.com"):
        assert _allowed(pg, host), host
    for host in (
        "c1aude.ai",
        "claude.ai.example.com",
        "www.claude.ai",
        "CLAUDE.AI",
        "claude.ai.",
        "%.ai",
        "",
        "127.0.0.1",
        "[::1]",
        "loopback",
    ):
        assert not _allowed(pg, host), host
    assert _as(pg, GUI, "SELECT access.set_platform('loopback', true, 'adm')") == [("ok",)]
    assert _allowed(pg, "127.0.0.1")
    assert _allowed(pg, "[::1]")
    assert not _allowed(pg, "127.0.0.2")
    assert not _allowed(pg, "loopback")  # the entry's name is no host
    # Only a bare host matches: a URL, a port or another local address never does (the
    # scheme of a callback is checked by its caller, PR 3b).
    for host in ("http://127.0.0.1", "https://[::1]", "127.0.0.1:8080", "localhost", "0.0.0.0"):
        assert not _allowed(pg, host), host


def test_only_host_names_are_stored(pg: Any) -> None:
    for host in (
        "*.claude.ai",
        "https://claude.ai",
        "claude.ai/path",
        "claude.ai:443",
        "user@claude.ai",
        "Claude.ai",
        "claude",
        "-x.example",
        "x" * 64 + ".example",
        "192.0.2.1",
        "10.0.0.1",
        "example.123",
        "0x7f.1",
        "0x7f.0x1",
        "",
        None,
    ):
        assert _as(pg, GUI, "SELECT access.set_platform(%s, true, 'adm')", (host,)) == [
            ("invalid",)
        ], host
    assert len(_platforms(pg)) == 6


def test_add_switch_and_remove(pg: Any) -> None:
    assert _as(pg, GUI, "SELECT access.set_platform('example.org', true, 'adm')") == [("ok",)]
    assert _allowed(pg, "example.org")
    assert _as(pg, GUI, "SELECT access.set_platform('example.org', false, 'adm')") == [("ok",)]
    assert not _allowed(pg, "example.org")
    rows = _as(pg, None, "SELECT changed_by FROM access.platform WHERE host = 'example.org'")
    assert rows == [("adm",)]
    assert _as(pg, GUI, "SELECT access.remove_platform('example.org')") == [("ok",)]
    assert _as(pg, GUI, "SELECT access.remove_platform('example.org')") == [("unknown",)]
    assert _as(pg, GUI, "SELECT access.remove_platform('loopback')") == [("fixed",)]
    assert ("loopback", False) in _platforms(pg)


def test_only_the_admin_gui_changes_platforms(pg: Any) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    for role in (GUI, MCP, ROLES["ops_user"]):
        for sql in (
            "UPDATE access.platform SET enabled = true",
            "INSERT INTO access.platform (host) VALUES ('example.org')",
            "DELETE FROM access.platform",
        ):
            with pytest.raises(psycopg2.Error) as err:
                _as(pg, role, sql)
            assert err.value.pgcode == "42501", (role, sql)
    for role in (MCP, ROLES["ops_user"]):
        for sql in (
            "SELECT access.set_platform('example.org', true, 'x')",
            "SELECT access.remove_platform('claude.ai')",
            "SELECT access.platform_allowed('claude.ai')",
            "SELECT host FROM access.platform",
        ):
            with pytest.raises(psycopg2.Error) as err:
                _as(pg, role, sql)
            assert err.value.pgcode == "42501", (role, sql)
    assert ("loopback", False) in _platforms(pg)


def test_switching_an_unknown_host_off_only_records_it(pg: Any) -> None:
    assert _as(pg, GUI, "SELECT access.set_platform('example.org', false, 'adm')") == [("ok",)]
    assert ("example.org", False) in _platforms(pg)
    assert not _allowed(pg, "example.org")
