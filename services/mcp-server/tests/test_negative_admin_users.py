"""Negative tests of the admin menu PR 4 (Users, Claude connectors on MCP tokens, the
role of a new token), written by another session than the code (ADR 104).

What must be refused: other roles than Admin get neither the users nor the redirect of
the former page Access, cannot change roles or disconnect anyone, do not see the Claude
connectors on their tokens page and cannot issue a token above their role; behind
Home Assistant Ingress (add-on) there are no users at all.

These tests came as xomtra#166 against the code of #165. Findings were kept as strict
xfail (``NEG-U<n>``); NEG-U1 failed there, was fixed in #165 and lost its marker.
"""

import hashlib
import hmac
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr

from xomtra_mcp.access import ADMIN, READER, MemoryAccessStore
from xomtra_mcp.admin.app import SESSION_COOKIE, AdminApp
from xomtra_mcp.admin.config import PREFIX, AdminSettings
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.tokens import MemoryTokenStore, token_hash
from xomtra_testing.roles import give_role

BASE = "https://xomtra.lan"
SAME_ORIGIN = {"sec-fetch-site": "same-origin", "origin": BASE}
TENANT = "00000000-0000-0000-0000-0000000000aa"
ROLE_REFUSED = "Your role may not open this page"
CROSS_SITE = "Cross-site request refused"

# Names that only the user list or the connector list shows.
SECRET_NAMES = ("Admina Secretova", "Petr Connector", "Rita Reader", "Nora Norole")


# ---- set-up ---------------------------------------------------------------------------


def _settings(auth_mode: str, access_mode: str) -> AdminSettings:
    extra: dict[str, Any] = {}
    if auth_mode == "entra":
        extra = {
            "entra_tenant_id": TENANT,
            "entra_client_id": "client",
            "entra_client_secret": SecretStr("secret"),
        }
    return AdminSettings(
        auth_mode=auth_mode,  # type: ignore[arg-type]
        access_mode=access_mode,  # type: ignore[arg-type]
        base_url=BASE,  # type: ignore[arg-type]
        ha_url="http://ha.invalid:8123",
        ha_auth_url="https://ha.example.org",
        admin_session_key=SecretStr("n" * 40),
        **extra,
    )


class Setup:
    """An admin GUI with an admin, a Reader, a user without a role and a signed-in
    Claude connector of another user."""

    def __init__(self, auth_mode: str = "ha", access_mode: str = "local") -> None:
        self.auth_mode = auth_mode
        self.access = MemoryAccessStore()
        self.audit = MemoryAuditSink()
        self.tokens = MemoryTokenStore(role_of=self.access.principal_role)
        if auth_mode == "entra":
            self.ids = {
                "admin": f"{TENANT}:o-admin",
                "reader": f"{TENANT}:o-reader",
                "norole": f"{TENANT}:o-norole",
            }
            self.access.entra_user_seen(f"entra:{self.ids['admin']}", SECRET_NAMES[0], "a", None)
            give_role(
                self.access, f"entra:{self.ids['admin']}", ADMIN, "test"
            )  # ADR 126 A2: no seeding
            self.access.entra_user_seen(f"entra:{self.ids['reader']}", SECRET_NAMES[2], "r", None)
            give_role(
                self.access, f"entra:{self.ids['reader']}", READER, "test"
            )  # ADR 126 A2: no seeding
            self.access.entra_user_seen(f"entra:{self.ids['norole']}", SECRET_NAMES[3], "n", None)
        else:
            self.ids = {"admin": "u-admin", "reader": "u-reader", "norole": "u-norole"}
            self.access.ha_user_seen("u-admin", SECRET_NAMES[0], True)
            self.access.ha_user_seen("u-reader", SECRET_NAMES[2], False)
            self.access.set_ha_user_role("u-reader", READER, "test")
            self.access.ha_user_seen("u-norole", SECRET_NAMES[3], False)
            self.access.ha_user_seen("u-petr", SECRET_NAMES[1], False)
            self.access.set_ha_user_role("u-petr", READER, "test")
        # A Claude connector of another user (public mode with HA sign-in lists it).
        self.access.session_touch("rt-petr", "ha", "u-petr", SECRET_NAMES[1], 180)
        self.admin = AdminApp(
            _settings(auth_mode, access_mode),
            data=None,
            audit=self.audit,
            tokens=self.tokens,
            access=self.access,
        )
        self.app = self.admin.build()

    async def client(self, who: str) -> httpx2.AsyncClient:
        idp = "entra" if self.auth_mode == "entra" else "ha"
        sub = self.ids[who]
        cookie = await self.admin.start_session({"idp": idp, "sub": sub, "username": who})
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app),
            base_url=BASE,
            cookies={SESSION_COOKIE: cookie},
        )


