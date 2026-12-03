"""Independent negative tests of signing out of the admin GUI (#251, ADR 104 point 3).

Written from the documented behaviour (docs/security.md section 6: sessions live in the
database, sign-out ends the session; sign-out ends at the page *Signed out*, which starts
no new sign-in; *Sign in again* after an Entra sign-out asks which account), not from
the implementation:

- after signing out no valid session is left, and the old cookie is refused everywhere;
- until a deliberate sign-in, no page of the GUI goes on to the identity provider (the
  mark ``xomtra_admin_out``), and the mark itself grants nothing;
- sign-out is written to the audit, without cookie or session values;
- the page *Signed out* signs nobody in, sets no cookie and shows no data;
- a callback with the state of an earlier sign-in is refused, also after signing out;
- neither sign-out, the page *Signed out* nor the sign-in it links to redirect anywhere
  but to fixed paths of xomtra and to Entra ID with the fixed redirect URI.

Open finding (strict xfail, see the test): N251-1.
"""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest
from joserfc import jwt
from joserfc.jwk import RSAKey
from pydantic import SecretStr

from xomtra_mcp.access import AccessStoreError, MemoryAccessStore
from xomtra_mcp.admin.app import SESSION_COOKIE, TX_COOKIE, AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.admin.oidc import EntraOIDC
from xomtra_mcp.audit import MemoryAuditSink

TENANT = "00000000-0000-0000-0000-0000000000a1"
CLIENT = "00000000-0000-0000-0000-0000000000a2"
BASE = "https://xomtra.example.org"
KEY = RSAKey.generate_key(2048, parameters={"kid": "neg"})
SAME_ORIGIN = {"origin": BASE}
EVIL = "evil.example"
ENTRA_HOST = "login.microsoftonline.com"


class FakeEntra:
    """Token and JWKS endpoints of Entra ID; counts the redeemed codes."""

    def __init__(self) -> None:
        self.nonce = ""
        self.token_calls = 0
        self.roles = ["xomtra.Admin"]
        self.oid = "user-oid"
        self.name = "Admin"
        self.username = "admin@example.org"

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/discovery/v2.0/keys"):
            return httpx2.Response(200, json={"keys": [KEY.as_dict(private=False)]})
        if request.url.path.endswith("/oauth2/v2.0/token"):
            self.token_calls += 1
            claims = {
                "iss": f"https://{ENTRA_HOST}/{TENANT}/v2.0",
                "aud": CLIENT,
                "exp": int(time.time()) + 600,
                "iat": int(time.time()),
                "nonce": self.nonce,
                "tid": TENANT,
                "oid": self.oid,
                "name": self.name,
                "preferred_username": self.username,
                "roles": self.roles,
            }
            token = jwt.encode({"alg": "RS256", "kid": "neg"}, claims, KEY)
            return httpx2.Response(200, json={"id_token": token})
        return httpx2.Response(404)


def settings(**kwargs: Any) -> AdminSettings:
    values: dict[str, Any] = {
        "auth_mode": "entra",
        "base_url": BASE,
        "entra_tenant_id": TENANT,
        "entra_client_id": CLIENT,
        "entra_client_secret": SecretStr("secret"),
        "admin_session_key": SecretStr("n" * 40),
    }
    values.update(kwargs)
    return AdminSettings(**values)


def make_app(
    entra: FakeEntra,
    data: None,
    audit: MemoryAuditSink,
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
    return AdminApp(s, data=data, audit=audit, oidc=oidc, access=access).build()


def client_for(app: Any) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE)


async def start(client: httpx2.AsyncClient, **params: str) -> dict[str, list[str]]:
    """Start a deliberate sign-in (the link Sign in again); returns the query of the
    authorize URL."""
    resp = await client.get("/admin/login", params={"start": "1", **params})
    assert resp.status_code == 303
    url = urlparse(resp.headers["location"])
    assert url.scheme == "https"
    assert url.netloc == ENTRA_HOST
    return parse_qs(url.query)


async def finish(
    client: httpx2.AsyncClient, entra: FakeEntra, query: dict[str, list[str]]
) -> httpx2.Response:
    entra.nonce = query["nonce"][0]
    return await client.get(
        "/admin/auth/callback", params={"code": "c", "state": query["state"][0]}
    )


async def signed_in(
    client: httpx2.AsyncClient, entra: FakeEntra
) -> tuple[str, dict[str, list[str]]]:
    """Sign in; returns the session cookie and the authorize query used."""
    query = await start(client)
    done = await finish(client, entra, query)
    assert done.status_code == 303
    cookie = client.cookies.get(SESSION_COOKIE)
    assert cookie
    return cookie, query


