"""Independent negative tests of the last client address of a personal token (ADR 126
O16; RM-043 PR 4a-3b, xomtra#296).

Written by another session than the change (ADR 104), from ADR 126 O16 and the
description of #296. What must hold:

* the address comes from the request FastMCP authenticates: the peer, or only from
  the peer that is Caddy (``XOMTRA_TRUSTED_PROXY=caddy`` in compose, looked up by name)
  the last ``X-Forwarded-For`` entry, which Caddy sets itself; the add-on trusts no
  forwarding header, another container cannot choose the address, a failed lookup
  trusts no one; anything that is not an address is stored as none, never an error;
* the verification cache is per address, so a use from another address reaches the
  store; that never lets a token through that the store would refuse (revoked, store
  down, lowered role), and a wrong token cannot spoil the cache of a right one;
* the page MCP tokens shows the address as text, to the admin for every token and to
  everyone else only for their own, and nobody can set it through the form.

The database side (migration 0014) is in packages/hacore/tests/
test_negative_token_last_ip_db.py. Findings were strict xfails (N296-n);
N296-1 is fixed in #296 and its tests now pass.
"""

from __future__ import annotations

import os
import re
import socket
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
import uvicorn
from fastmcp.server.auth.auth import TokenVerificationError
from fastmcp.server.http import _current_http_request
from pydantic import SecretStr
from starlette.requests import Request
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from xomtra_mcp import tokens as tokens_module
from xomtra_mcp.access import ADMIN, READER, MemoryAccessStore
from xomtra_mcp.admin.app import SESSION_COOKIE, AdminApp
from xomtra_mcp.admin.config import PREFIX, AdminSettings
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.guidelines import Guidelines
from xomtra_mcp.reader_filter import CachedReaderFilter
from xomtra_mcp.server import create_server
from xomtra_mcp.tokens import (
    MemoryTokenStore,
    PersonalTokenVerifier,
    PostgresTokenStore,
    TokenInfo,
    TokenStoreError,
    token_hash,
    valid_ip,
)

ROOT = Path(__file__).resolve().parents[3]
BASE = "https://xomtra.example.com"
EVIL = "<script>alert(1)</script>'\"><img src=x onerror=alert(2)>"
CADDY = "172.18.0.5"  # the peer of mcp in compose: Caddy's container
LAN = "192.0.2.10"
FAR = "203.0.113.66"
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "negative-296", "version": "0"},
    },
}
MCP_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


class StubData:
    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *_a, **_k: {}


class Dns(dict[str, list[str]]):
    """The answers of the name lookup, and every name looked up (``lookups``)."""

    def __init__(self) -> None:
        super().__init__(caddy=[CADDY])
        self.lookups: list[str] = []


@pytest.fixture
def dns(monkeypatch: pytest.MonkeyPatch) -> Iterator[Dns]:
    """Name lookups answer only from this table (as Docker's DNS answers ``caddy``);
    any other lookup or connection fails the test (E10: no call to HA). A name mapped
    to an empty list fails like an unknown host. Every lookup is recorded."""
    table = Dns()
    seen: list[str] = []

    def lookup(host: Any, *args: Any, **kwargs: Any) -> Any:
        table.lookups.append(str(host))
        if host in table:
            if not table[host]:
                raise socket.gaierror("Name or service not known")
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in table[host]]
        seen.append(repr(host))
        raise OSError("outbound lookup in a test of personal tokens")

    def refuse(*args: Any, **kwargs: Any) -> Any:
        seen.append(repr(args[:1]))
        raise OSError("outbound connection in a test of personal tokens")

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "create_connection", refuse)
    yield table
    if seen:
        pytest.fail(f"outbound lookup or connection attempted: {seen}")


