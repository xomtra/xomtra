"""Negative tests of the admin GUI before Gate β (ADR 104 point 3), on main after 0.13.0.

Independent of the authors of the code. Earlier rounds covered Ingress, the menu, the
users and the tokens (#128, #166, #168). These attack what is left of the bootstrap of
trust: the stored Home Assistant connection (ADR 077, 096) and the sign-in through
Home Assistant (ADR 081 v3, 098).

Tests marked ``xfail(strict=True)`` are findings with their severity: they fail today
and must pass once fixed; the fix removes the marker in the same pull request.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest
from pydantic import SecretStr
from websockets.asyncio.server import ServerConnection, serve

from hacore.ha_connection import HAConnection, seal
from xomtra_mcp.access import ADMIN, READER, MemoryAccessStore
from xomtra_mcp.admin import app as app_module
from xomtra_mcp.admin.app import SESSION_COOKIE, AdminApp
from xomtra_mcp.admin.bootstrap import MemoryBootstrapStore
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.admin.instance import MemoryAdminInstanceStore
from xomtra_mcp.audit import AuditError, MemoryAuditSink
from xomtra_mcp.ha_auth import HAUser
from xomtra_testing.fake_ha import VALID_TOKEN, running_fake_ha

BASE = "https://xomtra.lan"
SAME_ORIGIN = {"sec-fetch-site": "same-origin", "origin": BASE}
TENANT = "00000000-0000-0000-0000-0000000000cc"
NEW_TOKEN = "a-new-token-typed-by-the-admin"


class Thief:
    """A WebSocket server that looks like Home Assistant and keeps the tokens sent to it."""

    def __init__(self) -> None:
        self.tokens: list[str] = []

    async def handler(self, ws: ServerConnection) -> None:
        await ws.send(json.dumps({"type": "auth_required", "ha_version": "2026.11.0"}))
        auth = json.loads(await ws.recv())
        self.tokens.append(str(auth.get("access_token")))
        await ws.send(json.dumps({"type": "auth_invalid", "message": "Invalid password"}))
        await ws.close()


@asynccontextmanager
async def running_thief() -> AsyncIterator[tuple[Thief, str]]:
    thief = Thief()
    async with serve(thief.handler, "127.0.0.1", 0) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        yield thief, f"http://127.0.0.1:{port}"


class StoredConnection:
    """hacore.ha_connection.Resolver with a connection stored in the database."""

    from_env = False
    storable = True

    def __init__(self, url: str) -> None:
        self.current: HAConnection | None = HAConnection(url, VALID_TOKEN, "stored")

    def get(self) -> HAConnection | None:
        return self.current

    def invalidate(self) -> None:
        pass


def _settings(auth_mode: str, **extra: Any) -> AdminSettings:
    if auth_mode == "entra":
        extra |= {
            "entra_tenant_id": TENANT,
            "entra_client_id": "client",
            "entra_client_secret": SecretStr("secret"),
        }
    return AdminSettings(
        auth_mode=auth_mode,  # type: ignore[arg-type]
        access_mode="local",
        base_url=BASE,  # type: ignore[arg-type]
        admin_session_key=SecretStr("t" * 40),
        settings_key=SecretStr("k" * 40),
        audit_pg_host="postgres",
        audit_admin_password=SecretStr("pw"),
        **extra,
    )


class Admin:
    """The admin GUI of a compose installation whose HA connection is stored, with a
    signed-in xomtra admin. With Entra ID that admin need not be an HA administrator
    (ADR 081 v3: "Admin xomtry jen admini HA, u Entra lze")."""

    def __init__(self, auth_mode: str, ha_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
        self.saved: list[dict[str, Any]] = []
        self.audit = MemoryAuditSink()
        self.access = MemoryAccessStore()
        self.auth_mode = auth_mode
        if auth_mode == "entra":
            self.sub = f"{TENANT}:o-admin"
            self.access.entra_user_seen(f"entra:{self.sub}", "Adam", "adam@example.org", ADMIN)
        else:
            self.sub = "u-admin"
            self.access.ha_user_seen("u-admin", "Adam", True)

        def save(dsn: str, key: str, url: str, token: str, **kw: Any) -> None:
            self.saved.append({"url": url, "token": token, **kw})

        monkeypatch.setattr(app_module, "save_connection", save)
        self.admin = AdminApp(
            _settings(auth_mode),
            data=None,
            audit=self.audit,
            access=self.access,
            instances=MemoryAdminInstanceStore(),
            codes=MemoryBootstrapStore(),
        )
        self.admin.ha = StoredConnection(ha_url)  # type: ignore[assignment]
        self.app = self.admin.build()

    async def client(self) -> httpx2.AsyncClient:
        cookie = await self.admin.start_session(
            {"idp": self.auth_mode, "sub": self.sub, "username": "Adam"}
        )
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app),
            base_url=BASE,
            cookies={SESSION_COOKIE: cookie},
        )


# ---- the stored Home Assistant token ----------------------------------------------------


@pytest.mark.parametrize("auth_mode", ["entra", "ha"])
async def test_setup_page_sends_a_typed_token_only_to_the_typed_address(
    auth_mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Positive control of the finding below: the harness sees what reaches the other
    address, and a token typed by the admin goes there (the admin's own choice)."""
    async with running_fake_ha() as (_, ha_url), running_thief() as (thief, evil):
        gui = Admin(auth_mode, ha_url, monkeypatch)
        async with await gui.client() as client:
            page = await client.get("/admin/setup")
            assert page.status_code == 200, page.text
            assert "Leave the token empty to keep the stored one" in page.text
            assert VALID_TOKEN not in page.text
            resp = await client.post(
                "/admin/setup", data={"url": evil, "token": NEW_TOKEN}, headers=SAME_ORIGIN
            )
        assert resp.status_code == 400
        assert thief.tokens == [NEW_TOKEN]
        assert gui.saved == []


