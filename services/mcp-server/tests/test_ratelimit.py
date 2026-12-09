"""Request limits of the public MCP server and the bounds of the token cache (ADR 126 E,
E7; RM-043 PR 4b-1)."""

from __future__ import annotations

from typing import Any

import httpx2
import pytest
from pydantic import SecretStr

from xomtra_mcp import ratelimit, tokens
from xomtra_mcp.access import MemoryAccessStore
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.guidelines import Guidelines
from xomtra_mcp.ratelimit import MCP, REGISTER, Counters, RateLimit, limit_for, network
from xomtra_mcp.reader_filter import CachedReaderFilter
from xomtra_mcp.server import create_server
from xomtra_mcp.tokens import MemoryTokenStore, PersonalTokenVerifier, TrustedProxy

READER = "xomtra.Reader"
BASE = "https://xomtra.example.com"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_paths_and_networks() -> None:
    assert limit_for("/register") is REGISTER
    assert limit_for("/mcp") is MCP
    assert limit_for("/mcp/") is MCP
    assert limit_for("/token").count == 30  # type: ignore[union-attr]
    assert limit_for("/consent") is limit_for("/authorize")
    assert limit_for("/.well-known/oauth-authorization-server") is None
    assert limit_for("/mcpx") is None
    assert network("192.0.2.7") == "192.0.2.7"
    assert network("2001:db8:1:2:aaaa::1") == network("2001:db8:1:2:ffff::9") == "2001:db8:1:2::/64"
    assert network("2001:db8:1:3::1") != network("2001:db8:1:2::1")
    assert network(None) == "unknown"


def test_counters_stay_bounded_and_expire() -> None:
    counters = Counters(REGISTER, cap=3)
    for i in range(10):
        counters.add(f"n{i}", 0.0)
        assert len(counters) <= 3
    for _ in range(5):
        counters.add("n9", 1.0)
    assert counters.retry_after("n9", 1.0) == 3599
    assert counters.retry_after("n9", 3600.5) is None  # the window ended
    counters.add("late", 3601.0)
    assert len(counters) == 1  # expired windows go first