def _started_uvicorn_config() -> Any:
    """The ``uvicorn.Config`` the real start (``xomtra_mcp.__main__.main``) gets: its
    ``server.run`` arguments captured and given to ``uvicorn.Config`` as FastMCP's HTTP
    transport does, without FORWARDED_ALLOW_IPS (compose and add-on set none)."""
    from xomtra_mcp import __main__ as entry

    captured: dict[str, Any] = {}

    class Captured:
        def run(self, **kwargs: Any) -> None:
            captured.update(kwargs)

    settings = Settings(
        auth_mode="ha",
        access_mode="public",
        base_url=BASE,  # type: ignore[arg-type]
        ha_url="http://ha.invalid:8123",
        jwt_signing_key=SecretStr("k" * 40),
        audit_pg_host="postgres",
        audit_pg_password=SecretStr("pw"),
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(entry, "readable_foreign_files", list)
        mp.setattr(entry, "Settings", lambda: settings)
        mp.setattr(entry, "build_data", lambda _s: None)
        mp.setattr(entry, "create_server", lambda *_a, **_k: Captured())
        mp.delenv("FORWARDED_ALLOW_IPS", raising=False)
        entry.main()
        assert captured.get("transport") == "http"
        return uvicorn.Config(app=None, **(captured.get("uvicorn_config") or {}))


@asynccontextmanager
async def _mcp(
    store: MemoryTokenStore, peer: str, trusted_proxy: str | None = None
) -> AsyncIterator[httpx2.AsyncClient]:
    """``/mcp`` as ``create_server`` builds it for HA sign-in in the public mode, reached
    from ``peer``, with ``XOMTRA_TRUSTED_PROXY`` as given (compose: ``caddy``; add-on:
    unset). uvicorn's own proxy middleware sits in front as ``uvicorn.Config`` adds it
    without FORWARDED_ALLOW_IPS (trusting only the loopback)."""
    settings = Settings(
        auth_mode="ha",
        access_mode="public",
        base_url=BASE,  # type: ignore[arg-type]
        ha_url="http://ha.invalid:8123",
        jwt_signing_key=SecretStr("k" * 40),
        audit_pg_host="postgres",
        audit_pg_password=SecretStr("pw"),
        trusted_proxy=trusted_proxy,
    )
    srv = create_server(
        settings,
        data=StubData(),  # type: ignore[arg-type]
        audit=MemoryAuditSink(),
        tokens=store,
        access=MemoryAccessStore(),
        guidelines=Guidelines(None),
        reader_filter=CachedReaderFilter(dict),
    )
    app = srv.http_app()
    config = _started_uvicorn_config()
    outer: Any = app
    if config.proxy_headers:  # as uvicorn.Config.load() wraps the app
        outer = ProxyHeadersMiddleware(app, trusted_hosts=config.forwarded_allow_ips)
    transport = httpx2.ASGITransport(app=outer, client=(peer, 40000))
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=transport, base_url=BASE) as http,
    ):
        yield http


async def _init(http: httpx2.AsyncClient, token: str, xff: str | None = None) -> int:
    headers = MCP_HEADERS | {"authorization": f"Bearer {token}"}
    if xff is not None:
        headers["x-forwarded-for"] = xff
    resp = await http.post("/mcp", json=INIT, headers=headers)
    return resp.status_code


def _issue(store: MemoryTokenStore, role: str = READER, user: str | None = None) -> tuple[str, str]:
    info, token = store.issue(
        owner="Jana",
        description="laptop",
        role=role,
        created_by="ha:u1",
        expires_at=None,
        user_principal=user,
    )
    return info.id, token


def _last_ip(store: MemoryTokenStore, token_id: str) -> str | None:
    return next(t for t in store.list() if t.id == token_id).last_ip


# ---- 1. Where the address comes from ---------------------------------------------------


async def test_the_peer_is_recorded_over_http(dns: Dns) -> None:
    """Control: without a trusted proxy the peer of the connection is the last address."""
    store = MemoryTokenStore()
    token_id, token = _issue(store)
    async with _mcp(store, LAN) as http:
        assert await _init(http, token) == 200
    assert _last_ip(store, token_id) == LAN


async def test_add_on_ignores_a_forged_forwarded_header(dns: Dns) -> None:
    """The add-on publishes port 8000 in the LAN and names no trusted proxy: a LAN
    client cannot choose the address shown, and nothing is looked up."""
    store = MemoryTokenStore()
    token_id, token = _issue(store)
    async with _mcp(store, LAN) as http:
        assert await _init(http, token, xff=FAR) == 200
        assert await _init(http, token, xff=f"{FAR}, 198.51.100.1") == 200
    assert _last_ip(store, token_id) == LAN
    assert dns.lookups == []  # no trusted proxy: nothing is looked up


