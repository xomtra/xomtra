"""Authorization matrix of the admin GUI (ADR 103, 3a).

Every route of the admin GUI x every role x missing or forged headers -> the expected
outcome. The table below is the specification: a new route fails
``test_every_route_is_in_the_matrix`` until it is classified here, so a route cannot be
added without deciding who may use it.

The gate itself (``AdminApp.protected``) runs unchanged; only the page handlers behind it
are replaced by a stub that answers ``reached <name>``, so the matrix tests who gets
through, not what the pages show (those have their own tests).
"""

import asyncio
import hashlib
import hmac
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest
from pydantic import SecretStr
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from xomtra_mcp.access import ADMIN, READER, MemoryAccessStore
from xomtra_mcp.admin import app as app_module
from xomtra_mcp.admin import bootstrap
from xomtra_mcp.admin.app import EVERY_ROLE, SESSION_COOKIE, AdminApp
from xomtra_mcp.admin.bootstrap import MemoryBootstrapStore
from xomtra_mcp.admin.config import PREFIX, AdminSettings
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.ha_auth import HAUser
from xomtra_mcp.tokens import MemoryTokenStore

BASE = "https://xomtra.lan"
PROXY = "127.0.0.1"  # httpx's ASGITransport calls from here
INGRESS_PATH = "/api/hassio_ingress/matrix"

# ---- the specification ---------------------------------------------------------------

#: Pages and actions behind the role gate: name -> roles that may use them.
ADMIN_ONLY = frozenset({ADMIN})
PROTECTED: dict[str, frozenset[str]] = {
    "overview": ADMIN_ONLY,
    "diagnostics": ADMIN_ONLY,
    "catalog": ADMIN_ONLY,
    "drift": ADMIN_ONLY,
    "retention": ADMIN_ONLY,
    "retention_setting": ADMIN_ONLY,
    "audit": ADMIN_ONLY,
    "instance": ADMIN_ONLY,
    "ha": ADMIN_ONLY,
    "analysis": ADMIN_ONLY,
    "analysis_setting": ADMIN_ONLY,
    "time_zone_setting": ADMIN_ONLY,
    "news_setting": ADMIN_ONLY,  # ADR 075 part 2b: the switches of the card News
    "news_check_now": ADMIN_ONLY,  # ADR 075 part 2b-2: "check now" on the card News
    "answers": ADMIN_ONLY,
    "answers_change": ADMIN_ONLY,
    "answers_export": ADMIN_ONLY,
    "findings": ADMIN_ONLY,
    "finding_dismiss": ADMIN_ONLY,
    "finding_undismiss": ADMIN_ONLY,
    "drop_acknowledge": ADMIN_ONLY,  # ADR 165 point 11
    "users": ADMIN_ONLY,
    "access": ADMIN_ONLY,
    "access_role": ADMIN_ONLY,
    "access_disconnect": ADMIN_ONLY,
    "access_disconnect_user": ADMIN_ONLY,
    "platforms": ADMIN_ONLY,  # ADR 126 O14: allowed platforms of OAuth connectors
    "platform": ADMIN_ONLY,
    "reader": ADMIN_ONLY,
    "roles": ADMIN_ONLY,
    "reader_redirect": ADMIN_ONLY,
    "reader_filter": ADMIN_ONLY,
    # Every role: only their own tokens and how to connect (ADR 097 B7).
    "tokens": EVERY_ROLE,
    "token_issue": EVERY_ROLE,
    "token_revoke": EVERY_ROLE,
    # ADR 126 E: the own pending connectors; admins any (checked in the database).
    "connector_confirm": EVERY_ROLE,
    "connector_disconnect": EVERY_ROLE,
    "connect": EVERY_ROLE,
    "download_mcpb": EVERY_ROLE,
}