MODES = [("ha", "local"), ("ha", "public"), ("entra", "local"), ("entra", "public")]


def _no_user_list(resp: httpx2.Response) -> None:
    for name in SECRET_NAMES:
        assert name not in resp.text, name
    assert "Home Assistant users" not in resp.text
    assert "/access/role" not in resp.text
    assert "/access/disconnect" not in resp.text


# ---- 1. Users and Access: 403 without Location for a Reader ---------------------------


@pytest.mark.parametrize(("auth_mode", "access_mode"), MODES)
@pytest.mark.parametrize(
    "path",
    [
        "/users",
        "/access",
        "/access?next=https://evil.example",
        "/users?id=u-admin",
    ],
)
async def test_reader_gets_403_without_location(
    auth_mode: str, access_mode: str, path: str
) -> None:
    s = Setup(auth_mode, access_mode)
    async with await s.client("reader") as client:
        resp = await client.get(f"{PREFIX}{path}")
        head = await client.head(f"{PREFIX}{path}")
    assert resp.status_code == 403
    assert "location" not in resp.headers
    assert ROLE_REFUSED in resp.text
    _no_user_list(resp)
    assert head.status_code == 403
    assert "location" not in head.headers


@pytest.mark.parametrize(("auth_mode", "access_mode"), MODES)
@pytest.mark.parametrize("path", ["/users", "/access"])
async def test_user_without_role_is_signed_out_not_shown(
    auth_mode: str, access_mode: str, path: str
) -> None:
    """A user without a role has no session at all: only the way to the sign-in."""
    s = Setup(auth_mode, access_mode)
    async with await s.client("norole") as client:
        resp = await client.get(f"{PREFIX}{path}")
    assert resp.status_code == 303
    assert resp.headers["location"] == f"{PREFIX}/login"
    _no_user_list(resp)


@pytest.mark.parametrize("path", ["/users", "/access"])
async def test_anonymous_gets_the_sign_in_only(path: str) -> None:
    s = Setup("ha", "public")
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=s.app), base_url=BASE
    ) as client:
        resp = await client.get(f"{PREFIX}{path}")
        forged = await client.get(
            f"{PREFIX}{path}",
            headers={
                "x-remote-user-id": "u-admin",
                "x-remote-user-groups": "system-admin",
                "x-ingress-path": "/api/hassio_ingress/x",
            },
        )
    for r in (resp, forged):
        assert r.status_code == 303
        assert r.headers["location"] == f"{PREFIX}/login"
        _no_user_list(r)


async def test_reader_refusals_are_audited_as_denied() -> None:
    s = Setup("ha", "local")
    async with await s.client("reader") as client:
        await client.get(f"{PREFIX}/users")
        await client.get(f"{PREFIX}/access")
    denied = {(r.tool, r.decision) for r in s.audit.records if r.decision == "denied"}
    assert ("admin:users", "denied") in denied
    assert ("admin:access", "denied") in denied