def test_add_on_and_server_do_not_trust_forwarding_headers() -> None:
    """Nothing in the add-on or in the MCP server's start widens the trust: no
    FORWARDED_ALLOW_IPS, no trusted proxy, no uvicorn_config with it."""
    run = (ROOT / "addon/xomtra/rootfs/etc/s6-overlay/s6-rc.d/mcp/run").read_text()
    main = (ROOT / "services/mcp-server/src/xomtra_mcp/__main__.py").read_text()
    for text in (run, main):
        assert "FORWARDED_ALLOW_IPS" not in text
        assert "TRUSTED_PROXY" not in text
        assert "forwarded" not in text.lower()
    # uvicorn's own trust of the loopback in the real start was N296-3 (fixed).
    # The add-on's CHANGELOG.md holds release notes (generated from changelog.d, with
    # upgrade notes of compose), not configuration: only that one file is skipped.
    notes = ROOT / "addon/xomtra/CHANGELOG.md"
    checked = 0
    for path in (ROOT / "addon/xomtra").rglob("*"):
        if path.is_file() and path.suffix not in {".png"} and path != notes:
            checked += 1
            text = path.read_text(errors="replace")
            assert "FORWARDED_ALLOW_IPS" not in text, path
            assert "TRUSTED_PROXY" not in text, path
    # Control: the run script, config and the rest of the add-on are still checked.
    assert checked >= 3
    assert run  # the s6 run script was read above and is among them


async def test_compose_records_the_address_caddy_sets(dns: Dns) -> None:
    """Compose: from Caddy's address the X-Forwarded-For Caddy sets is recorded; of a
    chain only the last entry (the one Caddy adds), never one a client wrote first."""
    store = MemoryTokenStore()
    token_id, token = _issue(store)
    async with _mcp(store, CADDY, "caddy") as http:
        assert await _init(http, token, xff=FAR) == 200
        assert _last_ip(store, token_id) == FAR
        assert await _init(http, token, xff=f"198.51.100.200, {FAR}") == 200
        assert _last_ip(store, token_id) == FAR
        assert await _init(http, token, xff=f"{LAN},198.51.100.200") == 200
    assert _last_ip(store, token_id) == "198.51.100.200"


@pytest.mark.parametrize("other", ["172.18.0.9", "172.18.0.50", "10.0.0.1", "fd00::9"])
async def test_compose_another_container_cannot_choose_the_address(other: str, dns: Dns) -> None:
    """Any peer that is not Caddy (another container of the stack, the loopback) gets
    its own address recorded, whatever X-Forwarded-For it sends."""
    store = MemoryTokenStore()
    token_id, token = _issue(store)
    async with _mcp(store, other, "caddy") as http:
        assert await _init(http, token, xff=FAR) == 200
        assert await _init(http, token, xff=f"{FAR}, {FAR}") == 200
    assert _last_ip(store, token_id) == valid_ip(other)
    assert _last_ip(store, token_id) != FAR


@pytest.mark.parametrize("loopback", ["127.0.0.1", "::1"])
@pytest.mark.parametrize("proxy", ["caddy", None])
async def test_n296_3_a_loopback_peer_cannot_choose_the_address(
    loopback: str, proxy: str | None, dns: Dns
) -> None:
    """Only the trusted proxy gives the address; a loopback peer (a process inside the
    mcp container, or on the add-on's host network) gets its own address recorded."""
    store = MemoryTokenStore()
    token_id, token = _issue(store)
    async with _mcp(store, loopback, proxy) as http:
        status = await _init(http, token, xff=FAR)
    if status != 200:  # a set-up failure is no expected failure of the finding
        raise RuntimeError(f"initialize: {status}")
    assert _last_ip(store, token_id) == valid_ip(loopback)


async def test_compose_a_failed_lookup_trusts_no_one(dns: Dns) -> None:
    """Caddy's name does not resolve: the peer's own address is recorded, the token
    still works (the address grants nothing)."""
    dns["caddy"] = []
    store = MemoryTokenStore()
    token_id, token = _issue(store)
    async with _mcp(store, CADDY, "caddy") as http:
        assert await _init(http, token, xff=FAR) == 200
    assert _last_ip(store, token_id) == CADDY


