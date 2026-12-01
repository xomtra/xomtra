"""Diagnostic bundle of the admin GUI (ADR 114): allowlist, no secrets, Admin only."""

import json
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr

from hacore.ha_connection import HAConnection
from xomtra_mcp.access import ADMIN, READER
from xomtra_mcp.admin import __main__ as admin_main
from xomtra_mcp.admin import diagnostics, status
from xomtra_mcp.admin.analysis import MemorySettingsStore
from xomtra_mcp.admin.app import AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.admin.diagnostics import BundleError, address_class, check
from xomtra_mcp.audit import AuditError, AuditRecord, MemoryAuditSink
from xomtra_mcp.tokens import MemoryTokenStore

BASE = "https://xomtra.lan"
# Planted secrets and private details that must never reach the bundle (T2).
HA_URL = "http://192.0.2.12:8123"
HA_TOKEN = "eyJhbGciOiJIUzI1NiJ9.planted-ha-token.c2lnbmF0dXJl"
SESSION_KEY = "planted-session-key-0123456789abcdef"
SETTINGS_KEY = "planted-settings-key-0123456789abcdef"
AUDIT_PASSWORD = "planted-audit-password"
PLANTED = (HA_URL, "192.0.2.12", HA_TOKEN, SESSION_KEY, SETTINGS_KEY, AUDIT_PASSWORD)


class FakeResolver:
    def __init__(self, url: str | None, token: str | None) -> None:
        self.conn = HAConnection(url, token, "env") if url and token else None
        self.storable, self.from_env = False, True

    def get(self) -> HAConnection | None:
        return self.conn


def _settings(**kw: Any) -> AdminSettings:
    return AdminSettings(
        auth_mode="none",
        base_url=BASE,
        access_mode="local",
        admin_session_key=SecretStr(SESSION_KEY),
        settings_key=SecretStr(SETTINGS_KEY),
        audit_admin_password=SecretStr(AUDIT_PASSWORD),
        ha_url=HA_URL,
        ha_token=SecretStr(HA_TOKEN),
        **kw,
    )


def _app(audit: MemoryAuditSink | None = None, tokens: MemoryTokenStore | None = None) -> AdminApp:
    app = AdminApp(
        _settings(),
        data=None,
        audit=audit or MemoryAuditSink(),
        tokens=tokens,
        analysis=_analysis(),
    )
    app.ha = FakeResolver(HA_URL, HA_TOKEN)  # type: ignore[assignment]
    return app


def _analysis() -> MemorySettingsStore:
    store = MemorySettingsStore()
    store.set("analysis_window", "90", by="alice", reason="planted reason")
    return store


@pytest.fixture
def ha_down(monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(url: str | None, token: str | None) -> dict[str, Any]:
        return {
            "configured": True,
            "ok": False,
            "error": "Home Assistant cannot be reached at this address.",
            "error_type": "ConnectionRefusedError",
            "detail": f"ConnectionRefusedError: {url} refused, token {token}",
        }

    monkeypatch.setattr(status, "ha_status", down)


async def test_bundle_keys_are_the_allowlist(ha_down: None) -> None:  # T1, T5
    tokens = MemoryTokenStore()
    tokens.issue(
        owner="alice", description="laptop of Alice", role=READER, created_by="a", expires_at=None
    )
    tokens.issue(owner="bob", description="phone", role=ADMIN, created_by="bob", expires_at=None)
    bundle = await diagnostics.collect(_app(tokens=tokens))
    assert set(bundle) == diagnostics.FIELDS[""]
    for section, value in bundle.items():
        if isinstance(value, dict) and section in diagnostics.FIELDS:
            assert set(value) <= diagnostics.FIELDS[section], section
    assert bundle["home_assistant"] == {
        "configured": True,
        "address": "private",
        "reachable": False,
        "error": "Home Assistant cannot be reached at this address.",
        "error_type": "ConnectionRefusedError",
    }
    assert bundle["lake"] == {}  # no lake: empty, not a failure (T5)
    assert bundle["tokens"] == {"active_by_role": {ADMIN: 1, READER: 1}}
    assert bundle["config"] == {"analysis": {"analysis_window": "90"}, "retention": {}}


async def test_no_planted_secret_or_private_detail(ha_down: None) -> None:  # T2
    tokens = MemoryTokenStore()
    tokens.issue(
        owner="alice", description="laptop of Alice", role=READER, created_by="a", expires_at=None
    )
    text = json.dumps(await diagnostics.collect(_app(tokens=tokens)), default=str)
    for secret in (*PLANTED, "alice", "laptop of Alice", "planted reason"):
        assert secret not in text


@pytest.mark.parametrize(
    "bundle",
    [
        {"format": 1, "ha_url": "x"},
        {"format": 1, "home_assistant": {"url": "http://h"}},
        {"format": 1, "config": {"analysis": {"anomaly_z": 4.0}}},  # not operational (113)
        {"format": 1, "config": {"retention": {"states_retention_days": {"a": 1}}}},
        {"format": 1, "tokens": {"active_by_role": {ADMIN: "abc"}}},
        {"format": 1, "lake": {"bytes": {"sensor.kitchen": 1}}},  # nested under a key
        {"format": 1, "config": {"analysis": {"analysis_window": "x" * 500}}},
        {"format": 1, "home_assistant": ["private"]},
    ],
)
def test_check_refuses_keys_outside_the_allowlist(bundle: dict[str, Any]) -> None:
    with pytest.raises(BundleError):
        check(bundle)


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        (None, "none"),
        ("192.0.2.1:8123", "unparseable"),
        ("http://[::1", "unparseable"),
        ("http://supervisor/core", "supervisor"),
        ("http://127.0.0.1:8123", "loopback"),
        ("http://localhost:8123", "loopback"),
        ("http://10.0.0.5:8123", "private"),
        ("http://[fe80::1]:8123", "private"),
        ("https://8.8.8.8", "public"),
        ("https://203.0.113.9", "private"),  # documentation range: not global
        ("http://homeassistant.local:8123", "local-name"),
        ("http://ha.home.arpa:8123", "local-name"),
        ("https://ha.example.com", "name"),
    ],
)
def test_address_class(url: str | None, kind: str) -> None:
    assert address_class(url) == kind


