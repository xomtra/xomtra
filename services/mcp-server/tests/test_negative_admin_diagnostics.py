"""Independent negative tests of the diagnostic bundle (ADR 114 part 1, ADR 104 point 3).

Written by a different session than the code, against the real handler (not the stub of
the authorization matrix): who may download the bundle, what can never be in it, what
``check()`` refuses, that no bundle leaves without an audit record, and the CLI
``xomtra-admin diagnostics``.

Findings that are not fixed yet are strict ``xfail`` (``N189-<n>``); remove the mark in
the PR that fixes them.
"""

import json
import logging
import socket
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr
from websockets.asyncio.server import ServerConnection, serve

from hacore.ha_connection import HAConnection
from xomtra_mcp.access import ADMIN, READER, MemoryAccessStore
from xomtra_mcp.admin import __main__ as cli
from xomtra_mcp.admin import diagnostics, status
from xomtra_mcp.admin.app import SESSION_COOKIE, AdminApp
from xomtra_mcp.admin.config import PREFIX, AdminSettings
from xomtra_mcp.admin.diagnostics import BundleError, check
from xomtra_mcp.audit import AuditError, AuditRecord, MemoryAuditSink
from xomtra_mcp.data import DataAccess
from xomtra_mcp.tokens import MemoryTokenStore

BASE = "https://xomtra.lan"
PROXY = "127.0.0.1"
INGRESS_PATH = "/api/hassio_ingress/neg189"

# Planted values that must never reach the bundle, the CLI output or the logs.
HA_TOKEN = "eyJhbGciOiJIUzI1NiJ9.neg189-ha-token.c2lnbmF0dXJl"
HA_USER, HA_PASS = "neg189user", "neg189-pass-in-url"
SESSION_KEY = "neg189-session-key-0123456789abcdef"
SETTINGS_KEY = "neg189-settings-key-0123456789abcdef"
AUDIT_PASSWORD = "neg189-audit-password"
ENV_SECRETS = {
    "XOMTRA_S3_ACCESS_KEY": "neg189-s3-access",
    "XOMTRA_S3_SECRET_KEY": "neg189-s3-secret",
    "XOMTRA_CATALOG_PASSWORD": "neg189-catalog-pass",
    "POSTGRES_PASSWORD": "neg189-postgres-pass",
    "XOMTRA_ENTRA_CLIENT_SECRET": "neg189-entra-secret",
    "XOMTRA_JWT_SECRET": "neg189-jwt-secret",
}
SECRETS = (
    HA_TOKEN,
    HA_USER,
    HA_PASS,
    SESSION_KEY,
    SETTINGS_KEY,
    AUDIT_PASSWORD,
    *ENV_SECRETS.values(),
)
# Names from Home Assistant and the lake: entities, areas, devices, people.
PRIVATE_NAMES = (
    "person.jana",
    "Jana",
    "sensor.temp",
    "Obývák",
    "binary_sensor.door",
    "Vstupní dveře",
    "lock.neg189_front_door",
    "person.neg189_owner",
    "Neg189 Bedroom",
    "Neg189 Door Lock",
)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Resolver:
    """A stored HA connection (as from the setup page): URL and token, no env."""

    def __init__(self, url: str | None, token: str | None) -> None:
        self.conn = HAConnection(url, token, "env") if url and token else None
        self.storable, self.from_env = False, True

    def get(self) -> Any:
        return self.conn


def settings(**kw: Any) -> AdminSettings:
    base: dict[str, Any] = {
        "auth_mode": "none",
        "base_url": BASE,
        "access_mode": "local",
        "admin_session_key": SecretStr(SESSION_KEY),
        "settings_key": SecretStr(SETTINGS_KEY),
        "audit_admin_password": SecretStr(AUDIT_PASSWORD),
        "ha_url": "http://ha.invalid:8123",
        "ha_token": SecretStr(HA_TOKEN),
    }
    return AdminSettings(**{**base, **kw})


def app_with(
    ha_url: str | None,
    *,
    audit: MemoryAuditSink | None = None,
    tokens: MemoryTokenStore | None = None,
    data: DataAccess | None = None,
) -> AdminApp:
    app = AdminApp(settings(), data=data, audit=audit or MemoryAuditSink(), tokens=tokens)
    app.ha = Resolver(ha_url, HA_TOKEN)  # type: ignore[assignment]
    return app