async def test_compose_a_mapped_address_of_caddy_is_caddy(dns: Dns) -> None:
    """A dual-stack peer ``::ffff:<Caddy>`` is Caddy; ``::ffff:<other>`` is not."""
    store = MemoryTokenStore()
    token_id, token = _issue(store)
    async with _mcp(store, f"::ffff:{CADDY}", "caddy") as http:
        assert await _init(http, token, xff=FAR) == 200
    assert _last_ip(store, token_id) == FAR
    async with _mcp(store, "::ffff:172.18.0.9", "caddy") as http:
        assert await _init(http, token, xff=LAN) == 200
    assert _last_ip(store, token_id) == "172.18.0.9"


async def test_compose_a_moved_caddy_is_trusted_only_after_the_new_lookup(
    monkeypatch: pytest.MonkeyPatch, dns: Dns
) -> None:
    """Caddy's address is looked up at most once a minute: after a restart with another
    address, the old address is no proxy any more once the minute is over."""
    clock = Clock(monkeypatch)
    store = MemoryTokenStore()
    token_id, token = _issue(store)
    moved = "172.18.0.7"
    verifier = PersonalTokenVerifier(store, cache_seconds=30, trusted_proxy="caddy")
    with _from(CADDY, FAR):
        assert await verifier.verify_token(token) is not None
    assert _last_ip(store, token_id) == FAR
    dns["caddy"] = [moved]
    clock.now += 61
    with _from(CADDY, LAN):  # the old address of Caddy, now another container
        assert await verifier.verify_token(token) is not None
    assert _last_ip(store, token_id) == CADDY
    with _from(moved, LAN):
        assert await verifier.verify_token(token) is not None
    assert _last_ip(store, token_id) == LAN


async def test_compose_caddy_without_a_header_records_none(dns: Dns) -> None:
    """From Caddy without X-Forwarded-For (never sent by Caddy) nothing is recorded:
    not Caddy's own address, and the last one stays."""
    store = MemoryTokenStore()
    token_id, token = _issue(store)
    async with _mcp(store, CADDY, "caddy") as http:
        assert await _init(http, token, xff=FAR) == 200
        assert await _init(http, token) == 200
        assert await _init(http, token, xff="") == 200
    assert _last_ip(store, token_id) == FAR


async def test_a_random_bearer_looks_nothing_up(dns: Dns) -> None:
    """Only an ``xmt_`` bearer reaches the verifier's lookup of Caddy (E10). The request
    limits (#299) look the proxy up for the client address before authentication; that
    lookup is warmed up first and pinned in the next test, so this one still pins that a
    random bearer itself looks nothing up and reaches nothing."""
    store = MemoryTokenStore()
    async with _mcp(store, CADDY, "caddy") as http:
        assert (await http.post("/mcp", json=INIT, headers=MCP_HEADERS)).status_code == 401
        assert dns.lookups == ["caddy"]  # the limiter's, once
        dns.lookups.clear()
        assert await _init(http, "not-a-token", xff=FAR) == 401
        assert await _init(http, "not-a-token", xff=FAR) == 401
    assert dns.lookups == []


async def test_the_limits_look_up_only_the_proxy_name(dns: Dns) -> None:
    """The limiter's lookup (#299): the name of XOMTRA_TRUSTED_PROXY only, once for many
    requests; nothing reaches HA (the dns fixture fails any other lookup or connection);
    with no trusted proxy nothing is looked up."""
    store = MemoryTokenStore()
    async with _mcp(store, CADDY, "caddy") as http:
        for i in range(10):
            assert await _init(http, f"random{i}", xff=FAR) == 401
    assert dns.lookups == ["caddy"]
    dns.lookups.clear()
    async with _mcp(store, FAR) as http:
        for i in range(10):
            assert await _init(http, f"random{i}") == 401
    assert dns.lookups == []


def _service(compose: str, name: str) -> str:
    match = re.search(rf"^  {name}:\n(.*?)(?=^  [a-z][\w-]*:\n|^[a-z]|\Z)", compose, re.S | re.M)
    assert match, name
    return match.group(1)


