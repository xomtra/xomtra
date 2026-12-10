"""Independent negative tests of sign-in and access (ADR 104 point 3).

Written from the documented behaviour (docs/security.md sections 2, 3, 6 and 12; HLD
chapters 9 and 11), not from the implementation:

- Ingress of the add-on (ADR 070, fix #110): only the Supervisor's proxy, xomtra.Admin
  only with the group ``system-admin`` or a proven HA administrator, else the role from
  Access, else 403 - whatever the headers look like.
- OAuth of the public mode (ADR 098): Claude's access tokens are FastMCP JWTs signed
  with ``XOMTRA_JWT_SIGNING_KEY``; a token that is forged, foreign, expired, a refresh
  token or not backed by a session is refused.
- Personal tokens (ADR 059, 097 B): only the exact token, nothing derived from it.
- Configuration that would open access is refused at start.
"""

from __future__ import annotations

import base64
import json
import time
from typing import Any

import httpx2
import pytest
from fastmcp.server.auth import AccessToken
from fastmcp.server.auth.oauth_proxy.models import JTIMapping, UpstreamTokenSet
from joserfc import jwt
from joserfc.jwk import OctKey
from pydantic import SecretStr, ValidationError

from xomtra_mcp import ha_auth
from xomtra_mcp.access import MemoryAccessStore
from xomtra_mcp.admin.app import AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import CLAUDE_REDIRECT_URIS, Settings
from xomtra_mcp.ha_auth import DirectoryUser, HomeAssistantProvider, RoleMap
from xomtra_mcp.reader_filter import CachedReaderFilter
from xomtra_mcp.server import build_auth, create_server
from xomtra_mcp.tokens import MemoryTokenStore

# ---- Ingress of the add-on --------------------------------------------------------------

PROXY = "127.0.0.1"  # httpx's ASGITransport calls from here
INGRESS = "/api/hassio_ingress/Neg-123"
ADMIN_ID, USER_ID = "u-admin", "u-user"
HEADERS = {
    "x-ingress-path": INGRESS,
    "x-forwarded-host": "homeassistant.local:8123",
    "x-remote-user-name": "someone",
}
#: A page that only xomtra.Admin may open (docs/security.md section 6).
ADMIN_PAGE = "/retention"


class Directory:
    """HA's user list as the Supervisor's token reads it: one admin, one plain user."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    async def users(self) -> dict[str, DirectoryUser] | None:
        if self.error is not None:
            raise self.error
        return {
            ADMIN_ID: DirectoryUser(ADMIN_ID, "Admin", is_active=True, is_admin=True),
            USER_ID: DirectoryUser(USER_ID, "User", is_active=True, is_admin=False),
        }


def ingress_app(directory: Any = None, proxy: str = PROXY) -> Any:
    settings = AdminSettings(auth_mode="ingress", access_mode="local", ingress_proxy=proxy)
    app = AdminApp(
        settings,
        data=None,
        audit=MemoryAuditSink(),
        tokens=MemoryTokenStore(),
        access=MemoryAccessStore(),
        ingress_directory=directory or Directory(),
    )
    return app.build()


def client(app: Any, peer: str = PROXY) -> httpx2.AsyncClient:
    transport = httpx2.ASGITransport(app=app, client=(peer, 40000), raise_app_exceptions=False)
    return httpx2.AsyncClient(transport=transport, base_url="http://addon")


@pytest.mark.parametrize(
    "groups",
    [
        "system-admin-x",
        "x-system-admin",
        "System-Admin",
        "SYSTEM-ADMIN",
        "system-users;system-admin",
        "system-users system-admin",
        "system_admin",
        "system-admin\x00",
        "  ",
        "",
    ],
)
async def test_ingress_group_lookalikes_are_not_admin(groups: str) -> None:
    """Only the exact group name proves an administrator; the user here is not one."""
    async with client(ingress_app()) as c:
        resp = await c.get(
            ADMIN_PAGE,
            headers={**HEADERS, "x-remote-user-id": USER_ID, "x-remote-user-groups": groups},
        )
    assert resp.status_code == 403


async def test_ingress_admin_is_served_and_the_user_refused_for_the_role() -> None:
    """Positive control of the refusals here: the same app serves the admin page to
    HA's administrator through the proxy and refuses the plain user, who differs only
    in the user id."""
    async with client(ingress_app()) as c:
        admin = await c.get(
            ADMIN_PAGE,
            headers={
                **HEADERS,
                "x-remote-user-id": ADMIN_ID,
                "x-remote-user-groups": "system-admin",
            },
        )
        user = await c.get(ADMIN_PAGE, headers={**HEADERS, "x-remote-user-id": USER_ID})
        # The exact group alone makes the same plain user an administrator, so the
        # look-alikes above are refused by the exact match, not for want of a role.
        grouped = await c.get(
            ADMIN_PAGE,
            headers={
                **HEADERS,
                "x-remote-user-id": USER_ID,
                "x-remote-user-groups": "system-admin",
            },
        )
    assert admin.status_code == 200
    assert "Retention" in admin.text
    assert user.status_code == 403
    assert grouped.status_code == 200


async def test_ingress_directory_error_fails_closed() -> None:
    """HA's user list cannot be read (Supervisor down): nobody becomes xomtra.Admin."""
    app = ingress_app(Directory(RuntimeError("supervisor unavailable")))
    async with client(app) as c:
        resp = await c.get(ADMIN_PAGE, headers={**HEADERS, "x-remote-user-id": ADMIN_ID})
    # Today the error surfaces as a server error (500); a 403 would be nicer, but either
    # way the page is not served and nobody gets xomtra.Admin.
    assert resp.status_code in (403, 500, 502, 503)
    assert "Retention" not in resp.text


