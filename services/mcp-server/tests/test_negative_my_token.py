"""Negative tests of the admin menu PR 5 (My token), written by another session than
the code (ADR 104).

What must hold: every role other than Admin sees one menu item, My token, and a short
page with the form and its own tokens only; no tokens of others, no choice of the role
xomtra.Admin, no links to pages of the admin. A forged POST cannot issue an Admin token
and a token id of someone else cannot be revoked (IDOR). A user without a role gets no
page at all. In every mode (HA, Entra; local, public; add-on Ingress) and with names
and descriptions as text, not markup. The admin's page stays as it was.

These tests came as xomtra#168 against the code of #167 and found nothing; a later
finding would be kept as strict xfail (``NEG-T<n>``).
"""

import hashlib
import hmac
import re
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr

from xomtra_mcp.access import ADMIN, READER, MemoryAccessStore
from xomtra_mcp.admin.app import SESSION_COOKIE, AdminApp
from xomtra_mcp.admin.config import PREFIX, AdminSettings
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.tokens import MemoryTokenStore, TokenInfo, token_hash
from xomtra_testing.roles import give_role

BASE = "https://xomtra.lan"
SAME_ORIGIN = {"sec-fetch-site": "same-origin", "origin": BASE}
TENANT = "00000000-0000-0000-0000-0000000000bb"
EVIL = "<script>alert(1)</script>'\"><img src=x onerror=alert(2)>"

# Descriptions of tokens that only their owners (and the admin) may see.
ADMIN_DESC = "admin-laptop-secret"
OTHER_DESC = "other-reader-phone"
LEGACY_DESC = "legacy-shared-token"
MINE_DESC = "my-own-desktop"

# Texts and links of the admin page MCP tokens that other roles must not get.
ADMIN_ONLY_TEXT = (
    "type=radio name=role",
    "value=xomtra.Admin",
    "Your role, xomtra.Admin",
    "Limit to xomtra.Reader",
    "What the Reader sees",
    "Revoked tokens and changed roles take effect",
    "<h2>Connected assistants</h2>",
)
ADMIN_PAGES = (
    "/ha",
    "/instance",
    "/users",
    "/access",
    "/reader",
    "/roles",
    "/roles/xomtra.Reader",
    "/answers",
    "/catalog",
    "/drift",
    "/retention",
    "/analysis",
    "/audit",
    "/findings",
    "/setup",
    "/reset",
)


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
        admin_session_key=SecretStr("t" * 40),
        **extra,
    )


class Setup:
    """An admin, two Readers and a user without a role, each with tokens (except the
    last), and one legacy token from before the roles of users (no principal)."""

    def __init__(self, auth_mode: str = "ha", access_mode: str = "local") -> None:
        self.auth_mode = auth_mode
        self.access = MemoryAccessStore()
        self.audit = MemoryAuditSink()
        self.tokens = MemoryTokenStore(role_of=self.access.principal_role)
        self.secrets: dict[str, str] = {}
        if auth_mode == "entra":
            self.ids = {w: f"{TENANT}:o-{w}" for w in ("admin", "reader", "other", "norole")}
            self.principals = {w: f"entra:{i}" for w, i in self.ids.items()}
            self.access.entra_user_seen(self.principals["admin"], "Adam Admin", "a", None)
            give_role(
                self.access, self.principals["admin"], ADMIN, "test"
            )  # ADR 126 A2: no seeding
            self.access.entra_user_seen(self.principals["reader"], "Rita Reader", "r", None)
            give_role(
                self.access, self.principals["reader"], READER, "test"
            )  # ADR 126 A2: no seeding
            self.access.entra_user_seen(self.principals["other"], "Olga Other", "o", None)
            give_role(
                self.access, self.principals["other"], READER, "test"
            )  # ADR 126 A2: no seeding
            self.access.entra_user_seen(self.principals["norole"], "Nora Norole", "n", None)
        else:
            self.ids = {w: f"u-{w}" for w in ("admin", "reader", "other", "norole")}
            self.principals = {w: f"ha:{i}" for w, i in self.ids.items()}
            self.access.ha_user_seen("u-admin", "Adam Admin", True)
            self.access.ha_user_seen("u-reader", "Rita Reader", False)
            self.access.set_ha_user_role("u-reader", READER, "test")
            self.access.ha_user_seen("u-other", "Olga Other", False)
            self.access.set_ha_user_role("u-other", READER, "test")
            self.access.ha_user_seen("u-norole", "Nora Norole", False)
        self.admin_token = self._issue("Adam Admin", ADMIN_DESC, ADMIN, "admin")
        self.other_token = self._issue("Olga Other", OTHER_DESC, READER, "other")
        # A token from before ADR 097 B: no principal, the owner is only a name.
        self.legacy_token = self._issue("Rita Reader", LEGACY_DESC, READER, None)
        self.mine_token = self._issue("Rita Reader", MINE_DESC, READER, "reader")
        self.mine_secret = self.secrets[self.mine_token.id]
        self.admin = AdminApp(
            _settings(auth_mode, access_mode),
            data=None,
            audit=self.audit,
            tokens=self.tokens,
            access=self.access,
        )
        self.app = self.admin.build()

    def _issue(self, owner: str, desc: str, role: str, who: str | None) -> TokenInfo:
        info, secret = self.tokens.issue(
            owner=owner,
            description=desc,
            role=role,
            created_by=owner,
            expires_at=None,
            user_principal=self.principals[who] if who else None,
        )
        self.secrets[info.id] = secret
        return info

    def revoked(self, info: TokenInfo) -> bool:
        return next(t for t in self.tokens.list() if t.id == info.id).revoked_at is not None

    async def client(self, who: str) -> httpx2.AsyncClient:
        idp = "entra" if self.auth_mode == "entra" else "ha"
        cookie = await self.admin.start_session({"idp": idp, "sub": self.ids[who], "username": who})
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app),
            base_url=BASE,
            cookies={SESSION_COOKIE: cookie},
        )