def test_compose_caddy_never_passes_a_client_header_on() -> None:
    """What the compose setting relies on (ADR 126 O16, #296): Caddy trusts no proxy
    (it then replaces X-Forwarded-For, verified by hand with Caddy 2.11.9), no route
    copies a client header to mcp, and the port of mcp is published nowhere."""
    for name in ("Caddyfile", "Caddyfile.local"):
        text = (ROOT / "deploy/caddy" / name).read_text()
        assert "trusted_proxies" not in text, name
        assert "client_ip_headers" not in text, name
        assert not re.search(r"header_up\s+\+?X-Forwarded-For", text, re.I), name
        assert not re.search(r"header_up\s+\+?Forwarded", text, re.I), name
    compose = (ROOT / "deploy/compose/compose.yaml").read_text()
    mcp = _service(compose, "mcp")
    # The forwarded address is taken only from the peer named caddy (fixed in #296
    # after review: uvicorn no longer trusts every peer, see XOMTRA_TRUSTED_PROXY).
    assert "XOMTRA_TRUSTED_PROXY: caddy" in mcp
    assert not re.search(r"^    ports:", mcp, re.M)
    assert "network_mode" not in mcp
    # No service lets uvicorn trust a forwarded header (admin sets its own in code).
    assert "FORWARDED_ALLOW_IPS" not in compose
    assert compose.count("XOMTRA_TRUSTED_PROXY") == 1
    # The development override publishes mcp on the loopback only (O296-2).
    dev = (ROOT / "deploy/compose/compose.dev.yaml").read_text()
    published = re.findall(r'^\s+- "?([^"\n]+)"?$', _service(dev, "mcp"), re.M)
    assert published
    assert all(p.startswith("127.0.0.1:") for p in published), published


@pytest.mark.parametrize(
    "xff",
    [
        "unknown",
        "_hidden",
        EVIL,
        "1.2.3",
        "999.1.1.1",
        "x" * 4000,
        "203.0.113.1/24",
        "203.0.113.1:443",
        "[2001:db8::1]:443",
        f"{FAR}, unknown",
    ],
)
async def test_a_header_from_caddy_that_is_no_address_is_stored_as_none(xff: str, dns: Dns) -> None:
    """Junk in the last entry leaves the token working and keeps the last address (a
    port is junk too: Caddy never sends one)."""
    store = MemoryTokenStore()
    token_id, token = _issue(store)
    async with _mcp(store, CADDY, "caddy") as http:
        assert await _init(http, token, xff=LAN) == 200
        assert await _init(http, token, xff=xff) == 200
    assert _last_ip(store, token_id) == LAN  # kept, not replaced by the junk


@pytest.mark.parametrize("value", ["fe80::1%eth0", "fe80::1%1", "ff02::1%lo"])
def test_n296_1_an_address_with_a_zone_is_one_postgres_takes(value: str) -> None:
    shown = valid_ip(value)
    assert shown is None or "%" not in shown


# ---- 2. The verification cache per address ---------------------------------------------


@contextmanager
def _from(host: str | None, xff: str | None = None) -> Iterator[None]:
    headers = [(b"x-forwarded-for", xff.encode())] if xff is not None else []
    scope: dict[str, Any] = {
        "type": "http",
        "headers": headers,
        "client": (host, 1) if host else None,
    }
    token = _current_http_request.set(Request(scope))
    try:
        yield
    finally:
        _current_http_request.reset(token)


class Clock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 1000.0
        # Only the clock tokens.py sees: the event loop keeps the real time.monotonic.
        monkeypatch.setattr(tokens_module, "time", SimpleNamespace(monotonic=lambda: self.now))


class Switch(MemoryTokenStore):
    """A store that can go down and counts the calls that reach it."""

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.down = False
        self.calls: list[str | None] = []

    def verify(self, digest: bytes, client_ip: str | None = None) -> TokenInfo | None:
        self.calls.append(client_ip)
        if self.down:
            raise TokenStoreError("down")
        return super().verify(digest, client_ip)


