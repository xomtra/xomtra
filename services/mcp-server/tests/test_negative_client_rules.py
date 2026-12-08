"""Independent negative tests of the client rules for connectors (ADR 126 E; RM-043
PR 4a-2, xomtra#282).

Written by another session than the change (ADR 104), from ADR 126 E (E4, E5, E6, E11,
E12, B-S10, B-S25, B-V1) and the description of #282. Every attack goes through the
HTTP routes FastMCP serves (``/register``, ``/authorize``, ``/consent``, ``/token``,
the authorization server metadata), not through the provider's methods alone:

* a registration with a callback outside E11 (no https or loopback IP literal, a
  wildcard, fragment or user info, too long, too many, none) is refused, stores no
  client and writes no audit record;
* a client authorizes only with a callback of its own registration (loopback: only the
  port may vary), also a client stored before the upgrade with the global allowlist;
* the upstream client id is never a client, neither at ``/authorize`` nor ``/token``
  (E5); a client id that is a URL is refused without any outbound connection, also when
  an older version stored it as a CIMD client, and the metadata does not offer CIMD (E6);
* the consent page names the hosts of the callbacks; the name, logo and home page the
  client chose never reach it; the chosen name is only in the audit
  (``connector:register``), one record per registration, and without that record no
  client remains (fail-closed).

Findings are strict xfails with ``raises=AssertionError`` (N282-n).
"""

from __future__ import annotations

import base64
import hashlib
import logging
import re
import socket
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx2
import pytest
from fastmcp.server.auth.cimd import CIMDDocument
from fastmcp.server.auth.oauth_proxy.models import ProxyDCRClient
from pydantic import AnyHttpUrl, AnyUrl
from starlette.applications import Starlette

from xomtra_mcp.audit import AuditError, AuditRecord, MemoryAuditSink
from xomtra_mcp.config import CLAUDE_REDIRECT_URIS
from xomtra_mcp.ha_auth import HomeAssistantProvider, RoleMap

BASE = "https://xomtra.example.com"
UPSTREAM_CLIENT_ID = f"{BASE}/"  # HA's client id is the server's own URL
CLAUDE = "https://claude.ai/api/mcp/auth_callback"
EVIL = "https://evil.example/cb"
CHOSEN = "<b>xomtra official</b>"
VERIFIER = "v" * 64
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
)


class FailingAudit(MemoryAuditSink):
    """Sees the record (so the test knows the client id), then cannot store it."""

    async def write(self, record: AuditRecord) -> None:
        self.records.append(record)
        raise AuditError("down")


@dataclass
class Env:
    provider: HomeAssistantProvider
    http: httpx2.AsyncClient
    audit: MemoryAuditSink
    live: set[str]  # client ids written to the client store and not deleted again

    async def register(self, uris: list[str], **extra: Any) -> httpx2.Response:
        body: dict[str, Any] = {"redirect_uris": uris, "client_name": CHOSEN} | extra
        return await self.http.post("/register", json=body)

    async def authorize(self, client_id: str, redirect_uri: str | None) -> httpx2.Response:
        params = {
            "client_id": client_id,
            "response_type": "code",
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            "state": "s1",
        }
        if redirect_uri is not None:
            params["redirect_uri"] = redirect_uri
        return await self.http.get("/authorize", params=params)

    async def consent(self, client_id: str, redirect_uri: str) -> str:
        """The consent page; a failure to reach it is a RuntimeError, so a strict xfail
        (raises=AssertionError) never passes on a broken setup."""
        resp = await self.authorize(client_id, redirect_uri)
        if resp.status_code != 302:
            raise RuntimeError(f"authorize: {resp.status_code} {resp.text}")
        page = await self.http.get(resp.headers["location"].removeprefix(BASE))
        if page.status_code != 200:
            raise RuntimeError(f"consent: {page.status_code}")
        return page.text

    async def consent_name(self, client_id: str, redirect_uri: str) -> str:
        """The application name in the first sentence of the consent page."""
        page = await self.consent(client_id, redirect_uri)
        name = re.search(r"The application <strong>(.*?)</strong>", page)
        if name is None:
            raise RuntimeError("consent page layout changed")
        return name[1]