MODES = [("ha", "local"), ("ha", "public"), ("entra", "local"), ("entra", "public")]
LOCAL_MODES = [("ha", "local"), ("entra", "local")]
# Where /mcp takes personal tokens (ADR 126 O16, #285): also the public mode with HA sign-in.
TOKEN_MODES = [*LOCAL_MODES, ("ha", "public")]


def _menu(text: str) -> list[str]:
    header = text.split("<header>", 1)[1].split("</header>", 1)[0]
    nav = header.split("<nav>", 1)[1].split("</nav>", 1)[0]
    return re.findall(r"<a href=\"[^\"]*\"[^>]*>([^<]+)</a>", nav)


def _local_links(text: str, prefix: str = PREFIX) -> set[str]:
    """Every href and form action inside this GUI, without the prefix and the query."""
    found = re.findall(r"(?:href|action)=['\"]([^'\"]*)['\"]", text)
    return {
        u[len(prefix) :].split("?", 1)[0] or "/"
        for u in found
        if u.startswith(prefix) and not u.startswith("//")
    }


def _assert_short_own_page(s: Setup, text: str, prefix: str = PREFIX) -> None:
    assert _menu(text) == ["My assistants"]
    assert "<h1>My assistants</h1>" in text
    assert "<title>My assistants · xomtra admin</title>" in text
    for snippet in ADMIN_ONLY_TEXT:
        assert snippet not in text, snippet
    for desc in (ADMIN_DESC, OTHER_DESC, LEGACY_DESC):
        assert desc not in text, desc
    for info in (s.admin_token, s.other_token, s.legacy_token):
        assert info.id not in text, info.id
    assert "Adam Admin" not in text
    assert "Olga Other" not in text
    links = _local_links(text, prefix)
    for path in ADMIN_PAGES:
        assert path not in links, path
    static = {"/favicon.svg", "/ui.js", "/static.css"}
    assert links - static <= {"/", "/tokens", "/tokens/issue", "/tokens/revoke", "/logout"}


# ---- 1. The page My token: short, own tokens only -------------------------------------


@pytest.mark.parametrize(("auth_mode", "access_mode"), TOKEN_MODES)
async def test_reader_sees_only_my_token_and_own_tokens(auth_mode: str, access_mode: str) -> None:
    s = Setup(auth_mode, access_mode)
    async with await s.client("reader") as client:
        # The public mode shows the form under the choice "from your LAN" (ADR 132).
        resp = await client.get(f"{PREFIX}/tokens?via=lan")
    assert resp.status_code == 200
    _assert_short_own_page(s, resp.text)
    assert MINE_DESC in resp.text
    assert s.mine_token.id in resp.text
    # The form issues only a Reader token, fixed on the page.
    assert f"action='{PREFIX}/tokens/issue'" in resp.text
    assert "<input type=hidden name=role value=xomtra.Reader>" in resp.text
    assert resp.text.count("<button>Revoke</button>") == 1
    assert {"/tokens", "/tokens/issue", "/tokens/revoke"} <= _local_links(resp.text)


