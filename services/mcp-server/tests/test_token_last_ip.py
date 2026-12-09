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


@pytest.mark.parametrize("value", ["", "testclient", "192.0.2.1; DROP", "::g", "1.2.3"])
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
    monkeypatch.setattr(tokens, "client_ip", lambda: "192.0.2.10")
    await verifier.verify_token(token)
    monkeypatch.setattr(tokens, "client_ip", lambda: None)
    await verifier.verify_token(token)
    assert store.list()[0].last_ip == "192.0.2.10"


@pytest.mark.postgres
def test_the_postgres_store_records_and_lists_the_address() -> None:
    """Audit migration 0014 through PostgresTokenStore (as the superuser of the test)."""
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
        [listed] = store.list()
        assert (listed.id, listed.last_ip) == (info.id, "192.0.2.10")
        assert listed.effective_role is None
    finally:
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


@pytest.mark.parametrize(
    ("trusted", "peer", "forwarded", "expected"),
    [
        ("*", "172.18.0.5", "192.0.2.10", "192.0.2.10"),  # compose: Caddy's header
        ("127.0.0.1,::1", "192.0.2.20", "198.51.100.1", "192.0.2.20"),  # add-on: the peer
        ("127.0.0.1,::1", "192.0.2.20", None, "192.0.2.20"),
    ],
)
async def test_the_address_chain_through_uvicorn(
    trusted: str, peer: str, forwarded: str | None, expected: str
) -> None:
    """uvicorn's proxy headers (FORWARDED_ALLOW_IPS) before FastMCP's request context:
    the address the verifier records is Caddy's X-Forwarded-For only where trusted."""
    from fastmcp.server.http import RequestContextMiddleware
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    seen: list[str | None] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        seen.append(client_ip())
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    stack = ProxyHeadersMiddleware(RequestContextMiddleware(app), trusted_hosts=trusted)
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
    assert seen == [expected]
