"""Independent negative tests of the stored time zone in the audit database (ADR 108, ADR 104).

Written by another session than the migration, from ADR 108 v2 and the public functions
only. The MCP role (``audit_user``) may run ``setup.time_zone()`` and learn nothing but
time zone names and their source: no other column, table or function of ``setup``, no
write. Hostile names never reach a table; the change log is append-only.

Needs ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser), like test_migrations.py. The roles
log in with a password of their own so the Python stores run as them (as in production).
"""

from __future__ import annotations

import os
import secrets
import uuid
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from typing import Any

import pytest

from hacore import migrations as mig
from hacore import timezone as tz
from hacore.ha_instance import Identity, InstanceStoreError, PostgresInstanceStore, fingerprint

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")

SECRET_URL = "http://ha-secret-host.invalid:8123/?token=s3cr3t"
SECRET_LOCATION = "Secret location name"
NEW_FUNCTIONS = (
    "setup.time_zone()",
    "setup.time_zone_valid(text)",
    "setup.ha_instance_time_zone(uuid,text)",
    "setup.time_zone_effective(text,text,text)",
    "setup.time_zone_choose(text,text)",
)
NEW_TABLES = ("setup.time_zone_change", "setup.ha_instance")
ZWSP, BOM, RLO = chr(0x200B), chr(0xFEFF), chr(0x202E)  # invisible characters
HOSTILE = [
    "'; DROP TABLE setup.time_zone_change; --",
    "Europe/Prague'); DELETE FROM setup.ha_instance; --",
    "$f$; DROP SCHEMA setup CASCADE; $f$",
    "../../../../etc/passwd",
    "/usr/share/zoneinfo/Europe/Prague",
    "Europe/Pra" + ZWSP + "gue",
    BOM + "Europe/Prague",
    "Europe/Prague" + RLO,
    "Europe/Prague\n",
    " Europe/Prague",
    "europe/prague",
    "E" * 65,
    "x" * 10_000,
    "UTC+5",
    "EST5EDT,M3.2.0,M11.1.0",
    "",
]


@dataclass
class Db:
    name: str
    roles: dict[str, str]  # audit_user (MCP), audit_admin_user (admin), ops_user (ingest)
    password: str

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
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    suffix = uuid.uuid4().hex[:10]
    roles = {
        "audit_user": f"negtz_mcp_{suffix}",
        "audit_admin_user": f"negtz_admin_{suffix}",
        "ops_user": f"negtz_ops_{suffix}",
    }
    password = secrets.token_hex(16)
    name = f"negtz_{suffix}"
    su = psycopg2.connect(DSN)
    su.autocommit = True
    with su.cursor() as cur:
        for role in roles.values():
            cur.execute(f"CREATE ROLE {role} LOGIN PASSWORD %s", (password,))
        cur.execute(f"CREATE DATABASE {name}")
    try:
        params = mig.Params({**roles, "audit_db": name}, {"audit_retention_days": 90})
        with closing(psycopg2.connect(DSN, dbname=name)) as conn:
            mig.migrate(
                conn,
                mig.load("audit"),
                params,
                lambda n: '"' + n.replace('"', '""') + '"',
                version="test",
            )
        yield Db(name, roles, password)
    finally:
        with su.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            for role in roles.values():
                cur.execute(f"DROP ROLE IF EXISTS {role}")
        su.close()


def _bind(db: Db, time_zone: str | None = "Europe/Prague") -> str:
    """A bound instance with values the MCP role must never see."""
    row = db.rows(
        "INSERT INTO setup.ha_instance"
        " (fingerprint, location_name, ha_version, url, origin, bound_by)"
        " VALUES (ARRAY['dev-1'], %s, '2026.11.0', %s, 'connect', 'test') RETURNING id::text",
        (SECRET_LOCATION, SECRET_URL),
    )
    inst = str(row[0][0])
    if time_zone is not None:
        assert db.rows(
            "SELECT setup.ha_instance_time_zone(%s::uuid, %s)", (inst, time_zone), "ops_user"
        ) == [(True,)]
    return inst


def _refused(db: Db, key: str, sql: str, args: tuple[Any, ...] = ()) -> None:
    import psycopg2

    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        db.rows(sql, args, key)


# ---- MCP role: only the names --------------------------------------------------------------