@pytest.mark.parametrize(("auth_mode", "access_mode"), MODES)
async def test_reader_menu_is_my_token_on_every_page_it_reaches(
    auth_mode: str, access_mode: str
) -> None:
    """Also the pages around it: a refusal, the start and an error of the form."""
    s = Setup(auth_mode, access_mode)
    async with await s.client("reader") as client:
        refused = await client.get(f"{PREFIX}/audit")
        start = await client.get(f"{PREFIX}/")
        bad = await client.post(
            f"{PREFIX}/tokens/issue", data={"description": "", "days": "30"}, headers=SAME_ORIGIN
        )
    assert refused.status_code == 403
    assert _menu(refused.text) == ["My assistants"]
    assert start.status_code == 303
    assert start.headers["location"] == f"{PREFIX}/tokens"
    assert bad.status_code in {200, 400}
    assert _menu(bad.text) == ["My assistants"]
    for r in (refused, bad):
        for path in ADMIN_PAGES:
            assert path not in _local_links(r.text), path


@pytest.mark.parametrize(("auth_mode", "access_mode"), MODES)
async def test_user_without_role_gets_only_the_sign_in(auth_mode: str, access_mode: str) -> None:
    s = Setup(auth_mode, access_mode)
    before = len(s.tokens.list())
    async with await s.client("norole") as client:
        page = await client.get(f"{PREFIX}/tokens")
        issue = await client.post(
            f"{PREFIX}/tokens/issue",
            data={"description": "x", "role": ADMIN, "days": "30"},
            headers=SAME_ORIGIN,
        )
        revoke = await client.post(
            f"{PREFIX}/tokens/revoke", data={"id": s.admin_token.id}, headers=SAME_ORIGIN
        )
    for r in (page, issue, revoke):
        assert r.status_code == 303
        assert r.headers["location"] == f"{PREFIX}/login"
        assert ADMIN_DESC not in r.text
    assert len(s.tokens.list()) == before
    assert not s.revoked(s.admin_token)


async def test_reader_whose_role_is_taken_loses_the_page_at_once() -> None:
    s = Setup("ha", "local")
    async with await s.client("reader") as client:
        assert (await client.get(f"{PREFIX}/tokens")).status_code == 200
        s.access.set_ha_user_role("u-reader", None, "test")
        resp = await client.get(f"{PREFIX}/tokens")
    assert resp.status_code == 303
    assert resp.headers["location"] == f"{PREFIX}/login"
    assert MINE_DESC not in resp.text


async def test_demoted_admin_gets_my_token_not_every_token() -> None:
    """The role is read on every request: a demoted admin sees only own tokens."""
    s = Setup("ha", "local")
    async with await s.client("admin") as client:
        before = await client.get(f"{PREFIX}/tokens")
        s.access.users["u-admin"].is_admin = False
        s.access.set_ha_user_role("u-admin", READER, "test")
        after = await client.get(f"{PREFIX}/tokens")
    assert OTHER_DESC in before.text
    assert after.status_code == 200
    assert _menu(after.text) == ["My assistants"]
    assert ADMIN_DESC in after.text  # still their own token
    for desc in (OTHER_DESC, LEGACY_DESC, MINE_DESC):
        assert desc not in after.text, desc
    assert "type=radio name=role" not in after.text


@pytest.mark.parametrize("auth_mode", ["ha", "entra"])
async def test_public_reader_page_has_no_tokens_of_anyone(auth_mode: str) -> None:
    """Public mode: with Entra no personal tokens (the note); with HA sign-in /mcp takes
    them from the internet (ADR 126 O16), so the Reader sees only their own. Nothing of
    others either way."""
    s = Setup(auth_mode, "public")
    async with await s.client("reader") as client:
        resp = await client.get(f"{PREFIX}/tokens?via=lan")
    assert resp.status_code == 200
    assert _menu(resp.text) == ["My assistants"]
    if auth_mode == "entra":
        assert "only in the local access mode" in resp.text
        assert MINE_DESC not in resp.text
    else:
        assert "also works from the internet" in resp.text
        assert MINE_DESC in resp.text
    for snippet in ADMIN_ONLY_TEXT:
        assert snippet not in resp.text, snippet
    for desc in (ADMIN_DESC, OTHER_DESC, LEGACY_DESC):
        assert desc not in resp.text, desc
    for path in ADMIN_PAGES:
        assert path not in _local_links(resp.text), path


