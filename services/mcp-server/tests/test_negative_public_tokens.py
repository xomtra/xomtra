"""Independent negative tests of personal tokens on /mcp of the public mode and of the
removal of client registrations from before the client rules (ADR 126 O16, E15, E10, E;
RM-043 PR 4a-3a, xomtra#285).

Written by another session than the change (ADR 104), from ADR 126 (C, E, E10, E15,
"registrations from before the upgrade are deleted") and the description of #285. The
server is built as ``create_server`` builds it for ``XOMTRA_AUTH_MODE=ha`` in the public
mode (``build_auth`` wires the token verifier), and every attack goes through HTTP:
``/mcp`` with a bearer, and FastMCP's OAuth routes (``/register``, ``/authorize``,
``/token``):

* a personal token works on ``/mcp`` with its effective role (capped by the user's
  role, none without a user: only ``whoami``), creates no connector session and calls
  no Home Assistant; revoked or expired it is refused, also through the server's own
  30 s cache within a minute (E15);
* a bearer of the ``xmt_`` shape is never checked as a connector JWT (also a valid
  JWT behind the prefix); every other bearer never reaches the token store; a random
  bearer is refused without a connection to Home Assistant (E10); an unavailable token
  store never lets a token through;
* a personal token passes no OAuth path: not as a refresh token, an authorization code
  or a client id, and the server offers no revocation route that would take one;
* a stored client without the mark of the client rules is no client at ``/authorize``
  and ``/token`` and is deleted; a client registered over ``/register`` carries the mark
  and works (control); a mark that cannot be stored refuses the registration and removes
  the client; a corrupt mark counts as none; a removal is audited once, an unknown client
  id writes nothing; a mark that cannot be read refuses without deleting the client.

Findings are strict xfails with ``raises=AssertionError`` (N285-n).
"""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from fastmcp.server.auth.auth import AccessToken, TokenVerificationError
from fastmcp.server.auth.oauth_proxy import OAuthProxy
from fastmcp.server.auth.oauth_proxy.models import ProxyDCRClient
from pydantic import AnyUrl, SecretStr

from xomtra_mcp import tokens as tokens_module
from xomtra_mcp.access import ADMIN, READER, MemoryAccessStore
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.guidelines import Guidelines
from xomtra_mcp.ha_auth import HomeAssistantProvider
from xomtra_mcp.reader_filter import CachedReaderFilter
from xomtra_mcp.server import create_server
from xomtra_mcp.tokens import MemoryTokenStore, TokenInfo, TokenStoreError

BASE = "https://xomtra.example.com"
CLAUDE = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 64
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
)
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "negative-285", "version": "0"},
    },
}
MCP_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


class StubData:
    """Answers every Data Lake call with an empty result (the policy gate is tested)."""

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *_a, **_k: {}


class DownStore(MemoryTokenStore):
    def verify(self, digest: bytes) -> TokenInfo | None:
        raise TokenStoreError("down")


