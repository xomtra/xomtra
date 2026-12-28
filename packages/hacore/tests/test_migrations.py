"""Versioned schema of the databases (ADR 101).

The tests marked ``postgres`` need a server: ``XOMTRA_TEST_PG_DSN`` names a database of
a superuser (CI: the service container of the test job); each test gets its own
database next to it.
"""

from __future__ import annotations

import logging
import os
import re
import uuid
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime
from pathlib import Path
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
    """Migration 0008 (ADR 075 part 2b): the switches of the admin GUI; no row = news
    on and, since 0018 (ADR 134 point 7A), the count off.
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
    assert store.switches() == Switches(True, False)
    assert store.shown() == Shown()  # no row: news on, count off (opt-in, ADR 134 7A)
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


@pytest.mark.postgres
@needs_pg
def test_connector_session_without_the_directory(pg: tuple[Any, str]) -> None:
    """Migration 0007 (ADR 098 O1): without HA's user directory a sign-in of the Claude
    connector ends 30 days after it started; the end follows the directory."""
    connect, db = pg
    run(connect, db)

    def as_role(role: str, sql: str, args: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        with closing(connect()) as conn, conn.cursor() as cur:
            cur.execute(f"SET ROLE {role}")
            cur.execute(sql, args)
            out = list(cur.fetchall()) if cur.description else []
            conn.commit()
            return out

    def days_left(role: str, sql: str, args: tuple[Any, ...]) -> float:
        ((ends,),) = as_role(role, f"SELECT expires_at - now() FROM {sql}", args)
        return ends.total_seconds() / 86400

    as_role("mig_audit", "SELECT access.ha_user_seen_connector('u1', 'Jana', true)")
    touch = "access.session_touch(%s, 'ha', 'u1', 'Jana', 180)"
    assert 29.9 < days_left("mig_audit", touch, ("rt-1",)) <= 30
    # The stored end stays 180 days: the directory can lengthen the sign-in again.
    ((stored,),) = rows(connect, "SELECT expires_at - created_at FROM access.session")
    assert stored.days == 180
    # The admin GUI lists HA's users: 180 days.
    as_role(
        "mig_audit_admin",
        "SELECT access.ha_directory_sync(%s::jsonb)",
        ('[{"id": "u1", "is_active": true, "is_admin": true}]',),
    )
    check = "access.session_check(%s)"
    assert 179.9 < days_left("mig_audit", check, ("rt-1",)) <= 180
    assert 179.9 < days_left("mig_audit", touch, ("rt-1",)) <= 180
    # 40 days later and the directory last listed two days ago: ended.
    with closing(connect()) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE access.session SET created_at = created_at - interval '40 days', "
            "expires_at = expires_at - interval '40 days'"
        )
        cur.execute("UPDATE access.ha_user SET directory_at = now() - interval '2 days'")
        conn.commit()
    assert days_left("mig_audit", check, ("rt-1",)) < 0
    # The admin GUI shows the same end; other identity providers keep theirs.
    ((left,),) = as_role(
        "mig_audit_admin",
        "SELECT access.session_ends(s.idp, s.created_at, s.expires_at, u.directory_at) < now()"
        " FROM access.session s LEFT JOIN access.ha_user u ON u.ha_user_id = s.subject",
    )
    assert left is True
    ((entra,),) = as_role(
        "mig_audit_admin",
        "SELECT access.session_ends('entra', now() - interval '40 days', "
        "now() + interval '140 days', NULL) > now()",
    )
    assert entra is True
    # The MCP server's role reaches the rule only through its two functions.
    with pytest.raises(Exception, match="permission denied"):
        as_role("mig_audit", "SELECT access.session_ends('ha', now(), now(), NULL)")


@pytest.mark.postgres
@needs_pg
def test_session_end_does_not_depend_on_the_time_zone(pg: tuple[Any, str]) -> None:
    """The 30 days and the one-day window are fixed hours, not calendar days of the
    connection's TimeZone (a DST change in between would move the end by an hour)."""
    connect, db = pg
    run(connect, db)
    sql = "SELECT access.session_ends('ha', '2026-10-10 12:00+00', '2027-04-08 12:00+00', NULL)"
    ends = set()
    for zone in ("UTC", "Europe/Prague", "America/New_York"):
        with closing(connect()) as conn, conn.cursor() as cur:
            cur.execute(f"SET TimeZone = '{zone}'")
            cur.execute(sql)
            ends.add(cur.fetchone()[0])
    assert len(ends) == 1
    (end,) = ends
    assert (end - datetime.fromisoformat("2026-10-10T12:00:00+00:00")).total_seconds() == 720 * 3600