# ---- 2. Forged POST: no Admin token ---------------------------------------------------


@pytest.mark.parametrize(("auth_mode", "access_mode"), TOKEN_MODES)
async def test_forged_admin_role_issues_a_reader_token(auth_mode: str, access_mode: str) -> None:
    s = Setup(auth_mode, access_mode)
    forged = [
        f"description=a&days=30&role={ADMIN}",
        f"role={ADMIN}&description=b&days=30&role={ADMIN}",
        "description=c&days=30&role=xomtra.Admin%00",
        "description=d&days=30&ROLE=xomtra.Admin&role=xomtra.Reader",
        f"description=e&days=30&role={ADMIN}&roles={ADMIN}&is_admin=1",
    ]
    tokens = []
    async with await s.client("reader") as client:
        for body in forged:
            resp = await client.post(
                f"{PREFIX}/tokens/issue",
                content=body,
                headers={**SAME_ORIGIN, "content-type": "application/x-www-form-urlencoded"},
            )
            assert resp.status_code == 200, body
            assert ", xomtra.Admin)" not in resp.text, body
            tokens.append(resp.text.split("value='", 1)[1].split("'", 1)[0])
        # Without the origin headers the role holds as well.
        bare = await client.post(
            f"{PREFIX}/tokens/issue", data={"description": "f", "role": ADMIN, "days": "30"}
        )
        # Without Sec-Fetch-Site and Origin the origin check passes (a non-browser
        # client); the role must still cap the token.
        assert bare.status_code == 200
        tokens.append(bare.text.split("value='", 1)[1].split("'", 1)[0])
    for token in tokens:
        info = s.tokens.verify(token_hash(token))
        assert info is not None
        assert info.role == READER
        assert info.effective_role == READER
        assert info.user_principal == s.principals["reader"]
    assert not [t for t in s.tokens.list() if t.role == ADMIN and t.id != s.admin_token.id]
    issued = [r for r in s.audit.records if r.tool == "admin:token_issue"]
    assert issued
    assert all(r.arguments["role"] == READER for r in issued)


async def test_forged_cross_site_post_issues_nothing() -> None:
    s = Setup("ha", "local")
    before = len(s.tokens.list())
    async with await s.client("reader") as client:
        resp = await client.post(
            f"{PREFIX}/tokens/issue",
            data={"description": "x", "role": ADMIN, "days": "30"},
            headers={"sec-fetch-site": "cross-site", "origin": "https://evil.example"},
        )
    assert resp.status_code == 403
    assert len(s.tokens.list()) == before


async def test_new_token_page_of_a_reader_links_only_its_own_way() -> None:
    """The page of a new token: the token, how to connect, back to My token."""
    s = Setup("ha", "local")
    async with await s.client("reader") as client:
        resp = await client.post(
            f"{PREFIX}/tokens/issue",
            data={"description": "laptop", "role": ADMIN, "days": "30"},
            headers=SAME_ORIGIN,
        )
        download = await client.get(f"{PREFIX}/connect/xomtra.mcpb")
    assert resp.status_code == 200
    assert _menu(resp.text) == ["My assistants"]
    assert "xomtra.Reader" in resp.text
    links = _local_links(resp.text)
    for path in ADMIN_PAGES:
        assert path not in links, path
    for snippet in ADMIN_ONLY_TEXT:
        assert snippet not in resp.text, snippet
    # The download it offers works for the Reader (not a 403 behind the link).
    assert any(link.startswith("/connect/") for link in links)
    assert download.status_code == 200


# ---- 3. Revoke and list: own tokens only (IDOR on the token id) -----------------------


