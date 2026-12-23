"""Independent negative tests of #384, part 1: refresh tokens of the connector (FastMCP 4.2.11).

Written by another session than the change (ADR 104). A client registers and talks to
``/token`` and ``/mcp`` over HTTP, through the request limits and the client rules; only the
browser part of the sign-in is left out (its authorization code is put in the store) and
Home Assistant is replaced by two functions. The questions: does a stolen or old refresh
token ever give access, can anybody end the sign-in of someone else, and does an honest
client keep its sign-in? Synthetic data only.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from fastmcp.server.auth.oauth_proxy import proxy as fastmcp_proxy
from fastmcp.server.auth.oauth_proxy.models import ClientCode
from mcp.shared.auth import JWT_BEARER_GRANT_TYPE
from pydantic import SecretStr

from xomtra_mcp import ha_auth
from xomtra_mcp.access import ADMIN, READER, AccessStoreError, MemoryAccessStore
from xomtra_mcp.audit import AuditError, AuditRecord, MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.ha_auth import HAUser, HomeAssistantProvider
from xomtra_mcp.reader_filter import CachedReaderFilter
from xomtra_mcp.server import create_server
from xomtra_mcp.tokens import MemoryTokenStore
from xomtra_testing.connectors import CALLBACK, ConfirmingAccessStore

BASE = "https://xomtra.example.org"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=")
HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
INIT = {
    "protocolVersion": "2025-06-18",
    "capabilities": {},
    "clientInfo": {"name": "test", "version": "0"},
}
GRACE = 60.0
USERS = {
    "u1": HAUser("u1", "Jana", is_owner=False, is_admin=True, mfa=True),
    "u2": HAUser("u2", "Petr", is_owner=False, is_admin=False, mfa=True),
}


def _b64(data: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


def _ha_token(user: str, session: str) -> str:
    return f"{_b64({'alg': 'HS256'})}.{_b64({'iss': session, 'user': user})}.c2ln"


async def _current_user(_url: str, token: str) -> HAUser:
    payload = token.split(".")[1]
    return USERS[json.loads(base64.urlsafe_b64decode(payload + "=="))["user"]]


async def _revoked(_url: str, _token: str) -> bool:
    return True


@dataclass
class Tokens:
    access: str
    refresh: str


@dataclass
class Site:
    """One running MCP server with its stores; a client address per request, so that the
    request limits do not decide a test."""

    http: httpx2.AsyncClient
    provider: HomeAssistantProvider
    store: MemoryAccessStore
    audit: MemoryAuditSink
    personal: MemoryTokenStore

    async def register(self) -> str:
        reply = await self.http.post(
            "/register",
            json={"redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none"},
        )
        assert reply.status_code == 201, reply.text
        return str(reply.json()["client_id"])

    async def sign_in(self, client: str, user: str = "u1") -> tuple[Tokens, str]:
        """The tokens and the id of xomtra's session."""
        now, code, session = time.time(), uuid.uuid4().hex, f"rt-{uuid.uuid4().hex}"
        await self.provider._code_store.put(
            key=code,
            value=ClientCode(
                code=code,
                client_id=client,
                redirect_uri=CALLBACK,
                code_challenge=CHALLENGE.decode(),
                code_challenge_method="S256",
                scopes=[],
                idp_tokens={"access_token": _ha_token(user, session), "refresh_token": "ha-r"},
                expires_at=now + 60,
                created_at=now,
            ),
        )
        reply = await self.http.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client,
                "code": code,
                "redirect_uri": CALLBACK,
                "code_verifier": VERIFIER,
            },
        )
        assert reply.status_code == 200, reply.text
        body = reply.json()
        return Tokens(body["access_token"], body["refresh_token"]), session

    async def ask(self, client: str, refresh: str, **more: str) -> httpx2.Response:
        data = {"grant_type": "refresh_token", "client_id": client, "refresh_token": refresh}
        return await self.http.post("/token", data=data | more)

    async def refresh(self, client: str, refresh: str) -> Tokens:
        reply = await self.ask(client, refresh)
        assert reply.status_code == 200, reply.text
        return Tokens(reply.json()["access_token"], reply.json()["refresh_token"])

    async def mcp(
        self, token: str, method: str, params: dict[str, Any], session: str | None = None
    ) -> httpx2.Response:
        headers = HEADERS | {"authorization": f"Bearer {token}"}
        if session is not None:
            headers["mcp-session-id"] = session
        message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        return await self.http.post("/mcp", json=message, headers=headers)

    async def works(self, token: str) -> bool:
        # Past the 60 seconds for which a checked token is remembered.
        self.provider._verifier._cache.clear()
        status = (await self.mcp(token, "initialize", INIT)).status_code
        assert status in (200, 401)
        return status == 200

    async def whoami(self, token: str) -> dict[str, Any]:
        self.provider._verifier._cache.clear()
        opened = await self.mcp(token, "initialize", INIT)
        assert opened.status_code == 200, opened.text
        reply = await self.mcp(
            token,
            "tools/call",
            {"name": "whoami", "arguments": {}},
            opened.headers["mcp-session-id"],
        )
        return _result(reply)["structuredContent"]  # type: ignore[no-any-return]