# -- ADR 131: answer guidelines profiles as start data (0016) ---------------------------

_PROFILE = "SELECT set_id, name, body, version_id FROM guidance.active_profile()"
_BASIC_HEADING = "## Basic rules\n"


def _until(version: int) -> mig.Component:
    full = mig.load("audit")
    return mig.Component("audit", full.migrations[:version], full.repeatable)


def _latest_bodies(connect: Any) -> dict[str, tuple[str, str | None]]:
    return {
        r[0]: (r[1], r[2])
        for r in rows(
            connect,
            "SELECT DISTINCT ON (set_id) set_id, body, changed_by "
            "FROM guidance.answer_set_version ORDER BY set_id, id DESC",
        )
    }


@pytest.mark.postgres
@needs_pg
def test_fresh_install_gets_the_start_profiles_and_default_active(
    pg: tuple[Any, str],
) -> None:
    connect, db = pg
    run(connect, db)
    assert rows(connect, "SELECT id, origin FROM guidance.answer_set ORDER BY id") == [
        ("profile:basic", "basic"),
        ("profile:concise", "concise"),
        ("profile:default", "default"),
    ]
    assert rows(connect, "SELECT set_id, changed_by FROM guidance.active_change") == [
        ("profile:default", "xomtra:install")
    ]
    ((set_id, name, body, version_id),) = rows(connect, _PROFILE)
    assert (set_id, name) == ("profile:default", "Default")
    assert body.startswith(_BASIC_HEADING)
    assert version_id
    # The former core rules, without the sentence that a set cannot loosen them.
    assert "cannot be loosened" not in body
    assert "- xomtra only reads data and cannot control the house." in body


@pytest.mark.postgres
@needs_pg
def test_upgrade_keeps_the_rules_of_every_former_choice(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db, _until(15))
    big = "x" * 7500
    own = "## Basic rules\nMy own basic rules."
    crlf = "Intro.\r\n## Basic Rules \r\nMine, saved with CRLF."
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        for set_id, body in (
            ("custom:small", "Be brief."),
            ("custom:big", big),
            ("custom:own", own),
            ("custom:crlf", crlf),
            ("custom:empty", ""),
        ):
            cur.execute("INSERT INTO guidance.answer_set (id) VALUES (%s)", (set_id,))
            cur.execute(
                "INSERT INTO guidance.answer_set_version (set_id, name, body, changed_by) "
                "VALUES (%s, %s, %s, 'admin')",
                (set_id, set_id[7:], body),
            )
        cur.execute("INSERT INTO guidance.active_change (set_id) VALUES ('factory:concise')")
    assert run(connect, db, _until(16)) == ["0016_answer_profiles"]
    bodies = _latest_bodies(connect)
    basic = bodies["profile:basic"][0]
    assert bodies["custom:small"] == (f"{basic}\n\nBe brief.", "xomtra:upgrade")
    assert bodies["custom:empty"] == (basic, "xomtra:upgrade")
    assert bodies["custom:big"] == (big, "admin")  # would exceed 8000 characters
    assert bodies["custom:own"] == (own, "admin")  # has the heading already
    assert bodies["custom:crlf"] == (crlf, "admin")  # also with CRLF line ends
    assert dict(
        rows(connect, "SELECT id, needs_review FROM guidance.answer_set WHERE id LIKE 'custom:%'")
    ) == {
        "custom:small": False,
        "custom:big": True,
        "custom:own": False,
        "custom:crlf": False,
        "custom:empty": False,
    }
    assert rows(
        connect, "SELECT id FROM guidance.answer_set WHERE upgrade_notice IS NOT NULL ORDER BY id"
    ) == [("custom:empty",), ("custom:small",)]
    assert rows(connect, _PROFILE)[0][:2] == ("profile:concise", "Concise")
    assert rows(
        connect, "SELECT changed_by FROM guidance.active_change ORDER BY id DESC LIMIT 1"
    ) == [("xomtra:upgrade",)]
    # A second run of the same SQL adds nothing.
    count = (
        "SELECT (SELECT count(*) FROM guidance.answer_set_version), "
        "(SELECT count(*) FROM guidance.active_change)"
    )
    before = rows(connect, count)
    sql = mig.load("audit").migrations[15].sql
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(params_for(db).render(sql, quote))
    assert rows(connect, count) == before