#: Routes outside the role gate, each with the reason. A route here must either need no
#: user or check the user itself (and has its own row in the tests below).
PUBLIC: dict[str, str] = {
    "/healthz": "health check, no data",
    PREFIX: "redirect to /admin/",
    f"{PREFIX}/static.css": "static asset",
    f"{PREFIX}/fonts/{{name}}": "static asset (fixed allowlist of names)",
    f"{PREFIX}/favicon.svg": "static asset",
    f"{PREFIX}/ui.js": "static asset",
    f"{PREFIX}/tips.json": "static asset",
    f"{PREFIX}/login": "starts the sign-in",
    f"{PREFIX}/auth/callback": "ends the sign-in (state checked)",
    f"{PREFIX}/logout": "ends the own session",
    f"{PREFIX}/signed-out": "page after signing out, no data and no sign-in",
    f"{PREFIX}/setup": "own check: admin, or the one-time setup code (ADR 077)",
    f"{PREFIX}/instance/reset": "own check: admin, or the setup code (ADR 096)",
    f"{PREFIX}/auth/check": "own check: forward_auth of the Dagster UI, admins only",
}

# ---- the probe -----------------------------------------------------------------------


@dataclass(frozen=True)
class Gate:
    name: str
    path: str
    method: str


class Probe(AdminApp):
    """The real gate in front of stub pages that only say they were reached."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.gates: list[Gate] = []
        self._building: str | None = None
        super().__init__(*args, **kwargs)

    def protected(self, name: str, handler: Any, **kwargs: Any) -> Any:
        async def reached(_request: Request, _user: dict[str, Any]) -> Response:
            return PlainTextResponse(f"reached {name}")

        self.gates.append(Gate(name, "", ""))
        return super().protected(name, reached, **kwargs)


def gates_of(probe: Probe, app: Any) -> list[Gate]:
    """The protected routes as (gate name, path, method), in the order of build()."""
    names = iter(probe.gates)
    out = []
    for route in app.app.routes:
        assert isinstance(route, Route)
        qualname = getattr(route.endpoint, "__qualname__", "")
        if qualname.startswith("AdminApp.protected"):
            gate = next(names)
            method = "POST" if "POST" in (route.methods or ()) else "GET"
            out.append(Gate(gate.name, route.path, method))
    return out


def all_routes(app: Any) -> Iterator[tuple[str, Any]]:
    for route in app.app.routes:
        assert isinstance(route, Route)
        yield route.path, route.endpoint


# ---- session sign-in (Home Assistant or Entra, compose and VM) -------------------------

USERS = {
    # HA user id -> (is HA administrator, role given in xomtra)
    "u-admin": (True, None),
    "u-reader": (False, READER),
    "u-norole": (False, None),
}


def session_app() -> tuple[Probe, Any, MemoryAccessStore]:
    settings = AdminSettings(
        auth_mode="ha",
        access_mode="local",
        base_url=BASE,  # type: ignore[arg-type]
        ha_url="http://ha.invalid:8123",
        ha_auth_url="https://ha.example.org",
        admin_session_key=SecretStr("m" * 40),
    )
    access = MemoryAccessStore()
    for user_id, (is_admin, role) in USERS.items():
        access.ha_user_seen(user_id, user_id, is_admin)
        if role:
            access.set_ha_user_role(user_id, role, "matrix")
    probe = Probe(
        settings, data=None, audit=MemoryAuditSink(), tokens=MemoryTokenStore(), access=access
    )
    return probe, probe.build(), access


async def cookie_of(probe: Probe, user_id: str) -> str:
    return await probe.start_session({"idp": "ha", "sub": user_id, "username": user_id})


def session_client(app: Any, cookie: str | None = None) -> httpx2.AsyncClient:
    cookies = {SESSION_COOKIE: cookie} if cookie else None
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url=BASE, cookies=cookies
    )


SAME_ORIGIN = {"sec-fetch-site": "same-origin"}


async def request(client: httpx2.AsyncClient, gate: Gate, **kwargs: Any) -> httpx2.Response:
    headers = {**SAME_ORIGIN, **kwargs.pop("headers", {})}
    if gate.method == "POST":
        return await client.post(gate.path, headers=headers, **kwargs)
    return await client.get(gate.path, headers=headers, **kwargs)


def refused(resp: httpx2.Response, name: str) -> bool:
    """Not reached: refused, or sent to sign in or to the own tokens."""
    return resp.text != f"reached {name}" and resp.status_code in {302, 303, 400, 401, 403}


def to_login(resp: httpx2.Response) -> bool:
    return resp.status_code in {302, 303} and resp.headers["location"].endswith("/login")


# ---- tests ---------------------------------------------------------------------------


def test_every_route_is_in_the_matrix() -> None:
    """A new route fails here until it is classified in PROTECTED or PUBLIC."""
    probe, app, _ = session_app()
    gated = {g.name for g in gates_of(probe, app)}
    assert gated == set(PROTECTED), "classify new or removed gated routes in PROTECTED"
    paths = {path for path, endpoint in all_routes(app)}
    gated_paths = {g.path for g in gates_of(probe, app)}
    assert paths - gated_paths == set(PUBLIC), "classify new routes outside the gate in PUBLIC"


@pytest.mark.parametrize("user_id", sorted(USERS))
async def test_session_roles(user_id: str) -> None:
    """Each gated route x each signed-in role: reached exactly when the matrix says so."""
    probe, app, _ = session_app()
    is_admin, role = USERS[user_id]
    role = ADMIN if is_admin else role
    cookie = await cookie_of(probe, user_id)
    async with session_client(app, cookie) as client:
        for gate in gates_of(probe, app):
            resp = await request(client, gate)
            if role is not None and role in PROTECTED[gate.name]:
                assert resp.status_code == 200, (user_id, gate)
                assert resp.text == f"reached {gate.name}", (user_id, gate)
            elif role is None:
                # A user without a role has no session at all: sign in again.
                assert to_login(resp), (user_id, gate, resp.status_code)
            else:
                assert refused(resp, gate.name), (user_id, gate, resp.status_code)


@pytest.mark.parametrize(
    ("case", "cookie", "headers"),
    [
        ("no cookie", None, {}),
        ("forged cookie", "adm_forged", {}),
        ("cookie of another key", "eyJzaWQiOiJhZG1feCJ9.forged.sig", {}),
        (
            "Ingress headers without Ingress",
            None,
            {
                "x-remote-user-id": "u-admin",
                "x-remote-user-name": "u-admin",
                "x-remote-user-groups": "system-admin",
                "x-ingress-path": INGRESS_PATH,
            },
        ),
        ("forwarded user header", None, {"x-xomtra-user": "u-admin"}),
    ],
)
async def test_session_missing_or_forged(case: str, cookie: str | None, headers: dict) -> None:
    probe, app, _ = session_app()
    async with session_client(app, cookie) as client:
        for gate in gates_of(probe, app):
            resp = await request(client, gate, headers=headers)
            assert to_login(resp), (case, gate, resp.status_code)
        check = await client.get(f"{PREFIX}/auth/check", headers=headers)
        assert to_login(check), case
        reset = await client.post(f"{PREFIX}/instance/reset", headers={**SAME_ORIGIN, **headers})
        assert to_login(reset), (case, reset.status_code)


async def test_session_revoked_or_role_removed() -> None:
    """Sessions live in the database (ADR 098 N5): a change takes effect at once."""
    probe, app, access = session_app()
    gate = next(g for g in gates_of(probe, app) if g.name == "tokens")
    revoked, demoted = await cookie_of(probe, "u-admin"), await cookie_of(probe, "u-reader")
    access.revoke_user_sessions("u-admin", "matrix")
    access.set_ha_user_role("u-reader", None, "matrix")
    for cookie in (revoked, demoted):
        async with session_client(app, cookie) as client:
            assert to_login(await request(client, gate))


async def test_session_cross_site_posts_are_refused() -> None:
    """A signed-in admin's browser does not carry out another site's form."""
    probe, app, _ = session_app()
    cookie = await cookie_of(probe, "u-admin")
    async with session_client(app, cookie) as client:
        for gate in gates_of(probe, app):
            if gate.method != "POST":
                continue
            for headers in ({"sec-fetch-site": "cross-site"}, {"origin": "https://evil.example"}):
                resp = await client.post(gate.path, headers=headers)
                assert resp.status_code == 403, (gate, headers)
            # The same request from the GUI itself gets through: the refusal is the origin.
            ok = await client.post(gate.path, headers={"origin": BASE})
            assert ok.text == f"reached {gate.name}", gate


async def test_forward_auth_of_the_dagster_ui() -> None:
    probe, app, _ = session_app()
    expected = {"u-admin": 200, "u-reader": 302, "u-norole": 302}
    for user_id, status in expected.items():
        async with session_client(app, await cookie_of(probe, user_id)) as client:
            resp = await client.get(f"{PREFIX}/auth/check")
            assert resp.status_code == status, user_id


async def test_instance_reset_needs_an_admin() -> None:
    probe, app, _ = session_app()
    for user_id in ("u-reader", "u-norole"):
        async with session_client(app, await cookie_of(probe, user_id)) as client:
            resp = await client.post(f"{PREFIX}/instance/reset", headers=SAME_ORIGIN)
            assert to_login(resp), user_id


# ---- Home Assistant Ingress (add-on, ADR 070) ------------------------------------------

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


def ingress_app(proxy: str = PROXY) -> tuple[Probe, Any]:
    settings = AdminSettings(auth_mode="ingress", access_mode="local", ingress_proxy=proxy)
    access = MemoryAccessStore()
    access.ha_user_seen("u-reader", "reader", False)
    access.set_ha_user_role("u-reader", READER, "matrix")
    probe = Probe(
        settings, data=None, audit=MemoryAuditSink(), tokens=MemoryTokenStore(), access=access
    )
    return probe, probe.build()


def ingress_client(app: Any) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://addon")


def ingress_path(gate: Gate) -> str:
    """Behind Ingress the GUI sees its paths without /admin."""
    return gate.path.removeprefix(PREFIX) or "/"


def csrf(probe: Probe, user_id: str) -> str:
    msg = f"{user_id}|{INGRESS_PATH}".encode()
    return hmac.new(probe._csrf_key, msg, hashlib.sha256).hexdigest()


async def ingress_request(
    client: httpx2.AsyncClient, probe: Probe, gate: Gate, headers: dict[str, str]
) -> httpx2.Response:
    path = ingress_path(gate)
    if gate.method == "POST":
        token = csrf(probe, headers.get("x-remote-user-id", ""))
        return await client.post(path, headers=headers, data={"csrf": token})
    return await client.get(path, headers=headers)


@pytest.mark.parametrize(
    ("case", "headers", "role"),
    [
        ("HA administrator", ADMIN_HEADERS, ADMIN),
        ("HA user with the role Reader", READER_HEADERS, READER),
        ("HA user without a role", NOROLE_HEADERS, None),
    ],
)
async def test_ingress_roles(case: str, headers: dict[str, str], role: str | None) -> None:
    probe, app = ingress_app()
    async with ingress_client(app) as client:
        for gate in gates_of(probe, app):
            resp = await ingress_request(client, probe, gate, headers)
            if role is not None and role in PROTECTED[gate.name]:
                assert resp.text == f"reached {gate.name}", (case, gate, resp.status_code)
            else:
                assert refused(resp, gate.name), (case, gate, resp.status_code)


@pytest.mark.parametrize(
    ("case", "headers", "status"),
    [
        ("no user id", {k: v for k, v in ADMIN_HEADERS.items() if k != "x-remote-user-id"}, 403),
        ("empty user id", {**ADMIN_HEADERS, "x-remote-user-id": " "}, 403),
        ("no Ingress path", {k: v for k, v in ADMIN_HEADERS.items() if k != "x-ingress-path"}, 400),
        ("forged Ingress path", {**ADMIN_HEADERS, "x-ingress-path": "/admin"}, 400),
        ("no headers", {}, 400),
    ],
)
async def test_ingress_missing_or_forged(case: str, headers: dict[str, str], status: int) -> None:
    probe, app = ingress_app()
    async with ingress_client(app) as client:
        for gate in gates_of(probe, app):
            resp = await ingress_request(client, probe, gate, headers)
            assert resp.status_code == status, (case, gate, resp.status_code)
            assert resp.text != f"reached {gate.name}"


async def test_ingress_only_from_the_supervisor() -> None:
    """Requests that do not come from HA's Ingress proxy are refused before anything."""
    probe, app = ingress_app(proxy="172.30.32.2")
    async with ingress_client(app) as client:
        for gate in gates_of(probe, app):
            resp = await ingress_request(client, probe, gate, ADMIN_HEADERS)
            assert resp.status_code == 403, gate


