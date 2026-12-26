"""Independent negative tests of ``POST /admin/findings/drop`` (ADR 165 part C point 11).

Only a signed-in administrator confirms, from the admin GUI itself, once, and only the run
the warning shows now; the audit record comes first. Written by another session than the
code (ADR 104), against the whole application with its real gate and page.
"""

from __future__ import annotations

import asyncio
import os
import re
import uuid
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastmcp import Client
from pydantic import SecretStr

from hacore import migrations as mig
from hacore import run_history as rh
from hacore.lake import LAKE_ALIAS, connect_local, install_extensions
from xomtra_mcp.access import MemoryAccessStore
from xomtra_mcp.admin.analysis import MemorySettingsStore, PostgresSettingsStore, SettingsStoreError
from xomtra_mcp.admin.app import SESSION_COOKIE, AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.audit import AuditError, MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.data import DataAccess
from xomtra_mcp.ha_auth import DirectoryUser
from xomtra_mcp.server import create_server
from xomtra_mcp.tokens import MemoryTokenStore

from .conftest import EXT

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
BASE = "https://xomtra.lan"
PATH = "/admin/findings/drop"
SAME = {"sec-fetch-site": "same-origin"}
TITLE = "Far fewer findings than usual"
T0 = datetime(2026, 6, 1, 3, 15, 0, 123456, tzinfo=UTC)
USERS = {"u-admin": (True, None), "u-reader": (False, "xomtra.Reader"), "u-norole": (False, None)}


class House:
    """A lake with a history of runs behind the whole admin application."""

    def __init__(self, base: Path, *, directory: Any = None, **settings: Any) -> None:
        install_extensions(EXT)
        self.con = connect_local(
            str(base / "c.ducklake"), str(base / "data") + "/", extension_dir=EXT
        )
        self.con.execute("SET TimeZone = 'UTC'")
        self.audit, self.store = MemoryAuditSink(), MemorySettingsStore()
        access = MemoryAccessStore()
        for user, (is_admin, role) in USERS.items():
            access.ha_user_seen(user, user, is_admin)
            if role:
                access.set_ha_user_role(user, role, "test")
        values: dict[str, Any] = {
            "auth_mode": "ha",
            "access_mode": "local",
            "base_url": BASE,
            "ha_url": "http://ha.invalid:8123",
            "ha_auth_url": "https://ha.example.org",
            "admin_session_key": SecretStr("n" * 40),
        }
        self.access = access
        self.app = AdminApp(
            AdminSettings(**(values | settings)),
            data=DataAccess(self.con),
            audit=self.audit,
            tokens=MemoryTokenStore(),
            access=access,
            analysis=self.store,
            ingress_directory=directory,
        )
        self.asgi = self.app.build()

    def close(self) -> None:
        assert self.app.data is not None
        self.app.data.close()  # waits for a read that still runs

    def night(self, day: int, accepted: int, *, layer: int = 0, **kw: Any) -> datetime:
        now = T0 + timedelta(days=day)
        args: dict[str, Any] = {
            "finding_type": "correlation",
            "window_days": 365,
            "thresholds": {},
            "now": now,
            "alias": LAKE_ALIAS,
        }
        rh.record(self.con, [rh.Layer(accepted, layer=layer)], **(args | kw))
        return now

    def drop(self, **kw: Any) -> dict[str, str]:
        """Five usual nights and one without findings; the form of its warning."""
        for day in range(5):
            self.night(day, 1000, **kw)
        run = self.night(5, 0, **kw)
        return {
            "type": kw.get("finding_type", "correlation"),
            "slot": kw.get("slot", rh.MAIN),
            "layer": str(kw.get("layer", 0)),
            "run": run.isoformat(),
            "confirm": "1",
        }

    async def client(self, user: str | None = "u-admin") -> httpx2.AsyncClient:
        cookies = None
        if user:
            who = {"idp": "ha", "sub": user, "username": user}
            cookies = {SESSION_COOKIE: await self.app.start_session(who)}
        transport = httpx2.ASGITransport(app=self.asgi)
        return httpx2.AsyncClient(transport=transport, base_url=BASE, cookies=cookies)

    def records(self, decision: str | None = None) -> list[Any]:
        return [
            r
            for r in self.audit.records
            if r.tool == "admin:drop_acknowledge" and decision in (None, r.decision)
        ]