@pytest.mark.postgres
@needs_pg
def test_upgrade_maps_core_only_and_a_deleted_profile_gives_nothing(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db, _until(15))
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute("INSERT INTO guidance.active_change (set_id) VALUES ('factory:core-only')")
    run(connect, db)
    assert rows(connect, _PROFILE)[0][:2] == ("profile:basic", "Basic rules")

    # A deleted active profile (outside the GUI): no guidelines, no fallback (ADR 131 7c).
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute("INSERT INTO guidance.active_change (set_id) VALUES ('profile:concise')")
        cur.execute(
            "UPDATE guidance.answer_set SET deleted_at = now() WHERE id = 'profile:concise'"
        )
    assert rows(connect, _PROFILE) == []


@pytest.mark.postgres
@needs_pg
def test_upgrade_replaces_a_deleted_active_set_and_keeps_names_unique(
    pg: tuple[Any, str],
) -> None:
    """R319-1: 0.15 used Default with the core rules for a deleted active custom set;
    R319-5: an own set called "Basic rules" keeps its name."""
    connect, db = pg
    run(connect, db, _until(15))
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        for set_id, name, deleted in (
            ("custom:gone", "Gone", True),
            ("custom:br", "basic RULES", False),
        ):
            cur.execute(
                "INSERT INTO guidance.answer_set (id, deleted_at) VALUES (%s, %s)",
                (set_id, datetime.now() if deleted else None),
            )
            cur.execute(
                "INSERT INTO guidance.answer_set_version (set_id, name, body) VALUES (%s, %s, 'x')",
                (set_id, name),
            )
        cur.execute("INSERT INTO guidance.active_change (set_id) VALUES ('custom:gone')")
    run(connect, db)
    assert rows(connect, _PROFILE)[0][:2] == ("profile:default", "Default")
    names = dict(_latest_names(connect))
    assert names["profile:basic"] == "Basic rules (xomtra)"
    assert names["custom:br"] == "basic RULES"


def _latest_names(connect: Any) -> list[tuple[str, str]]:
    return rows(
        connect,
        "SELECT DISTINCT ON (set_id) set_id, name FROM guidance.answer_set_version "
        "ORDER BY set_id, id DESC",
    )


@pytest.mark.postgres
@needs_pg
def test_the_admin_role_cannot_change_origin(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db)
    assert rows(
        connect,
        "SELECT has_column_privilege('mig_audit_admin', 'guidance.answer_set', 'origin', 'UPDATE')",
    ) == [(False,)]
    assert rows(
        connect,
        "SELECT has_column_privilege('mig_audit_admin', "
        "'guidance.answer_set', 'needs_review', 'UPDATE')",
    ) == [(True,)]
    assert rows(
        connect,
        "SELECT has_function_privilege('mig_audit', 'guidance.active_profile()', 'EXECUTE')",
    ) == [(True,)]
    assert rows(
        connect,
        "SELECT has_column_privilege('mig_audit_admin', 'guidance.answer_set', 'origin', 'INSERT')",
    ) == [(False,)]
    assert rows(
        connect,
        "SELECT has_column_privilege('mig_audit_admin', 'guidance.answer_set', 'id', 'INSERT')",
    ) == [(True,)]
    assert rows(
        connect,
        "SELECT has_function_privilege('mig_audit_admin', 'guidance.active_profile()', 'EXECUTE')",
    ) == [(False,)]
    # The admin role writes exactly these columns of guidance.answer_set.
    grants = (
        "SELECT a.attname FROM pg_attribute a WHERE a.attrelid = 'guidance.answer_set'::regclass "
        "AND a.attnum > 0 AND NOT a.attisdropped "
        "AND has_column_privilege('mig_audit_admin', a.attrelid, a.attnum, %s) ORDER BY 1"
    )
    with closing(connect()) as conn, conn.cursor() as cur:
        cur.execute(grants, ("INSERT",))
        assert [r[0] for r in cur.fetchall()] == ["created_by", "id"]
        cur.execute(grants, ("UPDATE",))
        updatable = {r[0] for r in cur.fetchall()}
    assert updatable >= {"needs_review", "upgrade_notice"}
    assert "origin" not in updatable


# -- ADR 133: the section Voice answers for the start profiles (0017) ------------------