def assert_clean(text: str, extra: tuple[str, ...] = ()) -> None:
    for value in (*SECRETS, *extra):
        assert value not in text, value


# ---- fake Home Assistant ---------------------------------------------------------------


@pytest.fixture
async def fake_ha() -> AsyncIterator[dict[str, Any]]:
    """A WebSocket server that speaks HA's auth and registry protocol.

    ``mode`` = "ok" (registries with private names) or "invalid" (rejects the token and
    echoes it in its message, which must not travel any further).
    """
    state: dict[str, Any] = {"mode": "ok", "version": "2026.11.3"}

    async def handler(ws: ServerConnection) -> None:
        await ws.send(json.dumps({"type": "auth_required", "ha_version": state["version"]}))
        auth = json.loads(await ws.recv())
        if state["mode"] == "invalid":
            await ws.send(
                json.dumps(
                    {
                        "type": "auth_invalid",
                        "message": f"Invalid token {auth.get('access_token')} from {HA_USER}",
                    }
                )
            )
            return
        await ws.send(json.dumps({"type": "auth_ok", "ha_version": state["version"]}))
        registries: dict[str, Any] = {
            "config/floor_registry/list": [],
            "config/label_registry/list": [],
            "config/area_registry/list": [{"area_id": "neg189_bed", "name": "Neg189 Bedroom"}],
            "config/device_registry/list": [
                {"id": "dev1", "name": "Neg189 Door Lock", "area_id": "neg189_bed"}
            ],
            "config/entity_registry/list": [
                {"entity_id": "lock.neg189_front_door", "device_id": "dev1"},
                {"entity_id": "person.neg189_owner"},
            ],
        }
        async for raw in ws:
            msg = json.loads(raw)
            result = registries.get(msg.get("type"), [])
            await ws.send(
                json.dumps({"id": msg["id"], "type": "result", "success": True, "result": result})
            )

    port = free_port()
    async with serve(handler, "127.0.0.1", port):
        state["url"] = f"http://{HA_USER}:{HA_PASS}@127.0.0.1:{port}"
        yield state


# ---- T3: who may download it (real handler, compose session) ---------------------------


def session_app(audit: MemoryAuditSink) -> tuple[AdminApp, Any]:
    access = MemoryAccessStore()
    access.ha_user_seen("u-admin", "u-admin", True)
    access.ha_user_seen("u-reader", "u-reader", False)
    access.set_ha_user_role("u-reader", READER, "neg")
    access.ha_user_seen("u-norole", "u-norole", False)
    app = AdminApp(
        settings(auth_mode="ha", ha_auth_url="https://ha.example.org"),
        data=None,
        audit=audit,
        tokens=MemoryTokenStore(),
        access=access,
    )
    app.ha = Resolver(None, None)  # type: ignore[assignment]
    return app, app.build()


def client_for(asgi: Any, cookie: str | None = None, base: str = BASE) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=asgi),
        base_url=base,
        cookies={SESSION_COOKIE: cookie} if cookie else None,
    )


def no_bundle(resp: httpx2.Response) -> bool:
    if resp.status_code == 200 or "application/json" in resp.headers.get("content-type", ""):
        return False
    return '"format"' not in resp.text and "content-disposition" not in resp.headers


# Paths a client could try to reach the bundle around the gate.
VARIANTS = (
    ("GET", f"{PREFIX}/diagnostics"),
    ("GET", f"{PREFIX}/diagnostics/"),
    ("GET", f"{PREFIX}/diagnostics?format=1&role=admin"),
    ("GET", f"{PREFIX}//diagnostics"),
    ("GET", f"{PREFIX}/%64iagnostics"),
    ("GET", f"{PREFIX}/diagnostics.json"),
    ("GET", f"{PREFIX}/DIAGNOSTICS"),
    ("HEAD", f"{PREFIX}/diagnostics"),
    ("POST", f"{PREFIX}/diagnostics"),
)