@pytest.fixture
def house(tmp_path: Path) -> Iterator[House]:
    built = House(tmp_path)
    yield built
    built.close()


async def test_control_the_real_page_offers_what_the_route_takes(house: House) -> None:
    form = house.drop()
    async with await house.client() as client:
        page = (await client.get("/admin/")).text
        assert TITLE in page
        shown = dict(re.findall(r"<input type=hidden name=(\w+) value='([^']*)'", page))
        assert {k: shown.get(k) for k in ("type", "slot", "layer", "run")} == {
            k: v for k, v in form.items() if k != "confirm"
        }
        assert (await client.post(PATH, data=form, headers=SAME)).status_code == 303
    assert len(house.store.acknowledged) == len(house.records("allowed")) == 1


@pytest.mark.parametrize("user", ["u-reader", "u-norole", None])
async def test_no_other_role_confirms(house: House, user: str | None) -> None:
    form = house.drop()
    async with await house.client(user) as client:
        resp = await client.post(PATH, data=form, headers=SAME)
        assert resp.status_code in {303, 403}
        if resp.status_code == 303:
            assert resp.headers["location"].endswith("/login")
        assert TITLE not in resp.text
        assert TITLE not in (await client.get("/admin/")).text
    assert house.store.acknowledged == []
    assert house.records("allowed") == []
    assert len(house.records("denied")) == (1 if user == "u-reader" else 0)


async def test_a_forged_identity_confirms_nothing(house: House) -> None:
    form = house.drop()
    forged = [
        {"cookie": f"{SESSION_COOKIE}=adm_forged"},
        {"authorization": "Bearer xmt_forged"},
        {
            "x-ingress-path": "/api/hassio_ingress/x",
            "x-remote-user-id": "u-admin",
            "x-remote-user-name": "u-admin",
        },
        {"x-xomtra-user": "u-admin"},
    ]
    async with await house.client(None) as client:
        for headers in forged:
            resp = await client.post(PATH, data=form, headers={**SAME, **headers})
            assert resp.status_code == 303, headers
            assert resp.headers["location"].endswith("/login")
    assert house.store.acknowledged == []


async def test_a_session_that_ended_confirms_nothing(house: House) -> None:
    form = house.drop()
    async with await house.client() as client:
        house.access.revoke_user_sessions("u-admin", "test")
        assert (await client.post(PATH, data=form, headers=SAME)).status_code == 303
    assert house.store.acknowledged == []


@pytest.mark.parametrize(
    "headers",
    [
        {"origin": "https://evil.example"},
        {"origin": "null"},
        {"origin": "https://xomtra.lan.evil.example"},
        {"origin": "https://xomtra.lan:8443"},
        {"sec-fetch-site": "cross-site"},
        {"sec-fetch-site": "same-site"},
        {"sec-fetch-site": "cross-site", "origin": BASE},
    ],
)
async def test_another_site_confirms_nothing(house: House, headers: dict[str, str]) -> None:
    form = house.drop()
    async with await house.client() as client:
        assert (await client.post(PATH, data=form, headers=headers)).status_code == 403
        # A link or an image of another site neither.
        for method in ("GET", "HEAD", "PUT", "DELETE"):
            assert (await client.request(method, PATH, params=form)).status_code == 405
        assert TITLE in (await client.get("/admin/")).text
    assert house.store.acknowledged == []


async def test_the_query_string_is_no_form(house: House) -> None:
    form = house.drop()
    async with await house.client() as client:
        assert (await client.post(PATH, params=form, headers=SAME)).status_code == 400
        assert (await client.post(PATH, json=form, headers=SAME)).status_code == 400
        for confirm in ("", "0", "on", "true", "11"):
            resp = await client.post(PATH, data=form | {"confirm": confirm}, headers=SAME)
            assert resp.status_code == 400, confirm
    assert house.store.acknowledged == []
    assert house.records() == []