_VOICE_SQL = next(m.sql for m in mig.load("audit").migrations if m.name == "voice_answers")
_VOICE = re.findall(r"\$voice\$(.*?)\$voice\$", _VOICE_SQL, re.DOTALL)[0]
_START = ("profile:basic", "profile:concise", "profile:default")
_MARKS = "SELECT id, needs_review, upgrade_notice FROM guidance.answer_set ORDER BY id"


def _start_texts() -> dict[str, str]:
    sql = next(m.sql for m in mig.load("audit").migrations if m.name == "answer_profiles")
    default, concise, basic = re.findall(r"\$profile\$(.*?)\$profile\$", sql, re.DOTALL)
    return {"profile:default": default, "profile:concise": concise, "profile:basic": basic}


def test_voice_section_is_short_and_runs_after_0016() -> None:
    assert _VOICE.startswith("## Voice answers\n")
    assert len(_VOICE) <= 1000  # ADR 133 point 2
    assert mig.load("audit").migrations[16].name == "voice_answers"


@pytest.mark.postgres
@needs_pg
def test_fresh_install_gets_the_voice_section_without_a_notice(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db, _until(17))
    texts = _start_texts()
    bodies = _latest_bodies(connect)
    for set_id in _START:
        assert bodies[set_id] == (f"{texts[set_id]}\n\n{_VOICE}", "xomtra:upgrade")
    assert rows(connect, _MARKS) == [(s, False, None) for s in _START]
    ((set_id, _, body, _),) = rows(connect, _PROFILE)
    assert set_id == "profile:default"
    assert body.endswith(_VOICE)
    assert len(body) <= 8000


@pytest.mark.postgres
@needs_pg
def test_upgrade_across_0016_and_0017_shows_no_voice_notice(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db, _until(15))
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute("INSERT INTO guidance.answer_set (id) VALUES ('custom:own')")
        cur.execute(
            "INSERT INTO guidance.answer_set_version (set_id, name, body, changed_by) "
            "VALUES ('custom:own', 'Own', 'Be brief.', 'admin')"
        )
    assert run(connect, db, _until(17)) == ["0016_answer_profiles", "0017_voice_answers"]
    bodies = _latest_bodies(connect)
    assert all(bodies[s][0].endswith(_VOICE) for s in _START)
    assert "Voice answers" not in bodies["custom:own"][0]  # own sets: by hand only
    assert rows(connect, _MARKS) == [
        ("custom:own", False, "Basic rules"),
        *[(s, False, None) for s in _START],
    ]


@pytest.mark.postgres
@needs_pg
def test_upgrade_after_0016_extends_the_start_profiles_once(
    pg: tuple[Any, str], caplog: pytest.LogCaptureFixture
) -> None:
    connect, db = pg
    run(connect, db, _until(16))
    texts = _start_texts()
    mine = "My Concise.\r\n## voice  Answers \r\nSay it my way."
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        # Concise already has the heading (CRLF, other case, two spaces); Basic rules
        # carries an earlier notice; Default grows to the limit; a copy of Default
        # (no origin) is an own profile.
        cur.execute(
            "INSERT INTO guidance.answer_set_version (set_id, name, body, changed_by) "
            "VALUES ('profile:concise', 'Concise', %s, 'admin')",
            (mine,),
        )
        cur.execute(
            "UPDATE guidance.answer_set SET upgrade_notice = 'Basic rules' "
            "WHERE id = 'profile:basic'"
        )
        big = texts["profile:default"] + "\n" + "x" * (8000 - len(texts["profile:default"]) - 1)
        cur.execute(
            "INSERT INTO guidance.answer_set_version (set_id, name, body, changed_by) "
            "VALUES ('profile:default', 'Default', %s, 'admin')",
            (big,),
        )
        cur.execute("INSERT INTO guidance.answer_set (id) VALUES ('custom:copy')")
        cur.execute(
            "INSERT INTO guidance.answer_set_version (set_id, name, body, changed_by) "
            "VALUES ('custom:copy', 'Copy', %s, 'admin')",
            (texts["profile:default"],),
        )
    with caplog.at_level(logging.WARNING, logger=mig.__name__):
        assert run(connect, db, _until(17)) == ["0017_voice_answers"]
    # The NOTICE names only the profile this run marked, in the migration log.
    said = [r.getMessage() for r in caplog.records if "Voice answers" in r.getMessage()]
    assert len(said) == 1
    assert "profile:default" in said[0]
    assert said[0].startswith("audit: 0017_voice_answers: NOTICE:")
    bodies = _latest_bodies(connect)
    assert bodies["profile:basic"] == (
        f"{texts['profile:basic']}\n\n{_VOICE}",
        "xomtra:upgrade",
    )
    assert bodies["profile:concise"] == (mine, "admin")
    assert bodies["profile:default"] == (big, "admin")  # would exceed 8000 characters
    assert bodies["custom:copy"] == (texts["profile:default"], "admin")
    assert rows(connect, _MARKS) == [
        ("custom:copy", False, None),
        ("profile:basic", False, "Basic rules, Voice answers"),
        ("profile:concise", False, None),
        ("profile:default", True, None),
    ]
    # The SQL once more (a lost version table) adds nothing.
    count = "SELECT count(*) FROM guidance.answer_set_version"
    before = rows(connect, count)
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(params_for(db).render(_VOICE_SQL, quote))
    assert rows(connect, count) == before
    assert rows(connect, _MARKS)[1] == ("profile:basic", False, "Basic rules, Voice answers")


