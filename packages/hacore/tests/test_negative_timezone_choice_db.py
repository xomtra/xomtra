"""Independent negative tests of the admin GUI's time zone choice in the database (ADR 108
part 2a, migration 0004, ADR 104).

Written by another session than ``setup.time_zone_choose()``, from ADR 108 v2 and the
public functions only. Only the admin role chooses; the MCP role and the ingest cannot
choose, remove the choice or remove the upgrade pin, neither through the function nor
around it. Names that are no IANA zone never reach the log, whichever way they are
spelled. Every change is one row with who made it; the same choice again is none.

Needs ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser). The roles log in with a password of
their own so the Python store runs as them (as in production).
"""

from __future__ import annotations

import os
import secrets
import threading
import uuid
from collections.abc import Iterator
from contextlib import closing, suppress
from dataclasses import dataclass
from typing import Any

import pytest

from hacore import migrations as mig
from hacore import timezone as tz

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")

CHOOSE = "SELECT setup.time_zone_choose(%s, %s)"
ZWSP, BOM, RLO, NBSP = chr(0x200B), chr(0xFEFF), chr(0x202E), chr(0xA0)
CYRILLIC_E = chr(0x0415)  # looks like the Latin E
NO_ZONES = [
    "",
    " ",
    "localtime",
    "posixrules",
    "Factory",
    "posix/Europe/Prague",
    "right/Europe/Prague",
    "right/UTC",
    "posix/UTC",
    "POSIX/Europe/Prague",
    "posix",
    "right",
    "../Europe/Prague",
    "Europe/../Europe/Prague",
    "./Europe/Prague",
    "/usr/share/zoneinfo/Europe/Prague",
    "/etc/localtime",
    "Europe/Prague/",
    "Europe//Prague",
    "Europe\\Prague",
    "Europe/Prague ",
    " Europe/Prague",
    "Europe/Prague\n",
    "europe/prague",
    "EUROPE/PRAGUE",
    "Europe/Pra" + ZWSP + "gue",
    BOM + "Europe/Prague",
    "Europe/Prague" + RLO,
    "Europe" + NBSP + "Prague",
    CYRILLIC_E + "urope/Prague",
    "Europe/Pr" + chr(0xE1) + "gue",
    "Mars/Olympus",
    "UTC+5",
    "GMT+05:00",
    "EST5EDT,M3.2.0,M11.1.0",
    "+05",
    "Z",
    "E" * 65,
    "x" * 10_000,
    "'; DROP TABLE setup.time_zone_change; --",
    "$f$; DELETE FROM setup.time_zone_change; $f$",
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

    def migrate(self, count: int | None = None) -> None:
        import psycopg2

        audit = mig.load("audit")
        component = (
            audit
            if count is None
            else mig.Component(audit.name, audit.migrations[:count], audit.repeatable)
        )
        params = mig.Params({**self.roles, "audit_db": self.name}, {"audit_retention_days": 90})
        with closing(psycopg2.connect(self.dsn())) as conn:
            mig.migrate(
                conn, component, params, lambda n: '"' + n.replace('"', '""') + '"', version="t"
            )

    def choose(self, name: str | None, key: str = "audit_admin_user", by: str = "admin") -> Any:
        return self.rows(CHOOSE, (name, by), key)[0][0]

    def settings(self) -> list[tuple[Any, ...]]:
        return self.rows(
            "SELECT value, source, changed_by FROM setup.time_zone_change"
            " WHERE kind = 'setting' ORDER BY id"
        )

    def read(self, key: str = "audit_user") -> tuple[Any, ...]:
        return self.rows("SELECT setting, setting_source, ha FROM setup.time_zone()", (), key)[0]


def _new_db(migrate: int | None = None) -> Iterator[Db]:
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    suffix = uuid.uuid4().hex[:10]
    roles = {
        "audit_user": f"negch_mcp_{suffix}",
        "audit_admin_user": f"negch_admin_{suffix}",
        "ops_user": f"negch_ops_{suffix}",
    }
    password = secrets.token_hex(16)
    name = f"negch_{suffix}"
    su = psycopg2.connect(DSN)
    su.autocommit = True
    with su.cursor() as cur:
        for role in roles.values():
            cur.execute(f"CREATE ROLE {role} LOGIN PASSWORD %s", (password,))
        cur.execute(f"CREATE DATABASE {name}")
    try:
        db = Db(name, roles, password)
        db.migrate(migrate)
        yield db
    finally:
        with su.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            for role in roles.values():
                cur.execute(f"DROP ROLE IF EXISTS {role}")
        su.close()


@pytest.fixture
def db() -> Iterator[Db]:
    yield from _new_db()


@pytest.fixture
def older() -> Iterator[Db]:
    """An installation of 0.11 (baseline only, an instance bound), not yet upgraded."""
    yield from _new_db(migrate=1)


def _bind(db: Db, time_zone: str | None = "Europe/Prague") -> str:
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


def _refused(db: Db, key: str, sql: str, args: tuple[Any, ...] = ()) -> None:
    import psycopg2

    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        db.rows(sql, args, key)


def _pinned(older: Db) -> Db:
    """0.11 with Home Assistant in Europe/Prague, upgraded, UTC pinned by the ingest."""
    _bind(older, None)
    older.migrate(None)
    (inst,) = older.rows("SELECT id::text FROM setup.ha_instance")[0]
    older.rows("SELECT setup.ha_instance_time_zone(%s::uuid, 'Europe/Prague')", (inst,), "ops_user")
    assert older.rows("SELECT setup.time_zone_upgrade(true, 'ingest')", (), "ops_user") == [(True,)]
    assert older.read() == ("UTC", "upgrade", "Europe/Prague")
    return older


# ---- who may choose -------------------------------------------------------------------


@pytest.mark.parametrize("key", ["audit_user", "ops_user"])
@pytest.mark.parametrize("name", ["UTC", "Asia/Tokyo", None])
def test_only_the_admin_role_chooses(db: Db, key: str, name: str | None) -> None:
    _refused(db, key, CHOOSE, (name, "x"))
    assert db.settings() == []


@pytest.mark.parametrize("key", ["audit_user", "ops_user"])
def test_other_roles_cannot_choose_through_the_python_store(db: Db, key: str) -> None:
    store = tz.PostgresTimeZoneStore(db.dsn(key))
    for name in ("Asia/Tokyo", None):
        with pytest.raises(tz.StoreError, match="permission denied"):
            store.choose(name, by="x")
    assert db.settings() == []


def test_no_public_execute_and_no_definer_owned_by_a_service_role(db: Db) -> None:
    got = db.rows(
        "SELECT p.prosecdef, r.rolname, coalesce(array_to_string(p.proconfig, ','), ''),"
        " has_function_privilege('public', p.oid, 'EXECUTE')"
        " FROM pg_proc p JOIN pg_roles r ON r.oid = p.proowner"
        " WHERE p.oid = 'setup.time_zone_choose(text,text)'::regprocedure"
    )
    definer, owner, config, public = got[0]
    assert definer is True
    assert owner not in db.roles.values()
    assert config.replace(" ", "") == "search_path=pg_catalog,pg_temp"
    assert public is False
    # The checker it calls stays closed to every service role.
    for role in db.roles.values():
        assert db.rows(
            "SELECT has_function_privilege(%s, 'setup.time_zone_valid(text)', 'EXECUTE')",
            (role,),
        ) == [(False,)]


@pytest.mark.parametrize("key", ["audit_user", "audit_admin_user", "ops_user"])
@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO setup.time_zone_change (kind, value, source, changed_by)"
        " VALUES ('setting', 'Asia/Tokyo', 'admin', 'x')",
        "INSERT INTO setup.time_zone_change (kind, value, source, changed_by)"
        " VALUES ('setting', NULL, 'admin', 'x')",
        "DELETE FROM setup.time_zone_change WHERE kind = 'setting'",
        "UPDATE setup.time_zone_change SET value = 'Asia/Tokyo'",
        "TRUNCATE setup.time_zone_change",
        "DELETE FROM setup.time_zone_upgrade_pending",
        "INSERT INTO setup.time_zone_upgrade_pending VALUES (true)",
    ],
)
def test_no_role_goes_around_the_function(db: Db, key: str, sql: str) -> None:
    db.choose("Asia/Tokyo")
    _refused(db, key, sql)
    assert db.settings() == [("Asia/Tokyo", "admin", "admin")]


