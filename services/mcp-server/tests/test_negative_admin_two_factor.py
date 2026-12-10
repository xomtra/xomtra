"""Negative tests of two-factor authentication for the admin GUI sign-in (ADR 115).

Independent of the author of the fix (ADR 104 point 3). ADR 115 makes
``XOMTRA_HA_REQUIRE_MFA`` apply to every sign-in with a Home Assistant account: the
Claude connector and the admin GUI. Ingress (add-on) and Entra ID stay outside, by
decision. These tests attack the admin GUI path end to end: the real
``HomeAssistantLogin`` against a fake Home Assistant, malformed or forged
``mfa_modules`` in HA's reply, sessions from before a change of the setting, toggling
the setting, forged Ingress headers outside Ingress, the parsing of the variable in both
services and the compose file, and what a refusal shows and records.

The one finding, N193-1 (any truthy ``enabled`` counted as 2FA, low), was fixed in
#193; its cases (``enabled-string``, ``enabled-one``) now pass without a marker.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest
import yaml
from pydantic import SecretStr, ValidationError

from xomtra_mcp import ha_auth
from xomtra_mcp.access import MemoryAccessStore
from xomtra_mcp.admin.app import SESSION_COOKIE, AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.ha_auth import HomeAssistantLogin, HomeAssistantTokenVerifier, RoleMap
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA, running_fake_ha

BASE = "https://xomtra.lan"
CODE = "code-from-home-assistant"
REFRESH = "refresh-token-of-the-admin-sign-in"
COMPOSE = Path(__file__).resolve().parents[3] / "deploy" / "compose" / "compose.yaml"
TOTP_ON = [{"id": "totp", "name": "Authenticator app", "enabled": True}]


def _reply(modules: Any = TOTP_ON, *, admin: bool = True, **extra: Any) -> dict[str, Any]:
    reply: dict[str, Any] = {
        "id": "u-adam",
        "name": "Adam",
        "is_owner": False,
        "is_admin": admin,
        "credentials": [],
        **extra,
    }
    if modules is not _MISSING:
        reply["mfa_modules"] = modules
    return reply


_MISSING = object()


@pytest.fixture
async def fake_ha() -> AsyncIterator[tuple[FakeHA, str]]:
    async with running_fake_ha() as running:
        yield running


class HAHttp:
    """The HTTP side of Home Assistant's sign-in: /auth/token and /auth/revoke."""

    def __init__(self) -> None:
        self.codes: list[str] = []
        self.revoked: list[str] = []

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        form = parse_qs(request.content.decode())
        if request.url.path == "/auth/token":
            self.codes.append(form["code"][0])
            return httpx2.Response(
                200,
                json={"access_token": VALID_TOKEN, "refresh_token": REFRESH, "expires_in": 1800},
            )
        if request.url.path == "/auth/revoke":
            self.revoked.append(form["token"][0])
            return httpx2.Response(200)
        return httpx2.Response(404)


def _settings(**extra: Any) -> AdminSettings:
    values: dict[str, Any] = {
        "auth_mode": "ha",
        "access_mode": "local",
        "base_url": BASE,
        "ha_url": "http://ha.invalid:8123",
        "ha_auth_url": "https://ha.example.org",
        "admin_session_key": SecretStr("2" * 40),
    }
    return AdminSettings(**(values | extra))


class Site:
    """The admin GUI of a compose installation that signs in through a (fake) HA."""

    def __init__(
        self,
        ha_url: str,
        *,
        require_mfa: bool = True,
        access: MemoryAccessStore | None = None,
    ) -> None:
        self.http = HAHttp()
        self.audit = MemoryAuditSink()
        self.access = access or MemoryAccessStore()
        login = HomeAssistantLogin(
            ha_url=ha_url,
            ha_auth_url="https://ha.example.org",
            client_id=f"{BASE}/",
            redirect_uri=f"{BASE}/admin/auth/callback",
            http=httpx2.AsyncClient(transport=httpx2.MockTransport(self.http.handle)),
        )
        self.admin = AdminApp(
            _settings(ha_url=ha_url, ha_require_mfa=require_mfa),
            data=None,
            audit=self.audit,
            access=self.access,
            ha_login=login,
        )
        self.app = self.admin.build()

    def client(self, cookie: str | None = None) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app),
            base_url=BASE,
            cookies={SESSION_COOKIE: cookie} if cookie else None,
        )

    async def sign_in(self) -> httpx2.Response:
        async with self.client() as client:
            start = await client.get("/admin/login")
            assert start.status_code == 303, start.text
            state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
            return await client.get("/admin/auth/callback", params={"code": CODE, "state": state})

    def logins(self) -> list[Any]:
        return [r for r in self.audit.records if r.tool == "admin:login"]