async def _check(verifier: PersonalTokenVerifier, token: str, host: str | None) -> Any:
    with _from(host):
        return await verifier.verify_token(token)


async def test_a_revoked_token_is_refused_from_a_new_address_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    store = Switch()
    token_id, token = _issue(store)
    verifier = PersonalTokenVerifier(store, cache_seconds=30)
    assert await _check(verifier, token, LAN) is not None
    assert store.revoke(token_id, "ha:u1")
    assert await _check(verifier, token, FAR) is None  # not cached there: refused now
    assert await _check(verifier, token, None) is None
    clock.now += 31
    assert await _check(verifier, token, LAN) is None  # the cache of LAN ran out


async def test_store_down_never_lets_a_new_address_ride_on_the_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Clock(monkeypatch)
    store = Switch()
    _, token = _issue(store)
    verifier = PersonalTokenVerifier(store, cache_seconds=30)
    assert await _check(verifier, token, LAN) is not None
    store.down = True
    with pytest.raises(TokenVerificationError):
        await _check(verifier, token, FAR)
    with pytest.raises(TokenVerificationError):
        await _check(verifier, token, None)


async def test_a_lowered_role_holds_at_once_from_another_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    roles = {"ha:jana": ADMIN}
    store = Switch(role_of=roles.get)
    _, token = _issue(store, ADMIN, user="ha:jana")
    verifier = PersonalTokenVerifier(store, cache_seconds=30)
    first = await _check(verifier, token, LAN)
    assert first is not None
    assert first.claims["roles"] == [ADMIN]
    roles["ha:jana"] = READER
    other = await _check(verifier, token, FAR)
    assert other is not None
    assert other.claims["roles"] == [READER]
    roles["ha:jana"] = None  # type: ignore[assignment]
    clock.now += 31
    gone = await _check(verifier, token, LAN)
    assert gone is None or ADMIN not in gone.claims.get("roles", [])


async def test_a_wrong_token_does_not_spoil_the_cache_of_a_right_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal cached for a guessed token at the victim's address is keyed by that
    token's digest: the right token from the same address still works, and the guess
    stays refused from every address."""
    Clock(monkeypatch)
    store = Switch()
    _, token = _issue(store)
    verifier = PersonalTokenVerifier(store, cache_seconds=30)
    guess = token[:-1] + ("A" if token[-1] != "A" else "B")
    assert await _check(verifier, guess, LAN) is None
    assert await _check(verifier, token, LAN) is not None
    assert await _check(verifier, guess, FAR) is None
    # The cache key holds the digest, never the token itself.
    assert all(token not in repr(k) and guess not in repr(k) for k in verifier._cache)
    assert (token_hash(token), LAN) in verifier._cache


async def test_an_entry_without_an_address_is_not_used_for_an_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A verification outside an HTTP request (no address) is cached apart: the first
    use from an address still reaches the store and is recorded."""
    Clock(monkeypatch)
    store = Switch()
    token_id, token = _issue(store)
    verifier = PersonalTokenVerifier(store, cache_seconds=30)
    assert await _check(verifier, token, None) is not None
    assert await _check(verifier, token, FAR) is not None
    assert store.calls == [None, FAR]
    assert _last_ip(store, token_id) == FAR