async def logout(client: httpx2.AsyncClient, **kwargs: Any) -> httpx2.Response:
    headers = kwargs.pop("headers", SAME_ORIGIN)
    return await client.post("/admin/logout", headers=headers, **kwargs)


def replay(client: httpx2.AsyncClient, cookie: str) -> None:
    """The browser (or someone who copied it) sends exactly this session cookie."""
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE, cookie, path="/admin")


async def assert_not_signed_in(client: httpx2.AsyncClient) -> None:
    """Every kind of protected request treats the client as not signed in."""
    for path in ("/admin/", "/admin/retention", "/admin/users", "/admin/tokens"):
        resp = await client.get(path)
        assert resp.status_code == 303, path
        assert resp.headers["location"] == "/admin/login", path
    # forward_auth of the Dagster UI
    assert (await client.get("/admin/auth/check")).status_code == 302


# ---- no valid session after signing out ----------------------------------------------


async def test_session_ends_in_store_not_only_cookie() -> None:
    entra, access = FakeEntra(), MemoryAccessStore()
    app = make_app(entra, None, MemoryAuditSink(), access=access)
    async with client_for(app) as client:
        await signed_in(client, entra)
        assert [r for r in access.rows.values() if r.active()]
        assert (await logout(client)).status_code == 303
        assert not [r for r in access.rows.values() if r.active()]
        assert SESSION_COOKIE not in client.cookies
        await assert_not_signed_in(client)


async def test_old_cookie_is_refused_after_sign_out() -> None:
    entra = FakeEntra()
    async with client_for(make_app(entra, None, MemoryAuditSink())) as client:
        cookie, _ = await signed_in(client, entra)
        await logout(client)
        replay(client, cookie)
        await assert_not_signed_in(client)
        # a second sign-out with it changes nothing and reveals nothing
        again = await logout(client)
        assert again.status_code == 303
        assert again.headers["location"] == "/admin/signed-out"
        replay(client, cookie)
        await assert_not_signed_in(client)


async def test_old_cookie_stays_dead_after_signing_in_again() -> None:
    """Signing in again makes a new session; it does not revive the old one."""
    entra, access = FakeEntra(), MemoryAccessStore()
    async with client_for(make_app(entra, None, MemoryAuditSink(), access=access)) as client:
        old, _ = await signed_in(client, entra)
        await logout(client)
        new, _ = await signed_in(client, entra)
        assert new != old
        assert (await client.get("/admin/")).status_code == 200
        replay(client, old)
        await assert_not_signed_in(client)
        assert len([r for r in access.rows.values() if r.active()]) == 1


async def test_sign_out_only_ends_own_session() -> None:
    """Another browser of the same user stays signed in (not Disconnect everywhere)."""
    entra = FakeEntra()
    app = make_app(entra, None, MemoryAuditSink())
    async with client_for(app) as one, client_for(app) as two:
        await signed_in(one, entra)
        await signed_in(two, entra)
        await logout(one)
        await assert_not_signed_in(one)
        assert (await two.get("/admin/")).status_code == 200


async def test_sign_out_cannot_be_forced_cross_site_or_by_get() -> None:
    entra = FakeEntra()
    async with client_for(make_app(entra, None, MemoryAuditSink())) as client:
        await signed_in(client, entra)
        cross = await logout(client, headers={"sec-fetch-site": "cross-site", "origin": BASE})
        assert cross.status_code == 403
        cross = await logout(client, headers={"origin": f"https://{EVIL}"})
        assert cross.status_code == 403
        # a link or an <img> cannot sign out (nor bounce the user anywhere)
        assert (await client.get("/admin/logout")).status_code == 405
        assert (await client.get("/admin/")).status_code == 200


class FailingRevoke(MemoryAccessStore):
    """The database fails just when the session should end."""

    def revoke_session(self, session_id: str, revoked_by: str | None) -> bool:
        raise AccessStoreError("database unavailable")


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="N251-1: sign-out swallows AccessStoreError of revoke_session, deletes the "
    "cookie and shows 'Signed out' although the session in the database stays valid; "
    "a copied cookie keeps working for up to admin_session_hours",
)
async def test_failed_revoke_is_not_reported_as_signed_out() -> None:
    entra, access = FakeEntra(), FailingRevoke()
    async with client_for(make_app(entra, None, MemoryAuditSink(), access=access)) as client:
        try:  # a broken sign-in must fail this test, not count as the expected failure
            cookie, _ = await signed_in(client, entra)
            out = await logout(client)
            assert out.status_code in {303, 503}
        except AssertionError as err:
            raise RuntimeError("setup failed, not N251-1") from err
        replay(client, cookie)
        still = (await client.get("/admin/")).status_code == 200
        # Either the session really ended, or the user is told sign-out failed.
        assert not still or out.headers.get("location") != "/admin/signed-out"


