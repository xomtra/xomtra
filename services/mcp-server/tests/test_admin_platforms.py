"""Allowed platforms of OAuth connectors (ADR 126 O14, RM-043 PR 3a): the page, the
host check and the audit. Who may open the page is in test_authz_matrix_admin.py."""

from typing import Any

import httpx2
import pytest

from xomtra_mcp.access import AccessStoreError, MemoryAccessStore
from xomtra_mcp.admin.app import AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.audit import AuditError, MemoryAuditSink
from xomtra_mcp.platforms import LOOPBACK, host_name

BASE = "https://xomtra.lan"


def app_for(access: Any, audit: MemoryAuditSink) -> Any:
    settings = AdminSettings(auth_mode="none", base_url=BASE)  # type: ignore[arg-type]
    return AdminApp(settings, data=None, audit=audit, access=access).build()


def client_for(app: Any) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE)


@pytest.mark.parametrize(
    ("typed", "host"),
    [
        ("claude.ai", "claude.ai"),
        ("  Grok.COM ", "grok.com"),
        ("example.org.", "example.org"),
        ("loopback", LOOPBACK),
        ("*.claude.ai", None),
        ("https://claude.ai", None),
        ("claude.ai/x", None),
        ("claude.ai:443", None),
        ("user@claude.ai", None),
        ("claude", None),
        ("127.0.0.1", None),
        ("0x7f.1", None),
        ("0x7f.0x1", None),
        ("example.1x", None),
        ("1password.com", "1password.com"),
        ("\u212aaggle.com", None),
        ("[::1]", None),
        ("-x.example", None),
        ("x" * 64 + ".example", None),
        ("", None),
    ],
)
def test_host_names(typed: str, host: str | None) -> None:
    assert host_name(typed) == host


async def test_the_page_lists_adds_switches_and_removes() -> None:
    access, audit = MemoryAccessStore(), MemoryAuditSink()
    async with client_for(app_for(access, audit)) as client:
        page = await client.get("/admin/platforms")
        assert page.status_code == 200
        for host in ("claude.ai", "claude.com", "grok.com", "chatgpt.com", "deepseek.com"):
            assert host in page.text
        assert "local apps (127.0.0.1, [::1])" in page.text
        post = {"origin": BASE}
        for action, host in (("on", "Example.org"), ("off", "example.org"), ("off", "grok.com")):
            done = await client.post(
                "/admin/platforms", data={"action": action, "host": host}, headers=post
            )
            assert done.status_code == 303
        await client.post(
            "/admin/platforms", data={"action": "remove", "host": "claude.com"}, headers=post
        )
        fixed = await client.post(
            "/admin/platforms", data={"action": "remove", "host": LOOPBACK}, headers=post
        )
        assert fixed.status_code == 303
    state = {p.host: p.enabled for p in access.platforms()}
    assert state == {
        "chatgpt.com": True,
        "claude.ai": True,
        "deepseek.com": True,
        "example.org": False,
        "grok.com": False,
        LOOPBACK: False,
    }
    changes = [
        (r.arguments, r.outcome, r.error) for r in audit.records if r.tool == "admin:platform"
    ]
    assert changes == [
        ({"host": "example.org", "action": "on"}, "ok", None),
        ({"host": "example.org", "action": "off"}, "ok", None),
        ({"host": "grok.com", "action": "off"}, "ok", None),
        ({"host": "claude.com", "action": "remove"}, "ok", None),
        ({"host": LOOPBACK, "action": "remove"}, "error", "fixed"),
    ]
    attempts = [r.arguments for r in audit.records if r.tool == "admin:platform_attempt"]
    assert attempts == [args for args, _, _ in changes]
    # Each attempt is recorded before its result.
    mine = {"admin:platform_attempt", "admin:platform"}
    tools = [r.tool for r in audit.records if r.tool in mine]
    assert tools == ["admin:platform_attempt", "admin:platform"] * 5