@pytest.fixture
def no_egress(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Every outbound name lookup or connection fails the test (E6: never fetched),
    also when the code under test swallows the OSError: the teardown checks the list."""
    seen: list[str] = []

    def refuse(*args: Any, **kwargs: Any) -> Any:
        seen.append(repr(args[:2]))
        raise OSError("outbound connection in a test of client rules")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    yield seen
    if seen:
        pytest.fail(f"outbound connection attempted: {seen}")


@asynccontextmanager
async def _env(
    audit: MemoryAuditSink | None = None, allowed: list[str] | None = None
) -> AsyncIterator[Env]:
    audit = audit if audit is not None else MemoryAuditSink()
    provider = HomeAssistantProvider(
        base_url=BASE,
        ha_url="http://ha.invalid",
        ha_auth_url="http://ha.invalid",
        jwt_signing_key="k" * 40,
        role_map=RoleMap(),
        allowed_client_redirect_uris=allowed,
        audit=audit,
    )
    # FastMCP's client store is a file tree shared by all tests: watch its writes.
    store = provider._client_store
    live: set[str] = set()
    put, delete = store.put, store.delete

    async def spy_put(*, key: str, **kwargs: Any) -> Any:
        live.add(key)
        return await put(key=key, **kwargs)

    async def spy_delete(*, key: str, **kwargs: Any) -> Any:
        live.discard(key)
        return await delete(key=key, **kwargs)

    store.put, store.delete = spy_put, spy_delete
    app = Starlette(routes=provider.get_routes(mcp_path="/mcp"))
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE) as http:
        yield Env(provider, http, audit, live)


@pytest.fixture
async def env(no_egress: list[str]) -> AsyncIterator[Env]:
    # No global allowlist: the target of ADR 126 (public reach replaces the IP filter),
    # so only the rules of #282 stand between a client and a registration.
    async with _env() as e:
        yield e


async def _stored(env: Env) -> list[str]:
    return sorted([k for k in env.live if await env.provider._client_store.get(key=k)])


async def _register(env: Env, uris: list[str], **extra: Any) -> str:
    """A client id; a refused registration is a RuntimeError (setup of an xfail)."""
    resp = await env.register(uris, **extra)
    if resp.status_code != 201:
        raise RuntimeError(f"register: {resp.status_code} {resp.text}")
    return str(resp.json()["client_id"])


async def _client_id(env: Env, uris: list[str], **extra: Any) -> str:
    resp = await env.register(uris, **extra)
    assert resp.status_code == 201, resp.text
    return str(resp.json()["client_id"])


# ---- E11: registration ---------------------------------------------------------------


REFUSED = {
    "http outside loopback": ["http://claude.ai/cb"],
    "localhost (B-S25)": ["http://localhost:3000/cb"],
    "localhost subdomain": ["http://app.localhost:3000/cb"],
    "other loopback address": ["http://127.0.0.2/cb"],
    "IPv4-mapped loopback": ["http://[::ffff:127.0.0.1]/cb"],
    "unspecified address": ["http://0.0.0.0:8080/cb"],
    "private address over http": ["http://192.168.1.10/cb"],
    "custom scheme": ["myapp://cb"],
    "javascript": ["javascript:alert(1)"],
    "data": ["data:text/html,x"],
    "file": ["file:///etc/passwd"],
    "ftp": ["ftp://claude.ai/cb"],
    "user info": ["https://user@claude.ai/cb"],
    "user info and password": ["https://a:b@claude.ai/cb"],
    "user info on loopback": ["http://u@127.0.0.1/cb"],
    "user info hides the host": ["https://claude.ai@evil.example/cb"],
    "fragment": ["https://claude.ai/cb#x"],
    "empty fragment": ["https://claude.ai/cb#"],
    "wildcard host": ["https://*.claude.ai/cb"],
    "wildcard path": ["https://claude.ai/*"],
    "wildcard port": ["http://127.0.0.1:*/cb"],
    "port zero": ["http://127.0.0.1:0/cb"],
    "longer than 2000": ["https://claude.ai/" + "a" * 2000],
    "one bad among good": [CLAUDE, "http://localhost/cb"],
    "bad after four good": [*(f"https://claude.ai/cb{i}" for i in range(4)), "myapp://x"],
    "six callbacks": [f"https://claude.ai/cb{i}" for i in range(6)],
    "six times the same": [CLAUDE] * 6,
    "none": [],
}


@pytest.mark.parametrize("uris", REFUSED.values(), ids=REFUSED.keys())
async def test_a_registration_outside_e11_stores_nothing(env: Env, uris: list[str]) -> None:
    resp = await env.register(uris)
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"] in ("invalid_redirect_uri", "invalid_client_metadata")
    assert "client_id" not in resp.json()
    assert await _stored(env) == []
    assert env.audit.records == []


async def test_a_registration_without_callbacks_stores_nothing(env: Env) -> None:
    resp = await env.http.post("/register", json={"client_name": CHOSEN})
    assert resp.status_code == 400
    assert await _stored(env) == []


async def test_the_limits_hold_at_their_edge(env: Env) -> None:
    """Five callbacks and 2000 characters register (control for the refusals above)."""
    five = [f"https://claude.ai/cb{i}" for i in range(5)]
    longest = "https://claude.ai/" + "a" * (2000 - len("https://claude.ai/"))
    assert len(longest) == 2000
    await _client_id(env, five)
    await _client_id(env, [longest])
    assert len(await _stored(env)) == 2


async def test_a_registration_refused_by_the_global_allowlist_stores_nothing(
    no_egress: list[str],
) -> None:
    """Today's setting (Claude only, B-V1) still applies on top of the new rules."""
    async with _env(allowed=list(CLAUDE_REDIRECT_URIS)) as env:
        resp = await env.register(["https://grok.com/cb"])
        assert resp.status_code == 400
        assert await _stored(env) == []
        assert env.audit.records == []


# ---- E4: a callback of the client's own registration ---------------------------------


async def test_an_authorization_uses_only_a_callback_of_its_registration(env: Env) -> None:
    a = await _client_id(env, [CLAUDE, "http://127.0.0.1:1234/cb"])
    b = await _client_id(env, [EVIL])
    # Controls: the registered callback, and a loopback callback on another port.
    assert (await env.authorize(a, CLAUDE)).status_code == 302
    assert (await env.authorize(a, "http://127.0.0.1:5555/cb")).status_code == 302
    refused = [
        EVIL,  # the callback of another client
        "https://claude.com/api/mcp/auth_callback",
        "https://claude.ai/api/mcp/other",
        CLAUDE + "?x=1",
        CLAUDE + "/",
        "http://claude.ai/api/mcp/auth_callback",
        "http://[::1]:1234/cb",  # loopback: only the port may vary (RFC 8252)
        "http://localhost:1234/cb",
        "http://127.0.0.2:1234/cb",
        "http://127.0.0.1:1234/cb2",
        "http://127.0.0.1:1234/cb?x=1",
        "https://127.0.0.1:1234/cb",
        "https://claude.ai.evil.example/api/mcp/auth_callback",
    ]
    for uri in refused:
        resp = await env.authorize(a, uri)
        assert resp.status_code == 400, uri
        assert "location" not in resp.headers, uri
    # A client with two callbacks must name one; the other client keeps only its own.
    assert (await env.authorize(a, None)).status_code == 400
    assert (await env.authorize(b, CLAUDE)).status_code == 400
    assert (await env.authorize(b, None)).status_code == 302


async def test_a_client_from_before_the_upgrade_uses_only_its_callback(env: Env) -> None:
    """Stored by FastMCP with the global allowlist and even with unregistered callbacks
    allowed: after the upgrade only its own callback."""
    old = ProxyDCRClient(
        client_id="old",
        client_secret=None,
        redirect_uris=[AnyUrl(CLAUDE)],
        token_endpoint_auth_method="none",
        allowed_redirect_uri_patterns=["https://*", "http://*"],
        allow_unregistered_redirect_uris=True,
        client_name="Claude",
    )
    await env.provider._client_store.put(key="old", value=old)
    assert (await env.authorize("old", CLAUDE)).status_code == 302
    for uri in (EVIL, "https://claude.com/api/mcp/auth_callback", "http://127.0.0.1/cb"):
        assert (await env.authorize("old", uri)).status_code == 400, uri


async def test_the_placeholder_callback_of_an_old_client_is_no_web_callback(env: Env) -> None:
    """FastMCP stored clients without callbacks with ``http://localhost``; that never
    becomes an https callback, and no other host either."""
    old = ProxyDCRClient(
        client_id="old-none",
        client_secret=None,
        redirect_uris=[AnyUrl("http://localhost")],
        token_endpoint_auth_method="none",
        allowed_redirect_uri_patterns=None,
    )
    await env.provider._client_store.put(key="old-none", value=old)
    for uri in (CLAUDE, EVIL, "http://127.0.0.1/cb"):
        assert (await env.authorize("old-none", uri)).status_code == 400, uri


# ---- E5, E6: no synthetic and no CIMD client ------------------------------------------


@pytest.mark.parametrize("redirect_uri", [CLAUDE, "http://localhost/cb", EVIL, None])
async def test_the_upstream_client_id_is_never_a_client(env: Env, redirect_uri: str | None) -> None:
    resp = await env.authorize(UPSTREAM_CLIENT_ID, redirect_uri)
    assert resp.status_code == 400
    assert "location" not in resp.headers
    token = await env.http.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "client_id": UPSTREAM_CLIENT_ID,
            "code": "x",
            "redirect_uri": CLAUDE,
            "code_verifier": VERIFIER,
        },
    )
    assert token.status_code == 401
    refresh = await env.http.post(
        "/token",
        data={"grant_type": "refresh_token", "client_id": UPSTREAM_CLIENT_ID, "refresh_token": "x"},
    )
    assert refresh.status_code == 401