async def test_a_junk_address_shares_the_entry_of_no_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Junk peers all map to None: they share one entry and cannot be used to grow the
    cache by varying the header (only real addresses make new entries)."""
    Clock(monkeypatch)
    store = Switch()
    _, token = _issue(store)
    verifier = PersonalTokenVerifier(store, cache_seconds=30)
    for junk in ("a", "b", "unknown", "1.2.3", "x" * 100):
        assert await _check(verifier, token, junk) is not None
    assert store.calls == [None]
    assert len(verifier._cache) == 1


# ---- 3. The column on the page MCP tokens ----------------------------------------------


class Page:
    """An admin and two Readers with a token each, every token used from its own
    address, in the HA sign-in of the given access mode."""

    def __init__(self, access_mode: str) -> None:
        self.access = MemoryAccessStore()
        self.tokens = MemoryTokenStore(role_of=self.access.principal_role)
        self.access.ha_user_seen("u-admin", "Adam Admin", True)
        for who in ("reader", "other"):
            self.access.ha_user_seen(f"u-{who}", who.title(), False)
            self.access.set_ha_user_role(f"u-{who}", READER, "test")
        self.ips = {"admin": "203.0.113.99", "reader": "192.0.2.44", "other": "198.51.100.77"}
        self.infos: dict[str, TokenInfo] = {}
        self.digests: dict[str, bytes] = {}
        for who, ip in self.ips.items():
            info, secret = self.tokens.issue(
                owner=who,
                description=f"{who}-device",
                role=ADMIN if who == "admin" else READER,
                created_by=who,
                expires_at=None,
                user_principal=f"ha:u-{who}",
            )
            assert self.tokens.verify(token_hash(secret), ip)
            self.infos[who] = info
            self.digests[who] = token_hash(secret)
        self.admin = AdminApp(
            AdminSettings(
                auth_mode="ha",
                access_mode=access_mode,  # type: ignore[arg-type]
                base_url=BASE,  # type: ignore[arg-type]
                ha_url="http://ha.invalid:8123",
                ha_auth_url="https://ha.example.org",
                admin_session_key=SecretStr("t" * 40),
            ),
            data=None,
            audit=MemoryAuditSink(),
            tokens=self.tokens,
            access=self.access,
        )
        self.app = self.admin.build()

    async def get(self, who: str, path: str = "/tokens") -> httpx2.Response:
        cookie = await self.admin.start_session({"idp": "ha", "sub": f"u-{who}", "username": who})
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app),
            base_url=BASE,
            cookies={SESSION_COOKIE: cookie},
        ) as client:
            return await client.get(f"{PREFIX}{path}")

    async def post(self, who: str, path: str, data: dict[str, str]) -> httpx2.Response:
        cookie = await self.admin.start_session({"idp": "ha", "sub": f"u-{who}", "username": who})
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app),
            base_url=BASE,
            cookies={SESSION_COOKIE: cookie},
        ) as client:
            return await client.post(
                f"{PREFIX}{path}",
                data=data,
                headers={"sec-fetch-site": "same-origin", "origin": BASE},
            )


def _cells(page: str, token_id: str) -> list[str]:
    row = next(r for r in page.split("<tr>") if f"<td>{token_id}</td>" in r)
    return re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)


@pytest.mark.parametrize("access_mode", ["local", "public"])
async def test_a_reader_sees_no_address_of_another_token(access_mode: str) -> None:
    p = Page(access_mode)
    resp = await p.get("reader")
    assert resp.status_code == 200
    assert p.ips["reader"] in resp.text  # control: the own token's address is shown
    assert p.ips["other"] not in resp.text
    assert p.ips["admin"] not in resp.text


@pytest.mark.parametrize("access_mode", ["local", "public"])
async def test_the_admin_sees_each_address_under_its_column(access_mode: str) -> None:
    p = Page(access_mode)
    resp = await p.get("admin")
    assert resp.status_code == 200
    head = re.findall(
        r"<th[^>]*>(.*?)</th>",
        resp.text.split("<h2>Personal tokens</h2>", 1)[1].split("</tr>")[0],
    )
    column = head.index("last address")
    for who, ip in p.ips.items():
        cells = _cells(resp.text, p.infos[who].id)
        assert cells[column] == ip
        assert "<form" in cells[-1]  # the action keeps its own, last column


async def test_the_address_is_text_on_the_page() -> None:
    """The database only returns host(inet), but the column must not trust its value."""
    p = Page("local")
    for who in ("admin", "reader"):
        p.tokens.tokens[p.digests[who]].last_ip = EVIL
    for who in ("admin", "reader"):
        resp = await p.get(who)
        assert resp.status_code == 200
        assert "<script>alert(1)" not in resp.text
        assert "<img src=x" not in resp.text
        assert "&lt;script&gt;" in resp.text


async def test_nobody_sets_the_address_through_the_form() -> None:
    p = Page("public")
    before = {t.id for t in p.tokens.list()}
    resp = await p.post(
        "reader",
        "/tokens/issue",
        {"description": "new", "days": "30", "last_ip": FAR, "ip": FAR, "role": READER},
    )
    assert resp.status_code == 200
    [new] = [t for t in p.tokens.list() if t.id not in before]
    assert new.last_ip is None
    assert FAR not in (await p.get("reader")).text


# ---- 4. With the Postgres store --------------------------------------------------------

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")


@pytest.fixture
def pg_store() -> Iterator[tuple[PostgresTokenStore, Any]]:
    """A migrated audit database; the store connects as the MCP role (lip_audit)."""
    if not DSN:
        pytest.skip("needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")
    psycopg2 = pytest.importorskip("psycopg2")
    from hacore import migrations as mig

    roles = {"audit_user": "n296_audit", "audit_admin_user": "n296_admin", "ops_user": "n296_ops"}
    name = f"n296_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        for role in roles.values():
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if not cur.fetchone():
                cur.execute(f"CREATE ROLE {role}")
        cur.execute(f"CREATE DATABASE {name}")

    def connect() -> Any:
        return psycopg2.connect(DSN, dbname=name)

    params = mig.Params({**roles, "audit_db": name}, {"audit_retention_days": 90})
    with closing(connect()) as conn:
        mig.migrate(
            conn, mig.load("audit"), params, lambda n: '"' + n.replace('"', '""') + '"', "t"
        )
    store = PostgresTokenStore(DSN)
    store._run = _as_role(store, connect, roles["audit_user"])  # type: ignore[method-assign]
    try:
        yield store, connect
    finally:
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


def _as_role(store: PostgresTokenStore, connect: Any, role: str) -> Any:
    """``PostgresTokenStore._run`` on the test database as ``role`` (the error mapping
    of the real ``_run`` kept: every psycopg2 error is a TokenStoreError)."""
    import psycopg2

    def run(sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        try:
            with closing(connect()) as conn, conn, conn.cursor() as cur:
                cur.execute(f"SET ROLE {role}")
                cur.execute(sql, params)
                return list(cur.fetchall()) if cur.description else []
        except psycopg2.Error as err:
            raise TokenStoreError("Token store error") from err

    return run


def _pg_token(connect: Any) -> tuple[str, bytes]:
    token_id = f"t{uuid.uuid4().hex[:8]}"
    digest = token_hash(f"xmt_{uuid.uuid4().hex}")
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO access.token (id, token_hash, owner, description, role, "
            "user_principal, expires_at) VALUES (%s, %s, 'o', 'd', 'xomtra.Reader', NULL, "
            "now() + interval '1 day')",
            (token_id, digest),
        )
    return token_id, digest


@pytest.mark.postgres
@pytest.mark.parametrize("value", ["unknown", EVIL, "1.2.3", "203.0.113.1:443"])
def test_pg_junk_is_stored_as_none_without_an_error(
    value: str, pg_store: tuple[PostgresTokenStore, Any]
) -> None:
    store, connect = pg_store
    _, digest = _pg_token(connect)
    assert store.verify(digest, LAN) is not None
    assert store.verify(digest, value) is not None
    with closing(connect()) as conn, conn.cursor() as cur:
        cur.execute("SELECT host(last_ip) FROM access.token WHERE token_hash = %s", (digest,))
        assert cur.fetchone() == (LAN,)


@pytest.mark.postgres
def test_n296_1_pg_a_link_local_peer_with_a_zone_still_verifies(
    pg_store: tuple[PostgresTokenStore, Any],
) -> None:
    store, connect = pg_store
    _, digest = _pg_token(connect)
    try:
        found = store.verify(digest, "fe80::1%eth0")
    except TokenStoreError:
        found = None
    assert found is not None


@pytest.mark.postgres
def test_pg_listing_shows_the_address_as_host_only(
    pg_store: tuple[PostgresTokenStore, Any],
) -> None:
    """``host(last_ip)``: no prefix length, nothing else of the row shifts."""
    store, connect = pg_store
    token_id, digest = _pg_token(connect)
    store.verify(digest, "2001:DB8::1")
    store._run = _as_role(store, connect, "n296_admin")  # type: ignore[method-assign]
    [listed] = [t for t in store.list() if t.id == token_id]
    assert listed.last_ip == "2001:db8::1"
    assert listed.effective_role is None
    assert listed.role == READER
    assert listed.owner == "o"