@pytest.mark.parametrize(
    "form",
    [
        {"action": "on", "host": "*.example.org"},
        {"action": "on", "host": "https://example.org"},
        {"action": "on", "host": "192.0.2.1"},
        {"action": "on", "host": "evil.example" + " " * 300 + "x"},
        {"action": "on"},
        {"action": "drop", "host": "example.org"},
    ],
)
async def test_anything_but_a_host_changes_nothing(form: dict[str, str]) -> None:
    access, audit = MemoryAccessStore(), MemoryAuditSink()
    before = access.platforms()
    async with client_for(app_for(access, audit)) as client:
        resp = await client.post("/admin/platforms", data=form, headers={"origin": BASE})
    assert resp.status_code == 400
    assert access.platforms() == before
    refused = [r for r in audit.records if r.tool in {"admin:platform", "admin:platform_attempt"}]
    assert [(r.tool, r.decision, r.outcome) for r in refused] == [
        ("admin:platform", "denied", "error")
    ]


async def test_a_lost_result_record_keeps_the_attempt() -> None:
    class ResultDown(MemoryAuditSink):
        async def write(self, record: Any) -> None:
            if record.tool == "admin:platform":
                raise AuditError("down")
            await super().write(record)

    access, audit = MemoryAccessStore(), ResultDown()
    async with client_for(app_for(access, audit)) as client:
        resp = await client.post(
            "/admin/platforms",
            data={"action": "on", "host": "example.org"},
            headers={"origin": BASE},
        )
    assert resp.status_code == 503
    attempts = [r.arguments for r in audit.records if r.tool == "admin:platform_attempt"]
    assert attempts == [{"host": "example.org", "action": "on"}]
    # The change itself was made: the attempt record is its trail (docs/security.md).
    assert ("example.org", True) in {(p.host, p.enabled) for p in access.platforms()}


async def test_a_store_error_on_a_change_answers_503_after_the_attempt() -> None:
    class Down(MemoryAccessStore):
        def set_platform(self, host: str, enabled: bool, changed_by: str | None) -> bool:
            raise AccessStoreError("down")

    access, audit = Down(), MemoryAuditSink()
    async with client_for(app_for(access, audit)) as client:
        resp = await client.post(
            "/admin/platforms",
            data={"action": "on", "host": "example.org"},
            headers={"origin": BASE},
        )
    assert resp.status_code == 503
    mine = {"admin:platform", "admin:platform_attempt"}
    tools = [r.tool for r in audit.records if r.tool in mine]
    assert tools == ["admin:platform_attempt"]


async def test_the_page_warns_before_local_apps() -> None:
    access, audit = MemoryAccessStore(), MemoryAuditSink()
    async with client_for(app_for(access, audit)) as client:
        page = await client.get("/admin/platforms")
    assert "Switch local apps on only if you use one." in page.text


async def test_with_the_audit_down_nothing_changes() -> None:
    class AuditDown(MemoryAuditSink):
        async def write(self, record: Any) -> None:
            if record.tool in {"admin:platform", "admin:platform_attempt"}:
                raise AuditError("down")
            await super().write(record)

    access = MemoryAccessStore()
    before = access.platforms()
    async with client_for(app_for(access, AuditDown())) as client:
        for action, host in (("on", "example.org"), ("off", "claude.ai"), ("remove", "grok.com")):
            resp = await client.post(
                "/admin/platforms", data={"action": action, "host": host}, headers={"origin": BASE}
            )
            assert resp.status_code == 503
    assert access.platforms() == before


async def test_cross_site_posts_are_refused() -> None:
    access, audit = MemoryAccessStore(), MemoryAuditSink()
    async with client_for(app_for(access, audit)) as client:
        resp = await client.post(
            "/admin/platforms",
            data={"action": "on", "host": "example.org"},
            headers={"origin": "https://evil.example"},
        )
    assert resp.status_code == 403
    assert "example.org" not in {p.host for p in access.platforms()}


async def test_store_down_says_so() -> None:
    class Down(MemoryAccessStore):
        def platforms(self) -> Any:
            raise AccessStoreError("down")

    async with client_for(app_for(Down(), MemoryAuditSink())) as client:
        resp = await client.get("/admin/platforms")
    assert resp.status_code == 503