class App:
    """The app behind the limits: answers with a fixed status and counts its calls."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.calls = 0

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        self.calls += 1
        await send({"type": "http.response.start", "status": self.status, "headers": []})
        await send({"type": "http.response.body", "body": b""})


def _client(app: Any, peer: str) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app, client=(peer, 4000)), base_url=BASE
    )


async def test_the_sixth_registration_of_a_network_in_an_hour_is_refused() -> None:
    inner, clock = App(), Clock()
    app = RateLimit(inner, clock=clock)
    for i in range(5):
        async with _client(app, f"2001:db8:5:6::{i + 1}") as http:
            assert (await http.post("/register")).status_code == 200
    # Another address of the same /64 does not get around it.
    async with _client(app, "2001:db8:5:6:ffff::1") as http:
        refused = await http.post("/register")
    assert refused.status_code == 429
    assert refused.headers["retry-after"] == "3600"
    assert refused.json()["error"] == "rate_limited"
    assert inner.calls == 5
    # Another network is not affected, and an hour later the network may register again.
    async with _client(app, "2001:db8:5:7::1") as http:
        assert (await http.post("/register")).status_code == 200
    clock.now += 3600
    async with _client(app, "2001:db8:5:6::1") as http:
        assert (await http.post("/register")).status_code == 200


async def test_only_unauthorized_answers_count_on_mcp() -> None:
    inner, clock = App(200), Clock()
    app = RateLimit(inner, clock=clock)
    async with _client(app, "198.51.100.4") as http:
        for _ in range(100):
            assert (await http.post("/mcp")).status_code == 200
        inner.status = 401
        for _ in range(60):
            assert (await http.post("/mcp")).status_code == 401
        calls = inner.calls
        refused = await http.post("/mcp")
        assert refused.status_code == 429
        assert inner.calls == calls  # refused before the bearer is looked at
        clock.now += 60
        assert (await http.post("/mcp")).status_code == 401


async def test_the_client_header_counts_only_from_the_trusted_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        tokens.socket, "getaddrinfo", lambda *_: [(0, 0, 0, "", ("198.51.100.2", 0))]
    )
    inner = App()
    app = RateLimit(inner, proxy=TrustedProxy("caddy"), clock=Clock())
    async with _client(app, "198.51.100.2") as caddy:
        for i in range(5):
            response = await caddy.post("/register", headers={"x-forwarded-for": f"192.0.2.{i}"})
            assert response.status_code == 200
        far = {"x-forwarded-for": "198.51.100.200, 192.0.2.1"}  # Caddy appends the last
        assert (await caddy.post("/register", headers=far)).status_code == 200
    # Another container cannot pick an address: its own counts.
    async with _client(app, "198.51.100.7") as other:
        for i in range(5):
            response = await other.post("/register", headers={"x-forwarded-for": f"203.0.113.{i}"})
            assert response.status_code == 200
        response = await other.post("/register", headers={"x-forwarded-for": "203.0.113.99"})
        assert response.status_code == 429


def _server(store: MemoryTokenStore, access_mode: str = "public") -> Any:
    class StubData:
        def __getattr__(self, name: str) -> Any:
            if name.startswith("_"):
                raise AttributeError(name)
            return lambda *_a, **_k: {}

    settings = Settings(
        auth_mode="ha",
        access_mode=access_mode,  # type: ignore[arg-type]
        base_url=BASE,  # type: ignore[arg-type]
        ha_url="http://ha.invalid:8123",
        jwt_signing_key=SecretStr("k" * 40),
        audit_pg_host="postgres",
        audit_pg_password=SecretStr("pw"),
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


class CountingStore(MemoryTokenStore):
    def __init__(self) -> None:
        super().__init__()
        self.verified = 0

    def verify(self, digest: bytes, client_ip: str | None = None) -> Any:
        self.verified += 1
        return super().verify(digest, client_ip)


@pytest.mark.parametrize("access_mode", ["public", "local"])
async def test_wrong_personal_tokens_stop_reaching_the_store(access_mode: str) -> None:
    """The real app: in the public mode the 61st wrong ``xmt_`` of a network within a
    minute gets 429 without a store call; the local mode has no limits (LAN only)."""
    store = CountingStore()
    app = _server(store, access_mode)
    async with app.router.lifespan_context(app), _client(app, "203.0.113.9") as http:
        for i in range(60):
            bad = {"authorization": f"Bearer xmt_wrong{i}"}
            assert (await http.post("/mcp", json={}, headers=bad)).status_code == 401
        assert store.verified == 60
        last = await http.post("/mcp", json={}, headers={"authorization": "Bearer xmt_more"})
    if access_mode == "public":
        assert last.status_code == 429
        assert store.verified == 60
    else:
        assert last.status_code == 401


async def test_registrations_are_limited_in_the_real_app() -> None:
    app = _server(MemoryTokenStore())
    body = {"redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]}
    async with app.router.lifespan_context(app), _client(app, "192.0.2.50") as http:
        answers = [(await http.post("/register", json=body)).status_code for _ in range(6)]
    assert 429 not in answers[:5]
    assert answers[5] == 429


async def test_the_verification_cache_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tokens, "VERIFY_CACHE_MAX", 5)
    verifier = PersonalTokenVerifier(MemoryTokenStore())
    for i in range(20):
        assert await verifier.verify_token(f"xmt_unknown{i}") is None
        assert len(verifier._cache) <= 5
        assert len(verifier._latest) <= 5


async def test_a_token_from_many_addresses_has_a_budget_of_store_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """L5 of #296: a token used from many addresses within a minute makes at most
    STORE_CALLS_PER_MINUTE store calls; beyond that it gets its last result, unrecorded."""
    store = CountingStore()
    _, token = store.issue(
        owner="Jana", description="laptop", role=READER, created_by="ha:u1", expires_at=None
    )
    verifier = PersonalTokenVerifier(store)
    addresses = iter(f"2001:db8:{i:x}::1" for i in range(60))
    monkeypatch.setattr(tokens, "client_ip", lambda *_: next(addresses))
    for _ in range(50):
        assert await verifier.verify_token(token) is not None
    assert store.verified == tokens.STORE_CALLS_PER_MINUTE
    # After the cache time the token reaches the store again (a revocation still counts).
    verifier._latest.clear()
    verifier._cache.clear()
    store.revoke(store.list()[0].id, "ha:u1")
    assert await verifier.verify_token(token) is None


def test_the_limits_come_before_authentication() -> None:
    app = _server(MemoryTokenStore())
    first = app.user_middleware[1]  # after FastMCP's request context
    assert first.cls is ratelimit.RateLimit


def test_caddy_caps_the_body_of_the_oauth_endpoints() -> None:
    from pathlib import Path

    text = (Path(__file__).parents[3] / "deploy/caddy/Caddyfile").read_text()
    assert "@oauth_body path /register /token /revoke /authorize /consent" in text
    assert "request_body @oauth_body {\n\t\tmax_size 64KB\n\t}" in text


async def test_a_locked_network_still_reaches_authentication_with_a_jwt() -> None:
    """Review M1: a network over the /mcp limit (Claude's servers are shared by every
    claude.ai user) still has a connector's JWT checked; no bearer or an ``xmt_`` token
    is refused before it is looked up."""
    inner, clock = App(401), Clock()
    app = RateLimit(inner, clock=clock)
    async with _client(app, "203.0.113.10") as http:
        for _ in range(60):
            assert (await http.post("/mcp")).status_code == 401
        calls = inner.calls
        assert (await http.post("/mcp")).status_code == 429
        for refused in (
            "Bearer xmt_wrong",
            "Basic x",
            "Bearer junk",
            "Bearer a.b",
            "Bearer a.b.c.d",
        ):
            assert (await http.post("/mcp", headers={"authorization": refused})).status_code == 429
        two = [("authorization", "Bearer a.b.c"), ("authorization", "Bearer a.b.c")]
        assert (await http.post("/mcp", headers=two)).status_code == 429
        assert inner.calls == calls
        inner.status = 200
        jwt = {"authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.e30.sig"}
        assert (await http.post("/mcp", headers=jwt)).status_code == 200
        assert inner.calls == calls + 1


async def test_concurrent_unauthorized_requests_are_limited_too() -> None:
    """Review M2: a request counts when it comes in, so 200 concurrent requests of one
    network reach the app at most 60 times."""
    import asyncio

    class Slow(App):
        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            await asyncio.sleep(0.01)
            await super().__call__(scope, receive, send)

    inner = Slow(401)
    app = RateLimit(inner, clock=Clock())
    async with _client(app, "198.51.100.9") as http:
        answers = await asyncio.gather(*(http.post("/mcp") for _ in range(200)))
    assert inner.calls == 60
    assert sorted({a.status_code for a in answers}) == [401, 429]


async def test_answers_other_than_401_give_their_count_back() -> None:
    inner = App(200)
    app = RateLimit(inner, clock=Clock())
    async with _client(app, "198.51.100.10") as http:
        for _ in range(500):
            assert (await http.post("/mcp")).status_code == 200
    assert app.counters["mcp_unauthorized"]._windows["198.51.100.10"][1] == 0


async def test_a_refusal_is_logged_once_per_window(caplog: pytest.LogCaptureFixture) -> None:
    app = RateLimit(App(), clock=Clock())
    async with _client(app, "192.0.2.80") as http:
        for _ in range(20):
            await http.post("/register")
    assert sum("Request limit register" in r.message for r in caplog.records) == 1


async def test_a_failed_proxy_lookup_is_tried_again_soon(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review L1: after a failed lookup every request counts under Caddy's own address,
    so the lookup is tried again after 5 seconds, not a minute."""
    import time

    def failing(*_: Any) -> Any:
        raise OSError("no such host")

    proxy = TrustedProxy("caddy")
    monkeypatch.setattr(tokens.socket, "getaddrinfo", failing)
    before = time.monotonic()
    assert await proxy.addresses() == frozenset()
    assert proxy._found[0] <= before + 6
    monkeypatch.setattr(
        tokens.socket, "getaddrinfo", lambda *_: [(0, 0, 0, "", ("198.51.100.2", 0))]
    )
    proxy._found = (0.0, frozenset())
    assert await proxy.addresses() == frozenset({"198.51.100.2"})
    assert proxy._found[0] >= before + 59


