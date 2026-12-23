"""Independent negative tests of ADR 126 D in the admin GUI (RM-043 PR 1, #261).

Written by another session than the change (ADR 104), from ADR 126 D, docs/security.md
and docs/setup/ha-login.md:

- an administrator's or owner's data token is refused when it is saved and whenever the
  connection is checked (written for release N, which only warned; the author of the
  enforcing change, release N+1, switched the expected result);
- ``config/auth/list`` is sent only with the token of an HA administrator who signs in,
  and only before that token is revoked; the token is used for nothing after revocation;
- a sign-in whose HA token stayed unrevoked is written to the audit, without the token.

Findings of this review (N261-1, N261-2) were fixed in the PR; their tests now pass.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest
from pydantic import SecretStr

from hacore.ha_connection import HAConnection
from xomtra_mcp.access import MemoryAccessStore
from xomtra_mcp.admin import app as app_module
from xomtra_mcp.admin import bootstrap
from xomtra_mcp.admin.app import SESSION_COOKIE, AdminApp
from xomtra_mcp.admin.bootstrap import MemoryBootstrapStore
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.admin.instance import MemoryAdminInstanceStore
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.ha_auth import HomeAssistantLogin
from xomtra_mcp.tokens import MemoryTokenStore
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA, running_fake_ha

BASE = "https://xomtra.example"
REFRESH = "refresh-secret-1"
TWO_FACTOR = {"mfa_modules": [{"id": "totp", "name": "Authenticator app", "enabled": True}]}
ADMIN = {"id": "u1", "name": "Admin One", "is_admin": True, **TWO_FACTOR}
OWNER_ONLY = {"id": "u0", "name": "Owner", "is_owner": True, "is_admin": False, **TWO_FACTOR}
REFUSED = "belongs to an administrator of Home Assistant"
UNREVOKED = "Home Assistant token not revoked"
REGISTRIES = ("floor", "area", "label", "device", "entity")


@pytest.fixture
async def fake_ha() -> AsyncIterator[tuple[FakeHA, str]]:
    async with running_fake_ha() as (fake, url):
        for registry in REGISTRIES:
            fake.results[f"config/{registry}_registry/list"] = []
        yield fake, url


class HAHttp:
    """/auth/token and /auth/revoke of Home Assistant; records when revocation came."""

    def __init__(
        self, fake: FakeHA, *, revoke: str = "ok", refresh: bool = True, invalidate: bool = True
    ) -> None:
        self.fake = fake
        self.invalidate = invalidate
        self.revoke_mode = revoke  # ok | status | error
        self.refresh = refresh
        self.revoked: list[str] = []
        self.received_at_revoke: int | None = None

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if request.url.path == "/auth/token":
            tokens = {"access_token": VALID_TOKEN, "expires_in": 1800, "token_type": "Bearer"}
            if self.refresh:
                tokens["refresh_token"] = REFRESH
            return httpx2.Response(200, json=tokens)
        if request.url.path == "/auth/revoke":
            self.received_at_revoke = len(self.fake.received)
            if self.revoke_mode == "error":
                raise httpx2.ConnectError("HA unreachable", request=request)
            if self.revoke_mode == "status":
                return httpx2.Response(500)
            self.revoked.append(form["token"])
            # HA has revoked the session: the access token stops working too.
            if self.invalidate:
                self.fake.token = "revoked"
            return httpx2.Response(200)
        return httpx2.Response(404)


def sign_in_app(
    url: str, http: HAHttp, access: MemoryAccessStore | None = None, **kwargs: Any
) -> tuple[Any, MemoryAuditSink]:
    settings = AdminSettings(
        auth_mode="ha",
        access_mode="local",
        base_url=BASE,  # type: ignore[arg-type]
        ha_url=url,
        ha_auth_url="https://ha.example.org",
        admin_session_key=SecretStr("s" * 40),
        **kwargs,
    )
    login = HomeAssistantLogin(
        ha_url=url,
        ha_auth_url="https://ha.example.org",
        client_id=settings.client_id,
        redirect_uri=settings.redirect_uri,
        http=httpx2.AsyncClient(transport=httpx2.MockTransport(http.handler)),
    )
    audit = MemoryAuditSink()
    app = AdminApp(
        settings, data=None, audit=audit, ha_login=login, tokens=MemoryTokenStore(), access=access
    ).build()
    return app, audit


def client_for(app: Any) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE)


async def sign_in(client: httpx2.AsyncClient) -> httpx2.Response:
    start = await client.get("/admin/login")
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    return await client.get("/admin/auth/callback", params={"code": "good", "state": state})


def kinds(fake: FakeHA) -> list[str]:
    return [m["type"] for m in fake.received]


def xomtra_logs(caplog: pytest.LogCaptureFixture) -> str:
    """Every log line of the process at DEBUG, xomtra's and the websockets client's,
    except the fake HA's own server log (it shows the token it receives)."""
    return "\n".join(
        r.getMessage() for r in caplog.records if not r.name.startswith("websockets.server")
    )


