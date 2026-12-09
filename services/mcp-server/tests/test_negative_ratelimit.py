"""Independent negative tests of the request limits of the public MCP server and of the
bounded token cache (ADR 126 E, E7, E8, E10, E15; RM-043 PR 4b-1, xomtra#299).

Written by another session than the change (ADR 104), from ADR 126 E and the
description of #299. What must hold:

* a network (IPv4 /32, IPv6 /64) gets at most the limit within a window, whatever it
  does: other addresses of its /64, an IPv4-mapped form, a forged ``X-Forwarded-For``
  (add-on, another container, a chain through Caddy), every shape of a wrong bearer;
  a network over the limit is refused before its bearer reaches the token store, and
  before its body is read;
* memory stays bounded: the counters of each limit and the verification cache keep at
  most their cap, however many networks or tokens ask;
* a revoked token stops working within the cache time even from new addresses once it
  is over its store call budget;
* a random bearer reaches no host: at most the configured proxy name is looked up;
* the OAuth endpoints reachable from anywhere do not take unbounded bodies.

Findings are strict xfails (N299-n). Pins of accepted behaviour say so.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr

from xomtra_mcp import tokens as tokens_module
from xomtra_mcp.access import MemoryAccessStore
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.guidelines import Guidelines
from xomtra_mcp.ratelimit import MAX_NETWORKS, MCP, Counters, RateLimit
from xomtra_mcp.reader_filter import CachedReaderFilter
from xomtra_mcp.server import create_server
from xomtra_mcp.tokens import MemoryTokenStore, PersonalTokenVerifier, TrustedProxy

ROOT = Path(__file__).resolve().parents[3]
BASE = "https://xomtra.example.com"
READER = "xomtra.Reader"
CADDY = "172.18.0.5"
OTHER_CONTAINER = "172.18.0.9"
FAR = "203.0.113.66"


class StubData:
    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *_a, **_k: {}


class Dns(dict[str, list[str]]):
    def __init__(self) -> None:
        super().__init__(caddy=[CADDY])
        self.lookups: list[str] = []
        self.delay = 0.0


@pytest.fixture
def dns(monkeypatch: pytest.MonkeyPatch) -> Iterator[Dns]:
    """Lookups answer only from this table and are recorded; any other lookup or an
    outbound connection fails the test (E10: a random bearer reaches no host)."""
    table = Dns()
    seen: list[str] = []

    def lookup(host: Any, *args: Any, **kwargs: Any) -> Any:
        table.lookups.append(str(host))
        if table.delay:
            time.sleep(table.delay)
        if host in table:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in table[host]]
        seen.append(repr(host))
        raise OSError("outbound lookup in a test of request limits")

    def refuse(*args: Any, **kwargs: Any) -> Any:
        seen.append(repr(args[:1]))
        raise OSError("outbound connection in a test of request limits")

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "create_connection", refuse)
    yield table
    if seen:
        pytest.fail(f"outbound lookup or connection attempted: {seen}")


class CountingStore(MemoryTokenStore):
    """Counts store calls; ``delay`` makes each call slow (a loaded database)."""

    def __init__(self, delay: float = 0.0) -> None:
        super().__init__()
        self.verified = 0
        self.delay = delay

    def verify(self, digest: bytes, client_ip: str | None = None) -> Any:
        self.verified += 1
        if self.delay:
            time.sleep(self.delay)
        return super().verify(digest, client_ip)


def _app(store: MemoryTokenStore, trusted_proxy: str | None = None) -> Any:
    """The app ``create_server`` builds for HA sign-in in the public mode."""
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
    return create_server(
        settings,
        data=StubData(),  # type: ignore[arg-type]
        audit=MemoryAuditSink(),
        tokens=store,
        access=MemoryAccessStore(),
        guidelines=Guidelines(None),
        reader_filter=CachedReaderFilter(dict),
    ).http_app()


@asynccontextmanager
async def _serve(app: Any) -> AsyncIterator[Any]:
    async with app.router.lifespan_context(app):
        yield app


def _from(app: Any, peer: str) -> httpx2.AsyncClient:
    transport = httpx2.ASGITransport(app=app, client=(peer, 40000))
    return httpx2.AsyncClient(transport=transport, base_url=BASE)


async def _mcp(http: httpx2.AsyncClient, bearer: str | None, xff: str | None = None) -> int:
    headers = {"content-type": "application/json", "accept": "application/json"}
    if bearer is not None:
        headers["authorization"] = f"Bearer {bearer}"
    if xff is not None:
        headers["x-forwarded-for"] = xff
    return (await http.post("/mcp", json={}, headers=headers)).status_code


def _issue(store: MemoryTokenStore) -> tuple[str, str]:
    info, token = store.issue(
        owner="Jana", description="laptop", role=READER, created_by="ha:u1", expires_at=None
    )
    return info.id, token


# ---- 1. A network gets at most the limit ------------------------------------------------


async def test_rotating_addresses_in_a_64_does_not_reset_the_limit(dns: Dns) -> None:
    """E7: every wrong bearer from a new address of the same /64 counts to one limit;
    the next /64 is unaffected."""
    store = CountingStore()
    app = _app(store)
    async with _serve(app):
        for i in range(MCP.count):
            async with _from(app, f"2001:db8:aa:bb:{i:x}:{i:x}:{i:x}:1") as http:
                assert await _mcp(http, f"xmt_wrong{i}") == 401
        async with _from(app, "2001:db8:aa:bb:ffff:ffff:ffff:ffff") as http:
            assert await _mcp(http, "xmt_more") == 429
        async with _from(app, "2001:db8:aa:bc::1") as http:
            assert await _mcp(http, "xmt_other_net") == 401
    assert store.verified == MCP.count + 1


async def test_an_ipv4_mapped_peer_counts_as_its_ipv4(dns: Dns) -> None:
    store = CountingStore()
    app = _app(store)
    async with _serve(app):
        async with _from(app, "198.51.100.7") as http:
            for i in range(MCP.count):
                assert await _mcp(http, f"xmt_w{i}") == 401
        async with _from(app, "::ffff:198.51.100.7") as http:
            assert await _mcp(http, "xmt_mapped") == 429


async def test_every_shape_of_a_wrong_bearer_counts(dns: Dns) -> None:
    """E15: a bare prefix, a JWT behind the prefix, a non-``xmt_`` bearer and no bearer
    at all are all 401 and all count to the one limit. Over the limit, no bearer and
    every ``xmt_`` shape get 429; a bearer of another shape still reaches the signature
    check (review M1 of #299, so a shared network cannot lock out a connector) and gets
    401 without a store call or a lookup."""
    jwt_like = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2ln"
    shapes = ["xmt_", f"xmt_{jwt_like}", jwt_like, None]
    store = CountingStore()
    app = _app(store)
    async with _serve(app), _from(app, "192.0.2.40") as http:
        for i in range(MCP.count):
            assert await _mcp(http, shapes[i % len(shapes)]) == 401
        calls = store.verified
        for shape in ("xmt_", f"xmt_{jwt_like}", None):
            assert await _mcp(http, shape) == 429
        for _ in range(20):
            assert await _mcp(http, jwt_like) == 401
    assert store.verified == calls


@pytest.mark.parametrize(
    "headers",
    [
        [("authorization", "Bearer  xmt_doublespace")],
        [("authorization", "bearer xmt_lower")],
        [("authorization", "BEARER xmt_upper")],
        [("authorization", "Bearer XMT_upperprefix")],
        [("authorization", "Bearer\txmt_tab")],
        [("authorization", "Basic eG10Xzp4")],
        [("authorization", "Bearer eyJ.a.b"), ("authorization", "Bearer xmt_second")],
        [("authorization", "Bearer xmt_first"), ("authorization", "Bearer eyJ.a.b")],
    ],
)
async def test_a_locked_network_never_reaches_the_token_store(
    dns: Dns, headers: list[tuple[str, str]]
) -> None:
    """However the Authorization header is spelled or repeated, a network over the limit
    gets either 429 or a 401 that did not touch the token store (the limits and the
    bearer check read the same header the same way)."""
    store = CountingStore()
    app = _app(store)
    request_headers = [("content-type", "application/json"), *headers]
    async with _serve(app):
        # Control from an unlocked network: does this spelling reach the store at all?
        async with _from(app, "192.0.2.42") as http:
            before = store.verified
            assert (await http.post("/mcp", json={}, headers=request_headers)).status_code == 401
            reaches_store = store.verified > before
        async with _from(app, "192.0.2.41") as http:
            for i in range(MCP.count):
                assert await _mcp(http, f"xmt_w{i}") == 401
            calls = store.verified
            response = await http.post("/mcp", json={}, headers=request_headers)
    assert store.verified == calls
    # A spelling that reaches the store unlocked is refused before it when locked.
    assert response.status_code in ({429} if reaches_store else {401, 429})


async def test_add_on_a_forged_forwarded_header_does_not_choose_the_network(
    dns: Dns,
) -> None:
    """E8 in the add-on (no trusted proxy): the peer counts, whatever the header says,
    and nothing is looked up."""
    app = _app(MemoryTokenStore())
    async with _serve(app):
        async with _from(app, "192.0.2.10") as http:
            for i in range(MCP.count):
                assert await _mcp(http, "xmt_x", xff=f"198.51.100.{i}") == 401
            assert await _mcp(http, "xmt_x", xff="198.51.100.250") == 429
        async with _from(app, "192.0.2.11") as http:
            assert await _mcp(http, "xmt_x", xff="192.0.2.10") == 401
    assert dns.lookups == []


async def test_compose_another_container_cannot_choose_the_network(dns: Dns) -> None:
    """E8 in compose: only Caddy's header counts; another container counts as itself
    and cannot spend somebody else's limit."""
    app = _app(MemoryTokenStore(), trusted_proxy="caddy")
    async with _serve(app):
        async with _from(app, OTHER_CONTAINER) as http:
            for _ in range(MCP.count):
                assert await _mcp(http, "xmt_x", xff=FAR) == 401
            assert await _mcp(http, "xmt_x", xff="198.51.100.1") == 429
        async with _from(app, CADDY) as http:
            assert await _mcp(http, "xmt_x", xff=FAR) == 401  # FAR's limit untouched


async def test_compose_a_chain_counts_by_the_entry_caddy_appends(dns: Dns) -> None:
    """A client cannot pick its network by prefixing the header Caddy appends to: the
    last entry counts, so a rotating first entry shares one limit."""
    app = _app(MemoryTokenStore(), trusted_proxy="caddy")
    async with _serve(app), _from(app, CADDY) as http:
        for i in range(MCP.count):
            assert await _mcp(http, "xmt_x", xff=f"198.51.100.{i}, {FAR}") == 401
        assert await _mcp(http, "xmt_x", xff=f"198.51.100.250, {FAR}") == 429
        assert await _mcp(http, "xmt_x", xff=f"{FAR}, 198.51.100.251") == 401


async def test_a_host_name_in_the_header_is_never_looked_up(dns: Dns) -> None:
    """Pin: junk or a host name from Caddy is no address; it is not resolved, and all
    such requests share one counter ``unknown`` (Caddy always sets a valid address)."""
    app = _app(MemoryTokenStore(), trusted_proxy="caddy")
    async with _serve(app), _from(app, CADDY) as http:
        for i in range(MCP.count):
            assert await _mcp(http, "xmt_x", xff=f"evil{i}.example") == 401
        assert await _mcp(http, "xmt_x", xff="not-an-address") == 429
    assert set(dns.lookups) == {"caddy"}


# ---- 2. Before authentication -----------------------------------------------------------


async def test_a_network_over_the_limit_is_refused_even_with_a_valid_token(
    dns: Dns,
) -> None:
    """Pin of the trade-off: a network that used up its 401 limit gets 429 for the rest
    of the window also for a valid token, and the store is not called. Retry-After is
    whole seconds within the window, and the refusal does not read the body."""
    store = CountingStore()
    _, token = _issue(store)
    app = _app(store)
    read = 0

    async def outer(scope: Any, receive: Any, send: Any) -> None:
        async def counting() -> Any:
            nonlocal read
            message = await receive()
            read += len(message.get("body", b""))
            return message

        await app(scope, counting, send)

    async with _serve(app), _from(outer, "192.0.2.77") as http:
        assert await _mcp(http, token) != 401
        for i in range(MCP.count):
            assert await _mcp(http, f"xmt_w{i}") == 401
        calls = store.verified
        read = 0
        refused = await http.post(
            "/mcp",
            content=b"{" + b" " * 70_000 + b"}",
            headers={"authorization": f"Bearer {token}", "content-type": "application/json"},
        )
    assert refused.status_code == 429
    assert 1 <= int(refused.headers["retry-after"]) <= MCP.seconds
    assert store.verified == calls
    assert read == 0


async def test_an_unauthorized_mcp_request_does_not_read_the_body(dns: Dns) -> None:
    """A wrong bearer is refused before the body is read (a large body costs nothing)."""
    app = _app(MemoryTokenStore())
    read = 0

    async def outer(scope: Any, receive: Any, send: Any) -> None:
        async def counting() -> Any:
            nonlocal read
            message = await receive()
            read += len(message.get("body", b""))
            return message

        await app(scope, counting, send)

    async with _serve(app), _from(outer, "192.0.2.78") as http:
        response = await http.post(
            "/mcp",
            content=b"{" + b" " * 1_000_000 + b"}",
            headers={"authorization": "Bearer xmt_wrong", "content-type": "application/json"},
        )
    assert response.status_code == 401
    assert read == 0


async def test_the_log_of_a_refusal_names_no_token(
    dns: Dns, caplog: pytest.LogCaptureFixture
) -> None:
    secret = "xmt_SECRETVALUEnevershown"
    app = _app(MemoryTokenStore())
    caplog.set_level(logging.DEBUG)
    async with _serve(app), _from(app, "192.0.2.79") as http:
        for _ in range(MCP.count + 3):
            await _mcp(http, secret)
    assert "Request limit mcp_unauthorized reached for 192.0.2.79" in caplog.text
    assert "SECRETVALUE" not in caplog.text


async def test_a_burst_of_concurrent_wrong_tokens_stays_within_the_limit(dns: Dns) -> None:
    """L6 of #285 / E15: one network does not reach the store more than the limit in a
    window, also with a burst sent at once (HTTP/2 streams, many connections). Before
    0410a86 (review M2 of #299) a 401 counted only when the answer started, and the whole
    burst got past the check."""
    store = CountingStore(delay=0.02)
    app = _app(store)
    async with _serve(app), _from(app, "203.0.113.90") as http:
        answers = await asyncio.gather(*(_mcp(http, f"xmt_burst{i}") for i in range(150)))
    assert answers.count(401) <= MCP.count
    assert store.verified <= MCP.count


# ---- 3. Bounded memory ------------------------------------------------------------------


def test_the_counters_of_a_limit_stay_at_their_cap() -> None:
    counters = Counters(MCP)
    for i in range(MAX_NETWORKS * 2 + 7):
        counters.add(f"n{i}", 0.0)
    assert len(counters) == MAX_NETWORKS


async def test_a_flood_of_networks_keeps_the_middleware_bounded() -> None:
    """Every limit of the middleware keeps at most its cap of networks."""

    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 401, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    limits = RateLimit(app, cap=50)
    for path in ("/register", "/token", "/authorize", "/consent", "/mcp"):
        for i in range(120):
            async with _from(limits, f"2001:db8:{i:x}::1") as http:
                await http.post(path)
    assert all(len(c) <= 50 for c in limits.counters.values())


def test_the_counter_table_has_its_production_cap() -> None:
    """Pin of the cap behind O299-1: each limit keeps 10,000 networks, and a refused
    network stays refused until 10,000 other networks asked within its window."""
    assert MAX_NETWORKS == 10_000
    limits = RateLimit(lambda *_: None)  # type: ignore[arg-type,return-value]
    assert all(c.cap == MAX_NETWORKS for c in limits.counters.values())
    counters = Counters(MCP)
    for _ in range(MCP.count):
        counters.add("attacker", 0.0)
    for i in range(MAX_NETWORKS - 1):
        counters.add(f"other{i}", 1.0)
    assert counters.retry_after("attacker", 2.0) is not None
    counters.add("one-more", 2.0)
    assert counters.retry_after("attacker", 3.0) is None


def test_the_writers_of_the_counters_cannot_free_a_refused_network() -> None:
    """Every method that writes a window: add (counts), give_back (only a request that
    did not end in 401), first_refusal (marks the log). Refusals do not count, a give
    back never takes a window below zero or into the next window, and marking the log
    does not change the count."""
    writers = {
        name
        for name, value in vars(Counters).items()
        if callable(value) and not name.startswith("__") and name != "retry_after"
    }
    assert writers == {"_window", "add", "give_back", "first_refusal"}
    counters = Counters(MCP)
    for _ in range(MCP.count):
        counters.add("n", 0.0)
    assert counters.first_refusal("n", 1.0)
    assert not counters.first_refusal("n", 1.0)
    assert counters.retry_after("n", 1.0) is not None
    counters.give_back("n", 1.0)
    assert counters.retry_after("n", 1.0) is None  # one request given back: one more
    counters.add("n", 1.0)
    assert counters.retry_after("n", 1.0) is not None
    fresh = Counters(MCP)
    fresh.give_back("x", 0.0)
    fresh.add("x", 0.0)
    assert fresh._windows["x"][1] == 1  # nothing given back before the window existed


def test_a_full_counter_table_releases_the_oldest_network() -> None:
    """Pin of the trade-off (O299-1): with the table full, a refused network is freed
    once ``cap`` other networks asked within its window; that takes ``cap`` distinct
    /64s (10,000 by default), which the /64 rotation alone already offers."""
    counters = Counters(MCP, cap=3)
    for _ in range(MCP.count):
        counters.add("attacker", 0.0)
    assert counters.retry_after("attacker", 1.0) is not None
    for i in range(3):
        counters.add(f"other{i}", 1.0)
    assert counters.retry_after("attacker", 2.0) is None


async def test_the_verification_cache_stays_at_its_real_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Many wrong tokens from many addresses: every map of the verifier stays at
    VERIFY_CACHE_MAX (1000)."""
    verifier = PersonalTokenVerifier(MemoryTokenStore())
    addresses = iter(f"2001:db8:{i // 65536:x}:{i % 65536:x}::1" for i in range(10**6))
    monkeypatch.setattr(tokens_module, "client_ip", lambda *_: next(addresses))
    for i in range(2500):
        assert await verifier.verify_token(f"xmt_flood{i}") is None
    cap = tokens_module.VERIFY_CACHE_MAX
    assert len(verifier._cache) <= cap
    assert len(verifier._latest) <= cap
    assert len(verifier._calls) <= cap


# ---- 4. Revocation through the bounded cache --------------------------------------------


def _age(verifier: PersonalTokenVerifier, seconds: float) -> None:
    """Move every cache entry of the verifier ``seconds`` closer to its end."""
    for cache in (verifier._cache, verifier._latest):
        for key, (ends, value) in list(cache.items()):
            cache[key] = (ends - seconds, value)
    for window in verifier._calls.values():
        window[0] -= seconds


async def test_a_revoked_token_over_its_budget_stops_within_the_cache_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E15 (revoked → 401 within a minute) through the store call budget: from new
    addresses the token gets its last result only until that result's 30 s end; using it
    on does not extend that end, and after it every address is refused."""
    store = CountingStore()
    token_id, token = _issue(store)
    verifier = PersonalTokenVerifier(store)
    addresses = iter(f"2001:db8:{i:x}::1" for i in range(10_000))
    monkeypatch.setattr(tokens_module, "client_ip", lambda *_: next(addresses))
    for _ in range(tokens_module.STORE_CALLS_PER_MINUTE):
        assert await verifier.verify_token(token) is not None
    store.revoke(token_id, "ha:u1")
    calls = store.verified
    ends = next(iter(verifier._latest.values()))[0]
    # Pin: within the cache time, a new address of a token over budget gets the last
    # (still valid) result without a store call.
    for _ in range(20):
        assert await verifier.verify_token(token) is not None
    assert store.verified == calls
    assert next(iter(verifier._latest.values()))[0] == ends  # not extended by use
    _age(verifier, tokens_module.VERIFY_CACHE_SECONDS + 1)
    for _ in range(20):
        assert await verifier.verify_token(token) is None


async def test_a_lowered_role_over_budget_holds_within_the_cache_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pin (O299-2): over the budget a new address keeps the last role for at most the
    cache time, then the store's role holds everywhere."""
    store = CountingStore()
    token_id, token = _issue(store)
    verifier = PersonalTokenVerifier(store)
    addresses = iter(f"2001:db8:{i:x}::2" for i in range(10_000))
    monkeypatch.setattr(tokens_module, "client_ip", lambda *_: next(addresses))
    for _ in range(tokens_module.STORE_CALLS_PER_MINUTE):
        assert await verifier.verify_token(token) is not None
    digest = next(d for d, info in store.tokens.items() if info.id == token_id)
    store.tokens[digest] = replace(store.tokens[digest], role="xomtra.Lowered")
    held = await verifier.verify_token(token)
    assert held is not None
    assert held.claims["roles"] == [READER]
    _age(verifier, tokens_module.VERIFY_CACHE_SECONDS + 1)
    after = await verifier.verify_token(token)
    assert after is not None
    assert after.claims["roles"] == ["xomtra.Lowered"]


# ---- 5. Lookups (E10) -------------------------------------------------------------------


async def test_random_bearers_look_up_only_the_proxy_name(dns: Dns) -> None:
    """The weakened test of #297 allows one lookup of the proxy name. Over many random
    bearers and other limited paths the only name looked up is the configured one, at
    most once per minute and holder (the limits and the verifier each hold one)."""
    app = _app(MemoryTokenStore(), trusted_proxy="caddy")
    async with _serve(app), _from(app, CADDY) as http:
        for i in range(40):
            await _mcp(http, f"random{i}", xff=FAR)
            await _mcp(http, f"xmt_random{i}", xff=FAR)
        await http.post("/register", json={}, headers={"x-forwarded-for": "198.51.100.3"})
    # One lookup per holder: the limits (every request) and the verifier (xmt_ only).
    assert dns.lookups == ["caddy", "caddy"]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="N299-1: TrustedProxy stores its answer only after the lookup returns, so "
    "requests arriving during a lookup each start their own (one per request)",
)
async def test_concurrent_requests_share_one_proxy_lookup(dns: Dns) -> None:
    """Since #299 every limited request looks the proxy up before authentication. The
    docstring promises at most one lookup a minute; a burst while the cached answer is
    absent or expired starts one thread and one lookup per request."""
    dns.delay = 0.05
    proxy = TrustedProxy("caddy")
    found = await asyncio.gather(*(proxy.addresses() for _ in range(30)))
    assert all(f == frozenset({CADDY}) for f in found)
    assert len(dns.lookups) == 1