@pytest.mark.postgres
@needs_pg
def test_upgrade_after_0016_sets_the_notice_and_skips_a_deleted_profile(
    pg: tuple[Any, str],
) -> None:
    connect, db = pg
    run(connect, db, _until(16))
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE guidance.answer_set SET deleted_at = now() WHERE id = 'profile:concise'"
        )
    before = _latest_bodies(connect)["profile:concise"]
    run(connect, db, _until(17))
    # A deleted start profile gets no version and no notice.
    assert _latest_bodies(connect)["profile:concise"] == before
    assert rows(connect, _MARKS) == [
        ("profile:basic", False, "Voice answers"),
        ("profile:concise", False, None),
        ("profile:default", False, "Voice answers"),
    ]


@pytest.mark.postgres
@needs_pg
@pytest.mark.parametrize("over", [0, 1])
def test_voice_section_limit_is_exact(pg: tuple[Any, str], over: int) -> None:
    """A result of exactly 8000 characters is added; one more is marked for review."""
    connect, db = pg
    run(connect, db, _until(16))
    body = "b" * (8000 - len(_VOICE) - len("\n\n") + over)
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO guidance.answer_set_version (set_id, name, body, changed_by) "
            "VALUES ('profile:basic', 'Basic rules', %s, 'admin')",
            (body,),
        )
    run(connect, db, _until(17))
    text, by = _latest_bodies(connect)["profile:basic"]
    review = rows(
        connect, "SELECT needs_review FROM guidance.answer_set WHERE id = 'profile:basic'"
    )
    if over:
        assert (text, by, review) == (body, "admin", [(True,)])
    else:
        assert (text, by, review) == (f"{body}\n\n{_VOICE}", "xomtra:upgrade", [(False,)])
        assert len(text) == 8000


# -- ADR 135: the rule on data_freshness in the start profiles (0019) -------------------

_FRESH_SQL = next(m.sql for m in mig.load("audit").migrations if m.name == "data_freshness")
_RULE = re.findall(r"\$rule\$(.*?)\$rule\$", _FRESH_SQL, re.DOTALL)[0]


def test_freshness_rule_runs_last_and_names_the_top_level_field() -> None:
    assert mig.load("audit").migrations[18].name == "data_freshness"
    assert _RULE.startswith("- If the top-level data_freshness")
    assert len(_RULE) <= 250


@pytest.mark.postgres
@needs_pg
def test_fresh_install_has_the_rule_in_basic_rules(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db)
    texts = _start_texts()
    bodies = _latest_bodies(connect)
    for set_id in _START:
        body, by = bodies[set_id]
        assert by == "xomtra:upgrade"
        assert body.count(_RULE) == 1
        # After the last rule of the list, before the paragraph that follows it.
        rules, *rest = texts[set_id].split("\n\n", 1)
        after = f"\n\n{rest[0]}" if rest else ""
        assert body.startswith(f"{rules}\n{_RULE}{after}")
    assert rows(connect, _MARKS) == [(s, False, None) for s in _START]
    ((_, _, body, _),) = rows(connect, _PROFILE)
    assert len(body) <= 8000