@pytest.mark.parametrize("schema", ["setup", "public", "pg_catalog"])
def test_the_admin_role_cannot_plant_objects_the_function_could_resolve(
    db: Db, schema: str
) -> None:
    """A SECURITY DEFINER function runs as its owner: nothing a caller creates may reach it."""
    for key in db.roles:
        _refused(
            db,
            key,
            f"CREATE FUNCTION {schema}.time_zone_valid(tz varchar) RETURNS boolean"
            " LANGUAGE sql AS 'SELECT true'",
        )


def test_a_temporary_object_does_not_bypass_the_check(db: Db) -> None:
    """pg_temp is last on the search path: a temporary table cannot stand in for the catalog."""
    import psycopg2

    with closing(psycopg2.connect(db.dsn("audit_admin_user"))) as conn, conn.cursor() as cur:
        cur.execute("CREATE TEMP TABLE pg_timezone_names (name text)")
        cur.execute("INSERT INTO pg_temp.pg_timezone_names VALUES ('Mars/Olympus')")
        with pytest.raises(psycopg2.Error, match="not a time zone name"):
            cur.execute(CHOOSE, ("Mars/Olympus", "x"))
    assert db.settings() == []


# ---- what may be chosen ---------------------------------------------------------------


@pytest.mark.parametrize("name", NO_ZONES)
def test_no_zone_is_ever_chosen(db: Db, name: str) -> None:
    import psycopg2

    with pytest.raises(psycopg2.Error, match="not a time zone name"):
        db.choose(name)
    assert db.settings() == []
    assert db.read() == (None, None, None)