def test_mcp_role_learns_only_time_zone_names_and_sources(db: Db) -> None:
    import psycopg2

    _bind(db)
    db.rows(
        "INSERT INTO setup.time_zone_change (kind, value, source, changed_by)"
        " VALUES ('setting', 'Asia/Tokyo', 'admin', 'admin-user@example.invalid')"
    )
    with closing(psycopg2.connect(db.dsn("audit_user"))) as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM setup.time_zone()")
        columns = [d.name for d in cur.description]
        got = cur.fetchall()
    assert columns == ["setting", "setting_source", "ha"]
    assert got == [("Asia/Tokyo", "admin", "Europe/Prague")]
    flat = " ".join(str(v) for row in got for v in row)
    for secret in (SECRET_URL, SECRET_LOCATION, "admin-user@example.invalid", "dev-1", "2026.11.0"):
        assert secret not in flat
    # Through the store the MCP server uses: the same, nothing more.
    assert tz.PostgresTimeZoneStore(db.dsn("audit_user")).read() == tz.Stored(
        "Asia/Tokyo", "admin", "Europe/Prague"
    )


@pytest.mark.parametrize("table", [*NEW_TABLES, "setup.ha_instance_conflict", "setup.data_reset"])
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM {t}",
        "SELECT count(*) FROM {t}",
        "DELETE FROM {t}",
        "TRUNCATE {t}",
        "COPY (SELECT * FROM {t}) TO STDOUT",
        "LOCK TABLE {t} IN ACCESS EXCLUSIVE MODE",
    ],
)
def test_mcp_role_cannot_touch_the_tables(db: Db, table: str, sql: str) -> None:
    _bind(db)
    _refused(db, "audit_user", sql.format(t=table))


def test_mcp_role_cannot_write_any_value(db: Db) -> None:
    inst = _bind(db)
    _refused(
        db,
        "audit_user",
        "INSERT INTO setup.time_zone_change (kind, value, source)"
        " VALUES ('setting', 'Asia/Tokyo', 'admin')",
    )
    _refused(db, "audit_user", "UPDATE setup.ha_instance SET time_zone = 'Asia/Tokyo'")
    _refused(db, "audit_user", "UPDATE setup.time_zone_change SET value = 'Asia/Tokyo'")
    _refused(
        db, "audit_user", "SELECT setup.ha_instance_time_zone(%s::uuid, 'Asia/Tokyo')", (inst,)
    )
    _refused(db, "audit_user", "SELECT setup.time_zone_effective('Asia/Tokyo', 'ha', 'mcp')")
    _refused(db, "audit_user", "SELECT setup.time_zone_valid('Asia/Tokyo')")
    _refused(db, "audit_user", "SELECT * FROM setup.ha_connection()")
    assert db.rows("SELECT time_zone FROM setup.ha_instance") == [("Europe/Prague",)]
    assert db.rows("SELECT count(*) FROM setup.time_zone_change") == [(0,)]


def test_mcp_role_cannot_write_through_the_python_stores(db: Db) -> None:
    inst = _bind(db)
    store = tz.PostgresTimeZoneStore(db.dsn("audit_user"))
    with pytest.raises(tz.StoreError):
        store.record(tz.Effective("Asia/Tokyo", "ha"), "mcp")
    with pytest.raises(InstanceStoreError):
        PostgresInstanceStore(db.dsn("audit_user")).time_zone(inst, "Asia/Tokyo")
    assert db.rows("SELECT count(*) FROM setup.time_zone_change") == [(0,)]


def test_mcp_resolver_reads_but_never_records(db: Db) -> None:
    """``shared`` without a recorder (the MCP server), and even with one by mistake."""
    _bind(db)
    dsn = db.dsn("audit_user")
    assert tz.shared(None, dsn).get() == tz.Effective("Europe/Prague", "ha")
    # A recorder on the MCP role is refused by the database and does not break the read.
    assert tz.shared(None, dsn, recorder="mcp").get().name == "Europe/Prague"
    assert db.rows("SELECT count(*) FROM setup.time_zone_change") == [(0,)]


