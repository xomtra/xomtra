import asyncio
import socket
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest
from joserfc import jwt
from joserfc.jwk import RSAKey
from pydantic import SecretStr

from xomtra_mcp.access import AccessStoreError, MemoryAccessStore
from xomtra_mcp.admin import bootstrap, status
from xomtra_mcp.admin.app import SESSION_COOKIE, AdminApp, ha_host, lake_size
from xomtra_mcp.admin.bootstrap import MemoryBootstrapStore
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.admin.oidc import EntraOIDC
from xomtra_mcp.admin.session import Signer
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.data import DataAccess
from xomtra_testing.fake_ha import VALID_TOKEN, running_fake_ha
from xomtra_testing.roles import give_role

TENANT = "00000000-0000-0000-0000-000000000001"
CLIENT = "00000000-0000-0000-0000-000000000002"
BASE = "https://mcp.example.org"
KEY = RSAKey.generate_key(2048, parameters={"kid": "k1"})


def test_signer_roundtrip_tamper_expiry() -> None:
    s = Signer("x" * 40, "session")
    token = s.dumps({"a": 1}, 60)
    assert s.loads(token) is not None
    assert s.loads(token)["a"] == 1  # type: ignore[index]
    # Change the last two characters of the MAC to something else; "AA" alone is a no-op
    # when the MAC already ends with it (1 in 4096 runs, main 88fa9c3).
    tampered = token[:-2] + ("AA" if token[-2:] != "AA" else "BB")
    assert tampered != token
    assert s.loads(tampered) is None
    assert Signer("x" * 40, "login").loads(token) is None  # other purpose
    assert s.loads(s.dumps({"a": 1}, 60, now=time.time() - 120)) is None
    assert s.loads("garbage") is None


class FakeEntra:
    """Token and JWKS endpoints of Entra; issues ID tokens with the given roles."""

    def __init__(self) -> None:
        self.roles: list[str] = ["xomtra.Admin"]
        self.nonce = ""
        self.tenant = TENANT

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/discovery/v2.0/keys"):
            return httpx2.Response(200, json={"keys": [KEY.as_dict(private=False)]})
        if request.url.path.endswith("/oauth2/v2.0/token"):
            form = parse_qs(request.content.decode())
            assert form["code_verifier"]
            claims = {
                "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
                "aud": CLIENT,
                "exp": int(time.time()) + 600,
                "iat": int(time.time()),
                "nonce": self.nonce,
                "tid": self.tenant,
                "oid": "user-oid",
                "name": "Admin",
                "preferred_username": "admin@example.org",
                "roles": self.roles,
            }
            token = jwt.encode({"alg": "RS256", "kid": "k1"}, claims, KEY)
            return httpx2.Response(200, json={"id_token": token})
        return httpx2.Response(404)


def settings(**kwargs: Any) -> AdminSettings:
    values: dict[str, Any] = {
        "auth_mode": "entra",
        "base_url": BASE,
        "entra_tenant_id": TENANT,
        "entra_client_id": CLIENT,
        "entra_client_secret": SecretStr("secret"),
        "admin_session_key": SecretStr("s" * 40),
    }
    values.update(kwargs)
    return AdminSettings(**values)


def make_app(
    entra: FakeEntra,
    data: DataAccess | None,
    audit: MemoryAuditSink,
    codes: MemoryBootstrapStore | None = None,
    access: MemoryAccessStore | None = None,
) -> Any:
    s = settings()
    oidc = EntraOIDC(
        tenant_id=TENANT,
        client_id=CLIENT,
        client_secret="secret",
        redirect_uri=s.redirect_uri,
        http=httpx2.AsyncClient(transport=httpx2.MockTransport(entra.handler)),
    )
    if access is None:
        # ADR 126 A2: the app roles give no role; an admin gave this user's role on the
        # page Users before (FakeEntra.roles stands for that role here).
        access = MemoryAccessStore()
        role = next((r for r in ("xomtra.Admin", "xomtra.Reader") if r in entra.roles), None)
        if role is not None:
            who = f"entra:{TENANT}:user-oid"
            access.entra_user_seen(who, "User", "user", None)
            if role != "xomtra.Admin":  # a role is given by an admin (review of #268)
                access.entra_user_seen("entra:t:fixture-admin", "Admin", "admin", None)
                give_role(access, "entra:t:fixture-admin", "xomtra.Admin")
            give_role(access, who, role, "test")
    return AdminApp(s, data=data, audit=audit, oidc=oidc, codes=codes, access=access).build()