@pytest.mark.parametrize(("auth_mode", "access_mode"), TOKEN_MODES)
async def test_reader_cannot_revoke_tokens_of_others(auth_mode: str, access_mode: str) -> None:
    s = Setup(auth_mode, access_mode)
    async with await s.client("reader") as client:
        answers = []
        for token_id in (
            s.admin_token.id,
            s.other_token.id,
            s.legacy_token.id,  # same owner name, but no principal
            f" {s.admin_token.id} ",
            s.admin_token.id.upper(),
            "nonexistent",
        ):
            resp = await client.post(
                f"{PREFIX}/tokens/revoke", data={"id": token_id}, headers=SAME_ORIGIN
            )
            answers.append((resp.status_code, resp.headers.get("location")))
        # The id sent twice: the own one first, a foreign one second, and reversed.
        for body in (
            f"id={s.mine_token.id}&id={s.admin_token.id}",
            f"id={s.other_token.id}&id={s.mine_token.id}",
        ):
            await client.post(
                f"{PREFIX}/tokens/revoke",
                content=body,
                headers={**SAME_ORIGIN, "content-type": "application/x-www-form-urlencoded"},
            )
    assert not s.revoked(s.admin_token)
    assert not s.revoked(s.other_token)
    assert not s.revoked(s.legacy_token)
    # No oracle: a foreign id answers like an id that does not exist.
    assert len(set(answers)) == 1
    assert answers[0] == (303, f"{PREFIX}/tokens")
    denied = [r for r in s.audit.records if r.tool == "admin:token_revoke" and r.outcome != "ok"]
    assert denied
    assert all(r.outcome == "error" for r in denied)


async def test_reader_revokes_own_token() -> None:
    s = Setup("ha", "local")
    assert s.tokens.verify(token_hash(s.mine_secret)) is not None
    async with await s.client("reader") as client:
        resp = await client.post(
            f"{PREFIX}/tokens/revoke", data={"id": s.mine_token.id}, headers=SAME_ORIGIN
        )
        page = await client.get(f"{PREFIX}/tokens")
    assert resp.status_code == 303
    assert s.revoked(s.mine_token)
    assert s.tokens.verify(token_hash(s.mine_secret)) is None  # the secret no longer works
    assert "revoked" in page.text
    assert "<button>Revoke</button>" not in page.text


async def test_reader_list_ignores_query_and_headers() -> None:
    """Nothing in the request widens the list: not a query, not a forged header."""
    s = Setup("ha", "local")
    async with await s.client("reader") as client:
        resp = await client.get(
            f"{PREFIX}/tokens",
            params={"user": "u-admin", "all": "1", "principal": "ha:u-admin", "owner": ""},
            headers={
                "x-remote-user-id": "u-admin",
                "x-remote-user-groups": "system-admin",
                "x-ingress-path": "/api/hassio_ingress/x",
            },
        )
    assert resp.status_code == 200
    _assert_short_own_page(s, resp.text)


async def test_reader_get_on_actions_changes_nothing() -> None:
    s = Setup("ha", "local")
    before = len(s.tokens.list())
    async with await s.client("reader") as client:
        issue = await client.get(
            f"{PREFIX}/tokens/issue", params={"description": "x", "role": ADMIN, "days": "30"}
        )
        revoke = await client.get(f"{PREFIX}/tokens/revoke", params={"id": s.admin_token.id})
    assert issue.status_code == 405
    assert revoke.status_code == 405
    assert len(s.tokens.list()) == before
    assert not s.revoked(s.admin_token)


# ---- 4. Admin: unchanged --------------------------------------------------------------


@pytest.mark.parametrize(("auth_mode", "access_mode"), LOCAL_MODES)
async def test_admin_page_is_unchanged(auth_mode: str, access_mode: str) -> None:
    s = Setup(auth_mode, access_mode)
    async with await s.client("admin") as client:
        resp = await client.get(f"{PREFIX}/tokens")
        revoke = await client.post(
            f"{PREFIX}/tokens/revoke", data={"id": s.other_token.id}, headers=SAME_ORIGIN
        )
    assert resp.status_code == 200
    assert "<h1>AI assistants</h1>" in resp.text
    assert "My assistants" not in resp.text
    assert "AI assistants" in _menu(resp.text)
    assert len(_menu(resp.text)) > 1
    for snippet in ("<figure class='flow'>", "type=radio name=role", f"{PREFIX}/connect'"):
        assert snippet in resp.text, snippet
    for desc in (ADMIN_DESC, OTHER_DESC, LEGACY_DESC, MINE_DESC):
        assert desc in resp.text, desc  # every token
    assert revoke.status_code == 303
    assert s.revoked(s.other_token)  # the admin revokes any token


# ---- 5. Add-on (Ingress) --------------------------------------------------------------

INGRESS_PATH = "/api/hassio_ingress/negmytoken"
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
INGRESS_NOROLE = {
    **INGRESS_READER,
    "x-remote-user-id": "u-norole",
    "x-remote-user-name": "norole",
}