@pytest.mark.parametrize("name", NO_ZONES)
def test_the_python_store_refuses_no_zone_before_the_database(db: Db, name: str) -> None:
    store = tz.PostgresTimeZoneStore(db.dsn("audit_admin_user"))
    if tz.valid(name) is None:
        with pytest.raises(ValueError, match="not an IANA"):
            store.choose(name, by="x")
    else:  # valid() strips: the stored name must be the stripped one, never the raw one
        with suppress(ValueError, tz.StoreError):
            store.choose(name, by="x")
    assert all(v is None or tz.valid(v) == v for v, _, _ in db.settings())


@pytest.mark.xfail(
    strict=True,
    reason="F2: PostgresTimeZoneStore.choose checks valid(name) but sends the unstripped "
    "name, so ' Asia/Tokyo ' ends as a database error (StoreError, '503 store "
    "unavailable') instead of the stripped choice or a ValueError",
)
def test_the_python_store_chooses_the_name_valid_returns(db: Db) -> None:
    store = tz.PostgresTimeZoneStore(db.dsn("audit_admin_user"))
    assert tz.valid(" Asia/Tokyo ") == "Asia/Tokyo"
    assert store.choose(" Asia/Tokyo ", by="x") is True
    assert db.read()[:2] == ("Asia/Tokyo", "admin")


def test_the_new_check_also_guards_home_assistant_and_the_ingest(db: Db) -> None:
    """0004 replaces time_zone_valid(): the other writers refuse the same names."""
    import psycopg2

    inst = _bind(db, None)
    for name in ("localtime", "posixrules", "Factory", "posix/Europe/Prague", "right/UTC"):
        assert db.rows(
            "SELECT setup.ha_instance_time_zone(%s::uuid, %s)", (inst, name), "ops_user"
        ) == [(False,)]
        with pytest.raises(psycopg2.Error, match="not a time zone name"):
            db.rows("SELECT setup.time_zone_effective(%s, 'os', 'x')", (name,), "ops_user")
    assert db.read() == (None, None, None)