# ---- the mark "signed out" holds until a deliberate sign-in ---------------------------

SIGNED_OUT_MARK = "xomtra_admin_out"


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"account": "choose"},
        {"start": "0"},
        {"start": "true"},
        {"start": "1 "},
        {"prompt": "select_account"},
    ],
)
async def test_no_page_goes_on_to_entra_after_sign_out(params: dict[str, str]) -> None:
    """Reload, bookmark or a crafted link: only ``start=1`` goes on to Entra ID."""
    entra = FakeEntra()
    async with client_for(make_app(entra, None, MemoryAuditSink())) as client:
        await signed_in(client, entra)
        await logout(client)
        assert client.cookies.get(SIGNED_OUT_MARK)
        calls = entra.token_calls
        for path in ("/admin/", "/admin/users", "/admin/tokens"):
            first = await client.get(path)
            assert first.headers["location"] == "/admin/login", path
        resp = await client.get("/admin/login", params=params)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/admin/signed-out"
        assert TX_COOKIE not in client.cookies  # no sign-in was started
        assert entra.token_calls == calls
        await assert_not_signed_in(client)


async def test_mark_grants_nothing() -> None:
    """A forged mark (any value) only shows the page Signed out; it signs nobody in."""
    entra = FakeEntra()
    async with client_for(make_app(entra, None, MemoryAuditSink())) as client:
        for value in ("1", "0", "admin", '{"sid": "x"}'):
            client.cookies.clear()
            client.cookies.set(SIGNED_OUT_MARK, value, path="/admin")
            await assert_not_signed_in(client)
            assert (await client.get("/admin/login")).headers["location"] == ("/admin/signed-out")
        assert entra.token_calls == 0


async def test_deliberate_sign_in_removes_the_mark_and_old_cookie_stays_dead() -> None:
    entra = FakeEntra()
    async with client_for(make_app(entra, None, MemoryAuditSink())) as client:
        old, _ = await signed_in(client, entra)
        await logout(client)
        query = await start(client, account="choose")
        assert query["prompt"] == ["select_account"]
        assert (await finish(client, entra, query)).status_code == 303
        assert SIGNED_OUT_MARK not in client.cookies
        assert (await client.get("/admin/")).status_code == 200
        replay(client, old)
        await assert_not_signed_in(client)


async def test_failed_sign_in_keeps_the_mark() -> None:
    """A deliberate sign-in that fails (bad state) leaves the browser signed out."""
    entra = FakeEntra()
    async with client_for(make_app(entra, None, MemoryAuditSink())) as client:
        await signed_in(client, entra)
        await logout(client)
        query = await start(client, account="choose")
        bad = await client.get("/admin/auth/callback", params={"code": "c", "state": "x"})
        assert bad.status_code == 400
        assert client.cookies.get(SIGNED_OUT_MARK)
        assert SESSION_COOKIE not in client.cookies
        assert (await client.get("/admin/login")).headers["location"] == "/admin/signed-out"
        assert query["state"]


# ---- sign-out is audited ------------------------------------------------------------


async def test_sign_out_is_audited_without_secrets() -> None:
    entra, audit = FakeEntra(), MemoryAuditSink()
    async with client_for(make_app(entra, None, audit)) as client:
        cookie, query = await signed_in(client, entra)
        await logout(client)
    out = [r for r in audit.records if r.tool == "admin:logout"]
    assert len(out) == 1
    record = repr(out[0])
    assert out[0].username == "admin@example.org"
    for secret in (cookie, query["state"][0], query["nonce"][0]):
        assert secret not in record


async def test_sign_out_with_dead_cookie_writes_no_logout_of_someone() -> None:
    """A replayed or forged cookie does not put a sign-out of its user into the audit."""
    entra, audit = FakeEntra(), MemoryAuditSink()
    async with client_for(make_app(entra, None, audit)) as client:
        cookie, _ = await signed_in(client, entra)
        await logout(client)
        replay(client, cookie)
        await logout(client)
        client.cookies.clear()
        client.cookies.set(SESSION_COOKIE, "forged", path="/admin")
        await logout(client)
    assert [r.tool for r in audit.records].count("admin:logout") == 1


# ---- the page "Signed out" signs nobody in -------------------------------------------