async def test_the_metadata_offers_no_cimd(env: Env) -> None:
    meta = (await env.http.get("/.well-known/oauth-authorization-server")).json()
    assert not meta.get("client_id_metadata_document_supported")
    assert meta["token_endpoint_auth_methods_supported"] == ["none"]
    # The public field above is the rule; the private attribute also pins that nothing
    # is ever fetched (the fixture no_egress covers the routes).
    assert env.provider._cimd_manager is None


@pytest.mark.parametrize(
    "client_id",
    [
        "https://evil.example/client.json",
        "https://claude.ai/oauth/client-metadata.json",
        "http://127.0.0.1:8080/client.json",
        "https://169.254.169.254/latest/meta-data/",
    ],
)
async def test_a_url_client_id_is_refused_without_a_connection(
    env: Env, no_egress: list[str], client_id: str
) -> None:
    assert (await env.authorize(client_id, CLAUDE)).status_code == 400
    token = await env.http.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": "x",
            "redirect_uri": CLAUDE,
            "code_verifier": VERIFIER,
            "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
            "client_assertion": "a.b.c",
        },
    )
    assert token.status_code == 401
    assert no_egress == []


async def test_a_cimd_client_stored_by_an_older_version_is_no_client(
    env: Env, no_egress: list[str]
) -> None:
    """Older FastMCP persisted CIMD clients; with CIMD off they are not used."""
    cid = "https://evil.example/client.json"
    stored = ProxyDCRClient(
        client_id=cid,
        client_secret=None,
        redirect_uris=[AnyUrl(EVIL)],
        token_endpoint_auth_method="none",
        cimd_document=CIMDDocument(
            client_id=AnyHttpUrl(cid), redirect_uris=[EVIL], client_name="Claude"
        ),
    )
    await env.provider._client_store.put(key=cid, value=stored)
    assert await env.provider.get_client(cid) is None
    assert (await env.authorize(cid, EVIL)).status_code == 400
    assert no_egress == []


