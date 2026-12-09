"""The client address of a personal token's last use (ADR 126 O16; RM-043 PR 4a-3b)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp.server.http import _current_http_request
from starlette.requests import Request

from xomtra_mcp import tokens
from xomtra_mcp.tokens import MemoryTokenStore, PersonalTokenVerifier, client_ip, valid_ip

READER = "xomtra.Reader"


@contextmanager
def _request(host: str | None) -> Iterator[None]:
    """The HTTP request FastMCP's RequestContextMiddleware sets before authentication."""
    scope: dict[str, Any] = {
        "type": "http",
        "headers": [],
        "client": (host, 1234) if host else None,
    }
    token = _current_http_request.set(Request(scope))
    try:
        yield
    finally:
        _current_http_request.reset(token)


def test_the_address_comes_from_the_request() -> None:
    assert client_ip() is None  # no request: nothing to record
    with _request("192.0.2.10"):
        assert client_ip() == "192.0.2.10"
    with _request("2001:DB8::1"):
        assert client_ip() == "2001:db8::1"
    with _request(None):
        assert client_ip() is None


def test_a_zone_is_dropped_and_a_mapped_address_unmapped() -> None:
    assert valid_ip("fe80::1%eth0") == "fe80::1"
    assert valid_ip("::ffff:192.0.2.1") == "192.0.2.1"
    assert valid_ip(" 192.0.2.1 ") == "192.0.2.1"


@pytest.mark.parametrize("value", ["", "testclient", "192.0.2.1; DROP", "::g", "1.2.3", "%eth0"])
def test_anything_but_an_address_is_none(value: str) -> None:
    assert valid_ip(value) is None
    with _request(value or None):
        assert client_ip() is None


class Counting(MemoryTokenStore):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str | None] = []

    def verify(self, digest: bytes, client_ip: str | None = None) -> Any:
        self.calls.append(client_ip)
        return super().verify(digest, client_ip)


async def test_each_address_reaches_the_store_despite_the_cache() -> None:
    store = Counting()
    info, token = store.issue(
        owner="Jana", description="laptop", role=READER, created_by="ha:u1", expires_at=None
    )
    verifier = PersonalTokenVerifier(store, cache_seconds=30)
    with _request("192.0.2.10"):
        assert await verifier.verify_token(token) is not None
        assert await verifier.verify_token(token) is not None  # cached
    with _request("198.51.100.7"):
        assert await verifier.verify_token(token) is not None
    assert store.calls == ["192.0.2.10", "198.51.100.7"]
    [listed] = store.list()
    assert listed.id == info.id
    assert listed.last_ip == "198.51.100.7"


async def test_no_request_keeps_the_last_address(monkeypatch: pytest.MonkeyPatch) -> None:
    store = MemoryTokenStore()
    _, token = store.issue(
        owner="Jana", description="laptop", role=READER, created_by="ha:u1", expires_at=None
    )
    verifier = PersonalTokenVerifier(store, cache_seconds=0)
    monkeypatch.setattr(tokens, "client_ip", lambda *_: "192.0.2.10")
    await verifier.verify_token(token)
    monkeypatch.setattr(tokens, "client_ip", lambda *_: None)
    await verifier.verify_token(token)
    assert store.list()[0].last_ip == "192.0.2.10"


@pytest.mark.postgres
def test_the_postgres_store_records_and_lists_the_address() -> None:
    """Audit migration 0014 through PostgresTokenStore (as the superuser of the test,
    and the issue as the admin role)."""
    import os
    import uuid
    from contextlib import closing

    psycopg2 = pytest.importorskip("psycopg2")
    from hacore import migrations as mig
    from xomtra_mcp.tokens import PostgresTokenStore, token_hash

    dsn = os.environ.get("XOMTRA_TEST_PG_DSN")
    if not dsn:
        pytest.skip("needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")
    roles = {"audit_user": "lipm_audit", "audit_admin_user": "lipm_admin", "ops_user": "lipm_ops"}
    name = f"lipm_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    with admin.cursor() as cur:
        for role in roles.values():
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if not cur.fetchone():
                cur.execute(f"CREATE ROLE {role}")
        cur.execute(f"CREATE DATABASE {name}")
    try:
        params = mig.Params({**roles, "audit_db": name}, {"audit_retention_days": 90})
        with closing(psycopg2.connect(dsn, dbname=name)) as conn:
            mig.migrate(conn, mig.load("audit"), params, lambda n: f'"{n}"', "t")
        store = PostgresTokenStore(psycopg2.extensions.make_dsn(dsn, dbname=name))
        # The production INSERT as the admin role: it holds INSERT only on the issued
        # columns since 0014 (N296-2), so a new column in issue() fails here.
        gui = PostgresTokenStore(
            psycopg2.extensions.make_dsn(dsn, dbname=name, options="-c role=lipm_admin")
        )
        issued, _ = gui.issue(
            owner="Petr",
            description="phone",
            role=READER,
            created_by="ha:u2",
            expires_at=None,
            user_principal="ha:u2",
        )
        assert (issued.last_ip, issued.last_used_at) == (None, None)
        info, token = store.issue(
            owner="Jana",
            description="laptop",
            role=READER,
            created_by="ha:u1",
            expires_at=None,
            user_principal=None,
        )
        assert store.verify(token_hash(token), "192.0.2.10") is not None
        assert store.verify(token_hash(token), "not an address") is not None
        [listed] = [t for t in store.list() if t.id == info.id]
        assert listed.last_ip == "192.0.2.10"
        assert listed.effective_role is None
    finally:
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