def _session(resp: httpx2.Response) -> str | None:
    for header in resp.headers.get_list("set-cookie"):
        name, _, rest = header.partition("=")
        if name.strip() == SESSION_COOKIE:
            value = rest.split(";", 1)[0]
            return value or None
    return None


# ---- HA's reply: what counts as "two-factor authentication on" ------------------------

#: name -> (mfa_modules in HA's reply of auth/current_user, or _MISSING; admitted)
REPLIES: dict[str, tuple[Any, bool]] = {
    "totp-on": (TOTP_ON, True),
    "one-of-two-on": (
        [{"id": "notify", "enabled": False}, {"id": "totp", "enabled": True}],
        True,
    ),
    "missing": (_MISSING, False),
    "null": (None, False),
    "empty": ([], False),
    "disabled": ([{"id": "totp", "name": "Authenticator app", "enabled": False}], False),
    "no-enabled-key": ([{"id": "totp", "name": "Authenticator app"}], False),
    "dict-not-list": ({"totp": {"enabled": True}}, False),
    "names-only": (["totp"], False),
    "nested-list": ([[{"id": "totp", "enabled": True}]], False),
}

PARAMS = [pytest.param(*value, id=name) for name, value in REPLIES.items()] + [
    pytest.param([{"id": "totp", "enabled": "false"}], False, id="enabled-string"),
    pytest.param([{"id": "totp", "enabled": 1}], False, id="enabled-one"),
]


@pytest.mark.parametrize(("modules", "admitted"), PARAMS)
async def test_admin_gui_and_connector_decide_the_same_on_every_reply(
    fake_ha: tuple[FakeHA, str], modules: Any, admitted: bool
) -> None:
    """End to end through the real HomeAssistantLogin: the admin GUI admits exactly the
    replies that the connector's verifier admits, and only real 2FA."""
    fake, url = fake_ha
    fake.results["auth/current_user"] = _reply(modules)
    site = Site(url)
    done = await site.sign_in()
    assert site.http.codes == [CODE]
    assert (done.status_code == 303) is admitted, done.text
    assert (_session(done) is not None) is admitted

    verifier = HomeAssistantTokenVerifier(
        pairing_key=b"k" * 32,
        ha_url=url,
        role_map=RoleMap.parse(ha_auth.DEFAULT_ROLE_MAP),
        store=MemoryAccessStore(),
        require_mfa=True,
        cache_seconds=0,
    )
    if admitted:
        await verifier.checked_claims(VALID_TOKEN)
    else:
        with pytest.raises(ha_auth.RefusedError, match="two-factor"):
            await verifier.checked_claims(VALID_TOKEN)


@pytest.mark.parametrize(
    "forged",
    [
        {"mfa": True},
        {"two_factor": True, "mfa_enabled": True},
        {"mfa_modules_enabled": True},
        {"credentials": [{"auth_provider_type": "totp", "auth_provider_id": None}]},
    ],
    ids=["mfa", "two_factor", "mfa_modules_enabled", "totp-credential"],
)
async def test_other_fields_than_mfa_modules_do_not_count(
    fake_ha: tuple[FakeHA, str], forged: dict[str, Any]
) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = _reply(_MISSING, **forged)
    done = await Site(url).sign_in()
    assert done.status_code == 403
    assert _session(done) is None


# ---- the callback itself ----------------------------------------------------------------


async def test_callback_without_a_started_sign_in_makes_no_session(
    fake_ha: tuple[FakeHA, str],
) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = _reply(TOTP_ON)
    site = Site(url)
    async with site.client() as client:
        for params in ({"code": CODE}, {"code": CODE, "state": "guessed"}, {"state": "x"}):
            resp = await client.get("/admin/auth/callback", params=params)
            assert resp.status_code == 400, (params, resp.text)
            assert _session(resp) is None
    # The code never reaches HA, so no HA user is looked up or recorded.
    assert site.http.codes == []
    assert site.access.ha_users() == []


