"""The warning about far fewer findings than usual and its confirmation (ADR 165 part C)."""

import os
import re
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import httpx2
import pytest

from hacore import migrations as mig
from hacore import run_history as rh
from hacore.lake import LAKE_ALIAS, connect_local
from xomtra_mcp.admin.analysis import (
    MemorySettingsStore,
    PostgresSettingsStore,
    SettingsStoreError,
)
from xomtra_mcp.admin.app import AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.admin.drops import Drop, open_drops
from xomtra_mcp.audit import AuditError, MemoryAuditSink
from xomtra_mcp.data import DataAccess

from .conftest import EXT, _seed

BASE = "https://xomtra.lan"
ORIGIN = {"origin": BASE}
PATH = "/admin/findings/drop"
T0 = datetime(2026, 6, 1, 3, 15, 0, 123456, tzinfo=UTC)
TITLE = "Far fewer findings than usual"


class Lake:
    """What the page reads: the nightly runs written by ``hacore.run_history``."""

    timezone = "UTC"

    def __init__(self) -> None:
        self.con = duckdb.connect()
        self.con.execute(f"ATTACH ':memory:' AS {LAKE_ALIAS}")

    @contextmanager
    def trusted_cursor(self) -> Iterator[duckdb.DuckDBPyConnection]:
        yield self.con.cursor()

    def night(self, day: int, accepted: int, finding_type: str = "correlation") -> datetime:
        now = T0 + timedelta(days=day)
        rh.record(
            self.con,
            [rh.Layer(accepted)],
            finding_type=finding_type,
            window_days=90,
            thresholds={},
            now=now,
            alias=LAKE_ALIAS,
        )
        return now


@pytest.fixture
def house(monkeypatch: pytest.MonkeyPatch) -> tuple[Lake, MemorySettingsStore, MemoryAuditSink]:
    return Lake(), MemorySettingsStore(), MemoryAuditSink()


def client_for(house: tuple[Lake, MemorySettingsStore, MemoryAuditSink]) -> httpx2.AsyncClient:
    lake, store, audit = house
    app = AdminApp(
        AdminSettings(auth_mode="none", base_url=BASE),
        data=None,
        audit=audit,
        analysis=store,
    )

    async def overview(request: Any, user: Any, *, note: str = "", status_code: int = 200) -> Any:
        from starlette.responses import HTMLResponse

        app.data = lake  # type: ignore[assignment]
        return HTMLResponse(note + await app._drops(), status_code)

    app.overview = overview  # type: ignore[method-assign, assignment]
    built = app.build()
    app.data = lake  # type: ignore[assignment]
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=built), base_url=BASE)


def fields(page: str) -> dict[str, str]:
    return dict(re.findall(r"<input type=hidden name=(\w+) value='([^']*)'", page))


async def test_warn_confirm_and_apply(
    house: tuple[Lake, MemorySettingsStore, MemoryAuditSink],
) -> None:
    lake, store, audit = house
    async with client_for(house) as client:
        assert TITLE not in (await client.get("/admin/")).text  # before the first run
        for day in range(5):
            lake.night(day, 1000)
        assert TITLE not in (await client.get("/admin/")).text
        lake.night(5, 90)
        run_at = lake.night(6, 90)
        page = (await client.get("/admin/")).text
        assert TITLE in page
        assert page.count("<form") == 1

        form = {**fields(page), "reason": "removed a gateway"}
        # A number in the form is not used, and without the tick nothing happens.
        assert (await client.post(PATH, data=form, headers=ORIGIN)).status_code == 400
        assert store.acknowledged == []
        done = await client.post(
            PATH, data=form | {"confirm": "1", "accepted": "7"}, headers=ORIGIN
        )
        assert done.status_code == 303
        (stored,) = store.acknowledged
        assert (stored.drop.run_at, stored.drop.accepted, stored.drop.reference) == (
            run_at,
            90,
            1000,
        )
        (record,) = [r for r in audit.records if r.tool == "admin:drop_acknowledge"]
        assert record.arguments["run_at"] == run_at.isoformat()
        assert record.arguments["reason"] == "removed a gateway"

        page = (await client.get("/admin/")).text
        assert TITLE not in page
        assert "Confirmed drops" in page
        # Sent again: nothing is added.
        again = await client.post(PATH, data=form | {"confirm": "1"}, headers=ORIGIN)
        assert again.status_code == 409
        assert len(store.acknowledged) == 1

        # The next analysis takes the number as the usual one.
        ack = rh.Acknowledgement(*stored.drop.key, stored.drop.run_at)
        assert rh.apply_acknowledgements(lake.con, [ack], now=T0 + timedelta(days=7)) == 1
        lake.night(7, 80)
        assert TITLE not in (await client.get("/admin/")).text
        lake.night(8, 8)
        assert TITLE in (await client.get("/admin/")).text  # a new drop warns again