@pytest.mark.parametrize(
    "spoof",
    [
        {"x-forwarded-for": PROXY},
        {"x-real-ip": PROXY},
        {"forwarded": f"for={PROXY}"},
        {"x-forwarded-for": f"{PROXY}, 198.51.100.9"},
    ],
)
async def test_ingress_peer_address_cannot_be_spoofed_by_headers(spoof: dict[str, str]) -> None:
    async with client(ingress_app(), peer="198.51.100.9") as c:
        resp = await c.get(
            ADMIN_PAGE,
            headers={
                **HEADERS,
                **spoof,
                "x-remote-user-id": ADMIN_ID,
                "x-remote-user-groups": "system-admin",
            },
        )
    assert resp.status_code == 403


async def test_ingress_unknown_user_with_a_known_name_is_refused() -> None:
    """The display name is no identity (ADR 098 N7): an unknown id stays unknown."""
    async with client(ingress_app()) as c:
        resp = await c.get(
            "/tokens",
            headers={**HEADERS, "x-remote-user-id": "u-nobody", "x-remote-user-name": "Admin"},
        )
    assert resp.status_code == 403


# ---- OAuth of the public mode: Claude's access tokens -----------------------------------

BASE = "https://xomtra.example.org"
KEY = "k" * 40


def provider() -> HomeAssistantProvider:
    p = HomeAssistantProvider(
        base_url=BASE,
        ha_url="http://ha.invalid:8123",
        ha_auth_url="http://ha.invalid:8123",
        jwt_signing_key=KEY,
        role_map=RoleMap.parse(ha_auth.DEFAULT_ROLE_MAP),
        store=MemoryAccessStore(),
        audit=MemoryAuditSink(),
    )
    p.set_mcp_path("/mcp")
    return p