@pytest.mark.postgres
@needs_pg
def test_upgrade_adds_the_rule_once_and_marks_what_it_cannot_extend(
    pg: tuple[Any, str], caplog: pytest.LogCaptureFixture
) -> None:
    connect, db = pg
    run(connect, db, _until(18))
    texts = _start_texts()
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        # Concise lost its heading; Default grows to the limit; Basic rules carries an
        # earlier notice; a copy of Basic rules (no origin) is an own profile.
        cur.execute(
            "INSERT INTO guidance.answer_set_version (set_id, name, body, changed_by) "
            "VALUES ('profile:concise', 'Concise', 'My rules.\n- Be brief.', 'admin')"
        )
        big = texts["profile:default"] + "\n" + "x" * (8000 - len(texts["profile:default"]) - 1)
        cur.execute(
            "INSERT INTO guidance.answer_set_version (set_id, name, body, changed_by) "
            "VALUES ('profile:default', 'Default', %s, 'admin')",
            (big,),
        )
        cur.execute(
            "UPDATE guidance.answer_set SET upgrade_notice = 'Voice answers' "
            "WHERE id = 'profile:basic'"
        )
        cur.execute("INSERT INTO guidance.answer_set (id) VALUES ('custom:copy')")
        cur.execute(
            "INSERT INTO guidance.answer_set_version (set_id, name, body, changed_by) "
            "VALUES ('custom:copy', 'Copy', %s, 'admin')",
            (texts["profile:basic"],),
        )
    with caplog.at_level(logging.WARNING, logger=mig.__name__):
        assert run(connect, db, _until(19)) == ["0019_data_freshness"]
    said = sorted(r.getMessage() for r in caplog.records if "has no rule" in r.getMessage())
    assert len(said) == 2
    assert "profile:concise" in said[0]
    assert "no section Basic rules" in said[0]
    assert "profile:default" in said[1]
    assert "over 8000 characters" in said[1]
    bodies = _latest_bodies(connect)
    assert bodies["profile:basic"][1] == "xomtra:upgrade"
    assert bodies["profile:basic"][0].count(_RULE) == 1
    assert bodies["profile:concise"] == ("My rules.\n- Be brief.", "admin")
    assert bodies["profile:default"] == (big, "admin")
    assert bodies["custom:copy"] == (texts["profile:basic"], "admin")
    assert rows(connect, _MARKS) == [
        ("custom:copy", False, None),
        ("profile:basic", False, "Voice answers, Data freshness"),
        ("profile:concise", True, None),
        ("profile:default", True, None),
    ]
    # The SQL once more adds nothing.
    count = "SELECT count(*) FROM guidance.answer_set_version"
    before = rows(connect, count)
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(params_for(db).render(_FRESH_SQL, quote))
    assert rows(connect, count) == before


@pytest.mark.postgres
@needs_pg
def test_rule_goes_at_the_end_when_the_section_is_last(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db, _until(18))
    mine = "Intro.\r\n## basic  Rules \r\n- One.\r\n- Two."
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO guidance.answer_set_version (set_id, name, body, changed_by) "
            "VALUES ('profile:basic', 'Basic rules', %s, 'admin')",
            (mine,),
        )
    run(connect, db)
    assert _latest_bodies(connect)["profile:basic"] == (f"{mine}\n{_RULE}", "xomtra:upgrade")


def test_answer_profiles_doc_matches_the_migration() -> None:
    """docs/answer-profiles.md shows the start profiles exactly as 0016 creates them, the
    section Voice answers exactly as 0017 adds it and the rule of 0019 (ADR 135)."""
    sql = next(m.sql for m in mig.load("audit").migrations if m.name == "answer_profiles")
    created = re.findall(r"\$profile\$(.*?)\$profile\$", sql, re.DOTALL)
    added = re.findall(r"\$voice\$(.*?)\$voice\$", _VOICE_SQL, re.DOTALL)
    doc = (Path(__file__).parents[3] / "docs" / "answer-profiles.md").read_text("utf-8")
    shown = re.findall(r"```text\n(.*?)\n```", doc, re.DOTALL)
    assert len(created) == 3
    assert len(added) == 1
    assert shown == [*created, *added, _RULE]