def test_the_name_of_the_admin_is_stored_literally_and_bounded(db: Db) -> None:
    hostile = "admin'); DELETE FROM setup.time_zone_change; --" + RLO + "x" * 500
    assert db.choose("Asia/Tokyo", by=hostile) is True
    assert db.choose(None, by=None) is True  # type: ignore[arg-type]
    assert db.settings() == [("Asia/Tokyo", "admin", hostile[:200]), (None, "admin", None)]


# ---- removing the choice and the pin ---------------------------------------------------


@pytest.mark.parametrize("key", ["audit_user", "ops_user"])
def test_only_the_admin_removes_the_upgrade_pin(older: Db, key: str) -> None:
    db = _pinned(older)
    _refused(db, key, CHOOSE, (None, "x"))
    import psycopg2

    # The ingest's own functions cannot remove or replace it either.
    assert db.rows("SELECT setup.time_zone_upgrade(false, 'x')", (), "ops_user") == [(False,)]
    with pytest.raises(psycopg2.Error, match=r"not allowed|does not hold|permission denied"):
        db.rows("SELECT setup.time_zone_effective('Europe/Prague', 'upgrade', 'x')", (), key)
    assert db.read() == ("UTC", "upgrade", "Europe/Prague")


def test_the_admin_removes_the_pin_once_and_it_never_returns(older: Db) -> None:
    db = _pinned(older)
    assert db.choose(None) is True
    assert db.choose(None) is False
    assert db.read() == (None, "admin", "Europe/Prague")
    # Neither a new decision of the ingest nor running the migrations again re-pins UTC.
    assert db.rows("SELECT setup.time_zone_upgrade(true, 'x')", (), "ops_user") == [(False,)]
    db.migrate(None)
    assert db.rows("SELECT setup.time_zone_upgrade(true, 'x')", (), "ops_user") == [(False,)]
    found = tz.Resolver("", tz.PostgresTimeZoneStore(db.dsn("audit_user")), os_tz=lambda: None)
    assert found.get() == tz.Effective("Europe/Prague", "ha")
    assert db.settings() == [("UTC", "upgrade", "ingest"), (None, "admin", "admin")]


def test_a_choice_before_the_ingest_decides_wins_over_the_pin(older: Db) -> None:
    _bind(older, None)
    older.migrate(None)
    assert older.choose("Asia/Tokyo") is True
    assert older.rows("SELECT setup.time_zone_upgrade(true, 'x')", (), "ops_user") == [(False,)]
    assert older.read() == ("Asia/Tokyo", "admin", None)


def test_the_ingest_cannot_claim_a_removed_choice_as_the_admins(db: Db) -> None:
    import psycopg2

    db.choose("Asia/Tokyo")
    db.choose(None)
    with pytest.raises(psycopg2.Error, match="does not hold"):
        db.rows("SELECT setup.time_zone_effective('Asia/Tokyo', 'admin', 'x')", (), "ops_user")


# ---- every change once, under concurrency ---------------------------------------------


def test_every_change_is_one_row_and_the_same_choice_none(db: Db) -> None:
    steps = ["Asia/Tokyo", "Asia/Tokyo", "UTC", None, None, "UTC", "Asia/Tokyo"]
    assert [db.choose(s) for s in steps] == [True, False, True, True, False, True, True]
    assert [v for v, _, _ in db.settings()] == ["Asia/Tokyo", "UTC", None, "UTC", "Asia/Tokyo"]
    assert {s for _, s, _ in db.settings()} == {"admin"}


def test_concurrent_admins_record_each_change_once(db: Db) -> None:
    results: list[bool] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(8)

    def go(i: int) -> None:
        try:
            barrier.wait()
            results.append(db.choose("Asia/Tokyo", by=f"admin-{i}"))
        except BaseException as err:
            errors.append(err)

    threads = [threading.Thread(target=go, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    # Whatever the interleaving, the log holds one row per actual change.
    rows = db.settings()
    assert [v for v, _, _ in rows] == ["Asia/Tokyo"] * results.count(True)
    assert results.count(True) == 1