def unrevoked(audit: MemoryAuditSink) -> list[Any]:
    return [r for r in audit.records if r.error == UNREVOKED]


# ---- D1: an administrator's data token is refused ---------------------------------------


class Resolver:
    from_env = False
    storable = True

    def __init__(self) -> None:
        self.current: HAConnection | None = None

    def get(self) -> HAConnection | None:
        return self.current

    def invalidate(self) -> None:
        pass


def setup_app(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, str, list[dict[str, Any]]]:
    saved: list[dict[str, Any]] = []
    resolver = Resolver()

    def save(dsn: str, key: str, url: str, token: str, **kw: Any) -> None:
        saved.append({"url": url, "token": token})
        resolver.current = HAConnection(url, token, "stored")

    monkeypatch.setattr(app_module, "save_connection", save)
    codes = MemoryBootstrapStore()
    code = codes.issue(bootstrap.SETUP)
    settings = AdminSettings(
        auth_mode="ha",
        access_mode="local",
        base_url=BASE,  # type: ignore[arg-type]
        admin_session_key=SecretStr("s" * 40),
        settings_key=SecretStr("k" * 40),
        audit_pg_host="postgres",
        audit_admin_password=SecretStr("pw"),
    )
    admin = AdminApp(
        settings,
        data=None,
        audit=MemoryAuditSink(),
        instances=MemoryAdminInstanceStore(),
        codes=codes,
    )
    admin.ha = resolver  # type: ignore[assignment]
    return admin.build(), code, saved