@pytest.mark.parametrize(("auth_mode", "access_mode"), MODES)
async def test_admin_redirect_is_fixed_and_local(auth_mode: str, access_mode: str) -> None:
    """The 301 leads only to /users of this GUI, whatever the request carries."""
    s = Setup(auth_mode, access_mode)
    async with await s.client("admin") as client:
        plain = await client.get(f"{PREFIX}/access")
        query = await client.get(
            f"{PREFIX}/access",
            params={"next": "https://evil.example/", "redirect": "//evil.example"},
            headers={"host": "evil.example", "x-forwarded-host": "evil.example"},
        )
        users = await client.get(f"{PREFIX}/users")
    for r in (plain, query):
        assert r.status_code == 301
        assert r.headers["location"] == f"{PREFIX}/users"
        assert "evil" not in r.text
    assert users.status_code == 200
    assert SECRET_NAMES[2] in users.text  # the admin does see the users


async def test_demoted_admin_loses_users_at_once() -> None:
    """The role is read on every request (ADR 098 N5): a Reader now, no users."""
    s = Setup("ha", "local")
    async with await s.client("admin") as client:
        assert (await client.get(f"{PREFIX}/users")).status_code == 200
        s.access.users["u-admin"].is_admin = False
        s.access.set_ha_user_role("u-admin", READER, "test")
        resp = await client.get(f"{PREFIX}/users")
        old = await client.get(f"{PREFIX}/access")
    for r in (resp, old):
        assert r.status_code == 403
        assert "location" not in r.headers
        _no_user_list(r)


# ---- 2. POST actions of Users: refused by the role, not by the origin check -----------


def _actions(s: Setup) -> list[tuple[str, dict[str, str]]]:
    reader = s.ids["reader"]
    target = f"entra:{reader}" if s.auth_mode == "entra" else reader
    return [
        ("/access/role", {"id": target, "role": ADMIN}),
        ("/access/role", {"id": target, "role": ""}),
        ("/access/disconnect", {"id": "rt-petr"}),
        ("/access/disconnect-user", {"subject": "u-petr"}),
        ("/access/disconnect-user", {"subject": s.ids["admin"]}),
    ]


@pytest.mark.parametrize(("auth_mode", "access_mode"), MODES)
async def test_reader_posts_are_refused_by_the_role(auth_mode: str, access_mode: str) -> None:
    s = Setup(auth_mode, access_mode)
    before_role = s.access.principal_role(
        f"entra:{s.ids['reader']}" if auth_mode == "entra" else f"ha:{s.ids['reader']}"
    )
    async with await s.client("reader") as client:
        for path, data in _actions(s):
            resp = await client.post(f"{PREFIX}{path}", data=data, headers=SAME_ORIGIN)
            assert resp.status_code == 403, (path, data)
            assert ROLE_REFUSED in resp.text, (path, data)  # the role, not the origin
            assert CROSS_SITE not in resp.text
            assert "location" not in resp.headers
        # The Reader is still signed in and nothing changed.
        assert (await client.get(f"{PREFIX}/tokens")).status_code == 200
    after_role = s.access.principal_role(
        f"entra:{s.ids['reader']}" if auth_mode == "entra" else f"ha:{s.ids['reader']}"
    )
    assert before_role == after_role == READER
    assert s.access.rows["rt-petr"].revoked_at is None
    admin_rows = [r for r in s.access.rows.values() if r.subject == s.ids["admin"]]
    assert all(r.revoked_at is None for r in admin_rows)
    tools = {(r.tool, r.decision) for r in s.audit.records}
    assert ("admin:access_role", "denied") in tools
    assert ("admin:access_role", "allowed") not in tools
    assert ("admin:access_disconnect", "allowed") not in tools
    assert ("admin:access_disconnect_user", "allowed") not in tools


async def test_reader_posts_without_origin_headers_are_still_refused() -> None:
    """Without Sec-Fetch-Site and Origin the origin check passes; the role must hold."""
    s = Setup("ha", "public")
    async with await s.client("reader") as client:
        for path, data in _actions(s):
            resp = await client.post(f"{PREFIX}{path}", data=data)
            assert resp.status_code == 403, path
            assert ROLE_REFUSED in resp.text, path
    assert s.access.rows["rt-petr"].revoked_at is None
    assert s.access.users["u-reader"].role == READER