def _result(reply: httpx2.Response) -> dict[str, Any]:
    assert reply.status_code == 200, reply.text
    lines = [x for x in reply.text.splitlines() if x.startswith("data: {")]
    return json.loads(lines[-1].removeprefix("data: "))["result"]  # type: ignore[no-any-return]


def refused(reply: httpx2.Response) -> None:
    assert reply.status_code in (400, 401), reply.text
    assert reply.json()["error"] == "invalid_grant"
    assert "access_token" not in reply.text


class _Addresses:
    """Another client address for every request."""

    def __init__(self, app: Any) -> None:
        self.app, self.count = app, 0

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        self.count += 1
        address = f"198.{18 + self.count // 65536}.{self.count // 256 % 256}.{self.count % 256}"
        await self.app({**scope, "client": (address, 40000)}, receive, send)


@asynccontextmanager
async def running(
    monkeypatch: pytest.MonkeyPatch,
    store: MemoryAccessStore,
    audit: MemoryAuditSink | None = None,
) -> AsyncIterator[Site]:
    monkeypatch.setattr(ha_auth, "fetch_current_user", _current_user)
    monkeypatch.setattr(ha_auth, "revoke_ha_refresh_token", _revoked)
    audit, personal = audit or MemoryAuditSink(), MemoryTokenStore()
    settings = Settings(
        auth_mode="ha",
        access_mode="public",
        base_url=BASE,  # type: ignore[arg-type]
        ha_url="http://ha.invalid:8123",
        jwt_signing_key=SecretStr("k" * 40),
        audit_pg_host="db.invalid",
        audit_pg_password=SecretStr("x"),
    )
    server = create_server(
        settings,
        audit=audit,
        access=store,
        tokens=personal,
        reader_filter=CachedReaderFilter(dict),
    )
    app = server.http_app()
    assert isinstance(server.auth, HomeAssistantProvider)
    started, stop = asyncio.Event(), asyncio.Event()

    async def lifespan() -> None:
        # One task from start to end: a fixture's two halves may run in different ones.
        async with app.router.lifespan_context(app):
            started.set()
            await stop.wait()

    task = asyncio.create_task(lifespan())
    try:
        await asyncio.wait_for(started.wait(), 10)
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=_Addresses(app)), base_url=BASE
        ) as http:
            yield Site(http, server.auth, store, audit, personal)
    finally:
        stop.set()
        await task


def _users(store: MemoryAccessStore) -> MemoryAccessStore:
    store.ha_user_seen("u1", "Jana", True)
    store.ha_user_seen("u2", "Petr", False)
    store.set_ha_user_role("u2", READER, "test")
    return store