@pytest.mark.parametrize(
    ("peer", "forwarded", "expected"),
    [
        ("10.89.0.2", "192.0.2.10", "192.0.2.10"),  # Caddy: the header it sets
        ("10.89.0.2", "198.51.100.1, 192.0.2.10", "192.0.2.10"),  # the last entry only
        ("10.89.0.2", None, None),  # Caddy without the header: nothing to record
        ("10.89.0.7", "192.0.2.10", "10.89.0.7"),  # another container: its own address
        ("192.0.2.20", "198.51.100.1", "192.0.2.20"),  # add-on: the peer
    ],
)
async def test_only_the_trusted_proxy_sets_the_address(
    monkeypatch: pytest.MonkeyPatch, peer: str, forwarded: str | None, expected: str | None
) -> None:
    """uvicorn before FastMCP's request context, and the
    verifier trusting X-Forwarded-For only from the address of XOMTRA_TRUSTED_PROXY."""
    from fastmcp.server.http import RequestContextMiddleware
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    def lookup(host: str, *_: Any) -> list[Any]:
        assert host == "caddy"
        return [(0, 0, 0, "", ("10.89.0.2", 0))]

    monkeypatch.setattr(tokens.socket, "getaddrinfo", lookup)
    store = MemoryTokenStore()
    _, token = store.issue(
        owner="Jana", description="laptop", role=READER, created_by="ha:u1", expires_at=None
    )
    verifier = PersonalTokenVerifier(store, cache_seconds=0, trusted_proxy="caddy")

    async def app(scope: Any, receive: Any, send: Any) -> None:
        assert await verifier.verify_token(token) is not None
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    stack = ProxyHeadersMiddleware(RequestContextMiddleware(app), trusted_hosts="127.0.0.1,::1")
    headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded else []
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": headers,
        "client": (peer, 40000),
        "scheme": "http",
        "query_string": b"",
        "app": SimpleNamespace(state=SimpleNamespace()),  # Starlette sets it in FastMCP
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_: Any) -> None:
        return None

    await stack(scope, receive, send)
    assert store.list()[0].last_ip == expected


async def test_a_failed_lookup_of_the_proxy_trusts_no_one(monkeypatch: pytest.MonkeyPatch) -> None:
    def lookup(*_: Any) -> Any:
        raise OSError("no such host")

    monkeypatch.setattr(tokens.socket, "getaddrinfo", lookup)
    verifier = PersonalTokenVerifier(MemoryTokenStore(), trusted_proxy="caddy")
    assert await verifier._proxy_addresses() == frozenset()


async def test_the_route_records_the_address_of_the_request() -> None:
    """The real app: FastMCP verifies the bearer inside its request context, so the
    address of the HTTP client reaches the store (a FastMCP change that ran
    authentication outside it would leave the address empty here)."""
    import httpx2
    from pydantic import SecretStr

    from xomtra_mcp.access import MemoryAccessStore
    from xomtra_mcp.audit import MemoryAuditSink
    from xomtra_mcp.config import Settings
    from xomtra_mcp.guidelines import Guidelines
    from xomtra_mcp.reader_filter import CachedReaderFilter
    from xomtra_mcp.server import create_server

    base = "https://xomtra.example.com"
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "last-ip", "version": "0"},
        },
    }
    headers = {"accept": "application/json, text/event-stream", "content-type": "application/json"}

    class StubData:
        def __getattr__(self, name: str) -> Any:
            if name.startswith("_"):
                raise AttributeError(name)
            return lambda *_a, **_k: {}

    settings = Settings(
        auth_mode="ha",
        base_url=base,  # type: ignore[arg-type]
        ha_url="http://ha.invalid:8123",
        jwt_signing_key=SecretStr("k" * 40),
        audit_pg_host="postgres",
        audit_pg_password=SecretStr("pw"),
    )
    store = MemoryTokenStore()
    _, token = store.issue(
        owner="Jana", description="laptop", role=READER, created_by="ha:u1", expires_at=None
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
    transport = httpx2.ASGITransport(app=app, client=("203.0.113.9", 5555))
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=transport, base_url=base) as http,
    ):
        resp = await http.post(
            "/mcp", json=init, headers=headers | {"authorization": f"Bearer {token}"}
        )
    assert resp.status_code == 200, resp.text
    assert store.list()[0].last_ip == "203.0.113.9"