async def test_only_the_named_series_is_confirmed(house: House) -> None:
    """Two types, two windows and a layer drop in the same night; each is on its own."""
    form = house.drop()
    house.drop(finding_type="anomaly")
    house.drop(slot="configured-1", window_days=30)
    house.drop(layer=2)
    async with await house.client() as client:
        assert (await client.get("/admin/")).text.count(f"action='{PATH}'") == 4
        assert (await client.post(PATH, data=form, headers=SAME)).status_code == 303
        assert (await client.get("/admin/")).text.count(f"action='{PATH}'") == 3
        (kept,) = house.store.acknowledged
        assert kept.drop.key == ("correlation", rh.MAIN, 0)
        # The run is right but not the series: a finding type or slot that has none.
        for change in ({"type": "change_point"}, {"slot": "configured-2"}, {"layer": "3"}):
            resp = await client.post(PATH, data=form | change, headers=SAME)
            assert resp.status_code == 409, change
    assert len(house.store.acknowledged) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"layer": "00"},
        {"layer": "0.0"},
        {"layer": "-0"},
        {"type": "Correlation"},
        {"type": "correlation' OR '1'='1"},
        {"slot": "%"},
        {"run": "2026-06-06T03:15:00+00:00"},
        {"run": "2026-06-06 03:15:00.123456+00:00"},
        {"run": "now"},
        {"run": "9999-12-31T00:00:00+00:00"},
    ],
)
async def test_a_form_that_is_nearly_right_is_refused(house: House, change: dict[str, str]) -> None:
    form = house.drop()
    async with await house.client() as client:
        resp = await client.post(PATH, data=form | change, headers=SAME)
        assert resp.status_code == 409
    assert house.store.acknowledged == []
    assert house.records() == []


async def test_an_older_or_finished_drop_is_refused(house: House) -> None:
    form = house.drop()
    newer = house.night(6, 0)
    async with await house.client() as client:
        assert (await client.post(PATH, data=form, headers=SAME)).status_code == 409
        usual = form | {"run": (T0 + timedelta(days=4)).isoformat()}
        assert (await client.post(PATH, data=usual, headers=SAME)).status_code == 409
        now = form | {"run": newer.isoformat()}
        house.night(7, 1000)
        assert (await client.post(PATH, data=now, headers=SAME)).status_code == 409
    assert house.store.acknowledged == []


async def test_the_next_drop_warns_although_the_last_was_confirmed(house: House) -> None:
    form = house.drop()
    async with await house.client() as client:
        await client.post(PATH, data=form, headers=SAME)
        # The next run did not apply it (its store was down): the warning is back.
        house.night(6, 0)
        assert TITLE in (await client.get("/admin/")).text
        assert (await client.post(PATH, data=form, headers=SAME)).status_code == 409


async def test_many_clicks_store_one_confirmation(house: House) -> None:
    form = house.drop()
    async with await house.client() as client:
        got = await asyncio.gather(*(client.post(PATH, data=form, headers=SAME) for _ in range(12)))
    assert sorted({r.status_code for r in got}) in ([303], [303, 409])
    assert len(house.store.acknowledged) == 1
    assert [r.status_code for r in got].count(303) == 1


async def test_text_from_the_admin_is_cut_and_escaped(house: House) -> None:
    form = house.drop() | {"reason": "<script>alert(1)</script>" + "x" * 500}
    async with await house.client() as client:
        assert (await client.post(PATH, data=form, headers=SAME)).status_code == 303
        page = (await client.get("/admin/")).text
    assert "<script>alert(1)" not in page
    assert "&lt;script&gt;alert(1)" in page
    (kept,) = house.store.acknowledged
    assert kept.reason is not None
    assert len(kept.reason) == 200


async def test_the_numbers_and_the_author_never_come_from_the_form(house: House) -> None:
    form = house.drop() | {
        "accepted": "999",
        "reference": "1",
        "window_days": "7",
        "by": "somebody else",
        "username": "somebody else",
    }
    async with await house.client() as client:
        assert (await client.post(PATH, data=form, headers=SAME)).status_code == 303
    (kept,) = house.store.acknowledged
    assert (kept.drop.accepted, kept.drop.reference, kept.drop.window_days) == (0, 1000, 365)
    assert kept.by == "u-admin"
    (record,) = house.records()
    assert (record.username, record.arguments["accepted"]) == ("u-admin", 0)
    assert "somebody else" not in repr(record)