async def test_signed_out_page_starts_no_sign_in() -> None:
    entra, audit = FakeEntra(), MemoryAuditSink()
    async with client_for(make_app(entra, None, audit)) as client:
        await signed_in(client, entra)
        out = await logout(client)
        events = len(audit.records)
        calls = entra.token_calls
        for _ in range(3):  # reloads
            page = await client.get(out.headers["location"])
            assert page.status_code == 200
            assert "location" not in page.headers
            assert "set-cookie" not in page.headers  # neither a session nor a sign-in
            text = page.text.lower()
            assert ENTRA_HOST not in text
            assert "http-equiv" not in text  # no meta refresh
            assert "location.href" not in text
            assert "location.replace" not in text
        assert SESSION_COOKIE not in client.cookies
        assert TX_COOKIE not in client.cookies
        assert entra.token_calls == calls
        assert len(audit.records) == events  # no login recorded
        await assert_not_signed_in(client)


async def test_signed_out_page_ignores_cookies_and_shows_no_data() -> None:
    """Neither a revoked nor a valid session makes the page show anything of xomtra:
    its content is the fixed text, and no canary of the signed-in user appears."""
    entra = FakeEntra()
    entra.name, entra.username, entra.oid = "Canary-Name-7f3", "canary-7f3@example.org", "oid-7f3"
    async with client_for(make_app(entra, None, MemoryAuditSink())) as client:
        cookie, _ = await signed_in(client, entra)
        valid = await client.get("/admin/signed-out")
        await logout(client)
        replay(client, cookie)
        revoked = await client.get("/admin/signed-out")
    for page in (valid, revoked):
        assert page.status_code == 200
        assert "set-cookie" not in page.headers
        assert page.headers.get("cache-control") == "no-store"
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        main = page.text.split("<main>", 1)[1].split("</main>", 1)[0]
        assert main == (
            "<h1>Signed out</h1><p>You are signed out of xomtra.</p><p>"
            '<a href="/admin/login?start=1&amp;account=choose">Sign in again</a></p>'
        )
        for canary in ("7f3", "Sign out", "/admin/logout", cookie):
            assert canary not in page.text


@pytest.mark.parametrize("roles", [[], ["xomtra.Reader2"], ["Admin"], ["xomtra.admin"]])
async def test_sign_in_again_without_role_is_refused(roles: list[str]) -> None:
    """The deliberate sign-in gives no access to a new account without a role."""
    entra, access = FakeEntra(), MemoryAccessStore()
    async with client_for(make_app(entra, None, MemoryAuditSink(), access=access)) as client:
        await signed_in(client, entra)
        await logout(client)
        entra.oid, entra.username, entra.roles = "other-oid", "other@example.org", roles
        query = await start(client, account="choose")
        done = await finish(client, entra, query)
        assert done.status_code == 403
        assert SESSION_COOKIE not in client.cookies
        assert client.cookies.get(SIGNED_OUT_MARK)
        assert not [r for r in access.rows.values() if r.active()]
        await assert_not_signed_in(client)


async def test_signed_out_page_has_only_get() -> None:
    async with client_for(make_app(FakeEntra(), None, MemoryAuditSink())) as client:
        resp = await client.post("/admin/signed-out", headers=SAME_ORIGIN)
        assert resp.status_code == 405


# ---- a callback with an old state is refused -----------------------------------------


async def test_callback_with_state_of_finished_sign_in_is_refused() -> None:
    entra, access = FakeEntra(), MemoryAccessStore()
    async with client_for(make_app(entra, None, MemoryAuditSink(), access=access)) as client:
        _, query = await signed_in(client, entra)
        await logout(client)
        calls = entra.token_calls
        # the old callback URL from the browser history, with the old and a new code
        for code in ("c", "another-code"):
            replay = await client.get(
                "/admin/auth/callback", params={"code": code, "state": query["state"][0]}
            )
            assert replay.status_code == 400
            assert SESSION_COOKIE not in client.cookies
        assert entra.token_calls == calls  # the code is not even redeemed
        assert not [r for r in access.rows.values() if r.active()]
        await assert_not_signed_in(client)


async def test_callback_with_state_of_superseded_sign_in_is_refused() -> None:
    """After 'Sign in again' only the newest sign-in's state is accepted."""
    entra = FakeEntra()
    async with client_for(make_app(entra, None, MemoryAuditSink())) as client:
        await signed_in(client, entra)
        await logout(client)
        first = await start(client, account="choose")
        second = await start(client, account="choose")
        assert first["state"] != second["state"]
        old = await finish(client, entra, first)
        assert old.status_code == 400
        assert SESSION_COOKIE not in client.cookies
        assert entra.token_calls == 1  # only the first sign-in
        assert (await finish(client, entra, second)).status_code == 303