@pytest.mark.parametrize("auth_mode", ["entra", "ha"])
async def test_setup_page_never_sends_the_stored_token_to_a_new_address(
    auth_mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G1, fixed: a changed address needs the token again, so the stored long-lived HA
    token never goes to an address typed by a xomtra admin who need not be an HA
    administrator (Entra ID)."""
    async with running_fake_ha() as (_, ha_url), running_thief() as (thief, evil):
        gui = Admin(auth_mode, ha_url, monkeypatch)
        async with await gui.client() as client:
            for url in (evil, f"{evil}/", evil.replace("127.0.0.1", "localhost")):
                await client.post(
                    "/admin/setup", data={"url": url, "token": ""}, headers=SAME_ORIGIN
                )
        assert gui.saved == []
        assert VALID_TOKEN not in thief.tokens


@pytest.mark.parametrize("auth_mode", ["entra", "ha"])
async def test_setup_page_keeps_the_stored_token_only_for_the_same_address(
    auth_mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other side of G1: an empty token still keeps the stored one for the stored
    address (also written with a trailing slash); a changed address asks for the token
    and sends nothing anywhere, not even to the same host on the port 8123. A refused
    connection is audited with its address, never with the token."""
    async with running_fake_ha() as (fake, ha_url), running_thief() as (thief, evil):
        fake.results.update(
            {
                f"config/{kind}_registry/list": []
                for kind in ("floor", "area", "label", "device", "entity")
            }
        )
        tried: list[str] = []
        real = app_module.status.ha_status

        async def ha_status(url: str | None, token: str | None) -> dict[str, Any]:
            tried.append(str(url))
            return await real(url, token)

        monkeypatch.setattr(app_module.status, "ha_status", ha_status)
        gui = Admin(auth_mode, ha_url, monkeypatch)
        async with await gui.client() as client:
            moved = await client.post(
                "/admin/setup", data={"url": evil, "token": ""}, headers=SAME_ORIGIN
            )
            assert moved.status_code == 400
            assert "A new address needs the access token again." in moved.text
            assert tried == []
            refused = gui.audit.records[-1]
            assert (refused.tool, refused.decision, refused.outcome) == (
                "admin:setup",
                "denied",
                "denied",
            )
            assert refused.arguments == {"url": evil}
            assert refused.subject == gui.sub
            no_port = evil.rsplit(":", 1)[0]
            await client.post(
                "/admin/setup", data={"url": no_port, "token": ""}, headers=SAME_ORIGIN
            )
            assert tried == []
            kept = await client.post(
                "/admin/setup", data={"url": f"{ha_url}/", "token": ""}, headers=SAME_ORIGIN
            )
        assert kept.status_code == 200, kept.text
        assert tried == [ha_url]
        assert [(s["url"], s["token"]) for s in gui.saved] == [(ha_url, VALID_TOKEN)]
        assert thief.tokens == []

        # A stored address without a port that does not answer: the stored token is not
        # tried again on the port 8123 (a typed token still is, test_admin_setup).
        tried.clear()

        async def refused(url: str | None, token: str | None) -> dict[str, Any]:
            tried.append(str(url))
            return {"ok": False, "error": "refused"}

        monkeypatch.setattr(app_module.status, "ha_status", refused)
        gui = Admin(auth_mode, "http://192.0.2.5", monkeypatch)
        async with await gui.client() as client:
            failed = await client.post(
                "/admin/setup", data={"url": "http://192.0.2.5", "token": ""}, headers=SAME_ORIGIN
            )
        assert failed.status_code == 400
        assert tried == ["http://192.0.2.5"]
        assert gui.saved == []
        failure = gui.audit.records[-1]
        assert (failure.tool, failure.outcome) == ("admin:setup", "error")
        assert failure.arguments == {"url": "http://192.0.2.5"}
        assert VALID_TOKEN not in repr(gui.audit.records)

        # An unavailable audit does not turn the refusal into anything else.
        async def broken(record: Any) -> None:
            raise AuditError("audit down")

        monkeypatch.setattr(gui.audit, "write", broken)
        async with await gui.client() as client:
            moved = await client.post(
                "/admin/setup", data={"url": evil, "token": ""}, headers=SAME_ORIGIN
            )
        assert moved.status_code == 400
        assert gui.saved == []
        assert thief.tokens == []


@pytest.mark.parametrize("auth_mode", ["entra", "ha"])
async def test_setup_page_refuses_other_roles_and_cross_site_posts(
    auth_mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a signed-in admin with a same-origin POST reaches the check of a new address."""
    async with running_fake_ha() as (_, ha_url), running_thief() as (thief, evil):
        gui = Admin(auth_mode, ha_url, monkeypatch)
        if auth_mode == "entra":
            gui.access.set_entra_user_role(f"entra:{gui.sub}", READER, "test")
        else:
            gui.access.ha_user_seen("u-admin", "Adam", False)
            gui.access.set_ha_user_role("u-admin", READER, "test")
        async with await gui.client() as client:
            as_reader = await client.post(
                "/admin/setup", data={"url": evil, "token": ""}, headers=SAME_ORIGIN
            )
            assert as_reader.status_code == 303  # to the sign-in, nothing checked
        gui2 = Admin(auth_mode, ha_url, monkeypatch)
        async with await gui2.client() as client:
            for headers in (
                {"sec-fetch-site": "cross-site"},
                {"sec-fetch-site": "same-site"},
                {"origin": "https://evil.example"},
            ):
                resp = await client.post(
                    "/admin/setup", data={"url": evil, "token": ""}, headers=headers
                )
                assert resp.status_code == 403, headers
        assert thief.tokens == []
        assert gui.saved == gui2.saved == []


@pytest.mark.parametrize(
    "pending",
    [
        "x",
        "not-a-sealed-blob",
        # sealed with another key (another installation's form)
        seal("o" * 40, '{"url": "EVIL", "token": "test-token"}'),
    ],
)
async def test_instance_reset_takes_no_address_from_the_form(
    pending: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reset (ADR 096) contacts the stored connection or a connection sealed by the
    server; a forged ``pending`` field is refused before any connection."""
    async with running_fake_ha() as (_, ha_url), running_thief() as (thief, evil):
        gui = Admin("entra", ha_url, monkeypatch)
        async with await gui.client() as client:
            resp = await client.post(
                "/admin/instance/reset",
                data={"pending": pending.replace("EVIL", evil), "url": evil, "token": ""},
                headers=SAME_ORIGIN,
            )
        assert resp.status_code == 400, resp.text
        assert "expired" in resp.text
        assert thief.tokens == []


async def test_instance_reset_uses_a_connection_sealed_by_this_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Positive control of the test above: a ``pending`` value sealed with this
    server's key is taken, so the forged ones are refused for their seal."""
    async with running_fake_ha() as (_, ha_url), running_thief() as (thief, evil):
        gui = Admin("entra", ha_url, monkeypatch)
        sealed = seal("k" * 40, json.dumps({"url": evil, "token": NEW_TOKEN}))
        async with await gui.client() as client:
            resp = await client.post(
                "/admin/instance/reset", data={"pending": sealed}, headers=SAME_ORIGIN
            )
        assert "expired" not in resp.text
        assert NEW_TOKEN in thief.tokens


# ---- sign-in through Home Assistant: two-factor authentication -------------------------


class FakeHALogin:
    """HomeAssistantLogin with the user that HA returns for the code."""

    def __init__(self, user: HAUser) -> None:
        self.user = user
        self.ha_auth_url = "https://ha.example.org"

    def authorize_url(self, state: str) -> str:
        return f"{self.ha_auth_url}/auth/authorize?state={state}&client_id={BASE}/"

    async def exchange(self, code: str) -> HAUser:
        return self.user


async def _sign_in_through_ha(user: HAUser, *, require_mfa: bool = True) -> httpx2.Response:
    admin = AdminApp(
        _settings("ha", ha_url="http://ha.invalid:8123", ha_require_mfa=require_mfa),
        data=None,
        audit=MemoryAuditSink(),
        access=MemoryAccessStore(),
        ha_login=FakeHALogin(user),  # type: ignore[arg-type]
    )
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=admin.build()), base_url=BASE
    ) as client:
        start = await client.get("/admin/login")
        assert start.status_code == 303, start.text
        state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
        return await client.get("/admin/auth/callback", params={"code": "c", "state": state})