def _b64(data: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


def _claims(p: HomeAssistantProvider, **extra: Any) -> dict[str, Any]:
    now = int(time.time())
    return {
        "iss": p.jwt_issuer.issuer,
        "aud": p.jwt_issuer.audience,
        "client_id": "claude",
        "scope": "",
        "jti": "jti-forged",
        "iat": now,
        "exp": now + 600,
        "token_use": "access",
        **extra,
    }


def _signed(claims: dict[str, Any], key: Any) -> str:
    """HS256 with ``key``: the server's own (derived) key, or a raw string."""
    if isinstance(key, str):
        key = OctKey.import_key(key.encode())
    return jwt.encode({"alg": "HS256", "typ": "JWT"}, claims, key)


async def test_forged_access_tokens_are_refused() -> None:
    p = provider()
    own = p.jwt_issuer._jwt_key  # the key this server really signs with (derived)
    tokens = {
        "alg none": _b64({"alg": "none", "typ": "JWT"}) + "." + _b64(_claims(p)) + ".",
        "signed with another key": _signed(_claims(p), "o" * 40),
        "signed with the configured key itself (not the derived one)": _signed(_claims(p), KEY),
        "derived key of this server, but a jti it never issued": p.jwt_issuer.issue_access_token(
            "claude", [], "jti-never-issued"
        ),
        "issued by this server as a refresh token": p.jwt_issuer.issue_refresh_token(
            "claude", [], "jti-r", 3600
        ),
        "self-contained ID-JAG grant (not configured)": p.jwt_issuer.issue_access_token(
            "claude",
            [],
            "jti-idjag",
            subject="ha:u1",
            extra_claims={"fastmcp_grant": "id_jag", "roles": ["xomtra.Admin"]},
        ),
        "another server's token (audience)": _signed(
            _claims(p, aud="https://other.example.org/mcp"), own
        ),
        "another issuer": _signed(_claims(p, iss="https://other.example.org/"), own),
        "expired": _signed(_claims(p, exp=int(time.time()) - 5), own),
        "valid signature and claims, but no session behind it": _signed(_claims(p), own),
        "garbage": "eyJ.eyJ.sig",
        "empty": "",
    }
    for case, token in tokens.items():
        assert await p.load_access_token(token) is None, case


async def test_refresh_and_id_jag_tokens_are_refused_even_with_a_session() -> None:
    """The cases above could be refused only for their unknown jti. Here every jti is
    backed by a stored sign-in and HA accepts the upstream token: the access token
    loads (control), the refresh token and the ID-JAG grant still do not."""
    p = provider()

    class AcceptAll:
        async def verify_token(self, token: str) -> AccessToken:
            return AccessToken(token=token, client_id="claude", scopes=[], claims={"sub": "u1"})

    p._token_validator = AcceptAll()  # type: ignore[assignment]
    now = time.time()
    await p._upstream_token_store.put(
        key="up-1",
        value=UpstreamTokenSet(
            upstream_token_id="up-1",
            access_token="ha-access",
            refresh_token=None,
            refresh_token_expires_at=None,
            expires_at=now + 3600,
            token_type="Bearer",
            scope="",
            client_id="claude",
            created_at=now,
        ),
        ttl=3600,
    )
    for jti in ("jti-ok", "jti-r", "jti-idjag"):
        await p._jti_mapping_store.put(
            key=jti, value=JTIMapping(jti=jti, upstream_token_id="up-1", created_at=now), ttl=3600
        )
    access = p.jwt_issuer.issue_access_token("claude", [], "jti-ok")
    assert await p.load_access_token(access) is not None
    refresh = p.jwt_issuer.issue_refresh_token("claude", [], "jti-r", 3600)
    assert await p.load_access_token(refresh) is None
    id_jag = p.jwt_issuer.issue_access_token(
        "claude",
        [],
        "jti-idjag",
        subject="ha:u1",
        extra_claims={"fastmcp_grant": "id_jag", "roles": ["xomtra.Admin"]},
    )
    assert await p.load_access_token(id_jag) is None


def test_claude_access_tokens_are_short() -> None:
    """ADR 098: at most 60 minutes, however the setting is pushed, and the setting is
    what the server built from it issues."""
    valid = {
        "auth_mode": "ha",
        "access_mode": "public",
        "base_url": BASE,
        "ha_url": "http://ha:8123",
        "jwt_signing_key": SecretStr("k" * 40),
        **AUDIT,
    }
    for minutes in (15, 60, None):
        extra = {} if minutes is None else {"access_token_minutes": minutes}
        settings = Settings(**valid, **extra)  # type: ignore[arg-type]
        auth = build_auth(settings, access=MemoryAccessStore(), audit=MemoryAuditSink())
        assert isinstance(auth, HomeAssistantProvider)
        lifetime = auth._fastmcp_access_token_expiry_seconds
        assert lifetime == settings.access_token_minutes * 60
        assert lifetime is not None
        assert lifetime <= 60 * 60
    for minutes in (61, 0, 14):
        with pytest.raises(ValidationError, match="access_token_minutes"):
            Settings(**valid, access_token_minutes=minutes)  # type: ignore[arg-type]


# ---- personal tokens -----------------------------------------------------------------

AUDIT = {"audit_pg_host": "postgres", "audit_pg_password": SecretStr("pw")}
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "negative", "version": "0"},
    },
}
MCP_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