def test_mcp_role_may_run_no_other_new_function_and_create_nothing(db: Db) -> None:
    mcp = db.roles["audit_user"]
    for fn in NEW_FUNCTIONS:
        allowed = db.rows("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (mcp, fn))[0][0]
        assert allowed is (fn == "setup.time_zone()"), fn
    for table in NEW_TABLES:
        for priv in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
            assert db.rows("SELECT has_table_privilege(%s, %s, %s)", (mcp, table, priv)) == [
                (False,)
            ], (
                table,
                priv,
            )
    for schema in ("setup", "public"):
        assert db.rows("SELECT has_schema_privilege(%s, %s, 'CREATE')", (mcp, schema)) == [(False,)]
    # No column privilege on the new column either (a column grant would pass the table test).
    assert db.rows(
        "SELECT has_column_privilege(%s, 'setup.ha_instance', 'time_zone', 'SELECT')", (mcp,)
    ) == [(False,)]


def test_only_the_ingest_records_and_only_two_roles_store_the_ha_time_zone(db: Db) -> None:
    grants = {
        "setup.time_zone()": {"audit_user", "audit_admin_user", "ops_user"},
        "setup.ha_instance_time_zone(uuid,text)": {"audit_admin_user", "ops_user"},
        "setup.time_zone_effective(text,text,text)": {"ops_user"},
        "setup.time_zone_valid(text)": set(),
        "setup.time_zone_choose(text,text)": {"audit_admin_user"},
    }
    for fn, allowed in grants.items():
        for key, role in db.roles.items():
            got = db.rows("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, fn))[0][0]
            assert got is (key in allowed), (fn, key)


def test_no_new_function_is_open_to_public(db: Db) -> None:
    for fn in NEW_FUNCTIONS:
        assert db.rows("SELECT has_function_privilege('public', %s, 'EXECUTE')", (fn,)) == [
            (False,)
        ], fn


def test_security_definer_functions_pin_their_search_path(db: Db) -> None:
    """A SECURITY DEFINER function without a fixed search_path can be hijacked."""
    got = db.rows(
        "SELECT p.oid::regprocedure::text, p.prosecdef,"
        " coalesce(array_to_string(p.proconfig, ','), '')"
        " FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace"
        " WHERE n.nspname = 'setup'"
        " AND (p.proname LIKE 'time_zone%%' OR p.proname = 'ha_instance_time_zone')"
    )
    assert {r[0] for r in got} == {
        "setup.time_zone()",
        "setup.time_zone_valid(text)",
        "setup.ha_instance_time_zone(uuid,text)",
        "setup.time_zone_effective(text,text,text)",
        "setup.time_zone_upgrade(boolean,text)",  # 1b, migration 0003
        "setup.time_zone_choose(text,text)",  # part 2, migration 0005
    }
    for fn, definer, config in got:
        if definer:
            assert "search_path=pg_catalog" in config.replace(" ", ""), fn
            assert "public" not in config, fn


def test_functions_are_owned_by_no_service_role(db: Db) -> None:
    owners = db.rows(
        "SELECT DISTINCT r.rolname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace"
        " JOIN pg_roles r ON r.oid = p.proowner"
        " WHERE n.nspname = 'setup' AND p.proname LIKE '%%time_zone%%'"
    )
    assert not {o for (o,) in owners} & set(db.roles.values())


# ---- hostile names -------------------------------------------------------------------


@pytest.mark.parametrize("name", HOSTILE)
def test_hostile_time_zone_from_home_assistant_is_not_stored(db: Db, name: str) -> None:
    inst = _bind(db)
    for key in ("ops_user", "audit_admin_user"):
        assert db.rows("SELECT setup.ha_instance_time_zone(%s::uuid, %s)", (inst, name), key) == [
            (False,)
        ]
        PostgresInstanceStore(db.dsn(key)).time_zone(inst, name)  # never fails a check
    assert db.rows("SELECT time_zone FROM setup.ha_instance") == [("Europe/Prague",)]
    assert db.rows("SELECT ha FROM setup.time_zone()", key="audit_user") == [("Europe/Prague",)]
    assert db.rows("SELECT count(*) FROM setup.time_zone_change") == [(0,)]


@pytest.mark.parametrize("name", HOSTILE)
def test_hostile_effective_time_zone_is_refused(db: Db, name: str) -> None:
    import psycopg2

    with pytest.raises(psycopg2.errors.RaiseException, match="not a time zone name"):
        db.rows("SELECT setup.time_zone_effective(%s, 'ha', 'ingest')", (name,), "ops_user")
    assert db.rows("SELECT count(*) FROM setup.time_zone_change") == [(0,)]


@pytest.mark.parametrize("source", ["setting", "upgrade", "admin'); --", "", "HA"])
def test_the_ingest_cannot_forge_a_choice_or_a_source(db: Db, source: str) -> None:
    import psycopg2

    with pytest.raises(psycopg2.errors.RaiseException, match="is not allowed here"):
        db.rows(
            "SELECT setup.time_zone_effective('Asia/Tokyo', %s, 'ingest')", (source,), "ops_user"
        )
    assert db.rows("SELECT count(*) FROM setup.time_zone_change") == [(0,)]


def test_the_ingest_cannot_record_a_source_that_does_not_hold_the_value(db: Db) -> None:
    """``admin`` without a choice, or ``ha`` with another zone than Home Assistant's, is refused."""
    import psycopg2

    _bind(db)  # Home Assistant: Europe/Prague
    for tz_name, source in (("Asia/Tokyo", "admin"), ("Asia/Tokyo", "ha")):
        with pytest.raises(psycopg2.errors.RaiseException, match="does not hold"):
            db.rows(
                "SELECT setup.time_zone_effective(%s, %s, 'ingest')", (tz_name, source), "ops_user"
            )
    assert db.rows("SELECT setting, setting_source FROM setup.time_zone()", key="audit_user") == [
        (None, None)
    ]
    assert db.rows("SELECT count(*) FROM setup.time_zone_change") == [(0,)]
    assert db.rows(
        "SELECT setup.time_zone_effective('Europe/Prague', 'ha', 'ingest')", key="ops_user"
    ) == [(True,)]


def test_the_ingest_cannot_write_a_choice_directly(db: Db) -> None:
    _refused(
        db,
        "ops_user",
        "INSERT INTO setup.time_zone_change (kind, value, source)"
        " VALUES ('setting', 'Asia/Tokyo', 'admin')",
    )
    _refused(db, "ops_user", "UPDATE setup.ha_instance SET time_zone = 'Asia/Tokyo'")
    _refused(db, "ops_user", "SELECT * FROM setup.time_zone_change")


def test_hostile_recorder_name_is_stored_literally_and_bounded(db: Db) -> None:
    by = "x'); DROP TABLE setup.time_zone_change; --" + "y" * 500
    assert db.rows(
        "SELECT setup.time_zone_effective('Asia/Tokyo', 'os', %s)", (by,), "ops_user"
    ) == [(True,)]
    assert db.rows("SELECT changed_by FROM setup.time_zone_change") == [(by[:200],)]


# ---- append-only log -------------------------------------------------------------------


@pytest.mark.parametrize("key", ["audit_admin_user", "ops_user", "audit_user"])
@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE setup.time_zone_change SET value = 'Asia/Tokyo'",
        "DELETE FROM setup.time_zone_change",
        "TRUNCATE setup.time_zone_change",
        "ALTER TABLE setup.time_zone_change DROP CONSTRAINT time_zone_change_kind_check",
        "DROP FUNCTION setup.time_zone()",
        "CREATE OR REPLACE FUNCTION setup.time_zone_valid(tz text) RETURNS boolean"
        " LANGUAGE sql AS 'SELECT true'",
    ],
)
def test_the_log_is_append_only_for_every_service(db: Db, key: str, sql: str) -> None:
    db.rows("SELECT setup.time_zone_effective('Asia/Tokyo', 'os', 'ingest')", key="ops_user")
    _refused(db, key, sql)
    assert db.rows("SELECT value FROM setup.time_zone_change") == [("Asia/Tokyo",)]