@pytest.mark.postgres
@needs_pg
@pytest.mark.parametrize(
    ("before", "after"),
    [
        (None, None),  # no row: the default is off now
        ((True, True), (True, False)),  # the ticked default box was no choice
        ((False, True), (False, False)),
        ((True, False), (True, False)),  # off stays off and keeps its author
    ],
)
def test_upgrade_0018_turns_the_count_off_everywhere(
    pg: tuple[Any, str], before: tuple[bool, bool] | None, after: tuple[bool, bool] | None
) -> None:
    """ADR 134 point 7A: the count mark is opt-in; an installation without its own choice
    (every stored on, since the box was ticked by default) goes to off with the upgrade,
    the news switch stays, and the row names the upgrade as the author."""
    from hacore.news.store import PostgresNewsStore, Switches

    connect, db = pg
    run(connect, db, _until(17))
    if before is not None:
        with closing(connect()) as conn, conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO news.setting (id, news, news_count, changed_by) "
                "VALUES (1, %s, %s, 'admin')",
                before,
            )
    assert run(connect, db, _until(18)) == ["0018_news_count_opt_in"]
    got = rows(connect, "SELECT news, news_count, changed_by FROM news.setting")
    if after is None:
        assert got == []
        assert PostgresNewsStore(connect).switches() == Switches(True, False)
    else:
        author = "admin" if before == after else "xomtra:upgrade 0018 (ADR 134)"
        assert got == [(*after, author)]
    # Every change is in the audit log first, with the state it replaced.
    audited = rows(
        connect,
        "SELECT username, arguments->>'news_count', arguments->'before'->>'changed_by' "
        "FROM audit.tool_call WHERE tool = 'admin:news_setting'",
    )
    changed = before is not None and before[1]
    assert audited == ([("xomtra:upgrade", "false", "admin")] if changed else [])
    # A row stored later without the count (any client of the table) is off too.
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute("DELETE FROM news.setting")
        cur.execute("INSERT INTO news.setting (id, news) VALUES (1, true)")
    assert rows(connect, "SELECT news_count FROM news.setting") == [(False,)]
    assert run(connect, db, _until(18)) == []  # a second run changes nothing


@pytest.mark.postgres
@needs_pg
def test_fresh_install_has_the_count_off(pg: tuple[Any, str]) -> None:
    from hacore.news.store import PostgresNewsStore, Switches

    connect, db = pg
    run(connect, db)
    assert PostgresNewsStore(connect).switches() == Switches(news=True, news_count=False)
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute("INSERT INTO news.setting (id) VALUES (1)")
    assert rows(connect, "SELECT news, news_count FROM news.setting") == [(True, False)]


# -- ADR 165 part C: confirmed drops of the findings (0020) ------------------------------


@pytest.mark.postgres
@needs_pg
def test_confirmed_drops_are_only_added_and_the_ingest_reads_only_the_function(
    pg: tuple[Any, str],
) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    connect, db = pg
    run(connect, db)
    table = "analysis.drop_acknowledgement"
    insert = (
        f"INSERT INTO {table} (finding_type, slot, layer, run_at, window_days, accepted, "
        "reference) VALUES ('correlation', 'main', 0, %s, 90, 0, 100)"
    )
    read = "SELECT * FROM analysis.current_drop_acknowledgements()"

    def as_role(role: str, sql: str, *args: Any) -> list[tuple[Any, ...]]:
        with closing(connect()) as conn, conn, conn.cursor() as cur:
            cur.execute(f"SET ROLE {role}")
            cur.execute(sql, args)
            return list(cur.fetchall()) if cur.description else []

    for day in (2, 1):
        as_role("mig_audit_admin", insert, f"2026-06-0{day} 03:15:00.123456+00")
    with pytest.raises(psycopg2.errors.UniqueViolation):  # a run is confirmed once
        as_role("mig_audit_admin", insert, "2026-06-01 03:15:00.123456+00")
    assert len(as_role("mig_audit_admin", f"SELECT * FROM {table}")) == 2
    ((kind, slot, layer, run_at),) = as_role("mig_ops", read)
    assert (kind, slot, layer) == ("correlation", "main", 0)
    assert (run_at.day, run_at.microsecond) == (2, 123456)

    refused = [
        ("mig_audit_admin", f"UPDATE {table} SET accepted = 5"),
        ("mig_audit_admin", f"DELETE FROM {table}"),
        ("mig_ops", f"SELECT * FROM {table}"),
        ("mig_ops", f"INSERT INTO {table} (finding_type) VALUES ('x')"),
        ("mig_audit", read),
        ("mig_audit", f"SELECT * FROM {table}"),
    ]
    for role, sql in refused:
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            as_role(role, sql)