async def test_user_without_role_posts_go_to_sign_in() -> None:
    s = Setup("ha", "public")
    async with await s.client("norole") as client:
        for path, data in _actions(s):
            resp = await client.post(f"{PREFIX}{path}", data=data, headers=SAME_ORIGIN)
            assert resp.status_code == 303, path
            assert resp.headers["location"] == f"{PREFIX}/login"
    assert s.access.rows["rt-petr"].revoked_at is None
    assert s.access.users["u-norole"].role is None


async def test_reader_get_on_post_actions_does_nothing() -> None:
    s = Setup("ha", "public")
    async with await s.client("reader") as client:
        for path, data in _actions(s):
            resp = await client.get(f"{PREFIX}{path}", params=data)
            assert resp.status_code in {403, 405}, path
    assert s.access.rows["rt-petr"].revoked_at is None
    assert s.access.users["u-reader"].role == READER


# ---- 3. Claude connectors on MCP tokens: admins only ----------------------------------


async def test_public_ha_connectors_only_for_admins() -> None:
    s = Setup("ha", "public")
    async with await s.client("admin") as admin, await s.client("reader") as reader:
        mine = await admin.get(f"{PREFIX}/tokens")
        theirs = await reader.get(f"{PREFIX}/tokens")
    assert mine.status_code == 200
    assert "<h2>Connected assistants</h2>" in mine.text
    assert SECRET_NAMES[1] in mine.text
    assert f"{PREFIX}/access/disconnect" in mine.text
    assert theirs.status_code == 200
    assert "<h2>Connected assistants</h2>" not in theirs.text
    assert SECRET_NAMES[1] not in theirs.text
    assert "rt-petr" not in theirs.text
    assert "/access/disconnect" not in theirs.text
    assert "<button>Disconnect</button>" not in theirs.text


@pytest.mark.parametrize(("auth_mode", "access_mode"), [("ha", "local"), ("entra", "public")])
async def test_no_connectors_list_outside_public_ha(auth_mode: str, access_mode: str) -> None:
    """Connectors are listed only in the public mode with HA sign-in, even for admins."""
    s = Setup(auth_mode, access_mode)
    async with await s.client("admin") as admin:
        page = await admin.get(f"{PREFIX}/tokens")
    assert page.status_code == 200
    assert SECRET_NAMES[1] not in page.text
    assert "rt-petr" not in page.text


@pytest.mark.parametrize("auth_mode", ["ha", "entra"])
async def test_public_reader_cannot_issue_or_revoke_tokens(auth_mode: str) -> None:
    """Public mode with Entra: no personal tokens at all, also not a forged POST of a
    Reader. With HA sign-in /mcp takes them (ADR 126 O16): a forged Admin role still gives
    the Reader no Admin token."""
    s = Setup(auth_mode, "public")
    async with await s.client("reader") as reader:
        issue = await reader.post(
            f"{PREFIX}/tokens/issue",
            data={"description": "x", "role": ADMIN, "days": "30"},
            headers=SAME_ORIGIN,
        )
    if auth_mode == "entra":
        assert issue.status_code == 200  # the note of the public mode, no token form
        assert "value='xmt_" not in issue.text
        assert s.tokens.list() == []
    else:
        assert all(t.role != ADMIN for t in s.tokens.list())
    assert "<h2>Connected assistants</h2>" not in issue.text
    assert SECRET_NAMES[1] not in issue.text


async def test_public_entra_reader_tokens_page_has_no_admin_link() -> None:
    """NEG-U1 (fixed in #165): the Entra note is for admins only and links to Users."""
    s = Setup("entra", "public")
    async with await s.client("reader") as reader:
        page = await reader.get(f"{PREFIX}/tokens")
    assert page.status_code == 200
    assert f"{PREFIX}/access" not in page.text
    assert f"{PREFIX}/users" not in page.text


# ---- 4. Add-on (Ingress): no users ----------------------------------------------------

