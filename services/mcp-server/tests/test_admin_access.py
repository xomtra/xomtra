"""Admin GUI: sign-in with Home Assistant (ADR 053), personal tokens and the Claude
Desktop extension download (ADR 056/059)."""

import io
import json
import zipfile
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest
from pydantic import SecretStr

from xomtra_mcp.admin.app import SESSION_COOKIE, AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.ha_auth import HomeAssistantLogin
from xomtra_mcp.tokens import MemoryTokenStore, token_hash
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA, running_fake_ha

BASE = "https://xomtra.lan"
#: auth/current_user of a user with an authenticator app (XOMTRA_HA_REQUIRE_MFA, ADR 115)
TWO_FACTOR = {"mfa_modules": [{"id": "totp", "name": "Authenticator app", "enabled": True}]}


class FakeHAHttp:
    """/auth/token and /auth/revoke of Home Assistant."""

    def __init__(self) -> None:
        self.revoked: list[str] = []
        self.client_ids: list[str] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if request.url.path == "/auth/token":
            self.client_ids.append(form["client_id"])
            if form.get("code") != "good":
                return httpx2.Response(400, json={"error": "invalid_request"})
            return httpx2.Response(
                200,
                json={
                    "access_token": VALID_TOKEN,
                    "refresh_token": "refresh-1",
                    "expires_in": 1800,
                    "token_type": "Bearer",
                },
            )
        if request.url.path == "/auth/revoke":
            self.revoked.append(form["token"])
            return httpx2.Response(200)
        return httpx2.Response(404)


@pytest.fixture
async def fake_ha() -> AsyncIterator[tuple[FakeHA, str]]:
    async with running_fake_ha() as running:
        yield running


def make_app(
    ha_url: str, http: FakeHAHttp, **kwargs: Any
) -> tuple[Any, MemoryAuditSink, MemoryTokenStore]:
    access = kwargs.pop("access", None)
    settings = AdminSettings(
        auth_mode="ha",
        access_mode=kwargs.pop("access_mode", "local"),
        base_url=BASE,  # type: ignore[arg-type]
        ha_url=ha_url,
        ha_auth_url="https://ha.example.org",
        admin_session_key=SecretStr("s" * 40),
        **kwargs,
    )
    login = HomeAssistantLogin(
        ha_url=ha_url,
        ha_auth_url="https://ha.example.org",
        client_id=settings.client_id,
        redirect_uri=settings.redirect_uri,
        http=httpx2.AsyncClient(transport=httpx2.MockTransport(http.handler)),
    )
    audit, store = MemoryAuditSink(), MemoryTokenStore()
    app = AdminApp(
        settings, data=None, audit=audit, ha_login=login, tokens=store, access=access
    ).build()
    return app, audit, store


def client_for(app: Any) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE)