@pytest.mark.parametrize("broken", ["audit", "read", "write", "lake"])
async def test_an_outage_confirms_nothing(
    house: House, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    form = house.drop()

    def down(*_a: Any, **_k: Any) -> Any:
        raise SettingsStoreError("down")

    async def no_audit(_record: Any) -> None:
        raise AuditError("down")

    async with await house.client() as client:
        with monkeypatch.context() as m:
            if broken == "audit":
                m.setattr(house.audit, "write", no_audit)
            elif broken == "read":
                m.setattr(house.store, "acknowledged_drops", down)
            elif broken == "write":
                m.setattr(house.store, "acknowledge_drop", down)
            else:
                house.con.execute("ALTER TABLE lake.catalog.analysis_history RENAME suspect TO x")
            resp = await client.post(PATH, data=form, headers=SAME)
            assert resp.status_code == 503
            assert "Not saved" in resp.text
        assert house.store.acknowledged == []
        if broken == "lake":
            house.con.execute("ALTER TABLE lake.catalog.analysis_history RENAME x TO suspect")
        # After the outage the same form works.
        assert (await client.post(PATH, data=form, headers=SAME)).status_code == 303


@pytest.mark.xfail(strict=True, reason="N447-2: a series that is no longer computed warns on")
async def test_a_window_that_is_no_longer_analysed_does_not_warn(house: House) -> None:
    """The 30-day window dropped once and was then removed from the settings. The nightly
    analysis goes on without it, so its old run is not "the last analysis"."""
    for day in range(5):
        house.night(day, 1000)
        house.night(day, 100, slot="configured-1", window_days=30)
    house.night(5, 1000)
    house.night(5, 0, slot="configured-1", window_days=30)
    for day in range(6, 40):
        house.night(day, 1000)
    async with await house.client() as client:
        assert TITLE not in (await client.get("/admin/")).text


async def test_ingress_needs_the_token_of_the_form(tmp_path: Path) -> None:
    """The add-on (ADR 070): only with the form token of this user and this session."""

    class Directory:
        async def users(self) -> dict[str, DirectoryUser]:
            return {
                "u-admin": DirectoryUser("u-admin", "A", is_active=True, is_admin=True),
                "u-petr": DirectoryUser("u-petr", "P", is_active=True, is_admin=False),
            }

    house = House(
        tmp_path,
        auth_mode="ingress",
        ingress_proxy="127.0.0.1",
        base_url=None,
        ha_auth_url=None,
        directory=Directory(),
    )
    form = house.drop()
    who = {
        "x-ingress-path": "/api/hassio_ingress/abc",
        "x-remote-user-id": "u-admin",
        "x-remote-user-name": "u-admin",
    }
    path = PATH.removeprefix("/admin")
    async with await house.client(None) as client:
        page = (await client.get("/", headers=who)).text
        assert TITLE in page
        (token,) = set(re.findall(r"name=csrf value=(\w+)", page))
        for change, headers in (
            ({}, who),
            ({"csrf": ""}, who),
            ({"csrf": "0" * 64}, who),
            ({"csrf": token}, who | {"x-ingress-path": "/api/hassio_ingress/other"}),
            ({"csrf": token}, who | {"x-remote-user-id": "u-petr"}),
            ({"csrf": token}, who | {"sec-fetch-site": "cross-site"}),
        ):
            resp = await client.post(path, data=form | change, headers=headers)
            assert resp.status_code == 403, (change, headers)
        assert house.store.acknowledged == []
        done = await client.post(path, data=form | {"csrf": token}, headers=who)
        assert done.status_code == 303
    assert len(house.store.acknowledged) == 1
    house.close()


@pytest.mark.xfail(strict=True, reason="N447-3: the audit says ok for what was not stored")
async def test_the_audit_tells_a_failed_confirmation(
    house: House, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record is written first; when the store then refuses, or somebody else was
    faster, a second one has to say so. Otherwise the audit names a wrong person."""
    form = house.drop()

    def down(*_a: Any, **_k: Any) -> Any:
        raise SettingsStoreError("down")

    async with await house.client() as client:
        with monkeypatch.context() as m:
            m.setattr(house.store, "acknowledge_drop", down)
            assert (await client.post(PATH, data=form, headers=SAME)).status_code == 503
    assert house.store.acknowledged == []
    assert house.records()[-1].outcome != "ok"


# ---- with the real store ---------------------------------------------------------------


@pytest.fixture
def stored(house: House) -> Iterator[House]:
    """The house with its confirmations in Postgres, as the role of the admin GUI."""
    if not DSN:
        pytest.skip("needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")
    psycopg2 = pytest.importorskip("psycopg2")
    roles = {"audit_user": "n447_audit", "audit_admin_user": "n447_admin", "ops_user": "n447_ops"}
    name = f"n447w_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        for role in roles.values():
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if not cur.fetchone():
                cur.execute(f"CREATE ROLE {role}")
        cur.execute(f"CREATE DATABASE {name}")
    dsn = psycopg2.extensions.make_dsn(DSN, dbname=name, options="-c role=n447_admin")
    store = PostgresSettingsStore(dsn)
    try:
        params = mig.Params({**roles, "audit_db": name}, {"audit_retention_days": 90})
        with closing(psycopg2.connect(DSN, dbname=name)) as conn:
            mig.migrate(conn, mig.load("audit"), params, lambda n: f'"{n}"', "t")
        house.app.analysis = store
        yield house
    finally:
        if store._conn is not None:
            store._conn.close()
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE {name} WITH (FORCE)")
        admin.close()


async def test_many_clicks_store_one_row_in_postgres(stored: House) -> None:
    form = stored.drop()
    assert stored.app.analysis is not None
    async with await stored.client() as client:
        got = await asyncio.gather(*(client.post(PATH, data=form, headers=SAME) for _ in range(12)))
        assert sorted(r.status_code for r in got) == [303] + [409] * 11
        assert TITLE not in (await client.get("/admin/")).text
    assert len(stored.app.analysis.acknowledged_drops()) == 1


@pytest.mark.xfail(strict=True, reason="N447-4: a NUL in the reason is an unhandled error")
async def test_a_reason_the_database_cannot_hold_is_no_crash(stored: House) -> None:
    form = stored.drop() | {"reason": "a\0b"}
    async with await stored.client() as client:
        resp = await client.post(PATH, data=form, headers=SAME)
    assert resp.status_code in {303, 400, 503}


# ---- MCP -------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["xomtra.Admin", "xomtra.Reader"])
async def test_mcp_neither_offers_nor_reads_the_confirmation(data: DataAccess, role: str) -> None:
    settings = Settings(auth_mode="none", host="127.0.0.1", dev_roles=[role])  # type: ignore[arg-type]
    audit = MemoryAuditSink()
    srv = create_server(settings, data=data, audit=audit)
    async with Client(srv) as client:
        listed = [*await client.list_tools(), *await client.list_prompts()]
        text = " ".join(str(t) for t in [*listed, *await client.list_resources()])
        assert "acknowledge" not in text.lower()
        assert "findings/drop" not in text
        for tool in ("drop_acknowledge", "admin:drop_acknowledge", "finding_drop"):
            resp = await client.call_tool(tool, {}, raise_on_error=False)
            assert resp.is_error
        for sql in (
            "SELECT * FROM drop_acknowledgement",
            "SELECT * FROM analysis.drop_acknowledgement",
            "SELECT * FROM lake.analysis.drop_acknowledgement",
            "SELECT * FROM analysis.current_drop_acknowledgements()",
            "SELECT * FROM current_drop_acknowledgements()",
            "INSERT INTO analysis.drop_acknowledgement (finding_type) VALUES ('correlation')",
            "WITH x AS (SELECT * FROM analysis.drop_acknowledgement) SELECT * FROM x",
        ):
            resp = await client.call_tool("query_sql", {"sql": sql}, raise_on_error=False)
            assert resp.is_error, sql
    assert all(r.outcome != "ok" for r in audit.records if r.tool == "query_sql")


async def test_the_mcp_server_has_no_such_route(data: DataAccess) -> None:
    settings = Settings(auth_mode="none", host="127.0.0.1", dev_roles=["xomtra.Admin"])  # type: ignore[arg-type]
    asgi = create_server(settings, data=data, audit=MemoryAuditSink()).http_app()
    transport = httpx2.ASGITransport(app=asgi)
    async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        for path in (PATH, "/findings/drop"):
            assert (await client.post(path, data={"confirm": "1"})).status_code == 404