async def test_only_a_run_the_warning_shows_can_be_confirmed(
    house: tuple[Lake, MemorySettingsStore, MemoryAuditSink],
) -> None:
    lake, store, audit = house
    for day in range(5):
        lake.night(day, 1000)
    first = lake.night(5, 0)
    async with client_for(house) as client:
        form = fields((await client.get("/admin/")).text) | {"confirm": "1"}
        for change in (
            {"type": "anomaly"},
            {"slot": "configured"},
            {"layer": "1"},
            {"layer": "x"},
            {"run": (first - timedelta(days=1)).isoformat()},
            {"run": ""},
        ):
            refused = await client.post(PATH, data=form | change, headers=ORIGIN)
            assert refused.status_code == 409, change
        cross = await client.post(PATH, data=form, headers={"origin": "https://evil.example"})
        assert cross.status_code == 403
        assert (await client.get(PATH)).status_code == 405
        lake.night(6, 0)  # another run since the page was opened
        assert (await client.post(PATH, data=form, headers=ORIGIN)).status_code == 409
        lake.night(7, 1000)  # the warning ended
        assert TITLE not in (await client.get("/admin/")).text
        assert (await client.post(PATH, data=form, headers=ORIGIN)).status_code == 409
    assert store.acknowledged == []
    assert [r for r in audit.records if r.tool == "admin:drop_acknowledge"] == []


async def test_no_confirmation_without_the_audit_and_the_store(
    house: tuple[Lake, MemorySettingsStore, MemoryAuditSink], monkeypatch: pytest.MonkeyPatch
) -> None:
    lake, store, audit = house
    for day in range(5):
        lake.night(day, 1000)
    lake.night(5, 0)
    async with client_for(house) as client:
        form = fields((await client.get("/admin/")).text) | {"confirm": "1"}

        async def no_audit(_record: Any) -> None:
            raise AuditError("down")

        with monkeypatch.context() as m:
            m.setattr(audit, "write", no_audit)
            assert (await client.post(PATH, data=form, headers=ORIGIN)).status_code == 503
        assert store.acknowledged == []

        def no_store() -> Any:
            raise SettingsStoreError("down")

        monkeypatch.setattr(store, "acknowledged_drops", no_store)
        assert TITLE in (await client.get("/admin/")).text  # the warning stays
        assert (await client.post(PATH, data=form, headers=ORIGIN)).status_code == 503

        # A history that cannot be read is said, never shown as "all is well".
        lake.con.execute("DROP TABLE lake.catalog.analysis_guard")
        lake.con.execute("CREATE TABLE lake.catalog.analysis_guard (finding_type INTEGER)")
        assert "cannot be read" in (await client.get("/admin/")).text


async def test_a_lost_state_does_not_hide_the_warning(
    house: tuple[Lake, MemorySettingsStore, MemoryAuditSink],
) -> None:
    lake, _, _ = house
    for day in range(5):
        lake.night(day, 1000, "anomaly")
    lake.night(5, 0, "anomaly")
    lake.con.execute("DELETE FROM lake.catalog.analysis_guard")
    async with client_for(house) as client:
        assert TITLE in (await client.get("/admin/")).text