@pytest.mark.parametrize("user_id", ["u-reader", "u-norole", None])
async def test_session_non_admin_gets_no_bundle(user_id: str | None) -> None:
    audit = MemoryAuditSink()
    app, asgi = session_app(audit)
    cookie = None
    if user_id:
        cookie = await app.start_session({"idp": "ha", "sub": user_id, "username": user_id})
    async with client_for(asgi, cookie) as client:
        for method, path in VARIANTS:
            resp = await client.request(
                method, path, headers={"sec-fetch-site": "same-origin", "origin": BASE}
            )
            assert no_bundle(resp), (user_id, method, path, resp.status_code)
    # Nothing was recorded as an allowed download for anyone but an admin.
    assert not [
        r for r in audit.records if r.tool == "admin:diagnostics" and r.decision == "allowed"
    ]


async def test_session_reader_refusal_is_audited() -> None:
    audit = MemoryAuditSink()
    app, asgi = session_app(audit)
    cookie = await app.start_session({"idp": "ha", "sub": "u-reader", "username": "u-reader"})
    async with client_for(asgi, cookie) as client:
        resp = await client.get(f"{PREFIX}/diagnostics")
    assert no_bundle(resp)
    denied = [r for r in audit.records if r.tool == "admin:diagnostics"]
    assert denied
    assert all(r.decision == "denied" for r in denied)


async def test_session_forged_cookie_gets_no_bundle() -> None:
    _, asgi = session_app(MemoryAuditSink())
    for cookie in ("adm_forged", "eyJzaWQiOiJhZG1feCJ9.forged.sig"):
        async with client_for(asgi, cookie) as client:
            resp = await client.get(f"{PREFIX}/diagnostics")
        assert resp.status_code in {302, 303}
        assert resp.headers["location"].endswith("/login")


async def test_session_admin_positive_control() -> None:
    """The same setup lets an admin through, so the refusals above are the role."""
    audit = MemoryAuditSink()
    app, asgi = session_app(audit)
    cookie = await app.start_session({"idp": "ha", "sub": "u-admin", "username": "u-admin"})
    async with client_for(asgi, cookie) as client:
        resp = await client.get(f"{PREFIX}/diagnostics")
    assert resp.status_code == 200
    assert resp.json()["format"] == diagnostics.FORMAT
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["content-disposition"].startswith("attachment;")
    assert resp.headers["x-frame-options"] == "DENY"
    allowed = [r for r in audit.records if r.tool == "admin:diagnostics"]
    assert [r.decision for r in allowed] == ["allowed"]
    assert allowed[0].subject == "u-admin"


# ---- T3: the add-on behind Ingress ----------------------------------------------------

INGRESS_ADMIN = {
    "x-ingress-path": INGRESS_PATH,
    "x-remote-user-id": "u-admin",
    "x-remote-user-name": "admin",
    "x-remote-user-groups": "system-admin",
}
INGRESS_READER = {
    **INGRESS_ADMIN,
    "x-remote-user-id": "u-reader",
    "x-remote-user-groups": "system-users",
}


def ingress_app(proxy: str = PROXY) -> Any:
    access = MemoryAccessStore()
    access.ha_user_seen("u-reader", "reader", False)
    access.set_ha_user_role("u-reader", READER, "neg")
    app = AdminApp(
        AdminSettings(auth_mode="ingress", access_mode="local", ingress_proxy=proxy),
        data=None,
        audit=MemoryAuditSink(),
        tokens=MemoryTokenStore(),
        access=access,
    )
    app.ha = Resolver(None, None)  # type: ignore[assignment]
    return app.build()


@pytest.mark.parametrize(
    ("case", "headers", "proxy"),
    [
        ("Reader", INGRESS_READER, PROXY),
        ("user without a role", {**INGRESS_READER, "x-remote-user-id": "u-norole"}, PROXY),
        ("no user id", {k: v for k, v in INGRESS_ADMIN.items() if k != "x-remote-user-id"}, PROXY),
        ("no headers", {}, PROXY),
        ("admin headers, not from the Supervisor", INGRESS_ADMIN, "172.30.32.2"),
        ("forged Ingress path", {**INGRESS_ADMIN, "x-ingress-path": "/admin"}, PROXY),
    ],
)
async def test_ingress_refusals(case: str, headers: dict[str, str], proxy: str) -> None:
    async with client_for(ingress_app(proxy), base="http://addon") as client:
        for path in ("/diagnostics", "/diagnostics/", "//diagnostics"):
            resp = await client.get(path, headers=headers)
            assert no_bundle(resp), (case, path, resp.status_code)