async def sign_in(
    client: httpx2.AsyncClient, entra: FakeEntra, bootstrap_code: str | None = None
) -> httpx2.Response:
    params = {"bootstrap": bootstrap_code} if bootstrap_code else {}
    start = await client.get("/admin/login", params=params)
    assert start.status_code == 303
    query = parse_qs(urlparse(start.headers["location"]).query)
    assert query["code_challenge_method"] == ["S256"]
    assert query["redirect_uri"] == [f"{BASE}/admin/auth/callback"]
    entra.nonce = query["nonce"][0]
    return await client.get(
        "/admin/auth/callback", params={"code": "c", "state": query["state"][0]}
    )


def client_for(app: Any) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE)


async def test_admin_sign_in_pages_and_audit(data: DataAccess) -> None:
    entra, audit = FakeEntra(), MemoryAuditSink()
    async with client_for(make_app(entra, data, audit)) as client:
        assert (await client.get("/admin/")).status_code == 303  # not signed in
        assert (await client.get("/admin/auth/check")).status_code == 302
        done = await sign_in(client, entra)
        assert done.status_code == 303
        assert SESSION_COOKIE in client.cookies
        for path, text in [
            ("/admin/", "Data lake size"),
            ("/admin/", "Files awaiting deletion"),
            ("/admin/catalog?q=teplota", "sensor.temp"),
            ("/admin/drift", "Entity changes"),
            ("/admin/retention", "Hourly statistics"),
            ("/admin/audit", "not configured"),
        ]:
            resp = await client.get(path)
            assert resp.status_code == 200, path
            assert text in resp.text, path
            assert "frame-ancestors 'none'" in resp.headers["content-security-policy"]
        check = await client.get("/admin/auth/check")
        assert check.status_code == 200
        assert check.headers["x-xomtra-user"] == "admin@example.org"
        out = await client.post("/admin/logout", headers={"origin": BASE})
        assert out.status_code == 303
        assert (await client.get("/admin/")).status_code == 303
    tools = [r.tool for r in audit.records]
    assert tools[:2] == ["admin:login", "admin:overview"]
    assert audit.records[0].username == "admin@example.org"


async def test_catalog_escapes_input(data: DataAccess) -> None:
    entra, audit = FakeEntra(), MemoryAuditSink()
    async with client_for(make_app(entra, data, audit)) as client:
        await sign_in(client, entra)
        resp = await client.get("/admin/catalog", params={"q": "<script>x</script>"})
    assert "<script>x" not in resp.text
    assert "&lt;script&gt;" in resp.text


async def test_sign_in_without_a_role_is_denied() -> None:
    entra, audit = FakeEntra(), MemoryAuditSink()
    entra.roles = []
    async with client_for(make_app(entra, None, audit)) as client:
        resp = await sign_in(client, entra)
        assert resp.status_code == 403
        assert "no access to xomtra yet" in resp.text
        assert SESSION_COOKIE not in client.cookies
    assert [(r.tool, r.decision) for r in audit.records] == [("admin:login", "denied")]


async def test_reader_sees_only_own_tokens_and_no_settings() -> None:
    """ADR 097 B7: every other role signs in for its own tokens only, checked per route."""
    entra, audit = FakeEntra(), MemoryAuditSink()
    entra.roles = ["xomtra.Reader"]  # make_app gives this role in xomtra (ADR 126 A2)
    async with client_for(make_app(entra, None, audit)) as client:
        done = await sign_in(client, entra)
        assert done.status_code == 303
        assert done.headers["location"].endswith("/admin/tokens")
        home = await client.get("/admin/")
        assert home.status_code == 303
        assert home.headers["location"].endswith("/admin/tokens")
        for path in ("/admin/audit", "/admin/retention", "/admin/analysis", "/admin/access"):
            resp = await client.get(path)
            assert resp.status_code == 403, path
            assert "Retention" not in resp.text  # the menu shows only the tokens
        post = await client.post("/admin/retention", data={"key": "x"}, headers={"origin": BASE})
        assert post.status_code == 403
        assert (await client.get("/admin/auth/check")).status_code == 302  # no Dagster
    denied = [r.tool for r in audit.records if r.decision == "denied"]
    assert "admin:audit" in denied
    assert "admin:retention_setting" in denied