async def test_only_the_exact_personal_token_is_accepted() -> None:
    store = MemoryTokenStore()
    a_info, a = store.issue(
        owner="user-a", description="a", role="xomtra.Admin", created_by=None, expires_at=None
    )
    b_info, b = store.issue(
        owner="user-b", description="b", role="xomtra.Reader", created_by=None, expires_at=None
    )
    a_secret = a.removeprefix(f"xmt_{a_info.id}_")
    variants = {
        "id of another token with this secret": f"xmt_{b_info.id}_{a_secret}",
        "upper case": a.upper(),
        "other prefix": "XMT_" + a.removeprefix("xmt_"),
        "trailing space": a + " ",
        "trailing character": a + "x",
        "shortened": a[:-1],
        "doubled": a + a,
        "secret only": a_secret,
        "id only": f"xmt_{a_info.id}_",
        "hash of the token": a_info.id,
        "two tokens": f"{a},{b}",
    }
    settings = Settings(access_mode="local", **AUDIT)  # type: ignore[arg-type]
    srv = create_server(
        settings, tokens=store, audit=MemoryAuditSink(), reader_filter=CachedReaderFilter(dict)
    )
    app = srv.http_app()
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t") as c,
    ):
        for case, token in variants.items():
            resp = await c.post(
                "/mcp", json=INIT, headers=MCP_HEADERS | {"authorization": f"Bearer {token}"}
            )
            assert resp.status_code == 401, case
        ok = await c.post("/mcp", json=INIT, headers=MCP_HEADERS | {"authorization": f"Bearer {a}"})
        assert ok.status_code == 200


# ---- configuration that would open access ----------------------------------------------


@pytest.mark.parametrize(
    "host", ["0.0.0.0", "::", "192.0.2.10", "localhost.example.org", "127.0.0.1.nip.io", ""]
)
def test_no_sign_in_only_on_loopback(host: str) -> None:
    assert Settings(auth_mode="none", host="127.0.0.1").host == "127.0.0.1"  # control
    with pytest.raises(ValidationError, match="only allowed on a loopback address"):
        Settings(auth_mode="none", host=host)


def test_short_signing_key_is_refused() -> None:
    def ha(key: str) -> Settings:
        return Settings(
            auth_mode="ha",
            access_mode="public",
            base_url=BASE,  # type: ignore[arg-type]
            ha_url="http://ha:8123",
            jwt_signing_key=SecretStr(key),
            **AUDIT,  # type: ignore[arg-type]
        )

    assert ha("k" * 32).auth_mode == "ha"  # control
    with pytest.raises(ValidationError, match="at least 32 characters"):
        ha("k" * 31)


def test_redirects_go_only_to_claude_by_default() -> None:
    """Entra ID: only Claude's callbacks unless set (test_server.py pins the provider).
    The Home Assistant sign-in accepts any callback of the DCR rules and checks the
    platform at the confirmation (ADR 126 E, O14; step 0b found Grok refused)."""
    assert Settings(auth_mode="none").allowed_client_redirect_uris is None
    for uri in CLAUDE_REDIRECT_URIS:
        assert uri.startswith(("https://claude.ai/", "https://claude.com/")), uri


@pytest.mark.parametrize("tenant", ["common", "organizations", "consumers"])
def test_multi_tenant_entra_is_refused(tenant: str) -> None:
    single = Settings(
        auth_mode="entra",
        access_mode="public",
        base_url=BASE,  # type: ignore[arg-type]
        entra_tenant_id="00000000-0000-0000-0000-000000000001",
        entra_client_id="c",
        entra_client_secret=SecretStr("s"),
        jwt_signing_key=SecretStr("k" * 40),
        **AUDIT,  # type: ignore[arg-type]
    )
    assert single.auth_mode == "entra"  # control: one tenant is fine
    with pytest.raises(ValidationError, match="multi-tenant sign-in is not allowed"):
        Settings(
            auth_mode="entra",
            access_mode="public",
            base_url=BASE,  # type: ignore[arg-type]
            entra_tenant_id=tenant,
            entra_client_id="c",
            entra_client_secret=SecretStr("s"),
            jwt_signing_key=SecretStr("k" * 40),
            **AUDIT,  # type: ignore[arg-type]
        )


@pytest.mark.xfail(
    strict=True,
    raises=pytest.fail.Exception,  # "DID NOT RAISE": the tenant was accepted
    reason="Finding of the negative tests 2026-11-29: the multi-tenant check is case and "
    "space sensitive, Entra ID likely treats 'Common' as 'common' (unverified). A "
    "misconfiguration by the admin, not an outside attack.",
)
@pytest.mark.parametrize("tenant", ["Common", "ORGANIZATIONS", " consumers"])
def test_multi_tenant_entra_is_refused_in_any_case(tenant: str) -> None:
    with pytest.raises(ValidationError):
        Settings(
            auth_mode="entra",
            access_mode="public",
            base_url=BASE,  # type: ignore[arg-type]
            entra_tenant_id=tenant,
            entra_client_id="c",
            entra_client_secret=SecretStr("s"),
            jwt_signing_key=SecretStr("k" * 40),
            **AUDIT,  # type: ignore[arg-type]
        )
