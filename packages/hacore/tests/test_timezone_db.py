"""Stored time zone in the audit database (ADR 108): functions and grants.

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
from hacore.ha_instance import Identity, PostgresInstanceStore, check, fingerprint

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
    # New installation: nothing stored.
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
    # A source must hold the time zone recorded for it: the ingest cannot log a choice
    # of the admin GUI or Home Assistant's time zone that was never stored.
    for forged_rec in (("UTC", "admin"), ("Europe/Vienna", "ha")):
        with pytest.raises(Exception, match="does not hold"):
            _as(connect, "tz_ops", rec, forged_rec)
    # Defense in depth: names Postgres does not know are refused or ignored.
    with pytest.raises(Exception, match="not a time zone name"):
        _as(connect, "tz_ops", rec, ("Mars/Base", "ha"))
    assert _as(
        connect,
        "tz_ops",
        "SELECT setup.ha_instance_time_zone(%s::uuid, %s)",
        (inst, "'; DROP --"),
    ) == [(False,)]
    # Negative: the MCP role reads only through setup.time_zone().
    for sql in (
        "SELECT time_zone FROM setup.ha_instance",
        "SELECT * FROM setup.time_zone_change",
        "SELECT setup.time_zone_effective('UTC', 'env', 'x')",
        f"SELECT setup.ha_instance_time_zone('{inst}'::uuid, 'UTC')",
        "INSERT INTO setup.time_zone_change (kind, value, source) "
        "VALUES ('setting', 'UTC', 'admin')",
    ):
        with pytest.raises(Exception, match="permission denied"):
            _as(connect, "tz_audit", sql)
    # Nobody writes the log directly: not an unchecked choice, not a forged effective
    # row (the admin GUI stores Home Assistant's time zone only; the ingest records).
    forged = (
        "INSERT INTO setup.time_zone_change (kind, value, source) VALUES ('setting', "
        "'Mars/Base', 'admin')",
        "INSERT INTO setup.time_zone_change (kind, value, source) VALUES ('effective', "
        "'UTC', 'ha')",
        "SELECT * FROM setup.time_zone_change",
    )
    for role in ("tz_audit_admin", "tz_ops"):
        for sql in forged:
            with pytest.raises(Exception, match="permission denied"):
                _as(connect, role, sql)
    for sql in (
        "SELECT setup.time_zone_effective('UTC', 'env', 'x')",
        "SELECT setup.time_zone_valid('UTC')",
    ):
        with pytest.raises(Exception, match="permission denied"):
            _as(connect, "tz_audit_admin", sql)
    # A choice (written by part 2 through a validating function) wins in
    # setup.time_zone().
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO setup.time_zone_change (kind, value, source, changed_by) "
            "VALUES ('setting', 'America/New_York', 'admin', 'test')"
        )
    assert _as(connect, "tz_audit", "SELECT * FROM setup.time_zone()") == [
        ("America/New_York", "admin", "Europe/Prague")
    ]
    # The Python store calls the same functions.
    assert DSN
    store = tz.PostgresTimeZoneStore(DSN.rsplit("/", 1)[0] + f"/{db}")
    assert store.read() == tz.Stored("America/New_York", "admin", "Europe/Prague")
    store.record(tz.Effective("America/New_York", "admin"), "test")
    assert rows(
        connect,
        "SELECT value, source FROM setup.time_zone_change WHERE kind = 'effective' "
        "ORDER BY id DESC LIMIT 1",
    ) == [("America/New_York", "admin")]


@pytest.mark.postgres
@needs_pg
def test_instance_check_stores_the_time_zone_in_postgres(pg: tuple[Any, str]) -> None:
    """The real store: bound and checked instances get it, a released one does not."""
    connect, db = pg
    run(connect, db)
    assert DSN
    store = PostgresInstanceStore(DSN.rsplit("/", 1)[0] + f"/{db}")
    home = Identity(fingerprint(["dev-1", "ent-1"]), "Home", time_zone="Europe/Prague")
    verdict = check(store, home, "http://ha:8123", by="test")
    assert verdict.status == "bound"
    assert rows(connect, "SELECT time_zone FROM setup.ha_instance") == [("Europe/Prague",)]
    check(store, Identity(home.fingerprint, "Home", time_zone="Europe/Vienna"), None, by="test")
    assert rows(connect, "SELECT time_zone FROM setup.ha_instance") == [("Europe/Vienna",)]
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute("UPDATE setup.ha_instance SET released_at = now()")
    assert _as(
        connect,
        "tz_ops",
        "SELECT setup.ha_instance_time_zone(%s::uuid, 'UTC')",
        (verdict.instance_id,),
    ) == [(False,)]
    assert rows(connect, "SELECT time_zone FROM setup.ha_instance") == [("Europe/Vienna",)]


@pytest.mark.postgres
@needs_pg
def test_home_assistant_time_zone_only_while_the_binding_holds(pg: tuple[Any, str]) -> None:
    """ADR 108: no Home Assistant time zone during a conflict or a running reset."""
    connect, db = pg
    run(connect, db)
    inst = _bind(connect)
    tz_sql = "SELECT ha FROM setup.time_zone()"
    _as(connect, "tz_ops", "SELECT setup.ha_instance_time_zone(%s::uuid, 'Europe/Prague')", (inst,))
    assert _as(connect, "tz_audit", tz_sql) == [("Europe/Prague",)]
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO setup.ha_instance_conflict (instance_id, fingerprint, seen_at) "
            "VALUES (%s::uuid, ARRAY['b'], now() + interval '1 second')",
            (inst,),
        )
    assert _as(connect, "tz_audit", tz_sql) == [(None,)]
    with pytest.raises(Exception, match="does not hold"):
        _as(connect, "tz_ops", "SELECT setup.time_zone_effective('Europe/Prague', 'ha', 'x')")
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute("UPDATE setup.ha_instance SET checked_at = now() + interval '2 seconds'")
    assert _as(connect, "tz_audit", tz_sql) == [("Europe/Prague",)]
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO setup.data_reset (old_instance, backup) VALUES (%s, 'none')", (inst,)
        )
    assert _as(connect, "tz_audit", tz_sql) == [(None,)]


@pytest.mark.postgres
@needs_pg
@pytest.mark.parametrize(("keep_utc", "pinned"), [(True, True), (False, False), (None, False)])
def test_time_zone_upgrade_decides_once(
    pg: tuple[Any, str], keep_utc: bool | None, pinned: bool
) -> None:
    """An installation from before ADR 108 keeps UTC (compose without XOMTRA_TIMEZONE)."""
    connect, db = pg
    audit = mig.load("audit")
    run(connect, db, mig.Component(audit.name, audit.migrations[:1], audit.repeatable))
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
    rec = "SELECT setup.time_zone_effective(%s, 'upgrade', 'test')"
    if pinned:
        assert _as(connect, "tz_ops", rec, ("UTC",)) == [(True,)]
        with pytest.raises(Exception, match="does not hold"):
            _as(connect, "tz_ops", rec, ("Asia/Tokyo",))
    else:
        with pytest.raises(Exception, match="not allowed"):
            _as(connect, "tz_ops", rec, ("UTC",))
    for role in ("tz_audit", "tz_audit_admin"):
        with pytest.raises(Exception, match="permission denied"):
            _as(connect, role, "SELECT setup.time_zone_upgrade(true, 'x')")


@pytest.mark.postgres
@needs_pg
def test_a_new_installation_never_pins_utc(pg: tuple[Any, str]) -> None:
    connect, db = pg
    run(connect, db)
    assert _as(connect, "tz_ops", "SELECT setup.time_zone_upgrade(true, 'test')") == [(False,)]
    assert DSN
    store = tz.PostgresTimeZoneStore(DSN.rsplit("/", 1)[0] + f"/{db}")
    assert store.upgrade(keep_utc=True, by="test") is False


CHOOSE = "SELECT setup.time_zone_choose(%s, 'admin')"
READ = "SELECT setting, setting_source, ha FROM setup.time_zone()"


@pytest.mark.postgres
@needs_pg
def test_the_admin_chooses_a_time_zone(pg: tuple[Any, str]) -> None:
    """ADR 108 part 2: only the admin role chooses, only a zone name, once per change."""
    connect, db = pg
    run(connect, db)
    assert _as(connect, "tz_audit_admin", CHOOSE, ("Asia/Tokyo",)) == [(True,)]
    assert _as(connect, "tz_audit_admin", CHOOSE, ("Asia/Tokyo",)) == [(False,)]
    assert _as(connect, "tz_audit", READ) == [("Asia/Tokyo", "admin", None)]
    # The ingest may log the choice as source admin now, and the pin never replaces it.
    rec = "SELECT setup.time_zone_effective(%s, 'admin', 'test')"
    assert _as(connect, "tz_ops", rec, ("Asia/Tokyo",)) == [(True,)]
    assert _as(connect, "tz_ops", "SELECT setup.time_zone_upgrade(true, 'test')") == [(False,)]
    # Removed: follow Home Assistant again; removing twice records nothing.
    assert _as(connect, "tz_audit_admin", CHOOSE, (None,)) == [(True,)]
    assert _as(connect, "tz_audit_admin", CHOOSE, (None,)) == [(False,)]
    assert _as(connect, "tz_audit", READ) == [(None, "admin", None)]
    for role in ("tz_audit", "tz_ops"):
        with pytest.raises(Exception, match="permission denied"):
            _as(connect, role, CHOOSE, ("UTC",))


@pytest.mark.postgres
@needs_pg
@pytest.mark.parametrize(
    "name",
    ["Mars/Olympus", "localtime", "posixrules", "Factory", "posix/Europe/Prague", "right/UTC", ""],
)
def test_the_admin_cannot_choose_what_is_no_zone(pg: tuple[Any, str], name: str) -> None:
    connect, db = pg
    run(connect, db)
    with pytest.raises(Exception, match="not a time zone name"):
        _as(connect, "tz_audit_admin", CHOOSE, (name,))
    assert _as(connect, "tz_audit", READ) == [(None, None, None)]
    inst = _bind(connect)
    set_ha = "SELECT setup.ha_instance_time_zone(%s::uuid, %s)"
    assert _as(connect, "tz_ops", set_ha, (inst, name)) == [(False,)]


@pytest.mark.postgres
@needs_pg
def test_removing_the_pin_follows_home_assistant(pg: tuple[Any, str]) -> None:
    connect, db = pg
    audit = mig.load("audit")
    run(connect, db, mig.Component(audit.name, audit.migrations[:1], audit.repeatable))
    inst = _bind(connect)
    run(connect, db)
    _as(connect, "tz_ops", "SELECT setup.ha_instance_time_zone(%s::uuid, 'Europe/Prague')", (inst,))
    assert _as(connect, "tz_ops", "SELECT setup.time_zone_upgrade(true, 'test')") == [(True,)]
    assert DSN
    dsn = DSN.rsplit("/", 1)[0] + f"/{db}"
    assert tz.Resolver("", tz.PostgresTimeZoneStore(dsn), os_tz=lambda: None).get() == (
        tz.Effective("UTC", "upgrade")
    )
    assert _as(connect, "tz_audit_admin", CHOOSE, (None,)) == [(True,)]
    found = tz.Resolver("", tz.PostgresTimeZoneStore(dsn), os_tz=lambda: None).get()
    assert found == tz.Effective("Europe/Prague", "ha")
    # Choosing UTC itself is a choice of the admin, no longer the pin.
    assert _as(connect, "tz_audit_admin", CHOOSE, ("UTC",)) == [(True,)]
    assert _as(connect, "tz_audit", READ) == [("UTC", "admin", "Europe/Prague")]