async def test_one_time_code_makes_the_first_admin() -> None:
    """ADR 097 B3 / ADR 098 N4: with Entra ID the first admin comes from a one-time code,
    the role is xomtra's own and the code works once."""
    entra, audit = FakeEntra(), MemoryAuditSink()
    entra.roles = []
    codes, access = MemoryBootstrapStore(), MemoryAccessStore()
    code = codes.issue(bootstrap.ADMIN)
    app = make_app(entra, None, audit, codes=codes, access=access)
    async with client_for(app) as client:
        assert (await sign_in(client, entra, "AAAA-" * 7 + "AAAA")).status_code == 403
        done = await sign_in(client, entra, code)
        assert done.status_code == 303
        assert done.headers["location"].endswith("/admin/")
        users = await client.get("/admin/users")
        assert users.status_code == 200
        assert "Entra ID users" in users.text
        assert "(you)" in users.text
    assert access.principal_role(f"entra:{TENANT}:user-oid") == "xomtra.Admin"
    assert not codes.valid(code, bootstrap.ADMIN)  # used up
    assert "admin:bootstrap" in [r.tool for r in audit.records]
    async with client_for(make_app(entra, None, audit, codes, access)) as client:
        again = await sign_in(client, entra, code)  # same user, code is spent
        assert again.status_code == 303  # still Admin from the database, not the code


async def test_admin_gives_entra_users_their_role() -> None:
    entra, audit = FakeEntra(), MemoryAuditSink()
    access = MemoryAccessStore()
    access.entra_user_seen("entra:t:other", "Eva", "eva@example.org", None)
    access.entra_user_seen(f"entra:{TENANT}:user-oid", "Adam", "adam", None)
    give_role(access, f"entra:{TENANT}:user-oid", "xomtra.Admin", "setup link")
    async with client_for(make_app(entra, None, audit, access=access)) as client:
        await sign_in(client, entra)  # ADR 126 A2: the role from xomtra, not the app role
        origin = {"origin": BASE}
        own = await client.post(
            "/admin/access/role",
            data={"id": f"entra:{TENANT}:user-oid", "role": ""},
            headers=origin,
        )
        assert own.status_code == 400  # not the own role
        done = await client.post(
            "/admin/access/role",
            data={"id": "entra:t:other", "role": "xomtra.Reader"},
            headers=origin,
        )
        assert done.status_code == 303
    assert access.principal_role("entra:t:other") == "xomtra.Reader"