async def test_refused_sign_in_revokes_the_ha_token_and_leaves_nothing(
    fake_ha: tuple[FakeHA, str],
) -> None:
    """The HA session of a refused sign-in is revoked like an accepted one; no admin
    session row, no session cookie, one audited denial, the user listed as waiting."""
    fake, url = fake_ha
    fake.results["auth/current_user"] = _reply([])
    site = Site(url)
    done = await site.sign_in()
    assert done.status_code == 403
    assert _session(done) is None
    assert site.http.revoked == [REFRESH]
    assert [(r.decision, r.error) for r in site.logins()] == [
        ("denied", "no two-factor authentication")
    ]
    assert [u.ha_user_id for u in site.access.ha_users()] == ["u-adam"]
    # Nothing secret in the audit record.
    record = repr(site.logins()[0])
    for secret in (VALID_TOKEN, REFRESH, CODE):
        assert secret not in record


async def test_refusal_page_shows_no_account_data(fake_ha: tuple[FakeHA, str]) -> None:
    """The page says what to do (both ways out) and nothing about the account or HA."""
    fake, url = fake_ha
    fake.results["auth/current_user"] = {
        **_reply([]),
        "id": "u-<b>id</b>-7f3a",
        "name": "<script>alert(1)</script>Adam",
    }
    done = await Site(url).sign_in()
    assert done.status_code == 403
    text = done.text
    assert "two-factor" in text
    assert "XOMTRA_HA_REQUIRE_MFA=false" in text
    assert "security risk" in text
    for leaked in ("<script>", "alert(1)", "u-<b>id", "7f3a", url, "127.0.0.1", VALID_TOKEN, CODE):
        assert leaked not in text, leaked


async def test_without_a_role_the_refusal_does_not_reveal_the_2fa_state(
    fake_ha: tuple[FakeHA, str],
) -> None:
    """A user without a role learns only that, whether 2FA is on or not (same pages)."""
    fake, url = fake_ha
    pages = []
    for modules in (TOTP_ON, []):
        fake.results["auth/current_user"] = _reply(modules, admin=False)
        site = Site(url)
        done = await site.sign_in()
        assert done.status_code == 403
        assert "two-factor" not in done.text
        assert [r.error for r in site.logins()] == ["no role in xomtra"]
        pages.append(done.text)
    assert pages[0] == pages[1]


# ---- sessions and changes of the setting ------------------------------------------------


async def test_toggling_the_setting_takes_effect_at_the_next_sign_in(
    fake_ha: tuple[FakeHA, str],
) -> None:
    fake, url = fake_ha
    fake.results["auth/current_user"] = _reply([])
    access = MemoryAccessStore()
    for require, status in ((True, 403), (False, 303), (True, 403), (False, 303)):
        site = Site(url, require_mfa=require, access=access)
        done = await site.sign_in()
        assert done.status_code == status, (require, done.text)


async def test_session_from_before_the_setting_keeps_its_hours(
    fake_ha: tuple[FakeHA, str],
) -> None:
    """ADR 115 point 4, accepted: a session started with XOMTRA_HA_REQUIRE_MFA=false
    stays valid for its hours (at most 24) after the setting turns true; only a new
    sign-in is refused. Pinned here so that a change is a decision, not an accident."""
    fake, url = fake_ha
    fake.results["auth/current_user"] = _reply([])
    access = MemoryAccessStore()
    before = await Site(url, require_mfa=False, access=access).sign_in()
    cookie = _session(before)
    assert before.status_code == 303
    assert cookie

    after = Site(url, require_mfa=True, access=access)
    async with after.client(cookie) as client:
        page = await client.get("/admin/")
    assert page.status_code == 200
    assert (await after.sign_in()).status_code == 403


async def test_signing_out_ends_the_session_from_before(fake_ha: tuple[FakeHA, str]) -> None:
    """The way out of the accepted case above: signing out ends that session for good."""
    fake, url = fake_ha
    fake.results["auth/current_user"] = _reply([])
    access = MemoryAccessStore()
    cookie = _session(await Site(url, require_mfa=False, access=access).sign_in())
    assert cookie
    after = Site(url, require_mfa=True, access=access)
    async with after.client(cookie) as client:
        out = await client.post(
            "/admin/logout", headers={"sec-fetch-site": "same-origin", "origin": BASE}
        )
        assert out.status_code == 303
    async with after.client(cookie) as client:
        page = await client.get("/admin/")
    assert page.status_code == 303
    assert page.headers["location"].endswith("/admin/login")