async def test_ingress_posts_need_the_form_token() -> None:
    probe, app = ingress_app()
    async with ingress_client(app) as client:
        for gate in gates_of(probe, app):
            if gate.method != "POST":
                continue
            path = ingress_path(gate)
            missing = await client.post(path, headers=ADMIN_HEADERS)
            other = await client.post(
                path, headers=ADMIN_HEADERS, data={"csrf": csrf(probe, "u-reader")}
            )
            cross = await client.post(
                path,
                headers={**ADMIN_HEADERS, "sec-fetch-site": "cross-site"},
                data={"csrf": csrf(probe, "u-admin")},
            )
            for resp in (missing, other, cross):
                assert resp.status_code == 403, gate


async def test_ingress_without_groups_is_not_admin() -> None:
    """Fail-closed: a missing groups header is no proof of an HA administrator.

    Without Home Assistant to ask (no connection here), nobody may be xomtra.Admin.
    """
    probe, app = ingress_app()
    headers = {k: v for k, v in NOROLE_HEADERS.items() if k != "x-remote-user-groups"}
    async with ingress_client(app) as client:
        for gate in gates_of(probe, app):
            resp = await ingress_request(client, probe, gate, headers)
            assert refused(resp, gate.name), (gate, resp.status_code)


# ---- sign-in through Home Assistant: role and two-factor authentication (ADR 115) ------