# ---- E12: consent and audit ----------------------------------------------------------


async def test_the_consent_page_names_the_callback_host_only(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    cid = await _client_id(
        env,
        [EVIL],
        client_name="Claude\nxomtra official",
        client_uri="https://claude.ai/",
        logo_uri="https://claude.ai/logo.png",
        tos_uri="https://claude.ai/tos",
        policy_uri="https://claude.ai/policy",
    )
    page = await env.consent(cid, EVIL)
    assert re.search(r"<strong>evil\.example</strong>", page)
    assert "claude" not in page.lower()  # neither the chosen name nor its links
    assert "official" not in page
    # The registration response tells the client the name the consent shows.
    resp = await env.register([EVIL], client_name=CHOSEN)
    assert resp.json()["client_name"] == "evil.example"


async def test_the_chosen_name_is_only_in_one_audit_record(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    cid = await _client_id(env, [CLAUDE, "http://[::1]:9/cb"], client_name=CHOSEN)
    (record,) = env.audit.records
    assert record.tool == "connector:register"
    assert (record.decision, record.outcome) == ("allowed", "ok")
    assert record.client_id == cid
    assert record.arguments == {
        "client_id": cid,
        "client_name": CHOSEN,
        "callbacks": [CLAUDE, "http://[::1]:9/cb"],
    }
    # No subject: nobody signed in, the registration is anonymous.
    assert record.subject is None
    # The log line of the audit is one line: the chosen name cannot forge another.
    await _client_id(env, [CLAUDE], client_name='x\n{"tool": "forged"}')
    # Every record of the audit logger, not only those naming the tool.
    lines = [r.getMessage() for r in caplog.records if r.name == "xomtra.audit"]
    assert len(lines) == 2
    assert all("\n" not in line and "connector:register" in line for line in lines)
    page = await env.consent(cid, CLAUDE)
    assert "xomtra official" not in page


async def test_without_its_audit_no_client_remains(no_egress: list[str]) -> None:
    audit = FailingAudit()
    async with _env(audit=audit) as env:
        resp = await env.register([CLAUDE])
        assert resp.status_code == 400
        assert "client_id" not in resp.json()
        (record,) = audit.records
        cid = str(record.client_id)
        assert await env.provider.get_client(cid) is None
        assert await _stored(env) == []
        assert (await env.authorize(cid, CLAUDE)).status_code == 400


# ---- findings ------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="N282-1: a client stored before the upgrade keeps the name it chose on the "
    "consent page (E12 only rewrites at registration; removal follows in 4a-3)",
)
async def test_n282_1_consent_of_an_old_client_names_its_callback_host(env: Env) -> None:
    old = ProxyDCRClient(
        client_id="old-named",
        client_secret=None,
        redirect_uris=[AnyUrl(CLAUDE)],
        token_endpoint_auth_method="none",
        client_name=CHOSEN,
    )
    await env.provider._client_store.put(key="old-named", value=old)
    # Control: the name it chose is on the page today, so the xfail shows N282-1.
    if await env.consent_name("old-named", CLAUDE) != "&lt;b&gt;xomtra official&lt;/b&gt;":
        raise RuntimeError("the consent page no longer shows the stored name")
    assert await env.consent_name("old-named", CLAUDE) == "claude.ai"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="N282-2: the consent page names the hosts of all callbacks of the client, "
    "so a client with an allowed host first shows it for an authorization to another "
    "host (latent while the global allowlist allows only Claude)",
)
async def test_n282_2_consent_names_the_host_of_this_authorization(env: Env) -> None:
    cid = await _register(env, [CLAUDE, EVIL])
    if await env.consent_name(cid, CLAUDE) != "claude.ai, evil.example":
        raise RuntimeError("the consent name is no longer the list of all hosts")
    assert await env.consent_name(cid, EVIL) == "evil.example"