@pytest.mark.parametrize(
    "account",
    [
        {"id": "x", "name": "xomtra", "is_owner": True, "is_admin": False},
        {"id": "x", "name": "xomtra", "is_owner": True, "is_admin": True},
    ],
    ids=["owner-only", "owner-and-admin"],
)
async def test_setup_refuses_an_owner_token(
    fake_ha: tuple[FakeHA, str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    account: dict[str, Any],
) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = account
    app, code, saved = setup_app(monkeypatch)
    with caplog.at_level(logging.DEBUG):
        async with client_for(app) as client:
            done = await client.post(
                "/admin/setup", data={"code": code, "url": url, "token": VALID_TOKEN}
            )
    assert done.status_code == 400, done.text
    assert "is connected" not in done.text
    assert REFUSED in done.text
    assert saved == []
    assert VALID_TOKEN not in done.text
    assert VALID_TOKEN not in xomtra_logs(caplog)


@pytest.mark.parametrize(
    "broken",
    ["error", "list", "none"],
    ids=["ha-error", "malformed-reply", "no-reply"],
)
async def test_setup_stores_nothing_when_the_check_fails(
    fake_ha: tuple[FakeHA, str], monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    """Fail-closed, and the page does not claim that the token is an administrator's."""
    fake, url = fake_ha
    if broken == "error":
        fake.errors["auth/current_user"] = ("unauthorized", "Unauthorized")
    elif broken == "list":
        fake.results["auth/current_user"] = [{"is_admin": True}]
    else:
        fake.results["auth/current_user"] = None
    app, code, saved = setup_app(monkeypatch)
    async with client_for(app) as client:
        done = await client.post(
            "/admin/setup", data={"code": code, "url": url, "token": VALID_TOKEN}
        )
    assert done.status_code == 400, done.text
    assert "is connected" not in done.text
    assert REFUSED not in done.text
    assert saved == []


async def test_connection_page_checks_on_every_view(fake_ha: tuple[FakeHA, str]) -> None:
    """The check runs at every connection check, not once: a demoted account is used
    again, a promoted one is refused; the page itself always answers."""
    fake, url = fake_ha
    fake.results["auth/current_user"] = ADMIN
    # The data token and the sign-in share the fake's token: revocation must not end it.
    http = HAHttp(fake, invalidate=False)
    app, _ = sign_in_app(url, http, ha_token=SecretStr(VALID_TOKEN))
    async with client_for(app) as client:
        assert (await sign_in(client)).status_code == 303
        seen = []
        for account in (
            {"id": "x", "is_admin": False, "is_owner": False},
            {"id": "x", "is_admin": False, "is_owner": True},
            {"id": "x", "is_admin": False, "is_owner": False},
        ):
            fake.results["auth/current_user"] = account
            page = await client.get("/admin/ha")
            assert page.status_code == 200
            seen.append(REFUSED in page.text)
        fake.errors["auth/current_user"] = ("unknown_error", "boom")
        page = await client.get("/admin/ha")
        assert page.status_code == 200
        assert REFUSED not in page.text
    assert seen == [False, True, False]


# ---- config/auth/list only with an HA administrator's own token, before revocation -------


@pytest.mark.parametrize("account", [ADMIN, OWNER_ONLY], ids=["admin", "owner-only"])
async def test_directory_is_listed_before_revocation_and_never_after(
    fake_ha: tuple[FakeHA, str], account: dict[str, Any]
) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = account
    fake.results["config/auth/list"] = [
        {"id": account["id"], "name": "A", "is_active": True, "group_ids": ["system-admin"]},
        {"id": "u9", "name": "Gone", "is_active": False, "group_ids": ["system-users"]},
    ]
    access = MemoryAccessStore()
    access.ha_user_seen("u9", "Gone", False)
    http = HAHttp(fake)
    app, _ = sign_in_app(url, http, access)
    async with client_for(app) as client:
        assert (await sign_in(client)).status_code == 303
    assert http.revoked == [REFRESH]
    before = kinds(fake)[: http.received_at_revoke]
    after = kinds(fake)[http.received_at_revoke :]
    assert "config/auth/list" in before
    assert after == []  # the administrator's token is used for nothing after revocation
    # Read with the administrator's token, nothing else of HA's API was used with it.
    assert set(before) == {"auth/current_user", "config/auth/list"}
    users = {u.ha_user_id: u for u in access.ha_users()}
    assert users["u9"].directory_at is not None
    assert not users["u9"].is_active


@pytest.mark.parametrize(
    "account",
    [
        {"id": "u2", "name": "Plain", "is_admin": False, "is_owner": False, **TWO_FACTOR},
        {"id": "u3", "name": "Odd", "is_admin": None, **TWO_FACTOR},
    ],
    ids=["plain", "admin-null"],
)
async def test_no_directory_listing_with_a_non_admin_token(
    fake_ha: tuple[FakeHA, str], account: dict[str, Any]
) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = account
    http = HAHttp(fake)
    app, _ = sign_in_app(url, http, MemoryAccessStore())
    async with client_for(app) as client:
        await sign_in(client)
    assert "config/auth/list" not in kinds(fake)
    assert http.revoked == [REFRESH]


async def test_refused_directory_listing_keeps_sign_in_and_revocation(
    fake_ha: tuple[FakeHA, str],
) -> None:
    """HA refuses config/auth/list (e.g. rights changed meanwhile): the sign-in goes on,
    the token is still revoked, and no directory is recorded."""
    fake, url = fake_ha
    fake.results["auth/current_user"] = ADMIN
    fake.errors["config/auth/list"] = ("unauthorized", "Unauthorized")
    access = MemoryAccessStore()
    access.ha_user_seen("u9", "Other", False)
    http = HAHttp(fake)
    app, audit = sign_in_app(url, http, access)
    async with client_for(app) as client:
        assert (await sign_in(client)).status_code == 303
    assert http.revoked == [REFRESH]
    assert all(u.directory_at is None for u in access.ha_users())
    assert unrevoked(audit) == []


async def test_failed_identity_lists_nothing_and_still_revokes(
    fake_ha: tuple[FakeHA, str],
) -> None:
    fake, url = fake_ha
    fake.errors["auth/current_user"] = ("unknown_error", "boom")
    http = HAHttp(fake)
    app, _ = sign_in_app(url, http, MemoryAccessStore())
    async with client_for(app) as client:
        resp = await sign_in(client)
        assert resp.status_code == 400  # the sign-in failed page, no session
        assert SESSION_COOKIE not in client.cookies
    assert "config/auth/list" not in kinds(fake)
    assert http.revoked == [REFRESH]


# ---- an unrevoked HA token is audited (without the token) -------------------------------


@pytest.mark.parametrize("mode", ["status", "error"], ids=["http-500", "unreachable"])
async def test_unrevoked_token_is_audited_without_secrets(
    fake_ha: tuple[FakeHA, str], caplog: pytest.LogCaptureFixture, mode: str
) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = ADMIN
    http = HAHttp(fake, revoke=mode)
    app, audit = sign_in_app(url, http, MemoryAccessStore())
    with caplog.at_level(logging.DEBUG):
        async with client_for(app) as client:
            assert (await sign_in(client)).status_code == 303
    records = unrevoked(audit)
    assert [(r.tool, r.subject, r.outcome, r.idp) for r in records] == [
        ("admin:login", "u1", "error", "ha")
    ]
    dumped = repr(audit.records)
    assert REFRESH not in dumped
    assert VALID_TOKEN not in dumped
    assert REFRESH not in xomtra_logs(caplog)
    assert VALID_TOKEN not in xomtra_logs(caplog)


async def test_revoked_token_is_not_audited_as_unrevoked(fake_ha: tuple[FakeHA, str]) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = ADMIN
    app, audit = sign_in_app(url, HAHttp(fake), MemoryAccessStore())
    async with client_for(app) as client:
        assert (await sign_in(client)).status_code == 303
    assert unrevoked(audit) == []


async def test_unrevoked_token_of_a_refused_user_is_audited(
    fake_ha: tuple[FakeHA, str],
) -> None:
    """Not an HA administrator (refused by xomtra), yet HA issued a token that stayed
    valid: still audited."""
    fake, url = fake_ha
    fake.results["auth/current_user"] = {"id": "u2", "name": "Plain", **TWO_FACTOR}
    app, audit = sign_in_app(url, HAHttp(fake, revoke="status"), MemoryAccessStore())
    async with client_for(app) as client:
        await sign_in(client)
    assert [r.subject for r in unrevoked(audit)] == ["u2"]


async def test_unrevoked_token_without_identity_is_audited(fake_ha: tuple[FakeHA, str]) -> None:
    fake, url = fake_ha
    fake.errors["auth/current_user"] = ("unknown_error", "boom")
    app, audit = sign_in_app(url, HAHttp(fake, revoke="status"), MemoryAccessStore())
    async with client_for(app) as client:
        await sign_in(client)
    assert len(unrevoked(audit)) == 1


async def test_sign_in_without_refresh_token_is_audited(fake_ha: tuple[FakeHA, str]) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = ADMIN
    app, audit = sign_in_app(url, HAHttp(fake, refresh=False), MemoryAccessStore())
    async with client_for(app) as client:
        await sign_in(client)
    assert len(unrevoked(audit)) == 1


async def test_admin_without_two_factor_lists_before_refusal_and_is_revoked(
    fake_ha: tuple[FakeHA, str],
) -> None:
    """N261-O1, decided by the owner 2026-12-07 ("Podmínit 2FA"): an HA administrator
    without two-factor (refused by xomtra, ADR 115) neither reads nor writes HA's user
    directory; no session, the token is revoked and unused after that."""
    fake, url = fake_ha
    fake.results["auth/current_user"] = {"id": "u1", "name": "Admin One", "is_admin": True}
    fake.results["config/auth/list"] = [
        {"id": "u1", "name": "Admin One", "is_active": True, "group_ids": ["system-admin"]},
        {"id": "u9", "name": "Hidden Name", "is_active": True, "group_ids": ["system-users"]},
    ]
    access = MemoryAccessStore()
    http = HAHttp(fake)
    access.ha_user_seen("u9", "Hidden Name", False)
    app, audit = sign_in_app(url, http, access)
    async with client_for(app) as client:
        resp = await sign_in(client)
        assert resp.status_code == 403  # refused (ADR 115): no session
        assert SESSION_COOKIE not in client.cookies
        assert "Hidden Name" not in resp.text
        page = await client.get("/admin/users")
        assert page.status_code == 303
        assert page.headers["location"].endswith("/admin/login")
        assert "Hidden Name" not in page.text
    assert http.revoked == [REFRESH]
    assert kinds(fake)[http.received_at_revoke :] == []
    assert "config/auth/list" not in kinds(fake)  # no read of the directory
    hidden = next(u for u in access.ha_users() if u.ha_user_id == "u9")
    assert hidden.directory_at is None  # no write
    assert not [r for r in audit.records if r.tool == "admin:ha_directory"]
