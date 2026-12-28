"""Independent negative tests of the confirmed drops between the databases (ADR 165 C).

``analysis.drop_acknowledgement`` is written by the admin GUI only and never changed; the
ingest learns from it which run was confirmed and nothing else. Applying a confirmation
moves only the reference of that series, once, whole or not at all. The tests marked
``postgres`` need ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import Any

import duckdb
import pytest

from hacore import migrations as mig
from hacore import run_history as rh
from hacore.lake import LAKE_ALIAS

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
needs_pg = pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")
ROLES = {"audit_user": "n447_audit", "audit_admin_user": "n447_admin", "ops_user": "n447_ops"}
MCP, GUI, OPS = ROLES.values()
OTHER = "n447_other"  # a login of another service, without any grant
TABLE = "analysis.drop_acknowledgement"
CONFIRMED = "SELECT * FROM analysis.current_drop_acknowledgements()"
T0 = datetime(2026, 3, 25, 1, 30, 0, 123456, tzinfo=UTC)  # the nights cross a DST change

type Sql = Callable[..., list[tuple[Any, ...]]]


@pytest.fixture
def as_role() -> Iterator[Sql]:
    """Runs one statement as a role on a new, fully migrated audit database."""
    psycopg2 = pytest.importorskip("psycopg2")
    assert DSN
    name = f"n447_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        for role in (*ROLES.values(), OTHER):
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if not cur.fetchone():
                cur.execute(f"CREATE ROLE {role}")
        cur.execute(f"CREATE DATABASE {name}")
        cur.execute(f"GRANT CREATE ON DATABASE {name} TO {OPS}")

    def execute(role: str | None, sql: str, *args: Any) -> list[tuple[Any, ...]]:
        with closing(psycopg2.connect(DSN, dbname=name)) as conn, conn, conn.cursor() as cur:
            if role:
                cur.execute(f"SET ROLE {role}")
            cur.execute("SET TIME ZONE 'Europe/Prague'")
            cur.execute(sql, args or None)
            return list(cur.fetchall()) if cur.description else []

    try:
        params = mig.Params({**ROLES, "audit_db": name}, {"audit_retention_days": 90})
        with closing(psycopg2.connect(DSN, dbname=name)) as conn:
            mig.migrate(conn, mig.load("audit"), params, lambda n: f'"{n}"', version="test")
        yield execute
    finally:
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


def confirm(as_role: Sql, run_at: datetime, *, accepted: int = 0, **kw: Any) -> None:
    row = {"finding_type": "correlation", "slot": rh.MAIN, "layer": 0} | kw
    as_role(
        GUI,
        f"INSERT INTO {TABLE} (finding_type, slot, layer, run_at, window_days, accepted, "
        "reference, reason, acknowledged_by) VALUES (%s, %s, %s, %s, 365, %s, 1000, "
        "'secret reason', 'secret name')",
        *row.values(),
        run_at,
        accepted,
    )


# ---- the roles of the database ---------------------------------------------------------


@pytest.mark.postgres
@needs_pg
def test_the_grants_are_exactly_these(as_role: Sql) -> None:
    """Every privilege of every role, so a default privilege or a later grant shows."""
    kinds = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
    held = {
        (role, kind)
        for role in (MCP, GUI, OPS, OTHER)
        for kind in kinds
        if as_role(None, "SELECT has_table_privilege(%s, %s, %s)", role, TABLE, kind) == [(True,)]
    }
    assert held == {(GUI, "SELECT"), (GUI, "INSERT")}
    columns = {
        (role, kind)
        for role in (MCP, OPS, OTHER)
        for kind in ("SELECT", "INSERT", "UPDATE", "REFERENCES")
        if as_role(None, "SELECT has_any_column_privilege(%s, %s, %s)", role, TABLE, kind)
        == [(True,)]
    }
    assert columns == set()
    function = "analysis.current_drop_acknowledgements()"
    may = "SELECT has_function_privilege(%s, %s, 'EXECUTE')"
    assert {r for r in (MCP, OPS, OTHER) if as_role(None, may, r, function) == [(True,)]} == {OPS}
    public = (
        "SELECT count(*) FROM pg_class c, aclexplode(c.relacl) a "
        "WHERE a.grantee = 0 AND c.oid = %s::regclass"
    )
    assert as_role(None, public, TABLE) == [(0,)]


@pytest.mark.postgres
@needs_pg
def test_the_history_of_confirmations_cannot_be_rewritten(as_role: Sql) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    confirm(as_role, T0)
    before = as_role(None, f"SELECT * FROM {TABLE}")
    denied = psycopg2.errors.InsufficientPrivilege
    clash = (
        f"INSERT INTO {TABLE} (finding_type, slot, layer, run_at, window_days, accepted, "
        "reference) SELECT finding_type, slot, layer, run_at, 1, 1, 1 FROM "
        f"{TABLE} ON CONFLICT (finding_type, slot, layer, run_at) DO UPDATE SET accepted = 1"
    )
    for role, sql in (
        (GUI, clash),
        (GUI, f"TRUNCATE {TABLE}"),
        (GUI, f"DROP TABLE {TABLE}"),
        (GUI, f"ALTER TABLE {TABLE} DISABLE TRIGGER ALL"),
        (OPS, f"DELETE FROM {TABLE}"),
        (OPS, f"SELECT reason FROM {TABLE}"),
        (MCP, f"SELECT count(*) FROM {TABLE}"),
        (MCP, CONFIRMED),
        (OTHER, CONFIRMED),
    ):
        with pytest.raises(denied):
            as_role(role, sql)
    assert as_role(None, f"SELECT * FROM {TABLE}") == before


@pytest.mark.postgres
@needs_pg
def test_the_ingest_learns_the_run_and_nothing_else(as_role: Sql) -> None:
    for day in (3, 1, 2):
        confirm(as_role, T0 + timedelta(days=day))
    confirm(as_role, T0, finding_type="anomaly")
    confirm(as_role, T0, layer=2)
    got = as_role(OPS, CONFIRMED + " ORDER BY 1, 2, 3")
    assert got == [
        ("anomaly", rh.MAIN, 0, T0),
        ("correlation", rh.MAIN, 0, T0 + timedelta(days=3)),
        ("correlation", rh.MAIN, 2, T0),
    ]
    assert "secret" not in repr(got)


@pytest.mark.postgres
@needs_pg
def test_from_the_database_to_the_next_run(as_role: Sql, lake: duckdb.DuckDBPyConnection) -> None:
    """The time of the run survives both databases and another time zone to the microsecond,
    and a wrong number in the row is not used."""
    drop(lake)
    lake.execute("SET TimeZone = 'America/New_York'")
    confirm(as_role, at(5), accepted=777)
    acks = [rh.Acknowledgement(*row) for row in as_role(OPS, CONFIRMED)]
    assert rh.apply_acknowledgements(lake, acks, now=at(6)) == 1
    assert state(lake).reference == 50
    assert not night(lake, 6, 50).suspect


# ---- applying them ---------------------------------------------------------------------


def at(day: int) -> datetime:
    return T0 + timedelta(days=day)


def night(con: duckdb.DuckDBPyConnection, day: int, accepted: int, **kw: Any) -> rh.Verdict:
    args: dict[str, Any] = {
        "finding_type": "correlation",
        "window_days": 365,
        "thresholds": {},
        "now": at(day),
        "alias": LAKE_ALIAS,
    }
    return rh.record(con, [rh.Layer(accepted)], **(args | kw))[0]


def drop(con: duckdb.DuckDBPyConnection, accepted: int = 50, **kw: Any) -> None:
    for day in range(5):
        night(con, day, 1000, **kw)
    assert night(con, 5, accepted, **kw).suspect


def state(con: duckdb.DuckDBPyConnection, kind: str = "correlation", slot: str = rh.MAIN) -> Any:
    return rh.load_state(con, kind, slot, 0, LAKE_ALIAS)


def ack(day: int, kind: str = "correlation", slot: str = rh.MAIN) -> rh.Acknowledgement:
    return rh.Acknowledgement(kind, slot, 0, at(day))


def test_a_confirmation_moves_only_its_own_series(lake: duckdb.DuckDBPyConnection) -> None:
    drop(lake)
    drop(lake, finding_type="anomaly")
    drop(lake, slot="configured-1", window_days=30)
    before = [state(lake, "anomaly"), state(lake, slot="configured-1")]
    assert rh.apply_acknowledgements(lake, [ack(5)], now=at(6)) == 1
    assert [state(lake, "anomaly"), state(lake, slot="configured-1")] == before
    assert night(lake, 6, 50, finding_type="anomaly").suspect
    assert not night(lake, 6, 50).suspect


def test_a_confirmation_is_not_a_licence_for_the_next_drop(
    lake: duckdb.DuckDBPyConnection,
) -> None:
    drop(lake)
    for day in range(6, 9):  # the store returns the same confirmation every night
        rh.apply_acknowledgements(lake, [ack(5)], now=at(day))
        assert not night(lake, day, 50).suspect
    rh.apply_acknowledgements(lake, [ack(5)], now=at(9))
    assert night(lake, 9, 5).suspect
    assert rh.apply_acknowledgements(lake, [ack(5)], now=at(10)) == 0
    assert night(lake, 10, 0).suspect
    assert state(lake).suspect_since == at(9)  # not started again by the old confirmation


def test_a_late_confirmation_does_not_hide_a_drop_after_the_recovery(
    lake: duckdb.DuckDBPyConnection,
) -> None:
    """The store was down for a night in which the findings came back."""
    drop(lake, 0)
    assert not night(lake, 6, 1000).suspect
    rh.apply_acknowledgements(lake, [ack(5)], now=at(7))
    assert night(lake, 7, 0).suspect


def test_a_confirmation_for_another_lake_changes_nothing(
    lake: duckdb.DuckDBPyConnection,
) -> None:
    """After a reset of the instance the old rows stay in the audit database."""
    assert rh.apply_acknowledgements(lake, [ack(5)], now=at(6)) == 0
    drop(lake)
    before = state(lake)
    for other in (ack(4), ack(6), ack(5, slot="configured-1"), ack(5, "nonsense")):
        assert rh.apply_acknowledgements(lake, [other], now=at(6)) == 0, other
    near = rh.Acknowledgement("correlation", rh.MAIN, 0, at(5) + timedelta(microseconds=1))
    assert rh.apply_acknowledgements(lake, [near], now=at(6)) == 0
    assert state(lake) == before


@pytest.mark.parametrize("text", ["DELETE FROM", "INSERT INTO", "COMMIT"])
def test_a_failure_keeps_the_state_and_the_confirmation(
    lake: duckdb.DuckDBPyConnection, text: str
) -> None:
    drop(lake)
    before = state(lake)

    class Failing:
        failed = False

        def execute(self, sql: str, *args: Any) -> Any:
            if text in sql:
                self.failed = True
                raise duckdb.IOException("disk full")
            return lake.execute(sql, *args)

    broken: Any = Failing()
    with pytest.raises(duckdb.IOException, match="disk full"):
        rh.apply_acknowledgements(broken, [ack(5)], now=at(6))
    assert broken.failed
    assert state(lake) == before
    assert rh.apply_acknowledgements(lake, [ack(5)], now=at(6)) == 1
    assert state(lake).reference == 50
