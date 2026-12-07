"""Independent negative tests of the page *Allowed platforms* (ADR 126 E, O14; RM-043
PR 3a, xomtra#272).

Written by another session than the change (ADR 104), from ADR 126 O14 and the
description of xomtra#272. The real page handlers run (not the stubs of the
authorization matrix):

* A Reader, an HA user without a role and an Ingress user who is no HA administrator get
  neither the list nor any change: every action is refused and nothing is audited as ok.
* A form that is not exactly one host name and one of the three actions changes nothing
  and is not audited as ok (look-alike hosts, IPs, ports, schemes, wildcards).
* ``loopback`` cannot be removed through the page, whatever spelling the form uses.
* The same against Postgres (store ``PostgresAccessStore``, migration audit 0011).

The Postgres tests need ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser), like hacore's.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import uuid
from collections.abc import Iterator
from contextlib import closing
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr

from xomtra_mcp.access import READER, MemoryAccessStore, PostgresAccessStore
from xomtra_mcp.admin.app import SESSION_COOKIE, AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.platforms import LOOPBACK, host_name
from xomtra_mcp.tokens import MemoryTokenStore

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
needs_pg = pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")

BASE = "https://xomtra.example.org"
ORIGIN = {"origin": BASE}
PROXY = "127.0.0.1"  # httpx's ASGITransport calls from here
INGRESS_PATH = "/api/hassio_ingress/negplat"
DEFAULTS = {
    "claude.ai": True,
    "claude.com": True,
    "grok.com": True,
    "chatgpt.com": True,
    "deepseek.com": True,
    LOOPBACK: False,
}
# Every action a non-admin might try, with hosts that would matter.
ATTEMPTS = [
    {"action": "on", "host": "evil.example"},
    {"action": "on", "host": LOOPBACK},
    {"action": "off", "host": "claude.ai"},
    {"action": "remove", "host": "grok.com"},
    {"action": "remove", "host": LOOPBACK},
]


def state(access: Any) -> dict[str, bool]:
    return {p.host: p.enabled for p in access.platforms()}


def platform_records(audit: MemoryAuditSink) -> list[Any]:
    return [r for r in audit.records if r.tool == "admin:platform"]


# ---- session sign-in (compose): Reader and a user without a role -----------------------


def session_app(access: Any) -> tuple[AdminApp, Any, MemoryAuditSink]:
    settings = AdminSettings(
        auth_mode="ha",
        access_mode="local",
        base_url=BASE,  # type: ignore[arg-type]
        ha_url="http://ha.invalid:8123",
        ha_auth_url="https://ha.example.org",
        admin_session_key=SecretStr("n" * 40),
    )
    access.ha_user_seen("u-admin", "admin", True)
    access.ha_user_seen("u-reader", "reader", False)
    access.ha_user_seen("u-norole", "norole", False)
    access.set_ha_user_role("u-reader", READER, "neg")
    audit = MemoryAuditSink()
    gui = AdminApp(settings, data=None, audit=audit, tokens=MemoryTokenStore(), access=access)
    return gui, gui.build(), audit


async def client_as(gui: AdminApp, app: Any, user_id: str) -> httpx2.AsyncClient:
    cookie = await gui.start_session({"idp": "ha", "sub": user_id, "username": user_id})
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url=BASE, cookies={SESSION_COOKIE: cookie}
    )


async def assert_non_admins_refused(access: Any) -> None:
    gui, app, audit = session_app(access)
    before = state(access)
    for user_id in ("u-reader", "u-norole"):
        async with await client_as(gui, app, user_id) as client:
            page = await client.get("/admin/platforms")
            assert page.status_code in {302, 303, 403}, (user_id, page.status_code)
            assert "deepseek.com" not in page.text, user_id
            for form in ATTEMPTS:
                for headers in (ORIGIN, {"sec-fetch-site": "same-origin"}):
                    resp = await client.post("/admin/platforms", data=form, headers=headers)
                    assert resp.status_code in {302, 303, 403}, (user_id, form, resp.status_code)
                    if resp.status_code in {302, 303}:
                        assert not resp.headers["location"].endswith("/platforms"), user_id
    assert state(access) == before
    assert not [r for r in platform_records(audit) if r.outcome == "ok"]
    # the admin gets through the same gate: the refusal is the role, not the request
    async with await client_as(gui, app, "u-admin") as client:
        page = await client.get("/admin/platforms")
        assert page.status_code == 200
        assert "deepseek.com" in page.text


async def test_reader_and_user_without_role_are_refused() -> None:
    await assert_non_admins_refused(MemoryAccessStore())


# ---- Home Assistant Ingress (add-on) ---------------------------------------------------

ADMIN_HEADERS = {
    "x-ingress-path": INGRESS_PATH,
    "x-remote-user-id": "u-admin",
    "x-remote-user-name": "admin",
    "x-remote-user-groups": "system-admin",
}
READER_HEADERS = {
    **ADMIN_HEADERS,
    "x-remote-user-id": "u-reader",
    "x-remote-user-groups": "system-users",
}
NOROLE_HEADERS = {**READER_HEADERS, "x-remote-user-id": "u-norole"}


async def test_ingress_non_admins_are_refused_even_with_a_valid_form_token() -> None:
    settings = AdminSettings(auth_mode="ingress", access_mode="local", ingress_proxy=PROXY)
    access, audit = MemoryAccessStore(), MemoryAuditSink()
    access.ha_user_seen("u-reader", "reader", False)
    access.set_ha_user_role("u-reader", READER, "neg")
    gui = AdminApp(settings, data=None, audit=audit, tokens=MemoryTokenStore(), access=access)
    app = gui.build()

    def token(user_id: str) -> str:
        msg = f"{user_id}|{INGRESS_PATH}".encode()
        return hmac.new(gui._csrf_key, msg, hashlib.sha256).hexdigest()

    before = state(access)
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://addon") as client:
        for headers in (READER_HEADERS, NOROLE_HEADERS):
            page = await client.get("/platforms", headers=headers)
            assert page.status_code in {302, 303, 403}, (headers, page.status_code)
            assert "deepseek.com" not in page.text
            for form in ATTEMPTS:
                data = {**form, "csrf": token(headers["x-remote-user-id"])}
                resp = await client.post("/platforms", data=data, headers=headers)
                assert resp.status_code in {302, 303, 403}, (headers, form, resp.status_code)
        # an HA administrator without the form token, or with another user's, changes nothing
        for csrf in ("", token("u-reader"), "0" * 64):
            data = {"action": "on", "host": "evil.example", "csrf": csrf}
            resp = await client.post("/platforms", data=data, headers=ADMIN_HEADERS)
            assert resp.status_code == 403, csrf
        resp = await client.post(
            "/platforms",
            data={"action": "on", "host": "evil.example", "csrf": token("u-admin")},
            headers={**ADMIN_HEADERS, "sec-fetch-site": "cross-site"},
        )
        assert resp.status_code == 403
        assert state(access) == before
        assert not [r for r in platform_records(audit) if r.outcome == "ok"]
        # positive control: the same token format lets the HA administrator through, so the
        # refusals above are the role, not a wrong token
        resp = await client.post(
            "/platforms",
            data={"action": "off", "host": "grok.com", "csrf": token("u-admin")},
            headers=ADMIN_HEADERS,
        )
        assert resp.status_code == 303
    assert state(access) == {**before, "grok.com": False}


# ---- an admin's invalid forms ----------------------------------------------------------


def admin_app(access: Any) -> tuple[Any, MemoryAuditSink]:
    settings = AdminSettings(auth_mode="none", base_url=BASE)  # type: ignore[arg-type]
    audit = MemoryAuditSink()
    return AdminApp(settings, data=None, audit=audit, access=access).build(), audit


def client_for(app: Any) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE)


INVALID_FORMS = [
    *(
        {"action": "on", "host": host}
        for host in (
            "*.claude.ai",
            "*",
            "%",
            "claude.*",
            "https://evil.example",
            "http://evil.example/cb",
            "evil.example/cb",
            "evil.example:443",
            "evil.example?x=1",
            "evil.example#x",
            "user@evil.example",
            "user:pw@evil.example",
            "evil.example evil2.example",
            "evil.example,evil2.example",
            "evil.example\nevil2.example",
            "evil.example\x00",
            "evil..example",
            ".evil.example",
            "evil",
            "localhost",
            "127.0.0.1",
            "127.0.0.2",
            "10.0.0.1",
            "192.168.1.1",
            "169.254.169.254",
            "2130706433",
            "[::1]",
            "::1",
            "[::ffff:127.0.0.1]",
            "\u0441laude.ai",
            "\uff43\uff4c\uff41\uff55\uff44\uff45.ai",
            "claude.ai\u200b",
            "_dmarc.evil.example",
            "-evil.example",
            "x" * 64 + ".example",
            ("a" * 63 + ".") * 4 + "com",
            "",
            " ",
        )
    ),
    {"action": "on"},
    {"host": "evil.example"},
    {},
    {"action": "", "host": "evil.example"},
    {"action": "ON", "host": "evil.example"},
    {"action": "enable", "host": "evil.example"},
    {"action": "add", "host": "evil.example"},
    {"action": "delete", "host": "claude.ai"},
    {"action": "remove", "host": "*"},
    {"action": "remove", "host": "%"},
    {"action": "off", "host": "*.claude.ai"},
]


@pytest.mark.parametrize("form", INVALID_FORMS, ids=lambda f: repr(f)[:60])
async def test_an_invalid_form_changes_nothing_and_is_not_audited_as_ok(
    form: dict[str, str],
) -> None:
    access = MemoryAccessStore()
    app, audit = admin_app(access)
    async with client_for(app) as client:
        resp = await client.post("/admin/platforms", data=form, headers=ORIGIN)
    assert resp.status_code == 400, resp.status_code
    assert state(access) == DEFAULTS
    assert not [r for r in platform_records(audit) if r.outcome == "ok"]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "N272-3: the form value is cut to 300 characters before the check, so "
        "'example.org' + spaces + more text is stored as example.org (invalid form "
        "changes the list)"
    ),
)
async def test_a_long_form_value_is_checked_whole() -> None:
    access = MemoryAccessStore()
    app, _ = admin_app(access)
    async with client_for(app) as client:
        resp = await client.post(
            "/admin/platforms",
            data={"action": "on", "host": "evil.example" + " " * 300 + "x"},
            headers=ORIGIN,
        )
    assert resp.status_code == 400
    assert state(access) == DEFAULTS


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "N272-4: host_name takes hosts that browsers (WHATWG URL) read as IPv4 "
        "addresses because the last label is a number (0x7f.0.0.1 is 127.0.0.1)"
    ),
)
@pytest.mark.parametrize("typed", ["0x7f.0.0.1", "127.0.0.0x1", "0x7f.1", "192.168.0.0x1"])
def test_hosts_that_browsers_read_as_ip_addresses_are_refused(typed: str) -> None:
    assert host_name(typed) is None


@pytest.mark.parametrize("spelling", [LOOPBACK, "LOOPBACK", " loopback ", "Loopback", "loopback."])
async def test_loopback_cannot_be_removed_through_the_page(spelling: str) -> None:
    access = MemoryAccessStore()
    app, audit = admin_app(access)
    async with client_for(app) as client:
        resp = await client.post(
            "/admin/platforms", data={"action": "remove", "host": spelling}, headers=ORIGIN
        )
        assert resp.status_code in {303, 400}
        page = await client.get("/admin/platforms")
    assert state(access)[LOOPBACK] is False
    assert not [r for r in platform_records(audit) if r.outcome == "ok"]
    # the page offers no removal of loopback: its row has a switch but no remove form,
    # while another row has one (positive control of the markup)
    rows = page.text.split("</tr>")
    loopback_row = next(r for r in rows if "local apps (127.0.0.1, [::1])" in r)
    claude_row = next(r for r in rows if "claude.ai" in r and "name=action" in r)
    assert "value=remove" in claude_row
    assert "Remove" in claude_row
    assert "value=remove" not in loopback_row
    assert "Remove" not in loopback_row
    assert "name=action" in loopback_row


@pytest.mark.parametrize("typed", ["evil.example.", "evil.example..", "EVIL.example."])
async def test_trailing_dots_are_stored_as_the_plain_host(typed: str) -> None:
    """Pins the normalisation: a trailing dot never yields a second entry or a host that
    platform_allowed would match differently."""
    access = MemoryAccessStore()
    app, audit = admin_app(access)
    async with client_for(app) as client:
        resp = await client.post(
            "/admin/platforms", data={"action": "on", "host": typed}, headers=ORIGIN
        )
    assert resp.status_code == 303
    assert state(access) == {**DEFAULTS, "evil.example": True}
    assert [r.arguments["host"] for r in platform_records(audit)] == ["evil.example"]


async def test_loopback_is_off_by_default_and_listed_as_off() -> None:
    access = MemoryAccessStore()
    assert state(access) == DEFAULTS
    app, _ = admin_app(access)
    async with client_for(app) as client:
        page = await client.get("/admin/platforms")
    assert page.status_code == 200
    row = page.text.split("local apps (127.0.0.1, [::1])", 1)[1].split("</tr>", 1)[0]
    assert ">off<" in row
    assert "Switch on" in row


async def test_markup_in_who_changed_it_is_escaped() -> None:
    access = MemoryAccessStore()
    access.set_platform("example.org", True, "<script>alert(1)</script>")
    app, _ = admin_app(access)
    async with client_for(app) as client:
        page = await client.get("/admin/platforms")
    row = next(r for r in page.text.split("</tr>") if "example.org" in r)
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in row
    assert "<script>alert(1)</script>" not in page.text


# ---- the same against Postgres ---------------------------------------------------------

ROLES = {"audit_user": "negplat_mcp", "audit_admin_user": "negplat_gui", "ops_user": "negplat_ops"}


@pytest.fixture
def pg_store() -> Iterator[PostgresAccessStore]:
    if not DSN:
        pytest.skip("needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")
    psycopg2 = pytest.importorskip("psycopg2")
    from hacore import migrations as mig

    name = f"negplat_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        for role in ROLES.values():
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if not cur.fetchone():
                cur.execute(f"CREATE ROLE {role} LOGIN PASSWORD 'neg'")
            else:
                cur.execute(f"ALTER ROLE {role} LOGIN PASSWORD 'neg'")
        cur.execute(f"CREATE DATABASE {name}")
    params = mig.Params({**ROLES, "audit_db": name}, {"audit_retention_days": 90})
    with closing(psycopg2.connect(DSN, dbname=name)) as conn:
        mig.migrate(
            conn, mig.load("audit"), params, lambda n: '"' + n.replace('"', '""') + '"', "t"
        )
    dsn = psycopg2.extensions.parse_dsn(DSN)
    dsn.update(dbname=name, user=ROLES["audit_admin_user"], password="neg")
    gui_dsn = " ".join(f"{k}={v}" for k, v in dsn.items())
    try:
        yield PostgresAccessStore(gui_dsn)
    finally:
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


@needs_pg
@pytest.mark.postgres
async def test_postgres_invalid_forms_change_nothing(pg_store: PostgresAccessStore) -> None:
    app, audit = admin_app(pg_store)
    async with client_for(app) as client:
        for form in INVALID_FORMS:
            resp = await client.post("/admin/platforms", data=form, headers=ORIGIN)
            assert resp.status_code == 400, form
        for spelling in (LOOPBACK, "LOOPBACK", " loopback "):
            resp = await client.post(
                "/admin/platforms", data={"action": "remove", "host": spelling}, headers=ORIGIN
            )
            assert resp.status_code == 303
    assert state(pg_store) == DEFAULTS
    records = platform_records(audit)
    assert not [r for r in records if r.outcome == "ok"]
    assert [r.error for r in records] == ["fixed"] * 3


@needs_pg
@pytest.mark.postgres
async def test_postgres_non_admins_are_refused(pg_store: PostgresAccessStore) -> None:
    await assert_non_admins_refused(pg_store)