# ---- 6. Bodies of the OAuth endpoints ---------------------------------------------------


def _caddy_body_paths() -> set[str]:
    text = (ROOT / "deploy/caddy/Caddyfile").read_text()
    line = next(x for x in text.splitlines() if x.strip().startswith("@oauth_body path "))
    return set(line.split()[2:])


def _caddy_body_caps() -> list[str]:
    """The max_size of every request_body block of the matcher @oauth_body."""
    lines = (ROOT / "deploy/caddy/Caddyfile").read_text().splitlines()
    caps: list[str] = []
    for i, line in enumerate(lines):
        if line.strip() == "request_body @oauth_body {":
            block = []
            for inner in lines[i + 1 :]:
                if inner.strip() == "}":
                    break
                block.append(inner.split())
            caps += [words[1] for words in block if words and words[0] == "max_size"]
    return caps


def test_the_body_cap_covers_the_endpoints_of_the_adr() -> None:
    """E7: /register, /token and /revoke at 64 KB (checked against Caddy 2.11.9 by hand:
    413 also for chunked bodies, ``/REGISTER``, ``/regist%65r``, ``//register``,
    ``/register?x``; ``/register/`` passes Caddy but the app answers 307 unread)."""
    assert {"/register", "/token", "/revoke"} <= _caddy_body_paths()
    assert _caddy_body_caps() == ["64KB"]