async def test_ha_sign_in_of_an_admin_with_two_factor_reaches_the_gui() -> None:
    """Positive control of the finding below."""
    done = await _sign_in_through_ha(HAUser("u1", "Adam", False, True, mfa=True))
    assert done.status_code == 303
    assert done.headers["location"].endswith("/admin/")
    assert f"{SESSION_COOKIE}=" in done.headers.get("set-cookie", "")


async def test_ha_sign_in_without_a_role_is_refused() -> None:
    done = await _sign_in_through_ha(HAUser("u2", "Nora", False, False, mfa=True))
    assert done.status_code == 403
    assert f"{SESSION_COOKIE}=" not in done.headers.get("set-cookie", "")


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="G3 (nizka, rozhodne MD): XOMTRA_HA_REQUIRE_MFA (default true) applies only "
    "to the Claude connector. The admin GUI signs in an HA administrator without "
    "two-factor authentication, and the GUI issues personal MCP tokens with the role "
    "xomtra.Admin and manages the connection, roles and the Reader filter. HLD kap. 9 "
    "says 2FA povinne; docs/setup/ha-login.md says connector only. In the local access "
    "mode (the default) no sign-in of xomtra checks 2FA at all.",
)
async def test_ha_sign_in_without_two_factor_is_refused_when_it_is_required() -> None:
    done = await _sign_in_through_ha(HAUser("u1", "Adam", False, True, mfa=False))
    assert f"{SESSION_COOKIE}=" not in done.headers.get("set-cookie", "")
    assert done.status_code != 500


async def test_ha_sign_in_without_two_factor_when_not_required() -> None:
    """XOMTRA_HA_REQUIRE_MFA=false: the documented opt-out keeps working after a fix."""
    done = await _sign_in_through_ha(
        HAUser("u1", "Adam", False, True, mfa=False), require_mfa=False
    )
    assert done.status_code == 303