INGRESS_PATH = "/api/hassio_ingress/negusers"
INGRESS_ADMIN = {
    "x-ingress-path": INGRESS_PATH,
    "x-remote-user-id": "u-admin",
    "x-remote-user-name": "admin",
    "x-remote-user-groups": "system-admin",
}
INGRESS_READER = {
    **INGRESS_ADMIN,
    "x-remote-user-id": "u-reader",
    "x-remote-user-name": "reader",
    "x-remote-user-groups": "system-users",
}


def _ingress() -> tuple[AdminApp, Any, MemoryAccessStore]:
    settings = AdminSettings(auth_mode="ingress", access_mode="local", ingress_proxy="127.0.0.1")
    access = MemoryAccessStore()
    access.ha_user_seen("u-reader", SECRET_NAMES[2], False)
    access.set_ha_user_role("u-reader", READER, "test")
    access.ha_user_seen("u-petr", SECRET_NAMES[1], False)
    access.session_touch("rt-petr", "ha", "u-petr", SECRET_NAMES[1], 180)
    admin = AdminApp(
        settings,
        data=None,
        audit=MemoryAuditSink(),
        tokens=MemoryTokenStore(role_of=access.principal_role),
        access=access,
    )
    return admin, admin.build(), access


def _csrf(admin: AdminApp, user_id: str) -> str:
    msg = f"{user_id}|{INGRESS_PATH}".encode()
    return hmac.new(admin._csrf_key, msg, hashlib.sha256).hexdigest()


async def test_add_on_admin_gets_no_users() -> None:
    _admin, app, _ = _ingress()
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://addon"
    ) as client:
        users = await client.get("/users", headers=INGRESS_ADMIN)
        old = await client.get("/access", headers=INGRESS_ADMIN)
        tokens = await client.get("/tokens", headers=INGRESS_ADMIN)
        overview = await client.get("/", headers=INGRESS_ADMIN)
    for r in (users, old):
        assert r.status_code == 303
        assert r.headers["location"] == f"{INGRESS_PATH}/tokens"
        _no_user_list(r)
    for page in (tokens, overview):
        assert page.status_code == 200
        assert f'href="{INGRESS_PATH}/users"' not in page.text
        assert f"{INGRESS_PATH}/access" not in page.text
        assert SECRET_NAMES[1] not in page.text  # no connectors list behind Ingress
        assert "<h2>Connected assistants</h2>" not in page.text


async def test_add_on_actions_of_users_change_nothing() -> None:
    admin, app, access = _ingress()
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://addon"
    ) as client:
        for path, data in [
            ("/access/role", {"id": "u-reader", "role": ""}),
            ("/access/disconnect", {"id": "rt-petr"}),
            ("/access/disconnect-user", {"subject": "u-petr"}),
        ]:
            resp = await client.post(
                path, headers=INGRESS_ADMIN, data={**data, "csrf": _csrf(admin, "u-admin")}
            )
            assert resp.status_code == 303, path
            assert resp.headers["location"] == f"{INGRESS_PATH}/tokens"
    assert access.users["u-reader"].role == READER
    assert access.rows["rt-petr"].revoked_at is None


async def test_add_on_reader_is_refused() -> None:
    admin, app, _ = _ingress()
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://addon"
    ) as client:
        for path in ("/users", "/access"):
            resp = await client.get(path, headers=INGRESS_READER)
            assert resp.status_code == 403, path
            assert "location" not in resp.headers
            _no_user_list(resp)
        post = await client.post(
            "/access/role",
            headers=INGRESS_READER,
            data={"id": "u-reader", "role": ADMIN, "csrf": _csrf(admin, "u-reader")},
        )
        assert post.status_code == 403
        assert ROLE_REFUSED in post.text
        tokens = await client.get("/tokens", headers=INGRESS_READER)
    assert f"{INGRESS_PATH}/users" not in tokens.text
    assert f"{INGRESS_PATH}/access" not in tokens.text


# ---- 5. The role of a new token -------------------------------------------------------


