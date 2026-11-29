"""Independent negative tests of the one-time upgrade pin (ADR 108 part 1b, audit/0003).

Written by another session than the migration (ADR 104), from ADR 108 v2 point 7 and
the public functions only. The pin may keep an older compose installation on UTC and
nothing else: only the ingest decides, once, only UTC, never over a choice, never
re-armed; while it is undecided no reader may already switch to Home Assistant's zone.

Needs ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser), like test_migrations.py.
"""

from __future__ import annotations

import os
import secrets
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass
from typing import Any

import pytest

from hacore import migrations as mig
from hacore import timezone as tz

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")

UPGRADE = "SELECT setup.time_zone_upgrade(%s, %s)"
EFFECTIVE = "SELECT setup.time_zone_effective(%s, %s, 'test')"
READ = "SELECT setting, setting_source, ha FROM setup.time_zone()"


@dataclass
class Db:
    name: str
    roles: dict[str, str]  # audit_user (MCP), audit_admin_user (admin), ops_user (ingest)
    password: str
    migrate: Callable[[int | None], None]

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


@pytest.fixture
def db() -> Iterator[Db]:
    """An empty database; ``migrate(n)`` applies the first n audit migrations (None: all)."""
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    suffix = uuid.uuid4().hex[:10]
    roles = {
        "audit_user": f"negup_mcp_{suffix}",
        "audit_admin_user": f"negup_admin_{suffix}",
        "ops_user": f"negup_ops_{suffix}",
    }
    password = secrets.token_hex(16)
    name = f"negup_{suffix}"
    su = psycopg2.connect(DSN)
    su.autocommit = True
    with su.cursor() as cur:
        for role in roles.values():
            cur.execute(f"CREATE ROLE {role} LOGIN PASSWORD %s", (password,))
        cur.execute(f"CREATE DATABASE {name}")

    def migrate(upto: int | None = None) -> None:
        audit = mig.load("audit")
        if upto is not None:
            audit = mig.Component(audit.name, audit.migrations[:upto], audit.repeatable)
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


def _bind(db: Db, time_zone: str | None = None) -> str:
    row = db.rows(
        "INSERT INTO setup.ha_instance"
        " (fingerprint, location_name, ha_version, url, origin, bound_by)"
        " VALUES (ARRAY['dev-1'], 'Home', '2026.11.0', 'http://ha.invalid', 'connect', 'test')"
        " RETURNING id::text"
    )
    inst = str(row[0][0])
    if time_zone is not None:
        db.rows("SELECT setup.ha_instance_time_zone(%s::uuid, %s)", (inst, time_zone), "ops_user")
    return inst


def _older(db: Db, time_zone: str | None = None) -> None:
    """An installation of 0.11 (baseline only, an instance bound), then this version."""
    db.migrate(1)
    _bind(db)
    db.migrate(None)
    if time_zone is not None:  # the first instance check after the upgrade stores it
        (inst,) = db.rows("SELECT id::text FROM setup.ha_instance")[0]
        db.rows("SELECT setup.ha_instance_time_zone(%s::uuid, %s)", (inst, time_zone), "ops_user")


def _settings(db: Db) -> list[tuple[Any, ...]]:
    return db.rows(
        "SELECT value, source, changed_by FROM setup.time_zone_change"
        " WHERE kind = 'setting' ORDER BY id"
    )


def _refused(db: Db, key: str, sql: str, args: tuple[Any, ...] = ()) -> None:
    import psycopg2

    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        db.rows(sql, args, key)


# ---- who may decide, and what ---------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO setup.time_zone_upgrade_pending VALUES (true)",
        "DELETE FROM setup.time_zone_upgrade_pending",
        "SELECT * FROM setup.time_zone_upgrade_pending",
        "TRUNCATE setup.time_zone_upgrade_pending",
    ],
)
@pytest.mark.parametrize("key", ["audit_user", "audit_admin_user", "ops_user"])
def test_no_service_touches_the_marker_directly(db: Db, key: str, sql: str) -> None:
    """Nobody can re-arm the decision (a second pin later) or skip it."""
    _older(db)
    _refused(db, key, sql)


@pytest.mark.parametrize("key", ["audit_user", "audit_admin_user"])
def test_only_the_ingest_decides(db: Db, key: str) -> None:
    _older(db)
    _refused(db, key, UPGRADE, (True, "x"))
    assert db.rows("SELECT count(*) FROM setup.time_zone_upgrade_pending") == [(1,)]


def test_the_pin_can_only_be_utc(db: Db) -> None:
    """The one function takes no zone: a compromised ingest cannot pin Asia/Tokyo."""
    db.migrate(None)
    assert db.rows(
        "SELECT p.oid::regprocedure::text FROM pg_proc p"
        " JOIN pg_namespace n ON n.oid = p.pronamespace"
        " WHERE n.nspname = 'setup' AND p.proname = 'time_zone_upgrade'"
    ) == [("setup.time_zone_upgrade(boolean,text)",)]


@pytest.mark.parametrize("by", ["'); DROP TABLE setup.time_zone_change; --", "x" * 10_000])
def test_a_hostile_name_of_the_decider_is_stored_literally_and_bounded(db: Db, by: str) -> None:
    _older(db)
    assert db.rows(UPGRADE, (True, by), "ops_user") == [(True,)]
    assert _settings(db) == [("UTC", "upgrade", by[:200])]