def _client(app: AdminApp) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app.build()), base_url=BASE)


async def test_download_is_audited_and_linked(ha_down: None) -> None:  # T3 (Admin side)
    audit = MemoryAuditSink()
    async with _client(_app(audit)) as client:
        overview = await client.get("/admin/")
        assert "/admin/diagnostics" in overview.text
        got = await client.get("/admin/diagnostics")
    assert got.status_code == 200
    assert got.headers["content-type"].startswith("application/json")
    assert 'filename="xomtra-diagnostics-' in got.headers["content-disposition"]
    assert got.json()["format"] == diagnostics.FORMAT
    assert got.headers["cache-control"] == "no-store"
    assert any(r.tool == "admin:diagnostics" for r in audit.records)


class FailingAudit(MemoryAuditSink):
    async def write(self, record: AuditRecord) -> None:
        raise AuditError("down")


async def test_no_bundle_without_audit(ha_down: None) -> None:
    async with _client(_app(FailingAudit())) as client:
        got = await client.get("/admin/diagnostics")
    assert got.status_code == 503
    assert not got.headers["content-type"].startswith("application/json")
    assert "content-disposition" not in got.headers


async def test_a_failing_section_leaves_it_empty(
    ha_down: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(app: AdminApp) -> dict[str, Any]:
        raise RuntimeError(f"secret {HA_TOKEN}")

    monkeypatch.setattr(diagnostics, "_environment", boom)
    bundle = await diagnostics.collect(_app())
    assert bundle["environment"] == {}
    assert bundle["version"]["xomtra"]
    assert HA_TOKEN not in json.dumps(bundle)


def test_check_refuses_long_text() -> None:
    with pytest.raises(BundleError):
        check({"format": 1, "home_assistant": {"version": "x" * 500}})


def test_cli_prints_only_with_an_audit_record(
    ha_down: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sinks: list[MemoryAuditSink] = []

    def audit(_: AdminSettings) -> MemoryAuditSink:
        sinks.append(MemoryAuditSink())
        return sinks[-1]

    monkeypatch.setattr(admin_main, "_audit", audit)
    monkeypatch.setattr(admin_main, "_data", lambda _: None)
    assert admin_main.print_diagnostics(_settings()) == 0
    assert json.loads(capsys.readouterr().out)["format"] == diagnostics.FORMAT
    assert [r.tool for r in sinks[0].records] == ["admin:diagnostics"]
    assert sinks[0].records[0].client_id == "cli"

    monkeypatch.setattr(admin_main, "_audit", lambda _: FailingAudit())
    assert admin_main.print_diagnostics(_settings()) == 1
    assert capsys.readouterr().out == ""


async def test_real_ha_status_leaks_neither_token_nor_address() -> None:
    # The real status code, against a port that refuses: its detail carries the error
    # text, which must not reach the bundle.
    url = "http://127.0.0.1:9"
    app = _app()
    app.ha = FakeResolver(url, HA_TOKEN)  # type: ignore[assignment]
    bundle = await diagnostics.collect(app)
    assert bundle["home_assistant"]["reachable"] is False
    assert bundle["home_assistant"]["address"] == "loopback"
    text = json.dumps(bundle)
    assert HA_TOKEN not in text
    assert "127.0.0.1" not in text


async def test_an_unlisted_key_fails_the_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diagnostics, "_tokens", lambda app: {"owners": ["alice"]})
    with pytest.raises(BundleError):
        await diagnostics.collect(_app())