async def test_ingress_admin_positive_control() -> None:
    async with client_for(ingress_app(), base="http://addon") as client:
        resp = await client.get("/diagnostics", headers=INGRESS_ADMIN)
    assert resp.status_code == 200
    assert resp.json()["version"]["install"] == "addon"


# ---- T2: what is never in the bundle ---------------------------------------------------


@pytest.fixture
def env_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in ENV_SECRETS.items():
        monkeypatch.setenv(key, value)


async def test_unreachable_ha_with_credentials_in_url(env_secrets: None) -> None:
    """Connection refused, user and password in the URL: only the class and a fixed
    sentence, never the URL, port, user, password or token."""
    port = free_port()
    url = f"http://{HA_USER}:{HA_PASS}@127.0.0.1:{port}"
    bundle = await diagnostics.collect(app_with(url))
    ha = bundle["home_assistant"]
    assert ha["address"] == "loopback"
    assert ha["reachable"] is False
    sentences = {s for _, s in status._EXPLANATIONS} | {
        "Home Assistant cannot be reached at this address."
    }
    assert ha["error"] in sentences
    assert ha["error_type"].isidentifier()
    assert_clean(json.dumps(bundle, default=str), (str(port), "127.0.0.1"))


async def test_ha_rejecting_the_token_echoes_nothing(fake_ha: dict[str, Any]) -> None:
    fake_ha["mode"] = "invalid"
    bundle = await diagnostics.collect(app_with(fake_ha["url"]))
    ha = bundle["home_assistant"]
    assert ha["error_type"] == "HAAuthError"
    assert ha["reachable"] is False
    assert_clean(json.dumps(bundle, default=str))


async def test_reachable_ha_gives_only_counts(fake_ha: dict[str, Any]) -> None:
    bundle = await diagnostics.collect(app_with(fake_ha["url"]))
    ha = bundle["home_assistant"]
    assert ha["reachable"] is True
    assert (ha["areas"], ha["devices"], ha["entities"]) == (1, 1, 2)
    assert_clean(json.dumps(bundle, default=str), (*PRIVATE_NAMES, "neg189_bed", "dev1"))