def test_setup_link_issues_the_entra_admin_code(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from xomtra_mcp.admin import __main__ as cli

    codes, access = MemoryBootstrapStore(), MemoryAccessStore()
    s = settings(audit_pg_host="postgres", audit_admin_password=SecretStr("p"))
    monkeypatch.setattr(cli, "PostgresBootstrapStore", lambda dsn: codes)
    monkeypatch.setattr(cli, "PostgresAccessStore", lambda dsn: access)
    monkeypatch.setattr(cli, "_needs_setup", lambda settings: False)
    assert cli.print_setup_link(s) == 0
    code = capsys.readouterr().out.split("/admin/login?bootstrap=", 1)[1].split()[0]
    assert codes.valid(code, bootstrap.ADMIN)
    access.entra_user_seen("entra:t:a", "A", "a", None)
    give_role(access, "entra:t:a", "xomtra.Admin", "test")  # ADR 126 A2: no seeding
    assert cli.print_setup_link(s) == 0
    assert "bootstrap=" not in capsys.readouterr().out  # there is an admin
    assert cli.print_setup_link(s, force=True) == 0
    assert "bootstrap=" in capsys.readouterr().out


async def test_callback_rejects_bad_state_and_tenant() -> None:
    entra, audit = FakeEntra(), MemoryAuditSink()
    async with client_for(make_app(entra, None, audit)) as client:
        await client.get("/admin/login")
        bad = await client.get("/admin/auth/callback", params={"code": "c", "state": "x"})
        assert bad.status_code == 400
        entra.tenant = "other-tenant"
        resp = await sign_in(client, entra)
        assert resp.status_code == 400
        assert "not valid" in resp.text


async def test_forged_session_cookie_is_ignored() -> None:
    forged = Signer("another-key" * 4, "session").dumps(
        {"sub": "x", "roles": ["xomtra.Admin"]}, 3600
    )
    async with client_for(make_app(FakeEntra(), None, MemoryAuditSink())) as client:
        client.cookies.set(SESSION_COOKIE, forged, path="/admin")
        assert (await client.get("/admin/")).status_code == 303


async def test_logout_does_not_sign_in_again_at_once() -> None:
    """Signing out ends at a page of its own, not at /login: that goes straight on to
    Entra ID, which signs the browser in again with its own session (seen on compose).
    Until the next deliberate sign-in, no page of the GUI goes on to Entra ID."""
    entra, audit = FakeEntra(), MemoryAuditSink()
    async with client_for(make_app(entra, None, audit)) as client:
        await sign_in(client, entra)
        out = await client.post("/admin/logout", headers={"origin": BASE})
        assert out.status_code == 303
        assert out.headers["location"] == "/admin/signed-out"
        assert SESSION_COOKIE not in client.cookies
        set_cookies = {c.split("=", 1)[0]: c for c in out.headers.get_list("set-cookie")}
        for name in (SESSION_COOKIE, "xomtra_admin_out"):
            attrs = set_cookies[name].lower()
            for attr in ("path=/admin", "secure", "httponly", "samesite=lax"):
                assert attr in attrs, (name, attr)
        assert set_cookies["xomtra_admin_out"].startswith("xomtra_admin_out=1;")
        # an implausible bootstrap value does not get past the mark
        for code in ("x", "<script>"):
            refused = await client.get("/admin/login", params={"bootstrap": code})
            assert refused.headers["location"] == "/admin/signed-out", code
        assert [r.tool for r in audit.records][-1] == "admin:logout"
        page = await client.get("/admin/signed-out")
        assert page.status_code == 200
        assert "signed out" in page.text
        assert "login.microsoftonline.com" not in page.text
        assert 'href="/admin/login?start=1&amp;account=choose"' in page.text
        # Opening the GUI again (a reload, a bookmark, a new browser window) is refused
        # without reaching Entra ID, which would sign in without asking.
        for path in ("/admin/", "/admin/tokens", "/admin/auth/check"):
            first = await client.get(path)
            assert first.headers["location"] == "/admin/login", path
            then = await client.get("/admin/login")
            assert then.status_code == 303
            assert then.headers["location"] == "/admin/signed-out", path
        assert (await client.get("/admin/")).status_code == 303
        # Only the deliberate sign-in goes on, and Entra ID asks for the account.
        again = await client.get("/admin/login", params={"start": "1", "account": "choose"})
        assert again.headers["location"].startswith("https://login.microsoftonline.com/")
        query = parse_qs(urlparse(again.headers["location"]).query)
        assert query["prompt"] == ["select_account"]
        entra.nonce = query["nonce"][0]
        done = await client.get(
            "/admin/auth/callback", params={"code": "c", "state": query["state"][0]}
        )
        assert done.status_code == 303
        gone = next(c for c in done.headers.get_list("set-cookie") if "xomtra_admin_out" in c)
        assert "max-age=0" in gone.lower() or "expires=" in gone.lower()
        assert "path=/admin" in gone.lower()
        assert (await client.get("/admin/tokens")).status_code == 200
        # Signed in again: the mark is gone, a later sign-in goes on without a question.
        plain = await client.get("/admin/login")
        assert plain.headers["location"].startswith("https://login.microsoftonline.com/")
        assert "prompt" not in parse_qs(urlparse(plain.headers["location"]).query)


async def test_logout_with_the_database_down_says_so_and_keeps_the_session() -> None:
    """The session row would stay valid: no "Signed out" and no mark (N251-1)."""

    class Down(MemoryAccessStore):
        down = False

        def revoke_session(self, session_id: str, revoked_by: str | None) -> bool:
            if self.down:
                raise AccessStoreError("down")
            return super().revoke_session(session_id, revoked_by)

    entra, audit, access = FakeEntra(), MemoryAuditSink(), Down()
    access.entra_user_seen(f"entra:{TENANT}:user-oid", "Adam", "adam", None)
    give_role(access, f"entra:{TENANT}:user-oid", "xomtra.Admin", "setup link")
    async with client_for(make_app(entra, None, audit, access=access)) as client:
        await sign_in(client, entra)
        access.down = True
        out = await client.post("/admin/logout", headers={"origin": BASE})
        assert out.status_code == 503
        assert "still signed in" in out.text
        assert "set-cookie" not in out.headers
        assert "admin:logout" not in [r.tool for r in audit.records]
        access.down = False
        assert (await client.get("/admin/tokens")).status_code == 200


async def test_signed_out_page_with_home_assistant_sign_in_asks_for_no_account() -> None:
    s = settings(auth_mode="ha", ha_url="http://ha.example:8123")
    app = AdminApp(s, data=None, audit=MemoryAuditSink()).build()
    async with client_for(app) as client:
        page = await client.get("/admin/signed-out")
    assert page.status_code == 200
    assert 'href="/admin/login?start=1"' in page.text
    assert "account=choose" not in page.text


async def test_signed_out_mark_stops_the_home_assistant_sign_in() -> None:
    """Home Assistant with trusted networks would sign in again without asking."""
    s = settings(auth_mode="ha", ha_url="http://ha.example:8123")
    app = AdminApp(s, data=None, audit=MemoryAuditSink()).build()
    async with client_for(app) as client:
        client.cookies.set("xomtra_admin_out", "1", path="/admin")
        held = await client.get("/admin/login")
        assert held.status_code == 303
        assert held.headers["location"] == "/admin/signed-out"
        assert SESSION_COOKIE not in client.cookies
        started = await client.get("/admin/login", params={"start": "1"})
    # the deliberate sign-in passes the mark (here: HA is not connected yet)
    assert started.headers.get("location") != "/admin/signed-out"


async def test_logout_refuses_cross_site() -> None:
    async with client_for(make_app(FakeEntra(), None, MemoryAuditSink())) as client:
        resp = await client.post("/admin/logout", headers={"origin": "https://evil.example"})
    assert resp.status_code == 403


def test_settings_require_entra_and_key() -> None:
    with pytest.raises(ValueError, match="XOMTRA_ADMIN_SESSION_KEY"):
        settings(admin_session_key=None)
    with pytest.raises(ValueError, match="32 characters"):
        settings(admin_session_key=SecretStr("short"))
    s = settings(audit_pg_host="postgres", audit_admin_password=SecretStr("p"))
    assert s.audit_dsn is not None
    assert "user='xomtra_audit_admin'" in s.audit_dsn


async def test_ha_status() -> None:
    assert await status.ha_status(None, None) == {"configured": False}
    async with running_fake_ha() as (fake, url):
        fake.results.update(
            {
                "config/floor_registry/list": [],
                "config/area_registry/list": [{"area_id": "a", "name": "A"}],
                "config/label_registry/list": [],
                "config/device_registry/list": [],
                "config/entity_registry/list": [{"entity_id": "sensor.x"}],
            }
        )
        ok = await status.ha_status(url, VALID_TOKEN)
        bad = await status.ha_status(url, "wrong-token")
    assert ok["ok"] is True
    assert ok["entities"] == 1
    assert bad["ok"] is False
    assert bad["error"].startswith("Home Assistant rejected the access token.")
    assert "HAAuthError" in bad["detail"]
    assert "latency_ms" not in ok


def test_ha_host_shows_the_address_not_the_version() -> None:
    assert ha_host("http://ha.example.org:8123") == "ha.example.org"
    assert ha_host("https://192.0.2.10/") == "192.0.2.10"
    assert ha_host("http://[2001:db8::1]:8123") == "2001:db8::1"
    assert ha_host("http://supervisor/core") == "this Home Assistant"


def test_lake_size() -> None:
    assert lake_size(None) is None
    assert lake_size(5 * 2**20) == "5.0 MiB"
    assert lake_size(3 * 2**30 // 2) == "1.5 GiB"


async def _plain_http_server() -> tuple[asyncio.Server, int]:
    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read(1024)
        writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def test_ha_status_explains_https_on_a_plain_http_port() -> None:
    server, port = await _plain_http_server()
    async with server:
        https = await status.ha_status(f"https://127.0.0.1:{port}", "t")
        http = await status.ha_status(f"http://127.0.0.1:{port}", "t")
    assert https["error"].startswith("Home Assistant does not use HTTPS at this address.")
    assert "SSL" in https["detail"]
    # A plain HTTP answer that is not a WebSocket upgrade: no crash, a clear sentence.
    assert http["error"].startswith("Something other than Home Assistant answered")


async def test_ha_status_explains_refused_and_unknown_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        monkeypatch.delenv(var, raising=False)  # websockets would ask the proxy instead
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    refused = await status.ha_status(f"http://127.0.0.1:{port}", "t")
    assert refused["error"].startswith("Nothing answers on this address and port.")
    unknown = await status.ha_status("http://xomtra-test.invalid:8123", "t")
    assert unknown["error"].startswith("This server cannot resolve the name")


def test_connection_errors_are_translated() -> None:
    from xomtra_mcp.admin import i18n

    for sentence in (
        status.explain(OSError()),
        "Home Assistant does not use HTTPS at this address. Try the same address with "
        "http:// instead of https://.",
    ):
        for lang in ("cs", "de", "pl", "nl"):
            assert i18n.translate(f"<p>{sentence}</p>", lang) != f"<p>{sentence}</p>", lang


async def test_catalog_explains_missing_profile(
    data: DataAccess, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A new installation: no daily profile yet, so the page says why it is empty.
    monkeypatch.setattr(status, "catalog_rows", lambda *_a, **_k: [])
    monkeypatch.setattr(status, "catalog_profiled", lambda _d: False)
    entra, audit = FakeEntra(), MemoryAuditSink()
    async with client_for(make_app(entra, data, audit)) as client:
        await sign_in(client, entra)
        resp = await client.get("/admin/catalog")
    assert "No profile yet" in resp.text
    assert "<bdi>UTC</bdi>" in resp.text
    assert "all kinds" in resp.text


async def test_last_admin_is_refused_with_a_reason() -> None:
    """ADR 126 A2: the store refuses (a concurrent change by another admin); the page
    says why, nothing changes and the refusal is audited."""
    from xomtra_mcp.access import LastAdminError

    class Racing(MemoryAccessStore):
        def set_entra_user_role(
            self, user: str, role: str | None, changed_by: str | None, by: str | None = None
        ) -> bool:
            if user == "entra:t:other":
                raise LastAdminError(user)
            return super().set_entra_user_role(user, role, changed_by, by)

    entra, audit, access = FakeEntra(), MemoryAuditSink(), Racing()
    access.entra_user_seen(f"entra:{TENANT}:user-oid", "Adam", "adam", None)
    give_role(access, f"entra:{TENANT}:user-oid", "xomtra.Admin", "setup link")
    access.entra_user_seen("entra:t:other", "Eva", "eva", None)
    async with client_for(make_app(entra, None, audit, access=access)) as client:
        await sign_in(client, entra)
        resp = await client.post(
            "/admin/access/role",
            data={"id": "entra:t:other", "role": "xomtra.Reader"},
            headers={"origin": BASE},
        )
    assert resp.status_code == 409
    assert "last active admin" in resp.text
    (denied,) = [r for r in audit.records if r.tool == "admin:access_role"]
    assert denied.decision == "denied"
    assert denied.error == "the last active admin"


async def test_a_caller_demoted_meanwhile_is_refused() -> None:
    """Review of #268 (L1): the store checks the caller's own role again, under the lock
    of the change; an admin demoted after the page read the role changes nothing."""
    me = f"entra:{TENANT}:user-oid"

    class Demoted(MemoryAccessStore):
        def set_entra_user_role(
            self, user: str, role: str | None, changed_by: str | None, by: str | None = None
        ) -> bool:
            if by == me:  # another admin demotes the caller just before the change
                assert super().set_entra_user_role(me, "xomtra.Reader", "eva", "entra:t:other")
            return super().set_entra_user_role(user, role, changed_by, by)

    entra, audit, access = FakeEntra(), MemoryAuditSink(), Demoted()
    for p, name in ((me, "Adam"), ("entra:t:other", "Eva"), ("entra:t:new", "Ivo")):
        access.entra_user_seen(p, name, name.lower(), None)
    give_role(access, me, "xomtra.Admin", "setup link")
    give_role(access, "entra:t:other", "xomtra.Admin", "setup link")
    async with client_for(make_app(entra, None, audit, access=access)) as client:
        await sign_in(client, entra)
        resp = await client.post(
            "/admin/access/role",
            data={"id": "entra:t:new", "role": "xomtra.Admin"},
            headers={"origin": BASE},
        )
    assert resp.status_code == 403
    assert access.entra[me].role == "xomtra.Reader"  # the demotion did happen
    assert access.entra["entra:t:new"].role is None
    (denied,) = [r for r in audit.records if r.tool == "admin:access_role"]
    assert (denied.decision, denied.error) == ("denied", "not_admin")