# ---- Home Assistant missing, released, in conflict --------------------------------------


def test_without_home_assistant_there_is_no_ha_time_zone(db: Db) -> None:
    assert db.rows("SELECT * FROM setup.time_zone()", key="audit_user") == [(None, None, None)]
    store = tz.PostgresTimeZoneStore(db.dsn("audit_user"))
    assert tz.Resolver(None, store, os_tz=lambda: None).get() == tz.Effective("UTC", "fallback")


def test_an_unknown_instance_cannot_set_the_time_zone(db: Db) -> None:
    _bind(db)
    other = str(uuid.uuid4())
    assert db.rows(
        "SELECT setup.ha_instance_time_zone(%s::uuid, 'Asia/Tokyo')", (other,), "ops_user"
    ) == [(False,)]
    assert db.rows("SELECT ha FROM setup.time_zone()", key="audit_user") == [("Europe/Prague",)]


def test_a_released_instance_gives_no_time_zone(db: Db) -> None:
    inst = _bind(db)
    db.rows("UPDATE setup.ha_instance SET released_at = now(), released_by = 'test'")
    assert db.rows("SELECT ha FROM setup.time_zone()", key="audit_user") == [(None,)]
    assert db.rows(
        "SELECT setup.ha_instance_time_zone(%s::uuid, 'Asia/Tokyo')", (inst,), "ops_user"
    ) == [(False,)]