@pytest.fixture
def no_egress(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Every outbound lookup or connection fails the test (E10: no call to HA), also when
    the code under test swallows the OSError: the teardown checks the list."""
    seen: list[str] = []

    def refuse(*args: Any, **kwargs: Any) -> Any:
        seen.append(repr(args[:2]))
        raise OSError("outbound connection in a test of personal tokens")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    yield seen
    if seen:
        pytest.fail(f"outbound connection attempted: {seen}")


@dataclass
class Env:
    http: httpx2.AsyncClient
    provider: HomeAssistantProvider
    store: MemoryTokenStore
    access: MemoryAccessStore
    audit: MemoryAuditSink

    async def init(self, bearer: str | None) -> httpx2.Response:
        headers = dict(MCP_HEADERS)
        if bearer is not None:
            headers["authorization"] = f"Bearer {bearer}"
        return await self.http.post("/mcp", json=INIT, headers=headers)

    async def call(self, bearer: str, tool: str, args: dict[str, Any] | None = None) -> Any:
        """The JSON-RPC result of one tool call in a fresh MCP session; a failed set-up
        is a RuntimeError, never an AssertionError."""
        headers = MCP_HEADERS | {"authorization": f"Bearer {bearer}"}
        init = await self.http.post("/mcp", json=INIT, headers=headers)
        if init.status_code != 200:
            raise RuntimeError(f"initialize: {init.status_code} {init.text}")
        sid = init.headers.get("mcp-session-id")
        if sid:
            headers["mcp-session-id"] = sid
        note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        await self.http.post("/mcp", json=note, headers=headers)
        body = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": tool, "arguments": args or {}},
        }
        resp = await self.http.post("/mcp", json=body, headers=headers)
        if resp.status_code != 200:
            raise RuntimeError(f"tools/call: {resp.status_code} {resp.text}")
        return _rpc(resp)["result"]

    async def tools(self, bearer: str) -> set[str]:
        headers = MCP_HEADERS | {"authorization": f"Bearer {bearer}"}
        init = await self.http.post("/mcp", json=INIT, headers=headers)
        if init.status_code != 200:
            raise RuntimeError(f"initialize: {init.status_code}")
        if sid := init.headers.get("mcp-session-id"):
            headers["mcp-session-id"] = sid
        await self.http.post(
            "/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=headers
        )
        resp = await self.http.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, headers=headers
        )
        return {t["name"] for t in _rpc(resp)["result"]["tools"]}


def _rpc(resp: httpx2.Response) -> dict[str, Any]:
    if resp.headers.get("content-type", "").startswith("text/event-stream"):
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                return dict(json.loads(line.removeprefix("data:").strip()))
        raise RuntimeError("no data in the event stream")
    return dict(resp.json())


def _denied(result: dict[str, Any]) -> bool:
    text = " ".join(c.get("text", "") for c in result.get("content", []))
    return bool(result.get("isError")) and "Access denied" in text


def _whoami(result: dict[str, Any]) -> dict[str, Any]:
    if result.get("isError"):
        raise RuntimeError(f"whoami: {result}")
    return dict(result["structuredContent"].get("result", result["structuredContent"]))


@asynccontextmanager
async def _env(store: MemoryTokenStore | None = None) -> AsyncIterator[Env]:
    """The server as ``create_server`` builds it for HA sign-in in the public mode."""
    settings = Settings(
        auth_mode="ha",
        base_url=BASE,  # type: ignore[arg-type]
        ha_url="http://ha.invalid:8123",
        jwt_signing_key=SecretStr("k" * 40),
        audit_pg_host="postgres",
        audit_pg_password=SecretStr("pw"),
    )
    assert settings.access_mode == "public"  # the mode of #285
    store = store if store is not None else MemoryTokenStore()
    access = MemoryAccessStore()
    audit = MemoryAuditSink()
    srv = create_server(
        settings,
        data=StubData(),  # type: ignore[arg-type]
        audit=audit,
        tokens=store,
        access=access,
        guidelines=Guidelines(None),
        reader_filter=CachedReaderFilter(dict),
    )
    provider = srv.auth
    assert isinstance(provider, HomeAssistantProvider)
    app = srv.http_app()
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE) as http,
    ):
        yield Env(http, provider, store, access, audit)


def _issue(
    store: MemoryTokenStore,
    role: str = READER,
    *,
    user: str | None = None,
    expires_at: datetime | None = None,
) -> tuple[str, str]:
    info, token = store.issue(
        owner="Jana",
        description="laptop",
        role=role,
        created_by="ha:u1",
        expires_at=expires_at,
        user_principal=user,
    )
    return info.id, token


# ---- E15: a personal token on /mcp of the public mode ----------------------------------


async def test_a_personal_token_gets_its_role_and_no_more(no_egress: list[str]) -> None:
    async with _env() as env:
        _, token = _issue(env.store, READER)
        who = _whoami(await env.call(token, "whoami"))
        assert who["roles"] == [READER]
        assert who["identity_provider"] == "token"
        assert not _denied(await env.call(token, "list_views"))  # control: a Reader tool
        assert _denied(await env.call(token, "ha_overview"))  # Admin only
        assert "ha_overview" not in await env.tools(token)


async def test_the_effective_role_caps_the_token(no_egress: list[str]) -> None:
    """A token issued as Admin by a user who is now Reader acts as Reader; a token of a
    user without a role (removed, deactivated) gets only whoami (ADR 126 C)."""
    roles = {"ha:reader": READER, "ha:gone": None}
    store = MemoryTokenStore(role_of=roles.get)
    async with _env(store) as e:
        _, capped = _issue(store, ADMIN, user="ha:reader")
        assert _whoami(await e.call(capped, "whoami"))["roles"] == [READER]
        assert _denied(await e.call(capped, "ha_overview"))
        _, gone = _issue(store, ADMIN, user="ha:gone")
        assert _whoami(await e.call(gone, "whoami"))["roles"] == []
        assert _denied(await e.call(gone, "list_views"))
        assert await e.tools(gone) == {"whoami"}


async def test_a_personal_token_is_no_connector(no_egress: list[str]) -> None:
    """No access.session row (no pending connector, no pairing code), no call to HA."""
    async with _env() as env:
        _, token = _issue(env.store, READER)
        who = _whoami(await env.call(token, "whoami"))
        assert "pairing_code" not in who
        assert who.get("pending") is None
        assert env.access.rows == {}
        calls = [r for r in env.audit.records if r.tool == "whoami"]
        assert calls
        assert calls[-1].idp == "token"
        assert str(calls[-1].client_id).startswith("token:")


@pytest.mark.parametrize("case", ["revoked", "expired"])
async def test_a_revoked_or_expired_token_is_refused(no_egress: list[str], case: str) -> None:
    async with _env() as env:
        past = datetime.now(UTC) - timedelta(seconds=1)
        token_id, token = _issue(env.store, ADMIN, expires_at=past if case == "expired" else None)
        if case == "revoked":
            env.store.revoke(token_id, "ha:u1")
        assert (await env.init(token)).status_code == 401


async def test_a_revoked_token_ends_within_a_minute_through_the_cache(
    no_egress: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server's own verifier (cache of build_auth): used, revoked, then refused once
    a minute has passed (E15 "do minuty")."""
    clock = [1000.0]
    monkeypatch.setattr(tokens_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    store = MemoryTokenStore()
    async with _env(store) as e:
        token_id, token = _issue(store, ADMIN)
        assert (await e.init(token)).status_code == 200  # control, now cached
        store.revoke(token_id, "ha:u1")
        clock[0] += 60
        assert (await e.init(token)).status_code == 401


async def test_an_unavailable_token_store_lets_no_token_through(no_egress: list[str]) -> None:
    store = DownStore()
    async with _env(store) as e:
        token = "xmt_" + "a" * 12 + "_" + "b" * 43
        try:
            resp = await e.init(token)
        except TokenVerificationError:
            return  # unhandled: the HTTP server answers 500, nothing reaches a tool
        assert resp.status_code in (401, 500, 503)


# ---- the shape decides ----------------------------------------------------------------


@pytest.fixture
def jwt_path(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every bearer that reaches FastMCP's JWT path (OAuthProxy.load_access_token)."""
    seen: list[str] = []

    async def spy(self: OAuthProxy, token: str) -> AccessToken | None:
        seen.append(token)
        return None

    monkeypatch.setattr(OAuthProxy, "load_access_token", spy)
    return seen


async def test_an_xmt_bearer_never_reaches_the_jwt_check(
    no_egress: list[str], jwt_path: list[str]
) -> None:
    async with _env() as env:
        jwt = env.provider.jwt_issuer.issue_access_token(
            client_id="c", scopes=[], jti="j-285", expires_in=600
        )
        _, valid = _issue(env.store, ADMIN)
        shapes = {
            "prefix only": "xmt_",
            "prefix without a body": "xmt_x",
            "valid JWT behind the prefix": "xmt_" + jwt,
            "token id without its secret": valid[: valid.rindex("_") + 1],
            "valid token with one more character": valid + "x",
        }
        for case, bearer in shapes.items():
            assert (await env.init(bearer)).status_code == 401, case
        assert jwt_path == []
        assert (await env.init(valid)).status_code == 200  # control
        assert jwt_path == []


async def test_every_other_bearer_never_reaches_the_token_store(
    no_egress: list[str], jwt_path: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _env() as env:
        looked_up: list[bytes] = []
        verify = env.store.verify

        def spy(digest: bytes) -> TokenInfo | None:
            looked_up.append(digest)
            return verify(digest)

        monkeypatch.setattr(env.store, "verify", spy)
        _, valid = _issue(env.store, ADMIN)
        jwt = env.provider.jwt_issuer.issue_access_token(
            client_id="c", scopes=[], jti="j-285b", expires_in=600
        )
        others = {
            "JWT": jwt,
            "upper case prefix": "XMT_" + valid.removeprefix("xmt_"),
            "prefix after a space": " " + valid,
            "random": uuid.uuid4().hex,
        }
        for case, bearer in others.items():
            assert (await env.init(bearer)).status_code == 401, case
        assert looked_up == []
        assert len(jwt_path) >= 3  # control: they went the JWT way (a leading space may be cut)


async def test_a_random_bearer_is_refused_without_a_call_to_ha(no_egress: list[str]) -> None:
    """E10: nothing reaches Home Assistant (no_egress fails the test on any lookup)."""
    async with _env() as env:
        for bearer in (uuid.uuid4().hex, "eyJhbGciOiJIUzI1NiJ9.e30.x", "xmt_" + uuid.uuid4().hex):
            assert (await env.init(bearer)).status_code == 401, bearer
        assert (await env.init(None)).status_code == 401


async def test_without_a_token_store_an_xmt_bearer_is_refused(
    no_egress: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The provider without a verifier (no audit database) refuses the shape, it does not
    fall back to the JWT path."""
    seen: list[str] = []

    async def spy(self: OAuthProxy, token: str) -> AccessToken | None:
        seen.append(token)
        return AccessToken(token=token, client_id="c", scopes=[], claims={"idp": "ha"})

    async with _env() as e:
        e.provider._tokens = None
        monkeypatch.setattr(OAuthProxy, "load_access_token", spy)
        _, token = _issue(e.store, ADMIN)
        assert (await e.init(token)).status_code == 401
        assert seen == []


# ---- a personal token passes no OAuth path ---------------------------------------------


async def _client(env: Env) -> dict[str, Any]:
    resp = await env.http.post("/register", json={"redirect_uris": [CLAUDE], "client_name": "x"})
    if resp.status_code != 201:
        raise RuntimeError(f"register: {resp.status_code} {resp.text}")
    return dict(resp.json())


def _client_auth(client: dict[str, Any]) -> dict[str, str]:
    auth = {"client_id": client["client_id"]}
    if client.get("client_secret"):
        auth["client_secret"] = client["client_secret"]
    return auth


async def test_a_personal_token_is_no_refresh_token_or_code(no_egress: list[str]) -> None:
    async with _env() as env:
        client = await _client(env)
        _, token = _issue(env.store, ADMIN)
        refresh = await env.http.post(
            "/token",
            data={"grant_type": "refresh_token", "refresh_token": token, **_client_auth(client)},
        )
        assert refresh.status_code in (400, 401), refresh.text
        assert refresh.json()["error"] == "invalid_grant"
        assert "access_token" not in refresh.text
        code = await env.http.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": token,
                "redirect_uri": CLAUDE,
                "code_verifier": VERIFIER,
                **_client_auth(client),
            },
        )
        assert code.status_code in (400, 401), code.text
        assert code.json()["error"] == "invalid_grant"
        assert "access_token" not in code.text


async def test_a_personal_token_is_no_client_id(no_egress: list[str]) -> None:
    async with _env() as env:
        _, token = _issue(env.store, ADMIN)
        params = {
            "client_id": token,
            "redirect_uri": CLAUDE,
            "response_type": "code",
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            "state": "s",
        }
        assert (await env.http.get("/authorize", params=params)).status_code == 400
        resp = await env.http.post(
            "/token", data={"grant_type": "refresh_token", "refresh_token": "r", "client_id": token}
        )
        assert resp.status_code == 401, resp.text


async def test_no_revocation_route_takes_a_personal_token(no_egress: list[str]) -> None:
    """Without an upstream revocation endpoint FastMCP serves no /revoke: a personal token
    cannot be handed to OAuthProxy.revoke_token (and from there upstream)."""
    async with _env() as env:
        client = await _client(env)
        _, token = _issue(env.store, ADMIN)
        resp = await env.http.post("/revoke", data={"token": token, **_client_auth(client)})
        assert resp.status_code in (404, 405)
        assert (await env.init(token)).status_code == 200  # still valid


# ---- registrations from before the client rules ---------------------------------------


def _old(client_id: str) -> ProxyDCRClient:
    """A client as FastMCP stored it before #285 (its exact Claude callback, no mark)."""
    return ProxyDCRClient(
        client_id=client_id,
        client_secret=None,
        redirect_uris=[AnyUrl(CLAUDE)],
        grant_types=["authorization_code", "refresh_token"],
        scope="",
        token_endpoint_auth_method="none",
        client_name="claude.ai",
    )


async def _authorize(env: Env, client_id: str) -> httpx2.Response:
    params = {
        "client_id": client_id,
        "redirect_uri": CLAUDE,
        "response_type": "code",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "state": "s",
    }
    return await env.http.get("/authorize", params=params)


async def test_an_old_client_is_removed_at_the_token_endpoint(no_egress: list[str]) -> None:
    """A connector from before the upgrade refreshes: no client, deleted (it registers
    again), its refresh token yields nothing."""
    async with _env() as env:
        cid = f"old-{uuid.uuid4().hex}"
        await env.provider._client_store.put(key=cid, value=_old(cid))
        resp = await env.http.post(
            "/token", data={"grant_type": "refresh_token", "refresh_token": "r", "client_id": cid}
        )
        assert resp.status_code == 401, resp.text
        assert "access_token" not in resp.text
        assert await env.provider._client_store.get(key=cid) is None


async def test_an_old_client_is_removed_at_authorize(no_egress: list[str]) -> None:
    async with _env() as env:
        cid = f"old-{uuid.uuid4().hex}"
        await env.provider._client_store.put(key=cid, value=_old(cid))
        assert (await _authorize(env, cid)).status_code == 400
        assert await env.provider._client_store.get(key=cid) is None


async def test_a_registered_client_works_and_without_its_mark_it_is_removed(
    no_egress: list[str],
) -> None:
    async with _env() as env:
        client = await _client(env)
        cid = client["client_id"]
        assert (await _authorize(env, cid)).status_code == 302  # control: marked
        await env.provider._marks().delete(key=cid)
        assert (await _authorize(env, cid)).status_code == 400
        assert await env.provider._client_store.get(key=cid) is None


async def test_the_mark_of_another_client_does_not_count(no_egress: list[str]) -> None:
    async with _env() as env:
        other = (await _client(env))["client_id"]
        cid = f"old-{uuid.uuid4().hex}"
        await env.provider._client_store.put(key=cid, value=_old(cid))
        assert await env.provider._marks().get(key=other) is not None  # control
        assert (await _authorize(env, cid)).status_code == 400
        assert (await _authorize(env, other)).status_code == 302


async def test_a_mark_that_cannot_be_stored_refuses_the_registration(
    no_egress: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _env() as env:
        put = env.provider._client_store.put
        stored: list[str] = []

        async def spy_put(*, key: str, **kwargs: Any) -> Any:
            stored.append(key)
            return await put(key=key, **kwargs)

        async def broken(**_: Any) -> None:
            raise OSError("mark store down")

        monkeypatch.setattr(env.provider._client_store, "put", spy_put)
        monkeypatch.setattr(env.provider._marks(), "put", broken)
        resp = await env.http.post(
            "/register", json={"redirect_uris": [CLAUDE], "client_name": "x"}
        )
        assert resp.status_code == 400, resp.text
        assert "client_id" not in resp.json()
        # The client FastMCP stored before the mark failed is removed at once (ad70382).
        assert stored
        monkeypatch.undo()
        for cid in stored:
            assert await env.provider._client_store.get(key=cid) is None
            assert (await _authorize(env, cid)).status_code == 400
        removed = [r for r in env.audit.records if r.tool == "connector:register_removed"]
        assert [r.arguments for r in removed] == [{"reason": "no_mark"}]


async def test_a_corrupt_mark_is_no_mark(no_egress: list[str]) -> None:
    """A mark that does not validate counts as none (ad70382): refused, removed, audited."""
    async with _env() as env:
        cid = (await _client(env))["client_id"]
        await env.provider._client_storage.put(
            key=cid, value={"registered_at": "not a time"}, collection="xomtra-client-rules"
        )
        assert (await _authorize(env, cid)).status_code == 400
        assert await env.provider._client_store.get(key=cid) is None
        removed = [r for r in env.audit.records if r.tool == "connector:register_removed"]
        assert [r.client_id for r in removed] == [cid]


async def test_the_removal_of_an_old_client_is_audited_once(no_egress: list[str]) -> None:
    async with _env() as env:
        cid = f"old-{uuid.uuid4().hex}"
        await env.provider._client_store.put(key=cid, value=_old(cid))
        for _ in range(3):
            assert (await _authorize(env, cid)).status_code == 400
        removed = [r for r in env.audit.records if r.tool == "connector:register_removed"]
        assert len(removed) == 1
        assert removed[0].client_id == cid
        assert removed[0].arguments == {"reason": "registered_before_the_rules"}
        assert removed[0].subject is None


async def test_an_unknown_client_id_writes_no_audit(no_egress: list[str]) -> None:
    """Random client ids (no stored client) cannot flood the audit with removals."""
    async with _env() as env:
        for _ in range(20):
            cid = uuid.uuid4().hex
            assert (await _authorize(env, cid)).status_code == 400
            token = await env.http.post(
                "/token",
                data={"grant_type": "refresh_token", "refresh_token": "r", "client_id": cid},
            )
            assert token.status_code == 401
        assert env.audit.records == []


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "N285-1: any error reading the mark counts as no mark, so a store fault deletes a "
        "client registered under the rules (its connector registers and is confirmed again)"
    ),
)
async def test_n285_1_an_unreadable_mark_refuses_without_deleting(
    no_egress: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store fault is no missing mark: the client is refused now, not deleted (else one
    outage of the store removes every connector that is used during it)."""
    async with _env() as env:
        cid = (await _client(env))["client_id"]
        if (await _authorize(env, cid)).status_code != 302:
            raise RuntimeError("control: the registered client does not authorize")

        async def broken(**_: Any) -> None:
            raise OSError("mark store down")

        monkeypatch.setattr(env.provider._marks(), "get", broken)
        status: int | None = None
        try:
            status = (await _authorize(env, cid)).status_code
        except Exception:  # an error is a refusal (HTTP 500)
            status = None
        if status == 302:
            raise RuntimeError("an unreadable mark let the client through")
        kept = await env.provider._client_store.get(key=cid) is not None
    # Outside the server's task group, so the finding stays an AssertionError.
    assert kept