def test_the_pin_never_overrides_a_choice(db: Db) -> None:
    _older(db)
    db.rows(  # a choice of the admin GUI (part 2), written as the owner
        "INSERT INTO setup.time_zone_change (kind, value, source, changed_by)"
        " VALUES ('setting', 'Asia/Tokyo', 'admin', 'admin')"
    )
    assert db.rows(UPGRADE, (True, "x"), "ops_user") == [(False,)]
    assert db.rows(READ, (), "audit_user") == [("Asia/Tokyo", "admin", None)]
    assert db.rows("SELECT count(*) FROM setup.time_zone_upgrade_pending") == [(0,)]


def test_a_removed_choice_is_a_decision_too(db: Db) -> None:
    """A choice removed in the admin GUI (value NULL) must not be replaced by UTC."""
    _older(db)
    db.rows(
        "INSERT INTO setup.time_zone_change (kind, value, source, changed_by)"
        " VALUES ('setting', NULL, 'admin', 'admin')"
    )
    assert db.rows(UPGRADE, (True, "x"), "ops_user") == [(False,)]


def test_concurrent_first_starts_pin_once(db: Db) -> None:
    """Dagster daemon, code server and stream start together: one pin, one True."""
    _older(db)
    results: list[Any] = []
    barrier = threading.Barrier(8)

    def call() -> None:
        barrier.wait()
        results.append(db.rows(UPGRADE, (True, "race"), "ops_user")[0][0])

    threads = [threading.Thread(target=call) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [False] * 7 + [True]
    assert _settings(db) == [("UTC", "upgrade", "race")]


def test_running_the_migrations_again_does_not_re_arm_the_decision(db: Db) -> None:
    _older(db)
    assert db.rows(UPGRADE, (False, "x"), "ops_user") == [(False,)]
    db.migrate(None)
    assert db.rows(UPGRADE, (True, "x"), "ops_user") == [(False,)]
    assert _settings(db) == []


# ---- what the pin lets the ingest record -----------------------------------------------


@pytest.mark.parametrize("name", ["Etc/UTC", "UCT", "Zulu", "Europe/Prague", " UTC"])
def test_the_pin_holds_only_its_own_value(db: Db, name: str) -> None:
    import psycopg2

    _older(db)
    db.rows(UPGRADE, (True, "x"), "ops_user")
    with pytest.raises(psycopg2.errors.RaiseException):
        db.rows(EFFECTIVE, (name, "upgrade"), "ops_user")


@pytest.mark.xfail(
    strict=True,
    reason="finding: with the upgrade pin as the setting, time_zone_effective accepts "
    "source admin for UTC (it compares the value only, not setting_source)",
)
def test_the_pin_cannot_be_logged_as_a_choice_of_the_admin(db: Db) -> None:
    import psycopg2

    _older(db)
    db.rows(UPGRADE, (True, "x"), "ops_user")
    with pytest.raises(psycopg2.errors.RaiseException):
        db.rows(EFFECTIVE, ("UTC", "admin"), "ops_user")


def test_the_mcp_and_admin_roles_cannot_record_the_pin(db: Db) -> None:
    _older(db)
    db.rows(UPGRADE, (True, "x"), "ops_user")
    for key in ("audit_user", "audit_admin_user"):
        _refused(db, key, EFFECTIVE, ("UTC", "upgrade"))


def test_every_reader_keeps_utc_after_the_pin(db: Db) -> None:
    """MCP, admin and ingest stores see the pin; XOMTRA_TIMEZONE still wins."""
    _older(db, "Europe/Prague")
    db.rows(UPGRADE, (True, "x"), "ops_user")
    for key in ("audit_user", "audit_admin_user", "ops_user"):
        store = tz.PostgresTimeZoneStore(db.dsn(key))
        assert tz.Resolver("", store, os_tz=lambda: None).get() == tz.Effective("UTC", "upgrade")
        env = tz.Resolver("America/New_York", store, os_tz=lambda: None).get()
        assert (env.name, env.source) == ("America/New_York", "env")


# ---- upgrade without a change of behaviour (ADR 108 point 7) ---------------------------


def test_a_new_installation_is_never_pinned_even_once_ha_is_bound(db: Db) -> None:
    db.migrate(None)
    _bind(db, "Europe/Prague")
    assert db.rows(UPGRADE, (True, "x"), "ops_user") == [(False,)]
    assert db.rows(READ, (), "audit_user") == [(None, None, "Europe/Prague")]


@pytest.mark.xfail(
    strict=True,
    reason="finding: until the ingest has decided (first start after the upgrade, or a "
    "failed first call), MCP and admin already read Home Assistant's zone and switch "
    "an upgraded compose installation away from UTC for up to 10 minutes",
)
def test_no_reader_switches_to_home_assistant_before_the_decision(db: Db) -> None:
    _older(db, "Europe/Prague")  # the admin GUI's instance check came first
    for key in ("audit_user", "audit_admin_user"):
        found = tz.Resolver("", tz.PostgresTimeZoneStore(db.dsn(key)), os_tz=lambda: None).get()
        assert found.name == "UTC"


@pytest.mark.xfail(
    strict=True,
    reason="finding: the marker needs a bound instance or a connection stored in the "
    "admin GUI; a compose installation of 0.10 with XOMTRA_HA_URL in .env has neither "
    "(setup.ha_instance is new in 0.11) and moves to Home Assistant's zone",
)
def test_an_installation_with_data_but_without_a_bound_instance_keeps_utc(db: Db) -> None:
    db.migrate(1)
    db.rows(  # 0.10: the MCP server was used, Home Assistant came from .env
        "INSERT INTO audit.tool_call (ts, tool, decision, outcome)"
        " VALUES (now() - interval '30 days', 'get_timeseries', 'allowed', 'ok')"
    )
    db.migrate(None)
    assert db.rows(UPGRADE, (True, "x"), "ops_user") == [(True,)]