class IngressSetup(Setup):
    def __init__(self) -> None:  # the add-on behind HA Ingress
        super().__init__("ha", "local")
        settings = AdminSettings(
            auth_mode="ingress", access_mode="local", ingress_proxy="127.0.0.1"
        )
        self.admin = AdminApp(
            settings, data=None, audit=self.audit, tokens=self.tokens, access=self.access
        )
        self.app = self.admin.build()

    def csrf(self, user_id: str) -> str:
        msg = f"{user_id}|{INGRESS_PATH}".encode()
        return hmac.new(self.admin._csrf_key, msg, hashlib.sha256).hexdigest()

    def plain(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app), base_url="http://addon"
        )


async def test_add_on_reader_sees_my_token_only() -> None:
    s = IngressSetup()
    async with s.plain() as client:
        resp = await client.get("/tokens", headers=INGRESS_READER)
    assert resp.status_code == 200
    _assert_short_own_page(s, resp.text, prefix=INGRESS_PATH)
    assert MINE_DESC in resp.text


async def test_add_on_reader_forged_admin_role_and_foreign_revoke() -> None:
    s = IngressSetup()
    csrf = s.csrf("u-reader")
    async with s.plain() as client:
        issue = await client.post(
            "/tokens/issue",
            headers=INGRESS_READER,
            data={"description": "x", "role": ADMIN, "days": "30", "csrf": csrf},
        )
        revoke = await client.post(
            "/tokens/revoke",
            headers=INGRESS_READER,
            data={"id": s.admin_token.id, "csrf": csrf},
        )
        # The admin's csrf token does not let the Reader act for the admin.
        swapped = await client.post(
            "/tokens/revoke",
            headers=INGRESS_READER,
            data={"id": s.admin_token.id, "csrf": s.csrf("u-admin")},
        )
    assert issue.status_code == 200
    token = issue.text.split("value='", 1)[1].split("'", 1)[0]
    info = s.tokens.verify(token_hash(token))
    assert info is not None
    assert info.role == READER
    assert info.effective_role == READER
    assert revoke.status_code == 303
    # The CSRF token is bound to the user: the admin's one is a cross-site refusal.
    assert swapped.status_code == 403
    assert "Cross-site request refused" in swapped.text
    assert not s.revoked(s.admin_token)


async def test_add_on_user_without_role_is_refused() -> None:
    s = IngressSetup()
    async with s.plain() as client:
        resp = await client.get("/tokens", headers=INGRESS_NOROLE)
        issue = await client.post(
            "/tokens/issue",
            headers=INGRESS_NOROLE,
            data={"description": "x", "role": ADMIN, "days": "30", "csrf": s.csrf("u-norole")},
        )
    for r in (resp, issue):
        assert r.status_code == 403
        assert MINE_DESC not in r.text
        assert ADMIN_DESC not in r.text
    assert not [t for t in s.tokens.list() if t.description == "x"]


async def test_add_on_admin_page_is_unchanged() -> None:
    s = IngressSetup()
    async with s.plain() as client:
        resp = await client.get("/tokens", headers=INGRESS_ADMIN)
    assert resp.status_code == 200
    assert "<h1>AI assistants</h1>" in resp.text
    assert "type=radio name=role" in resp.text
    for desc in (ADMIN_DESC, OTHER_DESC, MINE_DESC):
        assert desc in resp.text, desc


# ---- 6. Names and descriptions are text -----------------------------------------------


@pytest.mark.parametrize("auth_mode", ["ha", "entra"])
async def test_reader_page_escapes_own_names_and_descriptions(auth_mode: str) -> None:
    s = Setup(auth_mode, "local")
    if auth_mode == "entra":
        s.access.entra_user_seen(s.principals["reader"], EVIL, EVIL, None)
        give_role(s.access, s.principals["reader"], READER, "test")  # ADR 126 A2: no seeding
    else:
        s.access.ha_user_seen("u-reader", EVIL, False)
    async with await s.client("reader") as client:
        issued = await client.post(
            f"{PREFIX}/tokens/issue",
            data={"description": EVIL, "role": ADMIN, "days": "30"},
            headers=SAME_ORIGIN,
        )
        page = await client.get(f"{PREFIX}/tokens")
    for r in (issued, page):
        assert r.status_code == 200
        assert "<script>alert(1)" not in r.text
        assert "<img src=x" not in r.text
    assert "&lt;script&gt;" in page.text  # the own token is listed, as text