class SignInLogin:
    """HomeAssistantLogin that returns a fixed HA user for any code."""

    ha_auth_url = "https://ha.example.org"

    def __init__(self, user: HAUser) -> None:
        self.user = user

    def authorize_url(self, state: str) -> str:
        return f"{self.ha_auth_url}/auth/authorize?state={state}"

    async def exchange(self, code: str) -> HAUser:
        return self.user


#: (HA user id, HA admin, 2FA on, XOMTRA_HA_REQUIRE_MFA or None = not set) -> HTTP status
SIGN_IN: dict[tuple[str, bool, bool, bool | None], int] = {
    # Not set: the default must refuse (fail-closed, ADR 115).
    ("u-admin", True, False, None): 403,
    ("u-admin", True, True, None): 303,
    ("u-admin", True, True, True): 303,
    ("u-admin", True, False, True): 403,
    ("u-admin", True, False, False): 303,
    ("u-reader", False, True, True): 303,
    ("u-reader", False, False, True): 403,
    ("u-reader", False, False, False): 303,
    ("u-norole", False, True, True): 403,
    ("u-norole", False, False, False): 403,
}


@pytest.mark.parametrize(("case", "status"), SIGN_IN.items(), ids=str)
async def test_ha_sign_in_matrix(case: tuple[str, bool, bool, bool | None], status: int) -> None:
    user_id, is_admin, mfa, require = case
    access = MemoryAccessStore()
    if user_id == "u-reader":
        access.ha_user_seen(user_id, user_id, is_admin)
        access.set_ha_user_role(user_id, READER, "matrix")
    audit = MemoryAuditSink()
    admin = AdminApp(
        AdminSettings(
            auth_mode="ha",
            access_mode="local",
            base_url=BASE,  # type: ignore[arg-type]
            ha_url="http://ha.invalid:8123",
            ha_auth_url="https://ha.example.org",
            admin_session_key=SecretStr("m" * 40),
            **({} if require is None else {"ha_require_mfa": require}),
        ),
        data=None,
        audit=audit,
        tokens=MemoryTokenStore(),
        access=access,
        ha_login=SignInLogin(HAUser(user_id, user_id, False, is_admin, mfa=mfa)),  # type: ignore[arg-type]
    )
    async with session_client(admin.build()) as client:
        start = await client.get(f"{PREFIX}/login")
        state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
        done = await client.get(f"{PREFIX}/auth/callback", params={"code": "c", "state": state})
    assert done.status_code == status, done.text
    session = f"{SESSION_COOKIE}=" in done.headers.get("set-cookie", "")
    assert session == (status == 303)
    logins = [r for r in audit.records if r.tool == "admin:login"]
    assert [r.decision for r in logins] == ["allowed" if status == 303 else "denied"]
    if status == 403 and user_id != "u-norole":
        assert logins[0].error == "no two-factor authentication"
        assert "two-factor" in done.text
        # Both ways out (ADR 115): turn on 2FA, or the opt-out with its risk.
        assert "XOMTRA_HA_REQUIRE_MFA=false" in done.text
        assert "security risk" in done.text
    # Refused or not, the user is listed so that an administrator sees who waits.
    assert any(u.ha_user_id == user_id for u in access.ha_users())