async def test_callback_after_sign_out_without_transaction_is_refused() -> None:
    """A state that was valid, but in another browser (no transaction cookie here)."""
    entra = FakeEntra()
    app = make_app(entra, None, MemoryAuditSink())
    async with client_for(app) as victim, client_for(app) as attacker:
        await signed_in(victim, entra)
        query = await start(victim)
        await logout(victim)
        resp = await attacker.get(
            "/admin/auth/callback", params={"code": "c", "state": query["state"][0]}
        )
        assert resp.status_code == 400
        assert SESSION_COOKIE not in attacker.cookies


# ---- no open redirect ---------------------------------------------------------------


@pytest.mark.parametrize(
    "params",
    [
        {"next": f"https://{EVIL}/"},
        {"redirect": f"//{EVIL}"},
        {"return_to": f"https://{EVIL}"},
        {"post_logout_redirect_uri": f"https://{EVIL}"},
    ],
)
async def test_sign_out_redirects_only_to_signed_out_page(params: dict[str, str]) -> None:
    entra = FakeEntra()
    async with client_for(make_app(entra, None, MemoryAuditSink())) as client:
        await signed_in(client, entra)
        out = await client.post(
            "/admin/logout",
            params=params,
            data=params,
            headers={**SAME_ORIGIN, "referer": f"https://{EVIL}/x", "host": EVIL},
        )
        assert out.status_code == 303
        assert out.headers["location"] == "/admin/signed-out"


@pytest.mark.parametrize(
    "query",
    [
        f"next=https://{EVIL}/",
        f"account=https://{EVIL}/",
        f"account=choose&next=//{EVIL}",
        'account="><script>alert(1)</script>',
        f"redirect_uri=https://{EVIL}/cb",
    ],
)
async def test_signed_out_page_links_only_to_own_sign_in(query: str) -> None:
    async with client_for(make_app(FakeEntra(), None, MemoryAuditSink())) as client:
        page = await client.get(f"/admin/signed-out?{query}", headers={"host": EVIL})
        assert page.status_code == 200
        assert EVIL not in page.text
        assert "<script>alert" not in page.text
        assert 'href="/admin/login?start=1&amp;account=choose"' in page.text


@pytest.mark.parametrize(
    "params",
    [
        {"account": "choose", "redirect_uri": f"https://{EVIL}/admin/auth/callback"},
        {"account": "choose", "next": f"https://{EVIL}/"},
        {"account": "choose", "prompt": "none"},
        {"account": "choose&prompt=none"},
        {"account": f"https://{EVIL}"},
        {"prompt": "none"},
        {"state": "attacker", "nonce": "attacker"},
    ],
)
async def test_sign_in_again_cannot_be_steered(params: dict[str, str]) -> None:
    """The authorize URL carries the fixed redirect URI and fresh state; a query can
    only add prompt=select_account, never a silent prompt=none or another target."""
    async with client_for(make_app(FakeEntra(), None, MemoryAuditSink())) as client:
        query = await start(client, **params)
    assert query["redirect_uri"] == [f"{BASE}/admin/auth/callback"]
    assert query["state"] != ["attacker"]
    assert query["nonce"] != ["attacker"]
    if params.get("account") == "choose":
        assert query.get("prompt") == ["select_account"]
    else:
        assert "prompt" not in query


async def test_callback_after_sign_in_again_lands_on_own_page() -> None:
    entra = FakeEntra()
    async with client_for(make_app(entra, None, MemoryAuditSink())) as client:
        await signed_in(client, entra)
        await logout(client)
        query = await start(client, account="choose", next=f"https://{EVIL}/")
        entra.nonce = query["nonce"][0]
        done = await client.get(
            "/admin/auth/callback",
            params={"code": "c", "state": query["state"][0], "next": f"https://{EVIL}/"},
        )
        assert done.status_code == 303
        assert done.headers["location"] == "/admin/"


async def test_signed_out_page_without_entra_does_not_ask_entra() -> None:
    """Without Entra ID the link is the plain sign-in, and no Entra parameter leaks."""
    ha = settings(auth_mode="ha", ha_url="http://ha.invalid:8123")
    app = AdminApp(ha, data=None, audit=MemoryAuditSink()).build()
    async with client_for(app) as client:
        page = await client.get("/admin/signed-out")
        assert page.status_code == 200
        assert 'href="/admin/login?start=1"' in page.text
        assert "account=choose" not in page.text
        assert ENTRA_HOST not in page.text