@pytest.mark.parametrize("auth_mode", ["ha", "entra"])
async def test_reader_has_no_role_choice_and_gets_a_reader_token(auth_mode: str) -> None:
    s = Setup(auth_mode, "local")
    async with await s.client("reader") as reader:
        page = await reader.get(f"{PREFIX}/tokens")
        assert page.status_code == 200
        assert "value=xomtra.Admin" not in page.text
        assert "type=radio name=role" not in page.text
        assert "Your role, xomtra.Admin" not in page.text
        issued = []
        for role in (ADMIN, " xomtra.Admin", "xomtra.admin", "", "xomtra.Bogus"):
            resp = await reader.post(
                f"{PREFIX}/tokens/issue",
                data={"description": f"t{role}", "role": role, "days": "30"},
                headers=SAME_ORIGIN,
            )
            assert resp.status_code == 200, role
            issued.append(resp.text.split("value='", 1)[1].split("'", 1)[0])
        # A role field sent twice: the last one must not win either.
        twice = await reader.post(
            f"{PREFIX}/tokens/issue",
            content=f"description=twice&days=30&role={READER}&role={ADMIN}",
            headers={**SAME_ORIGIN, "content-type": "application/x-www-form-urlencoded"},
        )
        assert twice.status_code == 200
        issued.append(twice.text.split("value='", 1)[1].split("'", 1)[0])
    for token in issued:
        info = s.tokens.verify(token_hash(token))
        assert info is not None
        assert info.role == READER
        assert info.effective_role == READER
    records = [r for r in s.audit.records if r.tool == "admin:token_issue"]
    assert records
    assert all(r.arguments["role"] == READER for r in records)


async def test_admin_role_choice_defaults_to_reader_and_rejects_unknown() -> None:
    s = Setup("ha", "local")
    async with await s.client("admin") as admin:
        page = await admin.get(f"{PREFIX}/tokens")
        bogus = await admin.post(
            f"{PREFIX}/tokens/issue",
            data={"description": "x", "role": "xomtra.Root", "days": "30"},
            headers=SAME_ORIGIN,
        )
        empty = await admin.post(
            f"{PREFIX}/tokens/issue",
            data={"description": "x", "days": "30"},
            headers=SAME_ORIGIN,
        )
    assert "<input type=radio name=role value=xomtra.Reader checked>" in page.text
    assert "name=role value=xomtra.Admin checked" not in page.text
    assert bogus.status_code == 400
    assert empty.status_code == 400  # no silent fallback to the admin's role
    assert s.tokens.list() == []


async def test_admin_token_follows_demotion() -> None:
    """An Admin token of a demoted admin acts as Reader (the role follows the user)."""
    s = Setup("ha", "local")
    async with await s.client("admin") as admin:
        resp = await admin.post(
            f"{PREFIX}/tokens/issue",
            data={"description": "laptop", "role": ADMIN, "days": "30"},
            headers=SAME_ORIGIN,
        )
    token = resp.text.split("value='", 1)[1].split("'", 1)[0]
    s.access.users["u-admin"].is_admin = False
    s.access.set_ha_user_role("u-admin", READER, "test")
    info = s.tokens.verify(token_hash(token))
    assert info is not None
    assert info.effective_role == READER


# ---- names from Home Assistant are text, not markup ----------------------------------

EVIL = "<script>alert(1)</script>'\"><img src=x onerror=alert(2)>"


async def test_names_in_users_and_connectors_are_escaped() -> None:
    """HA user names reach the Users page and the connectors on MCP tokens (moved
    there in this PR); both must show them as text."""
    s = Setup("ha", "public")
    s.access.ha_user_seen("u-evil", EVIL, False)
    s.access.session_touch("rt-evil'><b>", "ha", "u-evil", EVIL, 180)
    async with await s.client("admin") as admin:
        users = await admin.get(f"{PREFIX}/users")
        tokens = await admin.get(f"{PREFIX}/tokens")
    for page in (users, tokens):
        assert page.status_code == 200
        assert "<script>alert(1)" not in page.text
        assert "<img src=x" not in page.text
    assert "&lt;script&gt;" in tokens.text  # the connector row is there, escaped
    assert "value='rt-evil'><b>'" not in tokens.text