# ---- routes outside the gate that check the user themselves ---------------------------


class StorableResolver:
    """A Home Assistant connection entered on the setup page (ADR 077), none yet."""

    from_env = False
    storable = True

    def __init__(self) -> None:
        self.current: Any = None

    def get(self) -> Any:
        return self.current

    def invalidate(self) -> None:
        pass


def setup_app() -> tuple[Any, StorableResolver, MemoryBootstrapStore]:
    settings = AdminSettings(
        auth_mode="ha",
        access_mode="local",
        base_url=BASE,  # type: ignore[arg-type]
        admin_session_key=SecretStr("m" * 40),
        settings_key=SecretStr("k" * 40),
        audit_pg_host="postgres",
        audit_admin_password=SecretStr("pw"),
    )
    codes = MemoryBootstrapStore()
    admin = AdminApp(
        settings, data=None, audit=MemoryAuditSink(), tokens=MemoryTokenStore(), codes=codes
    )
    resolver = StorableResolver()
    admin.ha = resolver  # type: ignore[assignment]
    return admin.build(), resolver, codes


@pytest.mark.parametrize("code", ["", "AAAA-BBBB-CCCC-DDDD-EEEE-FFFF-GGGG-HHHH", "admin-purpose"])
async def test_setup_needs_a_valid_setup_code(code: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The connection form and its POST need the one-time setup code (ADR 077/098 N4)."""
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    saved: list[Any] = []
    monkeypatch.setattr(app_module, "save_connection", lambda *a, **_k: saved.append(a))
    app, resolver, codes = setup_app()
    if code == "admin-purpose":
        code = codes.issue(bootstrap.ADMIN)  # a real code, but for another purpose
    form = {"code": code, "url": "http://ha.example.org:8123", "token": "t"}
    async with session_client(app) as client:
        shown = await client.get(f"{PREFIX}/setup", params={"code": code})
        posted = await client.post(f"{PREFIX}/setup", data=form, headers=SAME_ORIGIN)
    # Without a code: the page that asks for one; with a wrong one: refused.
    assert shown.status_code == (403 if code else 200)
    assert posted.status_code == (403 if code else 200)
    for resp in (shown, posted):
        assert "name=token" not in resp.text
        assert "xomtra is not connected to Home Assistant yet" in resp.text
    assert saved == []
    assert resolver.current is None


async def test_setup_with_a_valid_code_shows_the_form() -> None:
    """Control for the test above: the same request with the right code gets the form."""
    app, _, codes = setup_app()
    code = codes.issue(bootstrap.SETUP)
    async with session_client(app) as client:
        shown = await client.get(f"{PREFIX}/setup", params={"code": code})
    assert shown.status_code == 200
    assert "name=token" in shown.text


async def test_setup_with_a_connection_needs_an_admin() -> None:
    app, resolver, _ = setup_app()
    resolver.current = object()
    async with session_client(app) as client:
        assert to_login(await client.get(f"{PREFIX}/setup"))


@pytest.mark.parametrize(
    "params", [{}, {"code": "c"}, {"state": "s"}, {"code": "c", "state": "forged"}]
)
async def test_callback_without_a_started_sign_in(params: dict[str, str]) -> None:
    """No session from a callback whose state this browser did not start."""
    _, app, _ = session_app()
    async with session_client(app) as client:
        resp = await client.get(f"{PREFIX}/auth/callback", params=params)
        assert resp.status_code in {303, 400}, resp.status_code
        assert SESSION_COOKIE not in resp.cookies
        assert to_login(await client.get(f"{PREFIX}/tokens"))


@pytest.mark.parametrize(
    ("case", "headers"), [("reader", READER_HEADERS), ("no role", NOROLE_HEADERS)]
)
async def test_ingress_instance_reset_and_setup(case: str, headers: dict[str, str]) -> None:
    probe, app = ingress_app()
    async with ingress_client(app) as client:
        token = csrf(probe, headers["x-remote-user-id"])
        reset = await client.post("/instance/reset", headers=headers, data={"csrf": token})
        setup = await client.get("/setup", headers=ADMIN_HEADERS)
    assert reset.status_code == 403, case
    assert setup.status_code == 404  # behind Ingress the add-on configures HA itself


async def _no_sleep(_seconds: float) -> None:
    return None