async def test_lake_with_people_and_entities(
    data: DataAccess, env_secrets: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lake with person.jana, rooms and states: sizes and counts only."""

    async def down(url: str | None, token: str | None) -> dict[str, Any]:
        return {"configured": True, "ok": False, "error": "x", "error_type": "OSError"}

    monkeypatch.setattr(status, "ha_status", down)
    bundle = await diagnostics.collect(app_with("http://10.9.8.7:8123", data=data))
    assert bundle["lake"], "the lake section is filled (positive control)"
    text = json.dumps(bundle, default=str)
    assert_clean(text, (*PRIVATE_NAMES, "10.9.8.7", "home", "away"))


async def test_tokens_only_counts_of_active_ones() -> None:
    tokens = MemoryTokenStore()
    issued = [
        tokens.issue(
            owner="neg189-owner",
            description="neg189 phone of Jana",
            role=READER,
            created_by="neg189-creator",
            expires_at=None,
        ),
        tokens.issue(
            owner="neg189-owner2",
            description="neg189 laptop",
            role=ADMIN,
            created_by="neg189-creator",
            expires_at=None,
        ),
        tokens.issue(
            owner="neg189-old",
            description="expired",
            role=READER,
            created_by="neg189-creator",
            expires_at=datetime.now(UTC) - timedelta(days=1),
        ),
    ]
    bundle = await diagnostics.collect(app_with(None, tokens=tokens))
    assert bundle["tokens"] == {"active_by_role": {ADMIN: 1, READER: 1}}
    text = json.dumps(bundle, default=str)
    for value in ("neg189-owner", "neg189 phone", "neg189-creator", "neg189 laptop"):
        assert value not in text
    for info, plaintext in issued:
        assert plaintext not in text
        assert info.id not in text


async def _collect_all(fake_ha: dict[str, Any]) -> None:
    for mode in ("invalid", "ok"):
        fake_ha["mode"] = mode
        await diagnostics.collect(app_with(fake_ha["url"]))
    await diagnostics.collect(app_with(f"http://{HA_USER}:{HA_PASS}@127.0.0.1:{free_port()}"))


def _client_side(caplog: pytest.LogCaptureFixture) -> str:
    """Log lines of xomtra and its libraries, not of the fake HA server in this test."""
    return "\n".join(
        r.getMessage() for r in caplog.records if not r.name.startswith("websockets.server")
    )


async def test_collect_logs_no_secret(
    fake_ha: dict[str, Any], env_secrets: None, caplog: pytest.LogCaptureFixture
) -> None:
    """ADR 114 T2: no planted secret in the logs written while the bundle is made
    (default level INFO)."""
    caplog.set_level(logging.INFO)
    await _collect_all(fake_ha)
    assert_clean(_client_side(caplog))


# N189-2 (low, pre-existing, not from #189): with XOMTRA_LOG_LEVEL=DEBUG the websockets
# client logs every frame, the auth frame included. It shortens long frames in the
# middle, so the start of the token and its last characters (the end of the JWT
# signature) end up in the log the user is asked to share.
@pytest.mark.xfail(strict=True, reason="N189-2: websockets DEBUG logs the auth frame")
async def test_collect_logs_no_token_part_at_debug(
    fake_ha: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    await _collect_all(fake_ha)
    text = _client_side(caplog)
    assert HA_TOKEN[-12:] not in text
    assert HA_TOKEN[:12] not in text


# ---- check(): the allowlist guard ------------------------------------------------------


@pytest.mark.parametrize(
    "bundle",
    [
        {"secret": 1},
        {"format": 1, "home_assistant": {"token": HA_TOKEN}},
        {"format": 1, "lake": {"entities": ["person.jana"]}},
        {"format": 1, "environment": {"ha_url": "http://h"}},
        {"format": 1, "version": {"env": {"XOMTRA_S3_SECRET_KEY": "x"}}},
        {"format": 1, "config": {"secrets": {}}},
        {"format": 1, "config": {"analysis": {"x_token": "a"}}},
        {"format": 1, "config": {"retention": {"states_retention_days": [1]}}},
        {"format": 1, "tokens": {"list": []}},
        {"format": 1, "tokens": {"active_by_role": {READER: 1.5}}},
    ],
)
def test_check_refuses(bundle: dict[str, Any]) -> None:
    with pytest.raises(BundleError):
        check(bundle)


# N189-1 (low): check() compares keys only. A section that is not a dict, a nested
# structure inside a section and the names in tokens.active_by_role pass unchecked, so a
# future change that puts e.g. the HA detail (URL, token) under an allowed key is not
# refused at run time. Only the content tests catch it.
@pytest.mark.xfail(strict=True, reason="N189-1: check() does not constrain values")
@pytest.mark.parametrize(
    "bundle",
    [
        pytest.param(
            {"format": 1, "home_assistant": f"http://h:8123 {HA_TOKEN}"}, id="section-str"
        ),
        pytest.param({"format": 1, "lake": [{"entity_id": "person.jana"}]}, id="section-list"),
        pytest.param(
            {"format": 1, "home_assistant": {"version": {"url": "http://192.168.1.5"}}},
            id="nested-dict",
        ),
        pytest.param(
            {"format": 1, "home_assistant": {"error": f"ConnectionRefused: http://h {HA_TOKEN}"}},
            id="detail-under-error",
        ),
        pytest.param(
            {"format": 1, "tokens": {"active_by_role": {"jana@example.org": 1}}}, id="role-name"
        ),
    ],
)
def test_check_refuses_values_outside_the_allowlist(bundle: dict[str, Any]) -> None:
    with pytest.raises(BundleError):
        check(bundle)


@pytest.mark.xfail(strict=True, reason="N189-1: values from HA reach the bundle unchecked")
async def test_value_sent_by_the_ha_address_is_not_copied(fake_ha: dict[str, Any]) -> None:
    """Whoever answers at the HA address decides home_assistant.version verbatim."""
    fake_ha["version"] = {"injected": "http://192.168.1.5/neg189"}
    bundle = await diagnostics.collect(app_with(fake_ha["url"]))
    assert "neg189" not in json.dumps(bundle, default=str)


# ---- no bundle without an audit record --------------------------------------------------


class FailingAudit(MemoryAuditSink):
    async def write(self, record: AuditRecord) -> None:
        raise AuditError("down")


class CountingCollect:
    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, app: AdminApp) -> dict[str, Any]:
        self.calls += 1
        return {"format": 1}


async def test_gui_does_not_even_collect_without_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = CountingCollect()
    monkeypatch.setattr(diagnostics, "collect", spy)
    app = app_with(None, audit=FailingAudit())
    async with client_for(app.build()) as client:
        resp = await client.get(f"{PREFIX}/diagnostics")
    assert resp.status_code == 503
    assert spy.calls == 0


async def test_reader_refused_also_when_audit_is_down() -> None:
    """A failing audit must not turn the refusal into a pass (fail-closed both ways)."""
    # start_session does not write to the audit, so a session exists.
    app, asgi = session_app(FailingAudit())
    cookie = await app.start_session({"idp": "ha", "sub": "u-reader", "username": "u-reader"})
    async with client_for(asgi, cookie) as client:
        resp = await client.get(f"{PREFIX}/diagnostics")
    assert no_bundle(resp)


# ---- CLI: xomtra-admin diagnostics ------------------------------------------------------


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch, env_secrets: None) -> list[AuditRecord]:
    """The CLI with planted settings, no lake and an in-memory audit."""
    records: list[AuditRecord] = []

    class Sink(MemoryAuditSink):
        async def write(self, record: AuditRecord) -> None:
            records.append(record)

    monkeypatch.setattr(cli, "_audit", lambda s: Sink())
    monkeypatch.setattr(cli, "_data", lambda s: None)

    async def down(url: str | None, token: str | None) -> dict[str, Any]:
        return {
            "configured": True,
            "ok": False,
            "error": "Home Assistant cannot be reached at this address.",
            "error_type": "ConnectionRefusedError",
            "detail": f"ConnectionRefusedError: {url} {token}",
        }

    monkeypatch.setattr(status, "ha_status", down)
    return records


def test_cli_prints_clean_bundle_and_audits(
    cli_env: list[AuditRecord], capsys: pytest.CaptureFixture[str]
) -> None:
    code = cli.print_diagnostics(settings(ha_url=f"http://{HA_USER}:{HA_PASS}@10.20.30.40:8123"))
    out, err = capsys.readouterr()
    assert code == 0
    bundle = json.loads(out)
    check(bundle)
    assert bundle["home_assistant"]["address"] == "private"
    assert_clean(out + err, ("10.20.30.40",))
    assert [(r.tool, r.client_id, r.decision) for r in cli_env] == [
        ("admin:diagnostics", "cli", "allowed")
    ]


def test_cli_no_bundle_without_audit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "_audit", lambda s: FailingAudit())
    monkeypatch.setattr(cli, "_data", lambda s: None)
    spy = CountingCollect()
    monkeypatch.setattr(diagnostics, "collect", spy)
    code = cli.print_diagnostics(settings())
    out, err = capsys.readouterr()
    assert code == 1
    assert out == ""
    assert spy.calls == 0
    assert "audit" in err.lower()


@pytest.mark.parametrize(
    "argv",
    [
        ["diagnostics", "--all"],
        ["diagnostics", "extra"],
        ["--diagnostics"],
        ["Diagnostics"],
        ["diagnostics", "--force"],
    ],
)
def test_cli_other_arguments_print_usage_only(
    argv: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    spy = CountingCollect()
    monkeypatch.setattr(diagnostics, "collect", spy)
    monkeypatch.setattr(cli, "print_diagnostics", lambda s: pytest.fail("bundle printed"))
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert "usage" in str(exc.value.code)
    assert spy.calls == 0
    assert capsys.readouterr().out == ""


def test_cli_runs_the_same_collect_as_the_gui(
    cli_env: list[AuditRecord],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One code path (ADR 114 point 6): the CLI prints what diagnostics.collect returns,
    after the audit record."""
    spy = CountingCollect()
    monkeypatch.setattr(diagnostics, "collect", spy)
    assert cli.print_diagnostics(settings()) == 0
    assert spy.calls == 1
    assert json.loads(capsys.readouterr().out) == {"format": 1}
    assert len(cli_env) == 1