@pytest.fixture
async def site(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Site]:
    async with running(monkeypatch, _users(ConfirmingAccessStore())) as s:
        yield s


@pytest.fixture
def later(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Moves the clock of FastMCP's token endpoint forward."""
    ahead = SimpleNamespace(seconds=0.0)

    def clock() -> float:
        return float(time.time() + ahead.seconds)

    monkeypatch.setattr(
        fastmcp_proxy, "time", SimpleNamespace(time=clock, monotonic=time.monotonic)
    )

    def move(seconds: float) -> None:
        ahead.seconds += seconds

    return move


# ---- replay -----------------------------------------------------


@pytest.mark.parametrize("replayed", [0, 1, 2])
async def test_any_old_refresh_token_ends_every_token_of_the_grant(
    site: Site, later: Any, replayed: int
) -> None:
    client = await site.register()
    chain = [(await site.sign_in(client))[0]]
    for _ in range(3):
        chain.append(await site.refresh(client, chain[-1].refresh))
    assert [await site.works(t.access) for t in chain] == [True] * 4
    later(GRACE + 5)
    refused(await site.ask(client, chain[replayed].refresh))
    assert [await site.works(t.access) for t in chain] == [False] * 4
    for tokens in chain:
        refused(await site.ask(client, tokens.refresh))


async def test_a_replay_answers_like_an_unknown_token(site: Site, later: Any) -> None:
    """Whoever tries a token does not learn whether it was ever valid."""
    client = await site.register()
    first, _ = await site.sign_in(client)
    await site.refresh(client, first.refresh)
    early = await site.ask(client, first.refresh)
    later(GRACE + 5)
    replay = await site.ask(client, first.refresh)
    unknown = await site.ask(client, "no-such-token")
    assert early.status_code == replay.status_code == unknown.status_code
    assert early.json() == replay.json() == unknown.json()


@pytest.mark.parametrize("ago", [0.0, 30.0, GRACE - 5])
async def test_a_repeat_within_a_minute_gets_nothing_and_ends_nothing(
    site: Site, later: Any, ago: float
) -> None:
    client = await site.register()
    first, _ = await site.sign_in(client)
    second = await site.refresh(client, first.refresh)
    later(ago)
    for _ in range(5):
        refused(await site.ask(client, first.refresh))
    assert await site.works(second.access)
    await site.refresh(client, second.refresh)


async def test_repeats_do_not_extend_the_minute(site: Site, later: Any) -> None:
    """A thief who keeps trying is still recognised a minute after the exchange."""
    client = await site.register()
    first, _ = await site.sign_in(client)
    second = await site.refresh(client, first.refresh)
    for _ in range(3):
        later(GRACE / 3 + 2)
        refused(await site.ask(client, first.refresh))
    assert not await site.works(second.access)


async def test_a_restart_forgets_neither_the_exchange_nor_the_end(
    monkeypatch: pytest.MonkeyPatch, later: Any
) -> None:
    store = _users(ConfirmingAccessStore())
    async with running(monkeypatch, store) as before:
        client = await before.register()
        first, _ = await before.sign_in(client)
        second = await before.refresh(client, first.refresh)
    later(GRACE + 5)
    async with running(monkeypatch, store) as after:
        assert await after.works(second.access)
        refused(await after.ask(client, first.refresh))
        assert not await after.works(second.access)
    async with running(monkeypatch, store) as again:
        assert not await again.works(second.access)
        refused(await again.ask(client, second.refresh))


# ---- concurrency ------------------------------------------------


async def test_parallel_refreshes_give_one_pair_and_keep_the_sign_in(site: Site) -> None:
    """An honest client that renews from several places at once."""
    client = await site.register()
    first, _ = await site.sign_in(client)
    replies = await asyncio.gather(*(site.ask(client, first.refresh) for _ in range(8)))
    won = [r for r in replies if r.status_code == 200]
    assert len(won) == 1
    for reply in replies:
        if reply is not won[0]:
            refused(reply)
    assert await site.works(won[0].json()["access_token"])
    await site.refresh(client, won[0].json()["refresh_token"])


async def test_two_refreshes_that_wait_together_give_one_pair(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both have passed every check of the token before either of them takes it."""
    client = await site.register()
    first, _ = await site.sign_in(client)
    both, inside = asyncio.Event(), 0
    real = site.provider._extract_upstream_claims

    async def together(tokens: dict[str, Any]) -> dict[str, Any] | None:
        nonlocal inside
        inside += 1
        if inside == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 5)
        return await real(tokens)

    monkeypatch.setattr(site.provider, "_extract_upstream_claims", together)
    replies = await asyncio.gather(*(site.ask(client, first.refresh) for _ in range(2)))
    monkeypatch.setattr(site.provider, "_extract_upstream_claims", real)
    assert sorted(r.status_code == 200 for r in replies) == [False, True]
    won = next(r for r in replies if r.status_code == 200).json()
    assert await site.works(won["access_token"])
    await site.refresh(client, won["refresh_token"])


async def test_a_refresh_under_way_does_not_survive_the_end_of_its_grant(
    site: Site, later: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = await site.register()
    first, _ = await site.sign_in(client)
    second = await site.refresh(client, first.refresh)
    later(GRACE + 5)
    waiting, go = asyncio.Event(), asyncio.Event()
    real = site.provider._extract_upstream_claims

    async def held(tokens: dict[str, Any]) -> dict[str, Any] | None:
        waiting.set()
        await asyncio.wait_for(go.wait(), 5)
        return await real(tokens)

    monkeypatch.setattr(site.provider, "_extract_upstream_claims", held)
    under_way = asyncio.create_task(site.ask(client, second.refresh))
    await asyncio.wait_for(waiting.wait(), 5)
    refused(await site.ask(client, first.refresh))  # the replay ends the grant
    go.set()
    refused(await under_way)
    monkeypatch.setattr(site.provider, "_extract_upstream_claims", real)
    assert not await site.works(second.access)
    refused(await site.ask(client, second.refresh))


async def test_parallel_replays_are_all_refused(site: Site, later: Any) -> None:
    client = await site.register()
    first, _ = await site.sign_in(client)
    second = await site.refresh(client, first.refresh)
    later(GRACE + 5)
    for reply in await asyncio.gather(*(site.ask(client, first.refresh) for _ in range(5))):
        refused(reply)
    assert not await site.works(second.access)


# ---- other clients, users and tokens ----------------------------


async def test_another_client_can_neither_use_nor_end_a_grant(site: Site, later: Any) -> None:
    owner, other = await site.register(), await site.register()
    first, _ = await site.sign_in(owner)
    second = await site.refresh(owner, first.refresh)
    later(GRACE + 5)
    for token in (first.refresh, second.refresh):
        refused(await site.ask(other, token))
        unknown = await site.ask("no-such-client", token)
        assert unknown.status_code == 401
        assert "access_token" not in unknown.text
    assert await site.works(second.access)
    await site.refresh(owner, second.refresh)


async def test_the_end_of_a_grant_leaves_every_other_sign_in(site: Site, later: Any) -> None:
    """The same client with another user, the same user again, another client."""
    client, other = await site.register(), await site.register()
    first, _ = await site.sign_in(client)
    ended = await site.refresh(client, first.refresh)
    rest = [
        (client, (await site.sign_in(client, "u2"))[0]),
        (client, (await site.sign_in(client))[0]),
        (other, (await site.sign_in(other))[0]),
    ]
    later(GRACE + 5)
    refused(await site.ask(client, first.refresh))
    assert not await site.works(ended.access)
    for of, tokens in rest:
        assert await site.works(tokens.access)
        assert await site.works((await site.refresh(of, tokens.refresh)).access)


async def test_forged_and_foreign_refresh_tokens_are_refused_and_end_nothing(
    site: Site, later: Any
) -> None:
    client = await site.register()
    first, _ = await site.sign_in(client)
    second = await site.refresh(client, first.refresh)
    head, body, mac = first.refresh.split(".")
    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    issuer = site.provider.jwt_issuer
    _, personal = site.personal.issue(
        owner="jana", description="laptop", role=READER, created_by=None, expires_at=None
    )
    tokens = {
        "alg none": f"{_b64({'alg': 'none', 'typ': 'JWT'})}.{body}.",
        "another signature": f"{head}.{body}.{mac[:-4]}{'AAAA' if mac[-4:] != 'AAAA' else 'BBBB'}",
        "signed here, never stored": issuer.issue_refresh_token(client, [], "jti-x", 3600),
        "signed here, the grant's own id": issuer.issue_refresh_token(
            client, [], "jti-x", 3600, grant_id=claims.get("grant")
        ),
        "signed here, the id of the live token": issuer.issue_refresh_token(
            client, [], claims["jti"], 3600
        ),
        "expired": issuer.issue_refresh_token(client, [], "jti-x", -10),
        "the access token": second.access,
        "a personal token": personal,
        "Home Assistant's token": "ha-r",
        "garbage": "x.y.z",
    }
    later(GRACE + 5)
    for case, token in tokens.items():
        reply = await site.ask(client, token)
        assert reply.status_code in (400, 401), case
        assert "access_token" not in reply.text, case
    assert await site.works(second.access)
    await site.refresh(client, second.refresh)


async def test_a_personal_token_does_not_depend_on_a_grant(site: Site, later: Any) -> None:
    _, personal = site.personal.issue(
        owner="jana", description="laptop", role=READER, created_by=None, expires_at=None
    )
    client = await site.register()
    first, _ = await site.sign_in(client)
    second = await site.refresh(client, first.refresh)
    later(GRACE + 5)
    refused(await site.ask(client, first.refresh))
    assert not await site.works(second.access)
    assert (await site.whoami(personal))["roles"] == [READER]


async def test_an_mcp_session_belongs_to_its_user_and_survives_a_refresh(site: Site) -> None:
    client = await site.register()
    jana, _ = await site.sign_in(client)
    petr, _ = await site.sign_in(client, "u2")
    _, personal = site.personal.issue(
        owner="jana", description="laptop", role=READER, created_by=None, expires_at=None
    )
    opened = await site.mcp(jana.access, "initialize", INIT)
    session = opened.headers["mcp-session-id"]
    call = {"name": "whoami", "arguments": {}}
    for foreign in (petr.access, personal):
        reply = await site.mcp(foreign, "tools/call", call, session)
        assert reply.status_code == 404
        assert "Jana" not in reply.text
    renewed = await site.refresh(client, jana.refresh)
    mine = _result(await site.mcp(renewed.access, "tools/call", call, session))
    assert mine["structuredContent"]["roles"] == [ADMIN]


# ---- roles and xomtra's own session -----------------------------


async def test_a_refresh_takes_a_lowered_role_and_never_a_higher_one(site: Site) -> None:
    client = await site.register()
    tokens, _ = await site.sign_in(client, "u2")
    assert (await site.whoami(tokens.access))["roles"] == [READER]
    for scope in ("xomtra.Admin", "openid", "xomtra.Admin xomtra.Reader"):
        reply = await site.ask(client, tokens.refresh, scope=scope)
        assert reply.status_code == 400
        assert reply.json()["error"] == "invalid_scope"
    renewed = await site.refresh(client, tokens.refresh)
    assert (await site.whoami(renewed.access))["roles"] == [READER]
    site.store.set_ha_user_role("u2", None, "test")
    # Without a role the sign-in is refused as a whole, for the older token too: the role
    # of now decides, not the copy a token was issued with.
    for token in (tokens.access, renewed.access):
        assert not await site.works(token)
    last = site.audit.records[-1]
    assert (last.tool, last.subject) == ("connector:session_refused", "u2")
    refused(await site.ask(client, renewed.refresh))


async def test_a_refresh_does_not_confirm_a_pending_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with running(monkeypatch, _users(MemoryAccessStore())) as site:
        client = await site.register()
        tokens, session = await site.sign_in(client)
        for _ in range(2):
            tokens = await site.refresh(client, tokens.refresh)
            me = await site.whoami(tokens.access)
            assert me["pending"] is True
            assert "roles" not in me
        assert site.store.sessions()[0].id == session
        assert site.store.sessions()[0].state == "pending"


async def test_a_disconnected_sign_in_is_not_refreshed_and_the_refusal_is_audited(
    site: Site,
) -> None:
    client = await site.register()
    first, session = await site.sign_in(client)
    second = await site.refresh(client, first.refresh)
    site.store.revoke_session(session, "admin")
    refused(await site.ask(client, second.refresh))
    last = site.audit.records[-1]  # by the refresh itself, before the token is used again
    assert (last.tool, last.decision, last.subject) == ("connector:session_refused", "denied", "u1")
    assert last.arguments == {"session": session}
    refused(await site.ask(client, second.refresh))
    assert not await site.works(second.access)


async def test_a_refresh_never_outlives_the_sign_in(site: Site, later: Any) -> None:
    """XOMTRA_SESSION_DAYS counts from the sign-in, however often a client renews."""
    client = await site.register()
    tokens, session = await site.sign_in(client)

    def ends(token: str) -> int:
        body = token.split(".")[1]
        return int(json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))["exp"])

    limit, stored = ends(tokens.refresh), site.store.sessions()[0].expires_at
    for _ in range(3):
        later(3600)
        tokens = await site.refresh(client, tokens.refresh)
        # The clock moves only for the token endpoint, so the end comes nearer.
        assert ends(tokens.refresh) <= limit
    assert site.store.sessions()[0].expires_at == stored
    assert site.store.sessions()[0].id == session


# ---- the other grants of the token endpoint ---------------------


@pytest.mark.parametrize("typ", ["oauth-wag+jwt", "oauth-id-jag+jwt", "JWT"])
async def test_no_token_for_an_assertion(site: Site, typ: str) -> None:
    """The workload grant is new in FastMCP and needs no client: it must stay off."""
    client = await site.register()
    assertion = f"{_b64({'alg': 'none', 'typ': typ})}.{_b64({'sub': 'u1', 'iss': BASE})}."
    form = {"grant_type": JWT_BEARER_GRANT_TYPE, "assertion": assertion}
    for data in (form, form | {"client_id": client}):
        reply = await site.http.post("/token", data=data)
        assert reply.status_code in (400, 401)
        assert "access_token" not in reply.text
    assert site.store.sessions() == []


@pytest.mark.parametrize("marker", ["workload", "id_jag"])
async def test_a_self_contained_token_is_refused_also_with_a_live_grant(
    site: Site, marker: str
) -> None:
    client = await site.register()
    tokens, _ = await site.sign_in(client)
    issuer = site.provider.jwt_issuer
    claims = issuer.verify_token(tokens.access)
    forged = issuer.issue_access_token(
        client,
        [],
        claims["jti"],
        subject="u1",
        extra_claims={"fastmcp_grant": marker, "roles": [ADMIN], "idp": "ha"},
    )
    assert await site.works(tokens.access)
    assert not await site.works(forged)


async def test_the_server_offers_no_new_grant_or_endpoint(site: Site) -> None:
    metadata = (await site.http.get("/.well-known/oauth-authorization-server")).json()
    assert set(metadata["grant_types_supported"]) == {"authorization_code", "refresh_token"}
    assert metadata["code_challenge_methods_supported"] == ["S256"]
    assert "authorization_grant_profiles_supported" not in metadata
    assert not metadata.get("client_id_metadata_document_supported")
    assert "revocation_endpoint" not in metadata
    assert (await site.http.post("/revoke", data={"token": "x"})).status_code == 404


@pytest.mark.parametrize("path", ["/token", "/register", "/authorize", "/consent"])
async def test_a_huge_body_is_refused_before_it_is_read(site: Site, path: str) -> None:
    sent = 0

    async def body() -> AsyncIterator[bytes]:
        nonlocal sent
        for _ in range(64):
            sent += 1
            yield b"x" * 1024 * 1024

    kind = "application/json" if path == "/register" else "application/x-www-form-urlencoded"
    reply = await site.http.post(path, content=body(), headers={"content-type": kind})
    assert reply.status_code == 413
    assert sent < 64
    assert site.audit.records == []


# ---- the record of a replay -------------------------------------


async def test_the_end_of_a_grant_is_audited(site: Site, later: Any) -> None:
    client = await site.register()
    first, session = await site.sign_in(client)
    second = await site.refresh(client, first.refresh)
    later(GRACE + 5)
    before = len(site.audit.records)
    refused(await site.ask(client, first.refresh))
    if await site.works(second.access):
        pytest.fail("the grant goes on")
    new = site.audit.records[before:]
    assert [(r.decision, r.subject, (r.arguments or {}).get("session")) for r in new] == [
        ("denied", "u1", session)
    ]


async def test_only_a_real_end_is_audited_and_never_with_a_token(site: Site, later: Any) -> None:
    """No record for a repeat in time, another client or a grant that had ended before."""
    client, other = await site.register(), await site.register()
    first, _ = await site.sign_in(client)
    second = await site.refresh(client, first.refresh)
    before = len(site.audit.records)
    refused(await site.ask(client, first.refresh))
    later(GRACE + 5)
    refused(await site.ask(other, first.refresh))
    refused(await site.ask(client, "no-such-token"))
    assert len(site.audit.records) == before
    for _ in range(3):
        refused(await site.ask(client, first.refresh))
    [record] = site.audit.records[before:]
    for tokens in (first, second):
        assert tokens.access not in str(record)
        assert tokens.refresh not in str(record)


async def test_parallel_replays_are_audited(site: Site, later: Any) -> None:
    client = await site.register()
    first, session = await site.sign_in(client)
    await site.refresh(client, first.refresh)
    later(GRACE + 5)
    before = len(site.audit.records)
    await asyncio.gather(*(site.ask(client, first.refresh) for _ in range(5)))
    new = site.audit.records[before:]
    assert new  # requests that ran together may each leave one
    assert {(r.tool, r.subject, r.arguments["session"]) for r in new} == {
        ("connector:refresh_reused", "u1", session)
    }


@pytest.mark.parametrize("broken", ["users", "users, unexpected", "audit", "audit, unexpected"])
async def test_the_grant_ends_whatever_fails_around_the_record(
    site: Site, later: Any, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    client = await site.register()
    first, session = await site.sign_in(client)
    second = await site.refresh(client, first.refresh)
    later(GRACE + 5)
    unexpected = "unexpected" in broken

    def no_store(_session: str) -> None:
        raise RuntimeError("bug") if unexpected else AccessStoreError("down")

    async def no_audit(_record: AuditRecord) -> None:
        raise RuntimeError("bug") if unexpected else AuditError("down")

    before = len(site.audit.records)
    with monkeypatch.context() as patch:
        if broken.startswith("users"):
            patch.setattr(site.store, "session_check", no_store)
        else:
            patch.setattr(site.audit, "write", no_audit)
        refused(await site.ask(client, first.refresh))
    assert not await site.works(second.access)
    refused(await site.ask(client, second.refresh))
    if broken.startswith("users"):  # the session is still named, only its user is unknown
        [record] = site.audit.records[before:]
        assert (record.arguments, record.subject) == ({"session": session}, None)