async def sign_in(client: httpx2.AsyncClient, code: str = "good") -> httpx2.Response:
    start = await client.get("/admin/login")
    assert start.status_code == 303
    location = urlparse(start.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == (
        "https://ha.example.org/auth/authorize"
    )
    query = parse_qs(location.query)
    assert query["client_id"] == [f"{BASE}/"]
    assert query["redirect_uri"] == [f"{BASE}/admin/auth/callback"]
    return await client.get(
        "/admin/auth/callback", params={"code": code, "state": query["state"][0]}
    )


async def test_ha_admin_signs_in_and_ha_token_is_revoked(fake_ha: tuple[FakeHA, str]) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = {"id": "u1", "name": "Jana", "is_admin": True, **TWO_FACTOR}
    http = FakeHAHttp()
    app, audit, _ = make_app(url, http)
    async with client_for(app) as client:
        done = await sign_in(client)
        assert done.status_code == 303
        assert SESSION_COOKIE in client.cookies
        page = await client.get("/admin/tokens")
        assert page.status_code == 200
        csp = page.headers["content-security-policy"]
        form_action = next(d for d in csp.split(";") if d.strip().startswith("form-action"))
        assert form_action.split()[1:] == ["'self'", "https://ha.example.org"]
    assert http.revoked == ["refresh-1"]
    assert http.client_ids == [f"{BASE}/"]
    login = next(r for r in audit.records if r.tool == "admin:login")
    assert (login.tool, login.subject, login.idp) == ("admin:login", "u1", "ha")


async def test_non_admin_ha_user_is_refused(fake_ha: tuple[FakeHA, str]) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = {
        "id": "u2",
        "name": "Petr",
        "is_admin": False,
        **TWO_FACTOR,
    }
    http = FakeHAHttp()
    app, audit, _ = make_app(url, http)
    async with client_for(app) as client:
        resp = await sign_in(client)
        assert resp.status_code == 403
        assert SESSION_COOKIE not in client.cookies
    assert http.revoked == ["refresh-1"]  # revoked also when refused
    assert [(r.tool, r.decision) for r in audit.records] == [("admin:login", "denied")]


async def test_ha_code_rejected(fake_ha: tuple[FakeHA, str]) -> None:
    _, url = fake_ha
    app, _, _ = make_app(url, FakeHAHttp())
    async with client_for(app) as client:
        resp = await sign_in(client, code="bad")
    assert resp.status_code == 400
    assert "did not issue a token" in resp.text


async def test_tokens_issue_list_revoke_and_mcpb(fake_ha: tuple[FakeHA, str]) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = {"id": "u1", "name": "Jana", "is_owner": True, **TWO_FACTOR}
    app, audit, store = make_app(url, FakeHAHttp(), mcp_url="https://xomtra.lan/mcp")
    async with client_for(app) as client:
        await sign_in(client)
        origin = {"origin": BASE}
        issued = await client.post(
            "/admin/tokens/issue",
            data={
                "owner": "Petr",
                "description": "Claude Desktop <laptop>",
                "role": "xomtra.Reader",
                "days": "90",
            },
            headers=origin,
        )
        assert issued.status_code == 200
        token = issued.text.split("value='", 1)[1].split("'", 1)[0]
        assert token.startswith("xmt_")
        assert "claude mcp add --transport http xomtra https://xomtra.lan/mcp" in issued.text
        assert "href='/admin/connect/xomtra.mcpb' download" in issued.text
        assert "Download for Claude Desktop" in issued.text
        assert "&lt;laptop&gt;" in issued.text
        assert issued.headers["cache-control"] == "no-store"
        info = store.verify(token_hash(token))
        assert info is not None
        # The token belongs to who issued it (ADR 097 B), limited to Reader.
        assert (info.owner, info.role, info.created_by, info.user_principal) == (
            "Jana",
            "xomtra.Reader",
            "Jana",
            "ha:u1",
        )

        listing = await client.get("/admin/tokens")
        assert info.id in listing.text
        assert token not in listing.text  # never shown again

        cross = await client.post(
            "/admin/tokens/revoke", data={"id": info.id}, headers={"origin": "https://evil.example"}
        )
        assert cross.status_code == 403
        assert store.verify(token_hash(token)) is not None

        bad = await client.post(
            "/admin/tokens/issue",
            data={"owner": "x", "description": "y", "role": "Root", "days": "30"},
            headers=origin,
        )
        assert bad.status_code == 400

        revoked = await client.post("/admin/tokens/revoke", data={"id": info.id}, headers=origin)
        assert revoked.status_code == 303
        assert store.verify(token_hash(token)) is None

        mcpb = await client.get("/admin/connect/xomtra.mcpb")
        assert mcpb.status_code == 200
        with zipfile.ZipFile(io.BytesIO(mcpb.content)) as archive:
            manifest = json.loads(archive.read("manifest.json"))
        assert manifest["user_config"]["url"]["default"] == "https://xomtra.lan/mcp"
        assert (await client.get("/admin/connect")).status_code == 200
    tools = [r.tool for r in audit.records]
    assert "admin:token_issue" in tools
    assert "admin:token_revoke" in tools
    issue = next(r for r in audit.records if r.tool == "admin:token_issue")
    assert token not in json.dumps(issue.arguments)
    assert issue.arguments["id"] == info.id


async def test_tokens_in_the_public_mode_with_ha_sign_in(fake_ha: tuple[FakeHA, str]) -> None:
    """/mcp takes personal tokens from the internet here (ADR 126 O16), so the page lists,
    issues and revokes them, and says that a token works from the internet."""
    fake, url = fake_ha
    fake.results["auth/current_user"] = {"id": "u1", "name": "Jana", "is_admin": True, **TWO_FACTOR}
    app, _, store = make_app(url, FakeHAHttp(), access_mode="public")
    async with client_for(app) as client:
        await sign_in(client)
        page = await client.get("/admin/tokens?via=lan")
        assert "only in the local access mode" not in page.text
        assert "also works from the internet" in page.text
        assert "<th>last address</th>" in page.text  # ADR 126 O16 (PR 4a-3b)
        resp = await client.post(
            "/admin/tokens/issue",
            data={"description": "phone", "role": "xomtra.Reader", "days": "30"},
            headers={"origin": BASE},
        )
        assert resp.status_code == 200, resp.text
        [token] = store.list()
        resp = await client.post(
            "/admin/tokens/revoke", data={"id": token.id}, headers={"origin": BASE}
        )
        assert resp.status_code in (200, 303)
    assert not store.list()[0].active()
    # The guide for clients holds here too: tokens work from the internet (ADR 132).
    async with client_for(app) as client:
        await sign_in(client)
        guide = (await client.get("/admin/connect")).text
        assert "only in the local access mode" not in guide
        assert "Claude Code" in guide


def test_admin_settings_for_ha() -> None:
    with pytest.raises(ValueError, match="XOMTRA_HA_URL"):
        AdminSettings(
            auth_mode="ha",
            base_url=BASE,  # type: ignore[arg-type]
            admin_session_key=SecretStr("s" * 40),
        )
    s = AdminSettings(
        auth_mode="ha",
        base_url=BASE,  # type: ignore[arg-type]
        ha_url="http://ha:8123",
        admin_session_key=SecretStr("s" * 40),
        ha_allowed_users="a, b",  # type: ignore[arg-type]
    )
    assert s.endpoint == f"{BASE}/mcp"
    assert s.client_id == f"{BASE}/"
    assert s.ha_allowed_users == ["a", "b"]


def test_admin_settings_empty_optional_values(monkeypatch: pytest.MonkeyPatch) -> None:
    # compose passes unset variables as empty strings (homelab .env without new keys)
    for key, value in {
        "XOMTRA_AUTH_MODE": "entra",
        "XOMTRA_BASE_URL": BASE,
        "XOMTRA_ADMIN_SESSION_KEY": "s" * 40,
        "XOMTRA_ENTRA_TENANT_ID": "t",
        "XOMTRA_ENTRA_CLIENT_ID": "c",
        "XOMTRA_ENTRA_CLIENT_SECRET": "x",
        "XOMTRA_MCP_URL": "",
        "XOMTRA_HA_AUTH_URL": "",
        "XOMTRA_HA_ALLOWED_USERS": "",
        "XOMTRA_ACCESS_MODE": "public",
    }.items():
        monkeypatch.setenv(key, value)
    s = AdminSettings()
    assert s.mcp_url is None
    assert s.ha_auth_url is None
    assert s.ha_allowed_users == []


# ---- access of the Claude connector (ADR 081) ------------------------------------------


async def test_access_page_roles_and_disconnect(fake_ha: tuple[FakeHA, str]) -> None:
    from xomtra_mcp.access import MemoryAccessStore

    fake, url = fake_ha
    fake.results["auth/current_user"] = {"id": "u1", "name": "Jana", "is_admin": True, **TWO_FACTOR}
    access = MemoryAccessStore()
    access.ha_user_seen("u1", "Jana", True)
    access.ha_user_seen("u2", "Petr", False)
    access.session_touch("rt-1", "ha", "u2", "Petr", 180)
    settings = AdminSettings(
        auth_mode="ha",
        access_mode="public",
        base_url=BASE,  # type: ignore[arg-type]
        ha_url=url,
        ha_auth_url="https://ha.example.org",
        admin_session_key=SecretStr("s" * 40),
    )
    http = FakeHAHttp()
    login = HomeAssistantLogin(
        ha_url=url,
        ha_auth_url="https://ha.example.org",
        client_id=settings.client_id,
        redirect_uri=settings.redirect_uri,
        http=httpx2.AsyncClient(transport=httpx2.MockTransport(http.handler)),
    )
    audit = MemoryAuditSink()
    app = AdminApp(settings, data=None, audit=audit, ha_login=login, access=access).build()
    origin = {"origin": BASE, "sec-fetch-site": "same-origin"}
    async with client_for(app) as client:
        await sign_in(client)
        old = await client.get("/admin/access")
        assert old.status_code == 301
        assert old.headers["location"] == "/admin/users"
        page = await client.get("/admin/users")
        assert page.status_code == 200
        assert 'href="/admin/users"' in page.text  # in the menu in the public mode
        assert "Home Assistant administrator" in page.text
        assert "Petr" in page.text
        assert "<h2>Connected assistants</h2>" not in page.text  # on MCP tokens now
        tokens = await client.get("/admin/tokens")
        assert "<h2>Connected assistants</h2>" in tokens.text
        assert "/admin/access/disconnect" in tokens.text
        cross = await client.post(
            "/admin/access/role",
            data={"id": "u2", "role": "xomtra.Reader"},
            headers={"origin": "https://evil.example"},
        )
        assert cross.status_code == 403
        bad = await client.post(
            "/admin/access/role", data={"id": "u2", "role": "xomtra.Admin"}, headers=origin
        )
        assert bad.status_code == 400
        ok = await client.post(
            "/admin/access/role", data={"id": "u2", "role": "xomtra.Reader"}, headers=origin
        )
        assert ok.status_code == 303
        assert access.users["u2"].role == "xomtra.Reader"
        gone = await client.post("/admin/access/disconnect", data={"id": "rt-1"}, headers=origin)
        assert gone.status_code == 303
        assert access.rows["rt-1"].revoked_by == "ha:u1"  # the principal, not the name (N-047)
        tokens = await client.get("/admin/tokens")
        assert "disconnected" in tokens.text
    tools = [r.tool for r in audit.records]
    assert "admin:access_role" in tools
    assert "admin:access_disconnect" in tools


async def test_access_page_in_the_local_mode(fake_ha: tuple[FakeHA, str]) -> None:
    """Users and their roles also with personal tokens (ADR 097 B), no connectors."""
    fake, url = fake_ha
    fake.results["auth/current_user"] = {"id": "u1", "name": "Jana", "is_admin": True, **TWO_FACTOR}
    app, _, _ = make_app(url, FakeHAHttp())  # local access mode
    async with client_for(app) as client:
        await sign_in(client)
        page = await client.get("/admin/users")
        assert page.status_code == 200
        assert "Home Assistant users" in page.text
        assert "Jana" in page.text  # recorded at the sign-in
        assert "does not see the users of Home Assistant" in page.text  # N1.1
        tokens = await client.get("/admin/tokens")
        assert "<h2>Connected assistants</h2>" not in tokens.text  # local mode: personal tokens
        assert "/admin/users" in tokens.text  # in the menu


async def test_reader_has_own_tokens_with_their_role(fake_ha: tuple[FakeHA, str]) -> None:  # noqa: PLR0915
    """ADR 097 B: a token has the role of its user; users see and revoke only theirs;
    Disconnect everywhere ends the user's sessions at once."""
    from xomtra_mcp.access import MemoryAccessStore

    fake, url = fake_ha
    access = MemoryAccessStore()
    settings = AdminSettings(
        auth_mode="ha",
        access_mode="local",
        base_url=BASE,  # type: ignore[arg-type]
        ha_url=url,
        ha_auth_url="https://ha.example.org",
        admin_session_key=SecretStr("s" * 40),
    )

    def login() -> HomeAssistantLogin:
        return HomeAssistantLogin(
            ha_url=url,
            ha_auth_url="https://ha.example.org",
            client_id=settings.client_id,
            redirect_uri=settings.redirect_uri,
            http=httpx2.AsyncClient(transport=httpx2.MockTransport(FakeHAHttp().handler)),
        )

    audit = MemoryAuditSink()
    store = MemoryTokenStore(role_of=access.principal_role)
    app = AdminApp(
        settings, data=None, audit=audit, ha_login=login(), tokens=store, access=access
    ).build()
    origin = {"origin": BASE}
    async with client_for(app) as admin, client_for(app) as petr:
        fake.results["auth/current_user"] = {
            "id": "u1",
            "name": "Jana",
            "is_admin": True,
            **TWO_FACTOR,
        }
        await sign_in(admin)
        fake.results["auth/current_user"] = {
            "id": "u2",
            "name": "Petr",
            "is_admin": False,
            **TWO_FACTOR,
        }
        refused = await sign_in(petr)
        assert refused.status_code == 403  # waits for a role, but is on the list now
        assert "no access to xomtra yet" in refused.text
        role = await admin.post(
            "/admin/access/role", data={"id": "u2", "role": "xomtra.Reader"}, headers=origin
        )
        assert role.status_code == 303
        done = await sign_in(petr)
        assert done.headers["location"] == "/admin/tokens"

        mine = await petr.post(
            "/admin/tokens/issue",
            data={"description": "tablet", "role": "xomtra.Admin", "days": "30"},
            headers=origin,
        )
        assert mine.status_code == 200
        petr_token = mine.text.split("value='", 1)[1].split("'", 1)[0]
        info = store.verify(token_hash(petr_token))
        assert info is not None
        # A Reader cannot issue more than their role.
        assert (info.role, info.effective_role, info.user_principal) == (
            "xomtra.Reader",
            "xomtra.Reader",
            "ha:u2",
        )
        theirs = await admin.post(
            "/admin/tokens/issue",
            data={"description": "laptop", "role": "xomtra.Admin", "days": "30"},
            headers=origin,
        )
        jana_token = theirs.text.split("value='", 1)[1].split("'", 1)[0]
        jana = store.verify(token_hash(jana_token))
        assert jana is not None
        assert jana.effective_role == "xomtra.Admin"

        listing = await petr.get("/admin/tokens")
        assert info.id in listing.text
        assert jana.id not in listing.text
        assert "/admin/access" not in listing.text  # the menu has only the tokens
        nope = await petr.post("/admin/tokens/revoke", data={"id": jana.id}, headers=origin)
        assert nope.status_code == 303
        assert store.verify(token_hash(jana_token)) is not None
        assert (await petr.get("/admin/access")).status_code == 403
        assert (await admin.get("/admin/tokens")).text.count("<tr>") >= 3  # admin: all

        # The role of a token follows its user.
        await admin.post("/admin/access/role", data={"id": "u2", "role": ""}, headers=origin)
        gone = store.verify(token_hash(petr_token))
        assert gone is not None
        assert gone.effective_role is None
        await admin.post(
            "/admin/access/role", data={"id": "u2", "role": "xomtra.Reader"}, headers=origin
        )
        assert (await petr.get("/admin/tokens")).status_code == 200
        ended = await admin.post(
            "/admin/access/disconnect-user", data={"subject": "u2"}, headers=origin
        )
        assert ended.status_code == 303
        assert (await petr.get("/admin/tokens")).status_code == 303  # signed out
        out = await admin.post("/admin/logout", headers=origin)
        assert out.status_code == 303
        assert (await admin.get("/admin/tokens")).status_code == 303
    tools = [(r.tool, r.decision) for r in audit.records]
    assert ("admin:access", "denied") in tools
    assert ("admin:access_disconnect_user", "allowed") in tools


PEM = b"-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"


@pytest.fixture
async def ca_server() -> AsyncIterator[tuple[str, dict[str, bytes]]]:
    """Caddy's internal listener with the local CA's root certificate."""
    import asyncio

    served = {"body": PEM}

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        body = served["body"]
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(body) + body
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        yield f"http://127.0.0.1:{port}/xomtra-ca.crt", served


async def test_desktop_extension_carries_the_local_ca(
    fake_ha: tuple[FakeHA, str], ca_server: tuple[str, dict[str, bytes]]
) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = {"id": "u1", "name": "Jana", "is_admin": True, **TWO_FACTOR}
    ca_url, served = ca_server
    app, _, _ = make_app(url, FakeHAHttp(), local_ca_url=ca_url)
    async with client_for(app) as client:
        await sign_in(client)
        connect = await client.get("/admin/connect")
        assert "Download for Claude Desktop" in connect.text
        assert "trusts only this certificate" in connect.text
        mcpb = await client.get("/admin/connect/xomtra.mcpb")
        with zipfile.ZipFile(io.BytesIO(mcpb.content)) as archive:
            assert archive.read("server/xomtra-ca.crt") == PEM
        # Anything else than a certificate is left out, the download still works.
        served["body"] = b"<html>not a certificate</html>"
        mcpb = await client.get("/admin/connect/xomtra.mcpb")
        assert mcpb.status_code == 200
        with zipfile.ZipFile(io.BytesIO(mcpb.content)) as archive:
            assert "server/xomtra-ca.crt" not in archive.namelist()


async def test_desktop_extension_without_a_reachable_ca(fake_ha: tuple[FakeHA, str]) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = {"id": "u1", "name": "Jana", "is_admin": True, **TWO_FACTOR}
    app, _, _ = make_app(url, FakeHAHttp(), local_ca_url="http://127.0.0.1:9/xomtra-ca.crt")
    async with client_for(app) as client:
        await sign_in(client)
        mcpb = await client.get("/admin/connect/xomtra.mcpb")
        assert mcpb.status_code == 200
        with zipfile.ZipFile(io.BytesIO(mcpb.content)) as archive:
            assert "server/xomtra-ca.crt" not in archive.namelist()
    # Without the setting (public mode, add-on) the page keeps the manual step.
    app, _, _ = make_app(url, FakeHAHttp())
    async with client_for(app) as client:
        await sign_in(client)
        connect = await client.get("/admin/connect")
        assert "Certificate of the server" in connect.text


async def test_admin_records_ha_user_directory(fake_ha: tuple[FakeHA, str]) -> None:
    """ADR 098: the admin GUI, not the MCP server, lists HA's users for the sessions."""
    from xomtra_mcp.access import MemoryAccessStore

    fake, url = fake_ha
    fake.results["config/auth/list"] = [
        {"id": "u1", "name": "Jana", "is_active": True, "group_ids": ["system-admin"]},
        {"id": "u2", "name": "Petr", "is_active": False, "group_ids": ["system-users"]},
    ]
    access = MemoryAccessStore()
    access.ha_user_seen("u1", "Jana", False)
    access.ha_user_seen("u2", "Petr", False)
    access.ha_user_seen("u3", "Eva", False)  # removed from HA since
    settings = AdminSettings(
        auth_mode="ingress",
        access_mode="local",
        base_url=BASE,  # type: ignore[arg-type]
        ha_url=url,
        ha_token=SecretStr(VALID_TOKEN),
        admin_session_key=SecretStr("s" * 40),
    )
    admin = AdminApp(settings, data=None, audit=MemoryAuditSink(), access=access)
    assert admin.syncs_directory()
    assert await admin.sync_directory() == 3
    users = {u.ha_user_id: u for u in access.ha_users()}
    assert users["u1"].is_active
    assert users["u1"].is_admin
    assert not users["u2"].is_active
    assert not users["u3"].is_active
    # No directory (token without admin rights, or HA unreachable): nothing changes.
    fake.results["config/auth/list"] = None
    assert await admin.sync_directory() is None
    assert users["u1"].is_active
    # A sign-in proves the user active again.
    access.ha_user_seen("u3", "Eva", False)
    assert {u.ha_user_id: u for u in access.ha_users()}["u3"].is_active
    # With the HA sign-in the data account is no administrator (ADR 126 D): it asks for
    # nothing, the list comes from the sign-ins of HA's administrators.
    fake.received.clear()
    signin = AdminApp(settings.model_copy(update={"auth_mode": "ha"}), data=None, access=access)
    assert signin.syncs_directory()  # tokens follow HA's users too (ADR 097 B)
    assert await signin.sync_directory() is None
    assert fake.received == []


async def test_users_page_counts_the_directory_like_the_sessions(
    fake_ha: tuple[FakeHA, str],
) -> None:
    """ADR 098 O1: the page says xomtra sees HA's users only while the connector sessions
    count the directory (listed within DIRECTORY_FRESH); otherwise it asks to disconnect."""
    from datetime import UTC, datetime, timedelta

    from xomtra_mcp.access import DIRECTORY_FRESH, DirectoryEntry, MemoryAccessStore

    _, url = fake_ha
    access = MemoryAccessStore()
    settings = AdminSettings(
        auth_mode="ha",
        access_mode="local",
        base_url=BASE,  # type: ignore[arg-type]
        ha_url=url,
        ha_auth_url="https://ha.example.org",
        admin_session_key=SecretStr("s" * 40),
    )
    login = HomeAssistantLogin(
        ha_url=url,
        ha_auth_url="https://ha.example.org",
        client_id=settings.client_id,
        redirect_uri=settings.redirect_uri,
        http=httpx2.AsyncClient(transport=httpx2.MockTransport(FakeHAHttp().handler)),
    )
    admin = AdminApp(
        settings,
        data=None,
        audit=MemoryAuditSink(),
        ha_login=login,
        tokens=MemoryTokenStore(),
        access=access,
    )
    access.ha_user_seen("u1", "Jana", True)
    assert "does not see the users" in await admin._ha_users_section()
    access.ha_directory_sync([DirectoryEntry("u1", True, True)])
    assert "whenever an administrator of Home Assistant signs in" in await admin._ha_users_section()
    # The admin token lost its rights a day ago: the sessions are short again, so is the page.
    stale = datetime.now(UTC) - DIRECTORY_FRESH - timedelta(seconds=1)
    access.users["u1"].directory_at = stale
    assert "does not see the users" in await admin._ha_users_section()


async def test_admin_sign_in_lists_ha_users_with_own_token(fake_ha: tuple[FakeHA, str]) -> None:
    """ADR 126 D: the data account is no administrator, so an HA administrator's sign-in
    lists HA's users once with the administrator's token, before it is revoked."""
    from xomtra_mcp.access import MemoryAccessStore

    fake, url = fake_ha
    fake.results["auth/current_user"] = {"id": "u1", "name": "Jana", "is_admin": True, **TWO_FACTOR}
    events: list[str] = []
    listing = [
        {"id": "u1", "name": "Jana", "is_active": True, "group_ids": ["system-admin"]},
        {"id": "u2", "name": "Petr", "is_active": False, "group_ids": ["system-users"]},
    ]
    fake.handlers["config/auth/list"] = lambda msg: events.append("list") or listing

    class Recording(FakeHAHttp):
        def handler(self, request: httpx2.Request) -> httpx2.Response:
            if request.url.path == "/auth/revoke":
                events.append("revoke")
            return super().handler(request)

    access = MemoryAccessStore()
    access.ha_user_seen("u2", "Petr", False)
    http = Recording()
    app, audit, _ = make_app(url, http, access=access)
    async with client_for(app) as client:
        assert (await sign_in(client)).status_code == 303
    refreshed = [r for r in audit.records if r.tool == "admin:ha_directory"]
    assert [r.arguments for r in refreshed] == [
        {"source": "sign_in", "listed": 2, "inactive": 1, "admins": 1, "recorded": 1}
    ]
    users = {u.ha_user_id: u for u in access.ha_users()}
    assert users["u2"].directory_at is not None
    assert not users["u2"].is_active
    assert http.revoked == ["refresh-1"]
    assert events == ["list", "revoke"]  # with the admin's token, before it is revoked
    kinds = [m["type"] for m in fake.received]
    assert kinds.index("config/auth/list") > kinds.index("auth/current_user")


async def test_plain_user_sign_in_lists_no_ha_users(fake_ha: tuple[FakeHA, str]) -> None:
    from xomtra_mcp.access import MemoryAccessStore

    fake, url = fake_ha
    fake.results["auth/current_user"] = {"id": "u2", "name": "Petr", **TWO_FACTOR}
    access = MemoryAccessStore()
    app, _, _ = make_app(url, FakeHAHttp(), access=access)
    async with client_for(app) as client:
        await sign_in(client)
    assert "config/auth/list" not in [m["type"] for m in fake.received]


async def test_unrevoked_ha_token_of_a_sign_in_is_audited(fake_ha: tuple[FakeHA, str]) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = {"id": "u1", "name": "Jana", "is_admin": True, **TWO_FACTOR}

    class NoRevoke(FakeHAHttp):
        def handler(self, request: httpx2.Request) -> httpx2.Response:
            if request.url.path == "/auth/revoke":
                return httpx2.Response(500)
            return super().handler(request)

    app, audit, _ = make_app(url, NoRevoke())
    async with client_for(app) as client:
        assert (await sign_in(client)).status_code == 303
    unrevoked = [r for r in audit.records if r.error == "Home Assistant token not revoked"]
    assert [(r.tool, r.subject, r.outcome) for r in unrevoked] == [("admin:login", "u1", "error")]


async def test_overview_and_connection_say_why_an_admin_data_account_is_refused(
    fake_ha: tuple[FakeHA, str],
) -> None:
    """ADR 126 D, release N+1: the pages stay up and show the reason and the way out."""
    fake, url = fake_ha
    for registry in ("floor", "area", "label", "device", "entity"):
        fake.results[f"config/{registry}_registry/list"] = []
    fake.results["auth/current_user"] = {"id": "u1", "name": "Jana", "is_admin": True, **TWO_FACTOR}
    app, _, _ = make_app(url, FakeHAHttp(), ha_token=SecretStr(VALID_TOKEN))
    async with client_for(app) as client:
        await sign_in(client)
        for path in ("/admin/", "/admin/ha"):
            page = await client.get(path)
            assert page.status_code == 200, path
            assert "belongs to an administrator of Home Assistant" in page.text, path
            assert "create a user without administrator rights" in page.text, path
            assert "refused" in page.text, path
        fake.results["auth/current_user"] = {
            "id": "x",
            "name": "xomtra",
            "is_admin": False,
            "is_owner": False,
        }
        page = await client.get("/admin/ha")
        assert "administrator of Home Assistant. xomtra does not" not in page.text
        assert "create a user without administrator rights" not in page.text


async def test_failed_check_of_the_data_account_is_unknown_not_plain(
    fake_ha: tuple[FakeHA, str],
) -> None:
    """Review R2: a check that could not run is reported as unknown, not as "no admin"."""
    from xomtra_mcp.admin import status
    from xomtra_mcp.admin.app import data_account_help

    fake, url = fake_ha
    for registry in ("floor", "area", "label", "device", "entity"):
        fake.results[f"config/{registry}_registry/list"] = []
    fake.errors["auth/current_user"] = ("unknown_error", "boom")
    ha = await status.ha_status(url, VALID_TOKEN)
    assert not ha["ok"]  # fail-closed: not used without a clear answer
    assert ha["data_admin"] is None
    assert "did not say whether" in ha["error"]
    assert data_account_help(ha) == ""  # nothing says the token is an administrator's
    supervisor = {"configured": True, "ok": True}  # the add-on: not checked, no note
    assert data_account_help(supervisor) == ""


async def test_unrevoked_token_of_an_unreadable_user_is_audited(
    fake_ha: tuple[FakeHA, str],
) -> None:
    """Review R3: HA does not say who the user is and the revocation fails too."""
    fake, url = fake_ha
    fake.errors["auth/current_user"] = ("unknown_error", "boom")

    class NoRevoke(FakeHAHttp):
        def handler(self, request: httpx2.Request) -> httpx2.Response:
            if request.url.path == "/auth/revoke":
                return httpx2.Response(500)
            return super().handler(request)

    app, audit, _ = make_app(url, NoRevoke())
    async with client_for(app) as client:
        resp = await sign_in(client)
    assert resp.status_code == 400
    unrevoked = [r for r in audit.records if r.error == "Home Assistant token not revoked"]
    assert [(r.tool, r.subject, r.outcome) for r in unrevoked] == [("admin:login", None, "error")]


async def test_failed_listing_at_admin_sign_in_is_audited(fake_ha: tuple[FakeHA, str]) -> None:
    """Round 2: HA refuses config/auth/list at an admin's sign-in: audited, sign-in goes on."""
    from xomtra_mcp.access import MemoryAccessStore

    fake, url = fake_ha
    fake.results["auth/current_user"] = {"id": "u1", "name": "Jana", "is_admin": True, **TWO_FACTOR}
    fake.errors["config/auth/list"] = ("unauthorized", "Unauthorized")
    app, audit, _ = make_app(url, FakeHAHttp(), access=MemoryAccessStore())
    async with client_for(app) as client:
        assert (await sign_in(client)).status_code == 303
    refreshed = [r for r in audit.records if r.tool == "admin:ha_directory"]
    assert [(r.outcome, r.arguments) for r in refreshed] == [("error", {"source": "sign_in"})]


def test_writers_and_readers_of_the_directory_are_pinned() -> None:
    """The directory (access.ha_user.directory_at) bounds connector sessions (ADR 098 O1)
    and drives the deadlines of ADR 126 C. A new writer or reader must be reviewed: this
    list fails until it is updated. Writers: the add-on's 5-minute listing and the admin sign-in,
    both through AdminApp._record_directory -> access.ha_directory_sync. Readers:
    access.session_ends (MCP sessions) and the page Users."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    found = {}
    for path in sorted([*root.glob("services/*/src/**/*.py"), *root.glob("packages/*/src/**/*")]):
        if path.is_file() and path.suffix in {".py", ".sql"}:
            text = path.read_text(encoding="utf-8")
            count = text.count("ha_directory_sync") + text.count("directory_at")
            if count:
                found[str(path.relative_to(root))] = count
    assert found == {
        "packages/hacore/src/hacore/migrations/audit/0001_baseline.sql": 6,
        "packages/hacore/src/hacore/migrations/audit/0006_connector_user_seen.sql": 1,
        "packages/hacore/src/hacore/migrations/audit/0007_session_without_directory.sql": 3,
        # ADR 126 C (RM-043 PR 2): ha_directory_sync stamps the age of the directory.
        "packages/hacore/src/hacore/migrations/audit/0009_effective_role.sql": 4,
        # RM-043 PR 2b: ha_directory_sync accepts only entries with a string id.
        "packages/hacore/src/hacore/migrations/audit/0010_entra_roles_last_admin.sql": 2,
        "services/mcp-server/src/xomtra_mcp/access.py": 13,
        "services/mcp-server/src/xomtra_mcp/admin/app.py": 3,
        # RM-043 PR 4a-1: access.session_touch reads it for the end of a new session.
        "packages/hacore/src/hacore/migrations/audit/0013_pending_connectors.sql": 2,
    }


async def test_admin_refused_for_two_factor_records_no_directory(
    fake_ha: tuple[FakeHA, str],
) -> None:
    """Round 3 (N261-O1): a sign-in refused by XOMTRA_HA_REQUIRE_MFA writes nothing of
    HA's users to xomtra; the HA token is still revoked."""
    from xomtra_mcp.access import MemoryAccessStore

    fake, url = fake_ha
    fake.results["auth/current_user"] = {"id": "u1", "name": "Jana", "is_admin": True}
    fake.results["config/auth/list"] = [
        {"id": "u2", "name": "Petr", "is_active": False, "group_ids": ["system-users"]},
    ]
    access = MemoryAccessStore()
    access.ha_user_seen("u2", "Petr", False)
    http = FakeHAHttp()
    app, audit, _ = make_app(url, http, access=access, ha_require_mfa=True)
    async with client_for(app) as client:
        assert (await sign_in(client)).status_code == 403
    petr = next(u for u in access.ha_users() if u.ha_user_id == "u2")
    assert petr.is_active
    assert petr.directory_at is None
    assert not [r for r in audit.records if r.tool == "admin:ha_directory"]
    assert http.revoked == ["refresh-1"]


@pytest.mark.parametrize(
    ("mode", "enabled"), [("ha", True), ("entra", True), ("none", True), ("ingress", False)]
)
async def test_only_ingress_turns_the_directory_deadlines_off(mode: str, enabled: bool) -> None:
    """ADR 126 O13, HLD 9 (review of #264): fail-closed for every mode but Ingress; a
    change of the value is audited once."""
    from xomtra_mcp.access import MemoryAccessStore

    access = MemoryAccessStore()
    access.directory_deadlines = not enabled
    audit = MemoryAuditSink()
    web = {"base_url": BASE, "admin_session_key": SecretStr("s" * 40)}
    extra: dict[str, Any] = {
        "ingress": {"ingress_proxy": "172.30.32.2"},
        "ha": {**web, "ha_url": "http://ha.invalid"},
        "entra": {
            **web,
            "entra_tenant_id": "t",
            "entra_client_id": "c",
            "entra_client_secret": SecretStr("x"),
        },
        "none": web,
    }[mode]
    settings = AdminSettings(auth_mode=mode, access_mode="local", **extra)  # type: ignore[arg-type]
    admin = AdminApp(settings, data=None, audit=audit, access=access)
    assert admin.directory_deadlines() is enabled
    await admin._directory_deadlines()
    await admin._directory_deadlines()
    assert access.directory_deadlines is enabled
    changes = [r for r in audit.records if r.tool == "admin:ha_directory_deadlines"]
    assert [r.arguments for r in changes] == [{"enabled": enabled}]


@pytest.mark.parametrize(("days", "warned"), [(4.9, False), (5.1, True), (40, True)])
async def test_directory_age_is_warned_from_day_5(days: float, warned: bool) -> None:
    """ADR 126 O13: the warning comes before the deadlines (7 and 30 days), only with the
    sign-in through HA."""
    from xomtra_mcp.access import AccessStoreError, MemoryAccessStore

    access = MemoryAccessStore()
    access.directory_listed_at = datetime.now(UTC) - timedelta(days=days)
    web = {"base_url": BASE, "admin_session_key": SecretStr("s" * 40)}
    ha = AdminSettings(auth_mode="ha", access_mode="local", ha_url="http://ha.invalid", **web)  # type: ignore[arg-type]
    note = await AdminApp(
        ha, data=None, audit=MemoryAuditSink(), access=access
    )._directory_age_warning()
    assert ("was last read" in note) is warned
    ingress = AdminSettings(auth_mode="ingress", access_mode="local", ingress_proxy="172.30.32.2")
    add_on = AdminApp(ingress, data=None, audit=MemoryAuditSink(), access=access)
    assert await add_on._directory_age_warning() == ""

    class Down(MemoryAccessStore):
        def ha_directory_listed_at(self) -> datetime | None:
            raise AccessStoreError("down")

    # Review of #268: with the database down the page says so instead of nothing.
    down = AdminApp(ha, data=None, audit=MemoryAuditSink(), access=Down())
    assert "could not be read" in await down._directory_age_warning()


@pytest.mark.parametrize(
    "bad",
    [
        {"name": "no id"},
        {"id": 7, "name": "number"},
        {"id": None},
        {"id": ""},
        {"id": "u9", "is_active": "yes"},
        {"id": "u9", "is_owner": 1},
        {"id": "u9", "group_ids": "system-admin"},
        "u9",
    ],
)
async def test_a_malformed_listing_is_ignored_whole(fake_ha: tuple[FakeHA, str], bad: Any) -> None:
    """Review of #268 (M1): one malformed entry and HA's whole reply counts as no
    listing, so it neither renews the directory's age nor deactivates anyone."""
    from xomtra_mcp.ha_auth import list_ha_users

    fake, url = fake_ha
    good = {"id": "u1", "name": "Jana", "is_active": True, "group_ids": ["system-admin"]}
    fake.results["config/auth/list"] = [good, bad]
    assert await list_ha_users(url, VALID_TOKEN) is None
    fake.results["config/auth/list"] = [good]
    assert set(await list_ha_users(url, VALID_TOKEN) or {}) == {"u1"}