async def test_the_app_redirects_a_trailing_slash_without_reading(dns: Dns) -> None:
    app = _app(MemoryTokenStore())
    read = 0

    async def outer(scope: Any, receive: Any, send: Any) -> None:
        async def counting() -> Any:
            nonlocal read
            message = await receive()
            read += len(message.get("body", b""))
            return message

        await app(scope, counting, send)

    async with _serve(app), _from(outer, "192.0.2.80") as http:
        for path in ("/register/", "/token/"):
            response = await http.post(path, content=b"x" * 70_000)
            assert response.status_code == 307
    assert read == 0


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="N299-2: /authorize and /consent take POST bodies from anywhere (Caddy's "
    "@browser) without request_body; the app holds the whole parsed form in memory "
    "(up to 1000 fields of 1 MB, more than the 1536 MiB of the mcp container)",
)
def test_the_browser_oauth_endpoints_have_a_body_cap() -> None:
    """HLD 13 says 'tělo 64 KB' for the public OAuth endpoints; /authorize and
    /consent are the only ones reachable from any address today (and stay so after the
    IP filter goes), and their forms are a few hundred bytes. Measured (tracemalloc,
    the app from create_server): a 10 MB form on /consent peaks at 10 MB, a 50 MB form
    at 48 MB, before the app answers 400 for the unknown transaction; Starlette allows
    1000 fields of 1 MB, so one unauthenticated request can pass the container's
    1536 MiB limit."""
    assert {"/authorize", "/consent"} <= _caddy_body_paths()
