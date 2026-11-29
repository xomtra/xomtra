"""Stored time zone in the audit database (ADR 108): functions, grants, the upgrade.

Like test_migrations.py these need ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser); each
test gets its own database.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from contextlib import closing
from typing import Any

import pytest

from hacore import migrations as mig
from hacore import timezone as tz

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
needs_pg = pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")
ROLES = {"audit_user": "tz_audit", "audit_admin_user": "tz_audit_admin", "ops_user": "tz_ops"}


@pytest.fixture
def pg() -> Iterator[tuple[Any, str]]:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"tz_{uuid.uuid4().hex[:12]}"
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

    try:
        yield connect, name
    finally:
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


def run(connect: Any, db: str, component: mig.Component | None = None) -> list[str]:
    params = mig.Params({**ROLES, "audit_db": db}, {"audit_retention_days": 90})
    with closing(connect()) as conn:
        return mig.migrate(
            conn,
            component or mig.load("audit"),
            params,
            lambda n: '"' + n.replace('"', '""') + '"',
            version="test",
        )


def rows(connect: Any, sql: str) -> list[tuple[Any, ...]]:
    with closing(connect()) as conn, conn.cursor() as cur:
        cur.execute(sql)
        return list(cur.fetchall())


def _as(connect: Any, role: str, sql: str, args: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(f"SET ROLE {role}")
        cur.execute(sql, args)
        return list(cur.fetchall()) if cur.description else []


def _bind(connect: Any) -> str:
    (inst,) = _as(
        connect,
        "tz_ops",
        "SELECT setup.ha_instance_bind(ARRAY['a'], 'Home', '2026.11', 'http://ha', "
        "'connect', 'test')::text",
    )[0]
    return str(inst)


@pytest.mark.postgres
@needs_pg
def test_time_zone_functions_and_grants(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db)
    # New installation: nothing stored, no upgrade pending.
    assert _as(connect, "tz_audit", "SELECT * FROM setup.time_zone()") == [(None, None, None)]
    inst = _bind(connect)
    assert _as(
        connect,
        "tz_ops",
        "SELECT setup.ha_instance_time_zone(%s::uuid, %s)",
        (inst, "Europe/Prague"),
    ) == [(True,)]
    # Unchanged: no write.
    assert _as(
        connect,
        "tz_ops",
        "SELECT setup.ha_instance_time_zone(%s::uuid, %s)",
        (inst, "Europe/Prague"),
    ) == [(False,)]
    assert _as(connect, "tz_audit", "SELECT * FROM setup.time_zone()") == [
        (None, None, "Europe/Prague")
    ]
    # Effective changes are logged once per change.
    rec = "SELECT setup.time_zone_effective(%s, %s, 'test')"
    assert _as(connect, "tz_ops", rec, ("Europe/Prague", "ha")) == [(True,)]
    assert _as(connect, "tz_ops", rec, ("Europe/Prague", "ha")) == [(False,)]
    assert _as(connect, "tz_ops", rec, ("UTC", "fallback")) == [(True,)]
    with pytest.raises(Exception, match="not allowed"):
        _as(connect, "tz_ops", rec, ("UTC", "upgrade"))
    # Defense in depth: names Postgres does not know are refused or ignored.
    with pytest.raises(Exception, match="not a time zone name"):
        _as(connect, "tz_ops", rec, ("Mars/Base", "ha"))
    assert _as(
        connect,
        "tz_ops",
        "SELECT setup.ha_instance_time_zone(%s::uuid, %s)",
        (inst, "'; DROP --"),
    ) == [(False,)]
    # A new installation never pins UTC.
    assert _as(connect, "tz_ops", "SELECT setup.time_zone_upgrade(true, 'test')") == [(False,)]
    # Negative: the MCP role reads only through setup.time_zone().
    for sql in (
        "SELECT time_zone FROM setup.ha_instance",
        "SELECT * FROM setup.time_zone_change",
        "SELECT setup.time_zone_effective('UTC', 'env', 'x')",
        "SELECT setup.time_zone_upgrade(true, 'x')",
        f"SELECT setup.ha_instance_time_zone('{inst}'::uuid, 'UTC')",
        "INSERT INTO setup.time_zone_change (kind, value, source) "
        "VALUES ('setting', 'UTC', 'admin')",
    ):
        with pytest.raises(Exception, match="permission denied"):
            _as(connect, "tz_audit", sql)
    # The admin GUI stores Home Assistant's time zone but neither records the effective
    # one nor makes the upgrade decision (the ingest does).
    for sql in (
        "SELECT setup.time_zone_effective('UTC', 'env', 'x')",
        "SELECT setup.time_zone_upgrade(true, 'x')",
    ):
        with pytest.raises(Exception, match="permission denied"):
            _as(connect, "tz_audit_admin", sql)
    # The ops role may not choose a time zone directly either.
    with pytest.raises(Exception, match="permission denied"):
        _as(
            connect,
            "tz_ops",
            "INSERT INTO setup.time_zone_change (kind, value, source) "
            "VALUES ('setting', 'UTC', 'admin')",
        )
    # A choice of the admin GUI wins in setup.time_zone().
    _as(
        connect,
        "tz_audit_admin",
        "INSERT INTO setup.time_zone_change (kind, value, source, changed_by) "
        "VALUES ('setting', 'America/New_York', 'admin', 'test')",
    )
    assert _as(connect, "tz_audit", "SELECT * FROM setup.time_zone()") == [
        ("America/New_York", "admin", "Europe/Prague")
    ]
    # The Python store calls the same functions.
    assert DSN
    store = tz.PostgresTimeZoneStore(DSN.rsplit("/", 1)[0] + f"/{db}")
    assert store.read() == tz.Stored("America/New_York", "admin", "Europe/Prague")
    store.record(tz.Effective("America/New_York", "admin"), "test")
    assert store.upgrade(keep_utc=True, by="test") is False
    assert rows(
        connect,
        "SELECT value, source FROM setup.time_zone_change WHERE kind = 'effective' "
        "ORDER BY id DESC LIMIT 1",
    ) == [("America/New_York", "admin")]


@pytest.mark.postgres
@needs_pg
@pytest.mark.parametrize(("keep_utc", "pinned"), [(True, True), (False, False)])
def test_time_zone_upgrade_decides_once(pg: tuple[Any, str], keep_utc: bool, pinned: bool) -> None:
    """An installation from before ADR 108 keeps UTC (compose without XOMTRA_TIMEZONE)."""
    connect, db = pg
    audit = mig.load("audit")
    first = mig.Component(audit.name, audit.migrations[:1], audit.repeatable)
    run(connect, db, first)
    _bind(connect)  # data of the older version
    run(connect, db)
    up = "SELECT setup.time_zone_upgrade(%s, 'test')"
    assert _as(connect, "tz_ops", up, (keep_utc,)) == [(pinned,)]
    # Decided once: removing XOMTRA_TIMEZONE later does not pin UTC again.
    assert _as(connect, "tz_ops", up, (True,)) == [(False,)]
    expected = ("UTC", "upgrade") if pinned else (None, None)
    assert _as(connect, "tz_audit", "SELECT setting, setting_source FROM setup.time_zone()") == [
        expected
    ]