async def test_the_real_overview_shows_the_warning_and_the_refusals(tmp_path: Path) -> None:
    """The whole page over a DuckLake, without the short overview of the tests above."""
    where = str(tmp_path / "c.ducklake"), str(tmp_path / "data") + "/"
    _seed(*where)
    con = connect_local(*where, extension_dir=EXT)
    store, audit = MemorySettingsStore(), MemoryAuditSink()

    def night(day: int, accepted: int) -> None:
        rh.record(
            con,
            [rh.Layer(accepted)],
            finding_type="change_point",
            window_days=90,
            thresholds={},
            now=T0 + timedelta(days=day),
            alias=LAKE_ALIAS,
        )

    def overview() -> tuple[DataAccess, httpx2.AsyncClient]:
        data = DataAccess.local(*where, extension_dir=EXT, timezone="UTC")
        app = AdminApp(
            AdminSettings(auth_mode="none", base_url=BASE), data=data, audit=audit, analysis=store
        )
        transport = httpx2.ASGITransport(app=app.build())
        return data, httpx2.AsyncClient(transport=transport, base_url=BASE)

    try:
        for day in range(5):
            night(day, 40)
        night(5, 0)
    finally:
        con.close()
    data, client = overview()
    try:
        async with client:
            page = (await client.get("/admin/")).text
            assert page.index(TITLE) < page.index("Current findings")
            (form,) = re.findall(rf"<form[^>]*action='{PATH}'.*?</form>", page, re.DOTALL)
            sent = fields(form)
            refused = await client.post(PATH, data=sent, headers=ORIGIN)
            assert refused.status_code == 400
            assert "Tick the box" in refused.text
            assert TITLE in refused.text
            sent["confirm"] = "1"
            done = await client.post(PATH, data=sent, headers=ORIGIN)
            assert done.status_code == 303
            again = await client.post(PATH, data=sent, headers=ORIGIN)
            assert again.status_code == 409
            assert "Nothing changed" in again.text
            assert TITLE not in again.text
    finally:
        data.close()


async def test_a_missing_table_or_lake_is_said() -> None:
    lake, store, audit = Lake(), MemorySettingsStore(), MemoryAuditSink()
    lake.night(0, 1000)
    async with client_for((lake, store, audit)) as client:
        lake.con.execute("DROP TABLE lake.catalog.analysis_history")
        assert "cannot be read" in (await client.get("/admin/")).text
    app = AdminApp(
        AdminSettings(auth_mode="none", base_url=BASE), data=None, audit=audit, analysis=None
    )
    assert "cannot be read" in await app._drops()
    transport = httpx2.ASGITransport(app=app.build())
    async with httpx2.AsyncClient(transport=transport, base_url=BASE) as client:
        refused = await client.post(PATH, data={"confirm": "1"}, headers=ORIGIN)
        assert refused.status_code == 503
    assert [r for r in audit.records if r.tool == "admin:drop_acknowledge"] == []


def test_the_store_in_postgres_keeps_a_confirmation_once() -> None:
    """The SQL of the store as the role of the admin GUI, and the ingest's read of it."""
    dsn = os.environ.get("XOMTRA_TEST_PG_DSN")
    if not dsn:
        pytest.skip("needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")
    psycopg2 = pytest.importorskip("psycopg2")
    roles = {"audit_user": "drop_audit", "audit_admin_user": "drop_admin", "ops_user": "drop_ops"}
    name = f"drop_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    with admin.cursor() as cur:
        for role in roles.values():
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if not cur.fetchone():
                cur.execute(f"CREATE ROLE {role}")
        cur.execute(f"CREATE DATABASE {name}")
    store = PostgresSettingsStore(
        psycopg2.extensions.make_dsn(dsn, dbname=name, options="-c role=drop_admin")
    )
    try:
        params = mig.Params({**roles, "audit_db": name}, {"audit_retention_days": 90})
        with closing(psycopg2.connect(dsn, dbname=name)) as conn:
            mig.migrate(conn, mig.load("audit"), params, lambda n: f'"{n}"', "t")
        drop = Drop("correlation", "main", 0, T0, 90, 0, 1000.0)
        assert store.acknowledged_drops() == []
        assert store.acknowledge_drop(drop, by="Petr", reason="moved")
        assert not store.acknowledge_drop(drop, by="Jana", reason=None)
        (kept,) = store.acknowledged_drops()
        assert (kept.drop, kept.by, kept.reason) == (drop, "Petr", "moved")
        assert open_drops([drop], [kept]) == []
    finally:
        if store._conn is not None:
            store._conn.close()
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE {name} WITH (FORCE)")
        admin.close()