def test_no_ha_time_zone_during_an_unresolved_conflict(db: Db) -> None:
    inst = _bind(db)
    PostgresInstanceStore(db.dsn("ops_user")).conflict(
        inst, Identity(fingerprint(["dev-77"]), "Elsewhere"), None, by="ingest"
    )
    assert db.rows(
        "SELECT conflict_at IS NOT NULL FROM setup.ha_instance_state()", key="ops_user"
    ) == [(True,)]
    assert db.rows("SELECT ha FROM setup.time_zone()", key="audit_user") == [(None,)]


def test_no_ha_time_zone_while_a_reset_runs(db: Db) -> None:
    _bind(db)
    db.rows("INSERT INTO setup.data_reset (backup, requested_by) VALUES ('none', 'test')")
    assert db.rows("SELECT resetting FROM setup.ha_instance_state()", key="ops_user") == [(True,)]
    assert db.rows("SELECT ha FROM setup.time_zone()", key="audit_user") == [(None,)]


@pytest.mark.parametrize("key", ["audit_user", "audit_admin_user", "ops_user"])
@pytest.mark.parametrize("name", ["Asia/Tokyo", "'; DROP TABLE x; --", "Europe/Pra" + ZWSP + "gue"])
def test_no_service_writes_or_reads_the_log_directly(db: Db, key: str, name: str) -> None:
    """Only the SECURITY DEFINER functions touch ``setup.time_zone_change`` (a choice of the
    admin GUI comes through a validating function in part 2)."""
    _refused(
        db,
        key,
        "INSERT INTO setup.time_zone_change (kind, value, source, changed_by)"
        " VALUES ('setting', %s, 'admin', 'admin')",
        (name,),
    )
    _refused(db, key, "SELECT * FROM setup.time_zone_change")
    assert db.rows("SELECT setting FROM setup.time_zone()", key="audit_user") == [(None,)]


def test_an_invalid_stored_setting_is_skipped_by_every_reader(db: Db) -> None:
    """Defense in depth: a bad value that got into the log some other way is skipped."""
    _bind(db)
    db.rows(
        "INSERT INTO setup.time_zone_change (kind, value, source, changed_by)"
        " VALUES ('setting', %s, 'admin', 'admin')",
        ("'; DROP TABLE x; --",),
    )
    store = tz.PostgresTimeZoneStore(db.dsn("audit_user"))
    got = tz.Resolver(None, store, os_tz=lambda: None).get()
    assert (got.name, got.source) == ("Europe/Prague", "ha")
    assert got.skipped
    assert got.skipped[0].startswith("admin:")


# ---- change at runtime ---------------------------------------------------------------------


def test_a_change_in_home_assistant_reaches_the_mcp_reader_without_restart(db: Db) -> None:
    inst = _bind(db)
    clock = [0.0]
    store = tz.PostgresTimeZoneStore(db.dsn("audit_user"))
    resolver = tz.Resolver(None, store, os_tz=lambda: None, clock=lambda: clock[0])
    assert resolver.get().name == "Europe/Prague"
    assert db.rows(
        "SELECT setup.ha_instance_time_zone(%s::uuid, 'Asia/Tokyo')", (inst,), "ops_user"
    ) == [(True,)]
    assert resolver.get().name == "Europe/Prague"  # cached
    clock[0] += tz.CACHE_SECONDS + 1
    assert resolver.get().name == "Asia/Tokyo"


def test_a_change_is_recorded_once_by_the_ingest(db: Db) -> None:
    inst = _bind(db)
    clock = [0.0]
    store = tz.PostgresTimeZoneStore(db.dsn("ops_user"))
    resolver = tz.Resolver(
        None,
        store,
        os_tz=lambda: None,
        clock=lambda: clock[0],
        on_change=lambda e: store.record(e, "ingest"),
    )
    for _ in range(3):
        resolver.get()
        clock[0] += tz.CACHE_SECONDS + 1
    db.rows("SELECT setup.ha_instance_time_zone(%s::uuid, 'Asia/Tokyo')", (inst,), "ops_user")
    for _ in range(3):
        resolver.get()
        clock[0] += tz.CACHE_SECONDS + 1
    assert db.rows("SELECT kind, value, source FROM setup.time_zone_change ORDER BY id") == [
        ("effective", "Europe/Prague", "ha"),
        ("effective", "Asia/Tokyo", "ha"),
    ]
