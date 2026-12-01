"""Versioned schema of the databases (ADR 101).

The tests marked ``postgres`` need a server: ``XOMTRA_TEST_PG_DSN`` names a database of
a superuser (CI: the service container of the test job); each test gets its own
database next to it.
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Iterator
from contextlib import closing
from typing import Any

import pytest

from hacore import migrations as mig
from hacore.migrations import __main__ as cli

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
needs_pg = pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")

PARAMS = mig.Params(
    identifiers={
        "audit_db": "",  # set per test
        "audit_user": "mig_audit",
        "audit_admin_user": "mig_audit_admin",
        "ops_user": "mig_ops",
    },
    integers={"audit_retention_days": 90},
)


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


# -- without a database ----------------------------------------------------------------


def test_packaged_components_load() -> None:
    audit = mig.load("audit")
    assert audit.latest >= 1
    assert audit.migrations[0].label == "0001_baseline"
    assert [s.label for s in audit.repeatable] == ["R_audit_retention"]
    ops = mig.load("ops")
    assert ops.migrations[0].label == "0001_baseline"
    assert ops.repeatable == ()
    assert [t.component for t in cli.targets()] == ["audit", "ops"]


def test_packaged_sql_is_plain_sql_with_known_placeholders() -> None:
    known = set(cli.params().identifiers) | set(cli.params().integers)
    components = [mig.load("audit"), mig.load("ops")]
    for step in [s for c in components for s in (*c.migrations, *c.repeatable)]:
        assert "\\gexec" not in step.sql, step.label  # psql only, not run by the driver
        assert not re.search(r":'[a-z]+'", step.sql), step.label
        assert set(re.findall(r"\$\{([a-z_]+)\}", step.sql)) <= known, step.label


def test_versions_must_be_contiguous() -> None:
    ok = mig.load("x", [("0002_b.sql", "B"), ("0001_a.sql", "A"), ("R_s.sql", "S")])
    assert [m.label for m in ok.migrations] == ["0001_a", "0002_b"]
    assert ok.latest == 2
    with pytest.raises(mig.MigrationError, match="0002 expected"):
        mig.load("x", [("0001_a.sql", ""), ("0003_c.sql", "")])
    with pytest.raises(mig.MigrationError, match="0002 expected"):
        mig.load("x", [("0001_a.sql", ""), ("0001_b.sql", "")])
    with pytest.raises(mig.MigrationError, match=r"not NNNN_name.sql"):
        mig.load("x", [("1_a.sql", "")])


def test_placeholders() -> None:
    p = mig.Params(identifiers={"usr": "Mixed-Name"}, integers={"days": 30})
    assert (
        p.render("GRANT x TO ${usr}; SELECT ${days}", quote) == 'GRANT x TO "Mixed-Name"; SELECT 30'
    )
    # Dollar quoting and JSON stay as they are.
    assert p.render("$f$ '{}' $f$", quote) == "$f$ '{}' $f$"
    with pytest.raises(mig.MigrationError, match="unknown placeholder"):
        p.render("${nope}", quote)
    with pytest.raises(mig.MigrationError, match="not a valid role"):
        mig.Params(identifiers={"usr": "a; DROP"}, integers={}).render("${usr}", quote)


def test_retention_must_be_a_number(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUDIT_RETENTION_DAYS", "90d")
    with pytest.raises(mig.MigrationError, match="whole number"):
        cli.params()


def test_lock_keys_differ_per_component() -> None:
    assert mig._lock_key("audit") != mig._lock_key("ops")
    assert 0 < mig._lock_key("audit") < 2**63


# -- with a database -------------------------------------------------------------------


@pytest.fixture
def pg() -> Iterator[tuple[Any, str]]:
    """A new empty database (and the roles of the grants); yields (connect, name)."""
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"mig_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        for role in ("mig_audit", "mig_audit_admin", "mig_ops"):
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if not cur.fetchone():
                cur.execute(f"CREATE ROLE {role}")
        cur.execute(f"CREATE DATABASE {name}")
        # In an installation the ops role owns its database (ensure-databases.sh).
        cur.execute(f"GRANT CREATE ON DATABASE {name} TO mig_ops")

    def connect() -> Any:
        return psycopg2.connect(DSN, dbname=name)

    try:
        yield connect, name
    finally:
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


def params_for(db: str) -> mig.Params:
    return mig.Params({**PARAMS.identifiers, "audit_db": db}, PARAMS.integers)


def run(connect: Any, db: str, component: mig.Component | None = None) -> list[str]:
    with closing(connect()) as conn:
        return mig.migrate(
            conn, component or mig.load("audit"), params_for(db), quote, version="test"
        )


def rows(connect: Any, sql: str) -> list[tuple[Any, ...]]:
    with closing(connect()) as conn, conn.cursor() as cur:
        cur.execute(sql)
        return list(cur.fetchall())


@pytest.mark.postgres
@needs_pg
def test_new_database_gets_the_baseline_once(pg: tuple[Any, str]) -> None:
    connect, db = pg
    latest = mig.load("audit").latest
    assert run(connect, db)[0] == "0001_baseline"
    assert rows(connect, "SELECT component, max(version) FROM xomtra_schema GROUP BY 1") == [
        ("audit", latest)
    ]
    assert run(connect, db) == []
    # The tables, functions and grants of 0.11.0 are there.
    assert rows(connect, "SELECT to_regclass('access.token') IS NOT NULL") == [(True,)]
    assert rows(
        connect,
        "SELECT has_function_privilege('mig_audit', 'access.verify_token(bytea)', 'EXECUTE')",
    ) == [(True,)]
    assert rows(
        connect, "SELECT has_table_privilege('mig_audit', 'audit.tool_call', 'SELECT')"
    ) == [(False,)]
    assert rows(
        connect, "SELECT has_function_privilege('mig_audit', 'audit.purge_expired()', 'EXECUTE')"
    ) == [(True,)]


@pytest.mark.postgres
@needs_pg
def test_installation_from_before_the_versioned_schema(pg: tuple[Any, str]) -> None:
    """0.10/0.11 created the same schema without xomtra_schema: the baseline passes."""
    connect, db = pg
    run(connect, db)
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO access.token (id, token_hash, owner, description, role) "
            "VALUES ('t', '\\x00', 'o', 'd', 'xomtra.Reader')"
        )
        cur.execute("DROP TABLE xomtra_schema")
    assert run(connect, db)[0] == "0001_baseline"
    assert rows(connect, "SELECT id FROM access.token") == [("t",)]


@pytest.mark.postgres
@needs_pg
def test_retention_is_applied_on_every_run(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db)
    p = mig.Params({**PARAMS.identifiers, "audit_db": db}, {"audit_retention_days": 7})
    with closing(connect()) as conn:
        assert mig.migrate(conn, mig.load("audit"), p, quote, version="test") == []
    (body,) = rows(connect, "SELECT prosrc FROM pg_proc WHERE proname = 'purge_expired'")[0]
    assert "days => 7" in body


@pytest.mark.postgres
@needs_pg
def test_newer_database_is_refused(pg: tuple[Any, str]) -> None:
    connect, db = pg
    two = mig.load(
        "t", [("0001_a.sql", "CREATE TABLE a (x int);"), ("0002_b.sql", "CREATE TABLE b (x int);")]
    )
    one = mig.load("t", [("0001_a.sql", "CREATE TABLE a (x int);")])
    assert run(connect, db, two) == ["0001_a", "0002_b"]
    with pytest.raises(mig.SchemaTooNewError, match=r"schema version 2.*only up to 1"):
        run(connect, db, one)


@pytest.mark.postgres
@needs_pg
def test_failed_migration_leaves_the_version_before(pg: tuple[Any, str]) -> None:
    connect, db = pg
    good = ("0001_a.sql", "CREATE TABLE a (x int);")
    bad = ("0002_b.sql", "CREATE TABLE b (x int); SELECT 1/0;")
    run(connect, db, mig.load("t", [good]))
    with pytest.raises(mig.MigrationError, match=r"0002_b failed.*stays at schema version 1"):
        run(connect, db, mig.load("t", [good, bad]))
    assert rows(connect, "SELECT to_regclass('b') IS NULL") == [(True,)]
    assert rows(connect, "SELECT max(version) FROM xomtra_schema") == [(1,)]
    fixed = ("0002_b.sql", "CREATE TABLE b (x int);")
    assert run(connect, db, mig.load("t", [good, fixed])) == ["0002_b"]


@pytest.mark.postgres
@needs_pg
def test_cli_status(
    pg: tuple[Any, str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _connect, db = pg
    from urllib.parse import urlparse

    url = urlparse(DSN or "")
    for key, value in {
        "PGHOST": url.hostname,
        "PGPORT": str(url.port or 5432),
        "PGUSER": url.username,
        "PGPASSWORD": url.password,
    }.items():
        if value:
            monkeypatch.setenv(key, value)
    monkeypatch.setenv("AUDIT_DB", db)
    monkeypatch.setenv("OPS_DB", db)  # both components in one database: rows per component
    monkeypatch.setenv("AUDIT_USER", "mig_audit")
    monkeypatch.setenv("AUDIT_ADMIN_USER", "mig_audit_admin")
    monkeypatch.setenv("OPS_USER", "mig_ops")
    assert cli.main(["status"]) == 1
    assert cli.main([]) == 0
    capsys.readouterr()
    assert cli.main(["status"]) == 0
    assert f'"version": {mig.load("audit").latest}' in capsys.readouterr().out


@pytest.mark.postgres
@needs_pg
def test_ops_baseline_belongs_to_the_ops_role(pg: tuple[Any, str]) -> None:
    connect, db = pg
    with closing(connect()) as conn:
        assert mig.migrate(conn, mig.load("ops"), params_for(db), quote, version="t") == [
            "0001_baseline"
        ]
    assert rows(
        connect,
        "SELECT tableowner FROM pg_tables WHERE schemaname = 'worker' ORDER BY tablename",
    ) == [("mig_ops",), ("mig_ops",)]
    # The row in xomtra_schema was written as postgres again (RESET ROLE).
    assert rows(connect, "SELECT component, version FROM xomtra_schema") == [("ops", 1)]
    assert rows(connect, "SELECT current_user") == [("postgres",)]


@pytest.mark.postgres
@needs_pg
def test_news_store_and_grants(pg: tuple[Any, str]) -> None:
    """Schema news (ADR 075): the admin stores, the MCP server and the worker see nothing."""
    from datetime import UTC, datetime

    from hacore.news import feed as nf
    from hacore.news import schedule
    from hacore.news.store import PostgresNewsStore

    connect, db = pg
    run(connect, db)
    store = PostgresNewsStore(connect)
    now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    initial = schedule.State(first_due=now)
    assert store.load(initial) == (initial, nf.Trust())
    item = nf.Item("a-1", "security", ("addon",), ">=0.10.0", now, now, {"en": "T"}, {"en": "B"})
    feed = nf.Feed("k2", 3, now, now, "0" * 64, {"stable": "0.12.1"}, (item,), frozenset({"k1"}))
    later = schedule.after_attempt(initial, now, ok=True, responded=True, marked=True)
    store.save_attempt(later, now, "ok", feed)
    store.save_attempt(later, now, "refused: expired")  # keeps the items and the trust
    assert store.load(initial) == (later, nf.trust_after(nf.Trust(), feed))
    assert rows(connect, "SELECT id, title->>'en' FROM news.item") == [("a-1", "T")]
    assert rows(connect, "SELECT last_result, seq FROM news.feed_state") == [
        ("refused: expired", 3)
    ]
    assert rows(
        connect,
        "SELECT has_schema_privilege('mig_audit', 'news', 'USAGE'), "
        "has_schema_privilege('mig_ops', 'news', 'USAGE'), "
        "has_table_privilege('mig_audit_admin', 'news.revoked_key', 'DELETE'), "
        "has_table_privilege('mig_audit_admin', 'news.revoked_key', 'UPDATE'), "
        "has_table_privilege('mig_audit_admin', 'news.item', 'INSERT')",
    ) == [(False, False, False, False, True)]


@pytest.mark.postgres
@needs_pg
def test_news_switches_and_what_the_card_shows(pg: tuple[Any, str]) -> None:
    """Migration 0006 (ADR 075 part 2b): the switches of the admin GUI; no row = on.
    Only the admin role has them; the MCP server and the worker still see nothing."""
    from datetime import UTC, datetime

    from hacore.news import feed as nf
    from hacore.news import schedule
    from hacore.news.store import PostgresNewsStore, Shown, Switches

    connect, db = pg
    run(connect, db)

    def as_admin() -> Any:
        conn = connect()
        with conn.cursor() as cur:
            cur.execute("SET ROLE mig_audit_admin")
        return conn

    store = PostgresNewsStore(as_admin)
    assert store.switches() == Switches(True, True)
    assert store.shown() == Shown()  # no row: both switches on
    store.set_switches(Switches(news=True, news_count=False), "ann")
    store.set_switches(Switches(news=False, news_count=False), "x" * 300)
    assert store.switches() == Switches(False, False)
    assert rows(connect, "SELECT count(*), max(char_length(changed_by)) FROM news.setting") == [
        (1, 200)
    ]
    now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    item = nf.Item("a-1", "update", ("addon",), ">=0.1.0", now, now, {"en": "T"}, {"en": "B"})
    feed = nf.Feed("k1", 4, now, now, "0" * 64, {"stable": "0.13.2"}, (item,), frozenset())
    initial = schedule.State(first_due=now)
    store.load(initial)
    store.save_attempt(initial, now, "ok seq=4 key=k1", feed)
    assert store.shown() == Shown(
        now, "ok seq=4 key=k1", now, now, {"stable": "0.13.2"}, (item,), Switches(False, False)
    )
    assert rows(
        connect,
        "SELECT has_table_privilege('mig_audit', 'news.setting', 'SELECT'), "
        "has_table_privilege('mig_ops', 'news.setting', 'SELECT'), "
        "has_table_privilege('mig_audit_admin', 'news.setting', 'DELETE')",
    ) == [(False, False, False)]


@pytest.mark.postgres
@needs_pg
def test_news_rollback_marker_only_grows(pg: tuple[Any, str]) -> None:
    """Not even the admin role can lower the highest accepted seq (ADR 075 §3)."""
    connect, db = pg
    run(connect, db)
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO news.key_state (key_name, max_seq, sha256) VALUES ('k1', 5, %s)",
            ("a" * 64,),
        )
    for sql, args in (
        ("UPDATE news.key_state SET max_seq = 4", ()),
        ("UPDATE news.key_state SET sha256 = %s", ("b" * 64,)),
        ("UPDATE news.key_state SET key_name = 'k2'", ()),
    ):
        with closing(connect()) as conn, conn.cursor() as cur:
            cur.execute("SET ROLE mig_audit_admin")
            with pytest.raises(Exception, match="may only grow"):
                cur.execute(sql, args)
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute("SET ROLE mig_audit_admin")
        cur.execute("UPDATE news.key_state SET max_seq = 6, sha256 = %s", ("c" * 64,))
    assert rows(connect, "SELECT max_seq FROM news.key_state") == [(6,)]
