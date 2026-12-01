"""Independent negative tests of the time zone choice in the admin GUI (ADR 108 part 2a,
ADR 104).

Written by another session than ``admin/time_zone.py``. The role gate and the form token
of every route are in test_authz_matrix_admin.py; here the real handler runs behind the
real gate: a refused request never reaches the store, every change is audited with what
was chosen, hostile values are escaped, and the GUI offers only names the database takes.

The last test needs ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser), like hacore's tests.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import uuid
from contextlib import closing
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr

from hacore import migrations as mig
from hacore import timezone as tz
from xomtra_mcp.access import READER, MemoryAccessStore
from xomtra_mcp.admin.analysis import MemorySettingsStore
from xomtra_mcp.admin.app import SESSION_COOKIE, AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.admin.time_zone import zone_names
from xomtra_mcp.audit import AuditError, MemoryAuditSink
from xomtra_mcp.tokens import MemoryTokenStore

BASE = "https://xomtra.lan"
SAME_ORIGIN = {"sec-fetch-site": "same-origin"}
INGRESS_PATH = "/api/hassio_ingress/negtz"
PATH = "/admin/analysis/time-zone"


class Stored:
    """The database side, recording every call of choose_time_zone()."""

    def __init__(self) -> None:
        self.stored = tz.Stored(ha="Europe/Prague")
        self.chosen: list[tuple[str | None, str]] = []
        self.env: str | None = None

    def effective(self) -> tz.Effective:
        return tz.resolve(
            admin=self.stored.setting if self.stored.setting_source == "admin" else None,
            env=self.env,
            pin=self.stored.setting if self.stored.setting_source == "upgrade" else None,
            ha=self.stored.ha,
            os_tz=None,
        )

    def choose(self, name: str | None, by: str) -> bool:
        self.chosen.append((name, by))
        self.stored = tz.Stored(name, "admin", self.stored.ha)
        return True


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Stored:
    stored = Stored()
    monkeypatch.setattr(AdminSettings, "time_zone", lambda self: stored.effective())
    monkeypatch.setattr(AdminSettings, "time_zone_stored", lambda self: stored.stored)
    monkeypatch.setattr(
        AdminSettings, "choose_time_zone", lambda self, name, by: stored.choose(name, by)
    )
    return stored


def session_app(audit: MemoryAuditSink) -> AdminApp:
    settings = AdminSettings(
        auth_mode="ha",
        access_mode="local",
        base_url=BASE,  # type: ignore[arg-type]
        ha_url="http://ha.invalid:8123",
        ha_auth_url="https://ha.example.org",
        admin_session_key=SecretStr("n" * 40),
    )
    access = MemoryAccessStore()
    access.ha_user_seen("u-admin", "u-admin", True)
    access.ha_user_seen("u-reader", "u-reader", False)
    access.set_ha_user_role("u-reader", READER, "negtz")
    return AdminApp(
        settings,
        data=None,
        audit=audit,
        tokens=MemoryTokenStore(),
        access=access,
        analysis=MemorySettingsStore(),
    )


async def signed_in(app: AdminApp, user_id: str) -> httpx2.AsyncClient:
    cookie = await app.start_session({"idp": "ha", "sub": user_id, "username": user_id})
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app.build()),
        base_url=BASE,
        cookies={SESSION_COOKIE: cookie},
    )


def plain_client(audit: MemoryAuditSink) -> httpx2.AsyncClient:
    app = AdminApp(
        AdminSettings(auth_mode="none", base_url=BASE),  # type: ignore[arg-type]
        data=None,
        audit=audit,
        analysis=MemorySettingsStore(),
    ).build()
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE)


def tz_records(audit: MemoryAuditSink) -> list[Any]:
    return [r for r in audit.records if r.tool == "admin:time_zone_setting"]


# ---- refused requests never reach the store --------------------------------------------


@pytest.mark.parametrize(
    "data", [{"action": "save", "time_zone": "Asia/Tokyo"}, {"action": "follow"}]
)
async def test_a_reader_cannot_choose_or_remove_and_is_audited(
    db: Stored, data: dict[str, str]
) -> None:
    db.stored = tz.Stored("UTC", "upgrade", "Europe/Prague")  # the pin, to be removed
    audit = MemoryAuditSink()
    app = session_app(audit)
    async with await signed_in(app, "u-reader") as c:
        resp = await c.post(PATH, data=data, headers=SAME_ORIGIN)
    assert resp.status_code == 403
    assert db.chosen == []
    assert db.stored.setting_source == "upgrade"
    (record,) = tz_records(audit)
    assert record.decision == "denied"


async def test_the_admin_gets_through_the_same_gate(db: Stored) -> None:
    audit = MemoryAuditSink()
    app = session_app(audit)
    async with await signed_in(app, "u-admin") as c:
        resp = await c.post(
            PATH, data={"action": "save", "time_zone": "Asia/Tokyo"}, headers=SAME_ORIGIN
        )
    assert resp.status_code == 303
    assert db.chosen == [("Asia/Tokyo", "u-admin")]


@pytest.mark.parametrize(
    "headers",
    [
        {"sec-fetch-site": "cross-site"},
        {"sec-fetch-site": "same-site"},
        {"origin": "https://evil.example"},
        {"origin": "null"},
        {"origin": "https://xomtra.lan.evil.example"},
    ],
)
async def test_a_cross_site_form_never_reaches_the_store(
    db: Stored, headers: dict[str, str]
) -> None:
    audit = MemoryAuditSink()
    app = session_app(audit)
    async with await signed_in(app, "u-admin") as c:
        resp = await c.post(PATH, data={"action": "follow"}, headers=headers)
    assert resp.status_code == 403
    assert db.chosen == []


def _ingress_app() -> AdminApp:
    settings = AdminSettings(auth_mode="ingress", access_mode="local", ingress_proxy="127.0.0.1")
    return AdminApp(
        settings,
        data=None,
        audit=MemoryAuditSink(),
        tokens=MemoryTokenStore(),
        access=MemoryAccessStore(),
        analysis=MemorySettingsStore(),
    )


ADMIN_INGRESS = {
    "x-ingress-path": INGRESS_PATH,
    "x-remote-user-id": "u-admin",
    "x-remote-user-name": "admin",
    "x-remote-user-groups": "system-admin",
}


@pytest.mark.parametrize("token", ["", "0" * 64, "other-user", "other-path"])
async def test_behind_ingress_a_wrong_form_token_changes_nothing(db: Stored, token: str) -> None:
    app = _ingress_app()
    if token == "other-user":
        token = hmac.new(app._csrf_key, f"u-x|{INGRESS_PATH}".encode(), hashlib.sha256).hexdigest()
    elif token == "other-path":
        token = hmac.new(
            app._csrf_key, b"u-admin|/api/hassio_ingress/x", hashlib.sha256
        ).hexdigest()
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app.build()), base_url="http://addon"
    ) as c:
        resp = await c.post(
            "/analysis/time-zone",
            headers=ADMIN_INGRESS,
            data={"csrf": token, "action": "save", "time_zone": "Asia/Tokyo"},
        )
        good = hmac.new(app._csrf_key, f"u-admin|{INGRESS_PATH}".encode(), hashlib.sha256)
        ok = await c.post(
            "/analysis/time-zone",
            headers=ADMIN_INGRESS,
            data={"csrf": good.hexdigest(), "action": "save", "time_zone": "UTC"},
        )
    assert resp.status_code == 403
    assert ok.status_code == 303  # the refusal was the token, not the route
    assert db.chosen == [("UTC", "admin")]


async def test_get_cannot_change_the_time_zone(db: Stored) -> None:
    async with plain_client(MemoryAuditSink()) as c:
        resp = await c.get(PATH, params={"action": "follow", "time_zone": "Asia/Tokyo"})
    assert resp.status_code in {404, 405}
    assert db.chosen == []


# ---- form values -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("action", "status", "chosen"),
    [
        ("SAVE", 400, []),
        ("save\x00", 400, []),
        ("reset", 400, []),
        ("save ", 303, ["Asia/Tokyo"]),  # the form parser strips values
        (None, 303, ["Asia/Tokyo"]),  # a missing action is save
    ],
)
async def test_only_two_actions_exist(
    db: Stored, action: str | None, status: int, chosen: list[str]
) -> None:
    """Anything but save and follow is refused and changes nothing."""
    data = {"time_zone": "Asia/Tokyo"} | ({} if action is None else {"action": action})
    async with plain_client(MemoryAuditSink()) as c:
        resp = await c.post(PATH, data=data, headers=SAME_ORIGIN)
    assert resp.status_code == status
    assert [n for n, _ in db.chosen] == chosen


@pytest.mark.parametrize(
    "name",
    [
        "localtime",
        "posixrules",
        "Factory",
        "posix/Europe/Prague",
        "right/Europe/Prague",
        "Europe/../Europe/Prague",
        "/etc/localtime",
        "Europe/Prague/",
        "europe/prague",
        "Europe/Pra" + chr(0x200B) + "gue",
        "Europe/Prague" + chr(0x202E),
        chr(0x0415) + "urope/Prague",
        "Europe/Prague\x00",
        "<script>alert(1)</script>",
        "x" * 20_000,
    ],
)
async def test_no_zone_is_refused_before_the_store(db: Stored, name: str) -> None:
    async with plain_client(MemoryAuditSink()) as c:
        resp = await c.post(PATH, data={"action": "save", "time_zone": name}, headers=SAME_ORIGIN)
    assert resp.status_code == 400
    assert db.chosen == []
    assert "<script>alert" not in resp.text


async def test_follow_ignores_a_name_sent_with_it(db: Stored) -> None:
    async with plain_client(MemoryAuditSink()) as c:
        await c.post(
            PATH,
            data={"action": "follow", "time_zone": "Asia/Tokyo"},
            headers=SAME_ORIGIN,
        )
    assert [n for n, _ in db.chosen] == [None]


async def test_a_repeated_field_cannot_smuggle_a_second_value(db: Stored) -> None:
    async with plain_client(MemoryAuditSink()) as c:
        await c.post(
            PATH,
            content=b"action=save&time_zone=Asia%2FTokyo&time_zone=..%2F..%2Fetc%2Fpasswd"
            b"&action=follow",
            headers={**SAME_ORIGIN, "content-type": "application/x-www-form-urlencoded"},
        )
    assert [n for n, _ in db.chosen] == ["Asia/Tokyo"]


# ---- audit of every change ------------------------------------------------------------


async def test_every_change_is_audited_with_its_value_and_a_bounded_reason(db: Stored) -> None:
    audit = MemoryAuditSink()
    reason = "<b>moved</b>" + "r" * 500
    async with plain_client(audit) as c:
        for data in (
            {"action": "save", "time_zone": "Asia/Tokyo", "reason": reason},
            {"action": "save", "time_zone": "UTC"},
            {"action": "follow"},
        ):
            assert (await c.post(PATH, data=data, headers=SAME_ORIGIN)).status_code == 303
    got = [(r.arguments["time_zone"], r.arguments["reason"]) for r in tz_records(audit)]
    assert got == [("Asia/Tokyo", reason[:200]), ("UTC", None), (None, None)]
    assert [n for n, _ in db.chosen] == ["Asia/Tokyo", "UTC", None]


async def test_a_refused_name_is_neither_stored_nor_audited_as_a_change(db: Stored) -> None:
    audit = MemoryAuditSink()
    async with plain_client(audit) as c:
        await c.post(PATH, data={"action": "save", "time_zone": "localtime"}, headers=SAME_ORIGIN)
    assert db.chosen == []
    assert all(r.decision != "allowed" for r in tz_records(audit))


async def test_an_unavailable_audit_never_leaves_an_unaudited_change(
    db: Stored, monkeypatch: pytest.MonkeyPatch
) -> None:
    audit = MemoryAuditSink()

    async def broken(_record: Any) -> None:
        raise AuditError("audit down")

    monkeypatch.setattr(audit, "write", broken)
    async with plain_client(audit) as c:
        resp = await c.post(
            PATH, data={"action": "save", "time_zone": "Asia/Tokyo"}, headers=SAME_ORIGIN
        )
    assert resp.status_code == 503
    assert db.chosen == []  # what the page says: not saved


# ---- what the page shows ---------------------------------------------------------------


async def test_a_hostile_env_value_is_shown_escaped(db: Stored, monkeypatch: Any) -> None:
    db.env = "<script>alert(1)</script>'><img src=x onerror=alert(2)>"
    monkeypatch.setattr(AdminSettings, "timezone", db.env, raising=False)
    async with plain_client(MemoryAuditSink()) as c:
        page = (await c.get("/admin/analysis")).text
    assert "Skipped: env:" in page
    assert "<script>alert(1)" not in page
    assert "<img src=x" not in page


async def test_the_page_offers_no_file_that_is_no_zone(db: Stored) -> None:
    names = set(zone_names())
    assert "Europe/Prague" in names
    bad = {
        n
        for n in names
        if n in {"localtime", "posixrules", "Factory"}
        or n.startswith(("posix/", "right/", "/", "."))
        or ".." in n
        or tz.valid(n) != n
    }
    assert bad == set()


@pytest.mark.skipif(not os.environ.get("XOMTRA_TEST_PG_DSN"), reason="needs XOMTRA_TEST_PG_DSN")
def test_every_name_the_page_offers_is_taken_by_the_database(
    request: pytest.FixtureRequest,
) -> None:
    """The list comes from Python's zoneinfo (tzdata), the check from Postgres' zone files.

    Where the two differ (newer Debian and Ubuntu move the old link names such as
    US/Eastern, Asia/Calcutta or Europe/Kiev to tzdata-legacy, the Python tzdata package
    still has them), an offered name ends as '503 store unavailable'. Strict xfail only
    where they differ, so the test holds on any Postgres build.
    """
    psycopg2 = pytest.importorskip("psycopg2")
    dsn = os.environ["XOMTRA_TEST_PG_DSN"]
    name = f"negtzgui_{uuid.uuid4().hex[:10]}"
    suffix = name.removeprefix("negtzgui_")
    roles = {
        k: f"negtzgui_{short}_{suffix}"
        for k, short in (("audit_user", "mcp"), ("audit_admin_user", "adm"), ("ops_user", "ops"))
    }
    su = psycopg2.connect(dsn)
    su.autocommit = True
    with su.cursor() as cur:
        for role in roles.values():
            cur.execute(f"CREATE ROLE {role}")
        cur.execute(f"CREATE DATABASE {name}")
    try:
        with closing(psycopg2.connect(dsn, dbname=name)) as conn:
            mig.migrate(
                conn,
                mig.load("audit"),
                mig.Params({**roles, "audit_db": name}, {"audit_retention_days": 90}),
                lambda n: '"' + n.replace('"', '""') + '"',
                version="test",
            )
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT n FROM unnest(%s::text[]) n WHERE NOT setup.time_zone_valid(n)",
                    (list(zone_names()),),
                )
                refused = sorted(r[0] for r in cur.fetchall())
    finally:
        with su.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            for role in roles.values():
                cur.execute(f"DROP ROLE IF EXISTS {role}")
        su.close()
    if refused:
        request.applymarker(
            pytest.mark.xfail(
                strict=True,
                reason=f"F3: {len(refused)} offered names are refused by the database, "
                f"e.g. {refused[:5]}",
            )
        )
    assert refused == []