async def test_the_store_budget_counts_every_call_over_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review round 1 of #299: every store call counts, also the one that renews a last
    result older than 30 s, so a token used from a new address every second makes at
    most 12 store calls a minute, over several minutes."""
    store = CountingStore()
    _, token = store.issue(
        owner="Jana", description="laptop", role=READER, created_by="ha:u1", expires_at=None
    )
    verifier = PersonalTokenVerifier(store)
    clock = Clock()
    verifier._clock = clock
    counter = iter(range(10_000))
    monkeypatch.setattr(tokens, "client_ip", lambda *_: f"2001:db8:{next(counter):x}::1")
    per_minute = []
    for _ in range(5):
        before = store.verified
        for _ in range(60):
            assert await verifier.verify_token(token) is not None
            clock.now += 1
        per_minute.append(store.verified - before)
    assert max(per_minute) <= 12
    assert min(per_minute) >= tokens.STORE_CALLS_PER_MINUTE


async def test_rotating_64s_within_one_48_is_limited_too() -> None:
    """Review O299-1 of #299: a /48 holds 65,536 /64s; its own counter caps wrong bearers
    from all of them at 300 a minute, and another /48 is not affected."""
    inner, clock = App(401), Clock()
    app = RateLimit(inner, clock=clock)
    for i in range(400):
        async with _client(app, f"2001:db8:7:{i:x}::1") as http:
            await http.post("/mcp", headers={"authorization": "Bearer xmt_wrong"})
    assert inner.calls == 300
    async with _client(app, "2001:db8:8::1") as http:
        assert (await http.post("/mcp")).status_code == 401
    clock.now += 60
    async with _client(app, "2001:db8:7:ffff::1") as http:
        assert (await http.post("/mcp")).status_code == 401


async def test_rotating_64s_does_not_multiply_registrations() -> None:
    """Every limit counts the /48 too: 25 registrations an hour from one /48 at most."""
    inner = App()
    app = RateLimit(inner, clock=Clock())
    for i in range(100):
        async with _client(app, f"2001:db8:9:{i:x}::1") as http:
            await http.post("/register")
    assert inner.calls == 25


async def test_concurrent_uses_of_a_token_share_its_store_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The budget is counted before the store is called: a burst from many addresses
    after the token's first result reaches the store at most STORE_CALLS_PER_MINUTE
    times (review round 5 of #299)."""
    import asyncio
    import time

    class Slow(CountingStore):
        def verify(self, digest: bytes, client_ip: str | None = None) -> Any:
            time.sleep(0.01)
            return super().verify(digest, client_ip)

    store = Slow()
    _, token = store.issue(
        owner="Jana", description="laptop", role=READER, created_by="ha:u1", expires_at=None
    )
    verifier = PersonalTokenVerifier(store)
    verifier._clock = Clock()
    counter = iter(range(10_000))
    monkeypatch.setattr(tokens, "client_ip", lambda *_: f"2001:db8:{next(counter):x}::1")
    assert await verifier.verify_token(token) is not None
    results = await asyncio.gather(*(verifier.verify_token(token) for _ in range(100)))
    assert all(r is not None for r in results)
    assert store.verified <= tokens.STORE_CALLS_PER_MINUTE


async def test_the_limits_pause_while_the_proxy_cannot_be_looked_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review round 6 of #299: with the trusted proxy unknown every client would count
    under the proxy's address; the limits pass requests on instead of locking all out."""

    def failing(*_: Any) -> Any:
        raise OSError("no such host")

    monkeypatch.setattr(tokens.socket, "getaddrinfo", failing)
    inner = App()
    app = RateLimit(inner, proxy=TrustedProxy("caddy"), clock=Clock())
    async with _client(app, "198.51.100.2") as caddy:
        for _ in range(10):
            assert (await caddy.post("/register")).status_code == 200
        assert all(len(c) == 0 for c in app.counters.values())
        # /mcp keeps counting (fail closed for wrong tokens): under the proxy's address.
        inner.status = 401
        for _ in range(60):
            await caddy.post("/mcp", headers={"authorization": "Bearer xmt_wrong"})
        calls = inner.calls
        refused = await caddy.post("/mcp", headers={"authorization": "Bearer xmt_wrong"})
        assert refused.status_code == 429
        assert inner.calls == calls
