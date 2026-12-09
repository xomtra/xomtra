"""Independent negative tests of the last client address of a personal token (ADR 126
O16; RM-043 PR 4a-3b, xomtra#296).

Written by another session than the change (ADR 104), from ADR 126 O16 and the
description of #296. What must hold:

* the address comes from the request FastMCP authenticates, as uvicorn sets the peer:
  the add-on trusts no forwarding header (a forged ``X-Forwarded-For`` from the LAN is
  ignored), compose trusts ``X-Forwarded-For`` only because Caddy replaces it and the
  port of ``mcp`` is published nowhere; anything that is not an address is stored as
  none, never an error;
* the verification cache is per address, so a use from another address reaches the
  store; that never lets a token through that the store would refuse (revoked, store
  down, lowered role), and a wrong token cannot spoil the cache of a right one;
* the page MCP tokens shows the address as text, to the admin for every token and to
  everyone else only for their own, and nobody can set it through the form.

The database side (migration 0014) is in packages/hacore/tests/
test_negative_token_last_ip_db.py. Findings are strict xfails with
``raises=AssertionError`` (N296-n).
"""

from __future__ import annotations

import os
import re
import socket
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, closing, contextmanager
from pathlib import Path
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


@pytest.fixture
def no_egress(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Every outbound lookup or connection fails the test (E10: no call to HA)."""
    seen: list[str] = []

    def refuse(*args: Any, **kwargs: Any) -> Any:
        seen.append(repr(args[:2]))
        raise OSError("outbound connection in a test of personal tokens")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    yield seen
    if seen:
        pytest.fail(f"outbound connection attempted: {seen}")


@asynccontextmanager
async def _mcp(
    store: MemoryTokenStore, peer: str, forwarded_allow_ips: str | None = None
) -> AsyncIterator[httpx2.AsyncClient]:
    """``/mcp`` as ``create_server`` builds it for HA sign-in in the public mode, reached
    from ``peer``. With ``forwarded_allow_ips`` uvicorn's proxy middleware sits in
    front, as ``uvicorn.Config`` adds it (``proxy_headers`` is on by default); the value
    is what ``uvicorn.Config`` takes from ``FORWARDED_ALLOW_IPS``."""
    settings = Settings(
        auth_mode="ha",
        base_url=BASE,  # type: ignore[arg-type]
        ha_url="http://ha.invalid:8123",
        jwt_signing_key=SecretStr("k" * 40),
        audit_pg_host="postgres",
        audit_pg_password=SecretStr("pw"),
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
    outer: Any = app
    if forwarded_allow_ips is not None:
        outer = ProxyHeadersMiddleware(app, trusted_hosts=forwarded_allow_ips)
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


def _config_allow_ips(monkeypatch: pytest.MonkeyPatch, value: str | None) -> Any:
    """What uvicorn makes of ``FORWARDED_ALLOW_IPS`` (as FastMCP's ``run`` builds the
    ``uvicorn.Config`` without its own value)."""
    if value is None:
        monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
    else:
        monkeypatch.setenv("FORWARDED_ALLOW_IPS", value)
    config = uvicorn.Config(app=None)
    assert config.proxy_headers  # on by default: the middleware is added
    return config.forwarded_allow_ips


# ---- 1. Where the address comes from ---------------------------------------------------


async def test_the_peer_is_recorded_over_http(no_egress: list[str]) -> None:
    """Control: without a proxy the peer of the connection is the last address."""
    store = MemoryTokenStore()
    token_id, token = _issue(store)
    async with _mcp(store, LAN) as http:
        assert await _init(http, token) == 200
    assert _last_ip(store, token_id) == LAN


async def test_add_on_ignores_a_forged_forwarded_header(
    monkeypatch: pytest.MonkeyPatch, no_egress: list[str]
) -> None:
    """The add-on publishes port 8000 in the LAN and sets no FORWARDED_ALLOW_IPS: uvicorn
    trusts only the loopback, so a LAN client cannot choose the address shown."""
    allow = _config_allow_ips(monkeypatch, None)
    store = MemoryTokenStore()
    token_id, token = _issue(store)
    async with _mcp(store, LAN, allow) as http:
        assert await _init(http, token, xff=FAR) == 200
        assert await _init(http, token, xff=f"{FAR}, 198.51.100.1") == 200
    assert _last_ip(store, token_id) == LAN


def test_add_on_and_server_do_not_trust_forwarding_headers() -> None:
    """Nothing in the add-on or in the MCP server's start widens the trust: no
    FORWARDED_ALLOW_IPS, no --forwarded-allow-ips, no uvicorn_config with it."""
    run = (ROOT / "addon/xomtra/rootfs/etc/s6-overlay/s6-rc.d/mcp/run").read_text()
    main = (ROOT / "services/mcp-server/src/xomtra_mcp/__main__.py").read_text()
    for text in (run, main):
        assert "FORWARDED_ALLOW_IPS" not in text
        assert "forwarded" not in text.lower()
        assert "proxy_headers" not in text
    for path in (ROOT / "addon/xomtra").rglob("*"):
        if path.is_file() and path.suffix not in {".png"}:
            assert "FORWARDED_ALLOW_IPS" not in path.read_text(errors="replace"), path


async def test_compose_records_the_address_caddy_sets(
    monkeypatch: pytest.MonkeyPatch, no_egress: list[str]
) -> None:
    """Compose: uvicorn trusts X-Forwarded-For from any peer; behind Caddy the header
    holds the client Caddy saw (Caddy replaces one sent by the client)."""
    allow = _config_allow_ips(monkeypatch, "*")
    store = MemoryTokenStore()
    token_id, token = _issue(store)
    async with _mcp(store, CADDY, allow) as http:
        assert await _init(http, token, xff=FAR) == 200
        assert _last_ip(store, token_id) == FAR
        # Pin: with "*" uvicorn takes the leftmost entry, the one a client would write
        # if a proxy appended instead of replacing. Safe only while Caddy replaces it
        # (checked by test_compose_caddy_never_passes_a_client_header_on).
        assert await _init(http, token, xff=f"198.51.100.200, {FAR}") == 200
    assert _last_ip(store, token_id) == "198.51.100.200"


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
    assert 'FORWARDED_ALLOW_IPS: "*"' in mcp
    assert not re.search(r"^    ports:", mcp, re.M)
    assert "network_mode" not in mcp
    # The trust is given to mcp alone among the services (admin sets it in code).
    assert compose.count("FORWARDED_ALLOW_IPS") == 1
    # The development override publishes mcp on the loopback only (O296-2).
    dev = (ROOT / "deploy/compose/compose.dev.yaml").read_text()
    published = re.findall(r'^\s+- "?([^"\n]+)"?$', _service(dev, "mcp"), re.M)
    assert published
    assert all(p.startswith("127.0.0.1:") for p in published), published


async def test_uvicorn_takes_the_host_of_a_forwarded_address_with_a_port(
    monkeypatch: pytest.MonkeyPatch, no_egress: list[str]
) -> None:
    """Pin: uvicorn drops a port from X-Forwarded-For; the host alone is recorded."""
    allow = _config_allow_ips(monkeypatch, "*")
    store = MemoryTokenStore()
    token_id, token = _issue(store)
    async with _mcp(store, CADDY, allow) as http:
        assert await _init(http, token, xff="203.0.113.1:443") == 200
        assert _last_ip(store, token_id) == "203.0.113.1"
        assert await _init(http, token, xff="[2001:db8::1]:443") == 200
    assert _last_ip(store, token_id) == "2001:db8::1"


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
    ],
)
async def test_a_forged_header_that_is_no_address_is_stored_as_none(
    xff: str, monkeypatch: pytest.MonkeyPatch, no_egress: list[str]
) -> None:
    """A container of the stack can reach mcp directly and write any header: the token
    still works (the address grants nothing) and nothing but an address is stored."""
    allow = _config_allow_ips(monkeypatch, "*")
    store = MemoryTokenStore()
    token_id, token = _issue(store)
    async with _mcp(store, CADDY, allow) as http:
        assert await _init(http, token, xff=LAN) == 200
        assert await _init(http, token, xff=xff) == 200
    assert _last_ip(store, token_id) == LAN  # kept, not replaced by the junk


@pytest.mark.parametrize("value", ["fe80::1%eth0", "fe80::1%1", "ff02::1%lo"])
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "N296-1: valid_ip passes an IPv6 address with a zone (fe80::1%eth0, as "
        "getpeername returns a link-local peer); Postgres inet refuses it, so "
        "verify_token fails with a store error (HTTP 500) for that client: the "
        "docstring promises never an error. Fix: drop the zone (ip.scope_id) or "
        "return None."
    ),
)
def test_n296_1_an_address_with_a_zone_is_one_postgres_takes(value: str) -> None:
    shown = valid_ip(value)
    assert shown is None or "%" not in shown


# ---- 2. The verification cache per address ---------------------------------------------


@contextmanager
def _from(host: str | None) -> Iterator[None]:
    scope: dict[str, Any] = {"type": "http", "headers": [], "client": (host, 1) if host else None}
    token = _current_http_request.set(Request(scope))
    try:
        yield
    finally:
        _current_http_request.reset(token)


class Clock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 1000.0
        monkeypatch.setattr(tokens_module.time, "monotonic", lambda: self.now)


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
    head = re.findall(r"<th[^>]*>(.*?)</th>", resp.text.split("<table>", 1)[1].split("</tr>")[0])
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
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="N296-1: a peer with an IPv6 zone makes the Postgres store fail (HTTP 500).",
)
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