# ---- Ingress stays an exception only behind Ingress -------------------------------------

FORGED_INGRESS = {
    "x-remote-user-id": "u-adam",
    "x-remote-user-name": "adam",
    "x-remote-user-display-name": "Adam",
    "x-remote-user-groups": "system-admin",
    "x-ingress-path": "/api/hassio_ingress/abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG",
}


@pytest.mark.parametrize("path", ["/admin/", "/admin/tokens", "/admin/users", "/admin/auth/check"])
async def test_forged_ingress_headers_do_not_sign_in_outside_the_add_on(
    fake_ha: tuple[FakeHA, str], path: str
) -> None:
    """Compose (XOMTRA_AUTH_MODE=ha): Supervisor headers from a browser sign in nobody,
    so the Ingress exception of ADR 115 cannot skip the 2FA check."""
    _, url = fake_ha
    site = Site(url)
    async with site.client() as client:
        resp = await client.get(path, headers=FORGED_INGRESS)
    assert resp.status_code in {302, 303}, (path, resp.status_code)
    assert resp.headers["location"].endswith("/admin/login"), resp.headers
    assert _session(resp) is None


async def test_ingress_mode_refuses_headers_not_from_the_supervisor() -> None:
    """Add-on (XOMTRA_AUTH_MODE=ingress): only the Supervisor's proxy may name the user."""
    admin = AdminApp(
        _settings(auth_mode="ingress", ingress_proxy="172.30.32.2"),
        data=None,
        audit=MemoryAuditSink(),
        access=MemoryAccessStore(),
    )
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=admin.build(), client=("192.0.2.50", 40000)),
        base_url=BASE,
    ) as client:
        for path in ("/", "/tokens", "/auth/callback"):
            resp = await client.get(path, headers=FORGED_INGRESS)
            assert resp.status_code == 403, (path, resp.text)
            assert resp.text == "Only Home Assistant Ingress"
    # Positive control: the same request from the Supervisor's proxy passes this gate.
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=admin.build(), client=("172.30.32.2", 40000)),
        base_url=BASE,
    ) as client:
        for path in ("/", "/tokens"):
            resp = await client.get(path, headers=FORGED_INGRESS)
            assert resp.status_code == 200, (path, resp.text)


# ---- the variable: one meaning in both services and in compose -------------------------

VALUES: dict[str, bool | None] = {
    "true": True,
    "1": True,
    "yes": True,
    "false": False,
    "False": False,
    "0": False,
    "off": False,
    # Not a boolean: the service must not start rather than silently drop 2FA.
    "": None,
    "flase": None,
    " false": None,
    "false # risk": None,
}


@pytest.mark.parametrize(("raw", "expected"), VALUES.items(), ids=repr)
def test_both_services_read_the_variable_alike(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: bool | None
) -> None:
    for name in list(os.environ):
        if name.startswith("XOMTRA_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XOMTRA_AUTH_MODE", "none")
    monkeypatch.setenv("XOMTRA_ACCESS_MODE", "local")
    monkeypatch.setenv("XOMTRA_HA_REQUIRE_MFA", raw)
    for cls in (Settings, AdminSettings):
        if expected is None:
            with pytest.raises(ValidationError):
                cls()
        else:
            assert cls().ha_require_mfa is expected, cls


def test_unset_variable_requires_two_factor(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("XOMTRA_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XOMTRA_AUTH_MODE", "none")
    monkeypatch.setenv("XOMTRA_ACCESS_MODE", "local")
    assert Settings().ha_require_mfa is True
    assert AdminSettings().ha_require_mfa is True


def test_compose_passes_one_variable_to_the_connector_and_the_admin_gui() -> None:
    """The opt-out block edits .env once; both services must read the same value with
    the same default, or one of them would keep (or drop) 2FA on its own."""
    services = yaml.safe_load(COMPOSE.read_text())["services"]
    values = {
        name: (svc.get("environment") or {}).get("XOMTRA_HA_REQUIRE_MFA")
        for name, svc in services.items()
        if isinstance(svc.get("environment"), dict)
        and (svc["environment"].get("XOMTRA_AUTH_MODE") is not None)
        # Caddy reads the sign-in only to pick the /mcp filter (RM-043 PR 5), never 2FA.
        and name != "caddy"
    }
    assert len(values) >= 2, values
    assert set(values.values()) == {"${XOMTRA_HA_REQUIRE_MFA:-true}"}, values
