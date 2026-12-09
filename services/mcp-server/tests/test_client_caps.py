"""Caps and cleanup of connector registrations and pending connectors (ADR 126 E, limits
table, E13; RM-043 PR 4b-2)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from starlette.applications import Starlette

from xomtra_mcp import clients
from xomtra_mcp.access import MemoryAccessStore, SessionInfo
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.clients import registration_network
from xomtra_mcp.ha_auth import HomeAssistantProvider, HomeAssistantTokenVerifier, RoleMap

BASE = "https://xomtra.example.com"
CLAUDE = "https://claude.ai/api/mcp/auth_callback"


class Env:
    def __init__(self, provider: HomeAssistantProvider, http: httpx2.AsyncClient) -> None:
        self.provider = provider
        self.http = http
        self.address = "192.0.2.10"

    async def register(self, address: str | None = None) -> httpx2.Response:
        self.address = address or self.address
        return await self.http.post(
            "/register",
            json={"redirect_uris": [CLAUDE], "token_endpoint_auth_method": "none"},
        )

    async def index(self) -> dict[str, Any]:
        found = await self.provider._load_index()
        return dict(found.clients)


@asynccontextmanager
async def _env(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Env]:
    provider = HomeAssistantProvider(
        base_url=BASE,
        ha_url="http://ha.invalid",
        ha_auth_url="http://ha.invalid",
        jwt_signing_key="k" * 40,
        role_map=RoleMap(),
        audit=MemoryAuditSink(),
    )
    app = Starlette(routes=provider.get_routes(mcp_path="/mcp"))
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE) as http:
        env = Env(provider, http)
        monkeypatch.setattr(clients, "client_ip", lambda *_: env.address)
        yield env


@pytest.fixture
async def env(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Env]:
    async with _env(monkeypatch) as e:
        yield e


def test_networks() -> None:
    assert registration_network("192.0.2.77") == "192.0.2.0/24"
    assert registration_network("2001:db8:1:2:3::1") == "2001:db8:1::/48"
    assert registration_network(None) == "unknown"


async def test_twenty_unused_registrations_per_network(env: Env) -> None:
    for i in range(20):
        assert (await env.register(f"192.0.2.{i}")).status_code == 201
    refused = await env.register("192.0.2.200")  # the same /24
    assert refused.status_code == 400
    assert "Too many registrations from this network" in refused.text
    assert len(await env.index()) == 20
    # Another network is not affected.
    assert (await env.register("198.51.100.1")).status_code == 201


async def test_a_registration_that_signed_in_no_longer_counts(env: Env) -> None:
    ids = [(await env.register()).json()["client_id"] for _ in range(20)]
    assert (await env.register()).status_code == 400
    await env.provider._signed_in(ids[0])
    assert (await env.register()).status_code == 201


async def test_a_full_store_frees_the_oldest_unused_registration(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(clients, "IN_ALL", 3)
    first = (await env.register("192.0.2.1")).json()["client_id"]
    second = (await env.register("198.51.100.1")).json()["client_id"]
    await env.provider._signed_in(first)
    await env.register("203.0.113.1")
    fourth = (await env.register("192.0.2.2")).json()["client_id"]
    index = await env.index()
    assert second not in index  # the oldest without a sign-in
    assert first in index  # signed in: stays
    assert fourth in index
    assert await env.provider.get_client(second) is None
    assert await env.provider._client_store.get(key=second) is None
    removed = [r for r in env.provider._audit.records if r.tool == "connector:register_removed"]  # type: ignore[union-attr]
    assert [(r.client_id, r.arguments["reason"]) for r in removed] == [(second, "store_full")]


async def test_a_full_store_of_signed_in_registrations_refuses(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(clients, "IN_ALL", 2)
    for address in ("192.0.2.1", "198.51.100.1"):
        await env.provider._signed_in((await env.register(address)).json()["client_id"])
    refused = await env.register("203.0.113.1")
    assert refused.status_code == 400
    assert "try again later" in refused.text


async def test_an_unused_registration_is_removed_after_a_day(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    old = (await env.register()).json()["client_id"]
    used = (await env.register()).json()["client_id"]
    await env.provider._signed_in(used)
    later = time.time() + clients.UNUSED_SECONDS + 1
    monkeypatch.setattr(clients.time, "time", lambda: later)
    # At its next use, and at the next registration of anyone.
    assert await env.provider.get_client(old) is None
    assert await env.provider._client_store.get(key=old) is None
    assert await env.provider.get_client(used) is not None
    new = (await env.register("198.51.100.5")).json()["client_id"]
    assert set(await env.index()) == {used, new}


async def test_the_next_registration_removes_every_unused_one(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    stale = [(await env.register()).json()["client_id"] for _ in range(3)]
    later = time.time() + clients.UNUSED_SECONDS + 1
    monkeypatch.setattr(clients.time, "time", lambda: later)
    await env.register("198.51.100.5")
    for cid in stale:
        assert await env.provider._client_store.get(key=cid) is None
        assert await env.provider._marks().get(key=cid) is None


async def test_a_refused_audit_leaves_no_index_entry(env: Env) -> None:
    class Down(MemoryAuditSink):
        async def write(self, record: Any) -> None:
            from xomtra_mcp.audit import AuditError

            raise AuditError("down")

    env.provider._audit = Down()
    assert (await env.register()).status_code == 400
    assert await env.index() == {}


async def test_an_index_that_cannot_be_read_refuses_registration(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*_: Any, **__: Any) -> Any:
        raise RuntimeError("store down")

    monkeypatch.setattr(env.provider._index(), "get", down)
    assert (await env.register()).status_code == 400
    assert await env.provider._client_store.get(key="x") is None


async def test_an_index_that_cannot_be_decoded_refuses_and_is_kept(env: Env) -> None:
    first = (await env.register()).json()["client_id"]
    # A corrupt index is neither read as empty nor overwritten (fail-closed).
    await env.provider._client_storage.put(
        key=clients.INDEX_KEY, value={"clients": "broken"}, collection="xomtra-client-index"
    )
    assert (await env.register("198.51.100.1")).status_code == 400
    stored = await env.provider._client_storage.get(
        key=clients.INDEX_KEY, collection="xomtra-client-index"
    )
    assert stored == {"clients": "broken"}
    assert await env.provider._client_store.get(key=first) is not None


async def test_the_sign_in_marks_the_registration(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exchange of an authorization code, not a direct call, marks the sign-in."""
    import time

    from fastmcp.server.auth.oauth_proxy import OAuthProxy
    from mcp.shared.auth import OAuthToken

    async def exchanged(self: Any, client: Any, code: Any) -> OAuthToken:
        return OAuthToken(access_token="a", token_type="Bearer")

    monkeypatch.setattr(OAuthProxy, "exchange_authorization_code", exchanged)
    cid = (await env.register()).json()["client_id"]
    client = await env.provider.get_client(cid)
    assert client is not None

    class Code:
        redirect_uri = CLAUDE

    await env.provider.exchange_authorization_code(client, Code())  # type: ignore[arg-type]
    assert (await env.index())[cid].signed_in
    later = time.time() + clients.UNUSED_SECONDS + 1
    monkeypatch.setattr(clients.time, "time", lambda: later)
    await env.register("198.51.100.5")  # prunes unused ones
    assert await env.provider.get_client(cid) is not None


async def test_a_registration_from_before_the_caps_is_counted(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    young = (await env.register()).json()["client_id"]
    old = (await env.register("198.51.100.1")).json()["client_id"]
    # As registered by a release with marks but without the index.
    await env.provider._index().put(key=clients.INDEX_KEY, value=clients.ClientIndex())
    await env.provider._marks().put(
        key=old, value=clients.ClientMark(registered_at=time.time() - clients.UNUSED_SECONDS - 5)
    )
    assert await env.provider.get_client(young) is not None
    assert await env.provider.get_client(old) is not None
    index = await env.index()
    assert not index[young].signed_in  # counted as unused, ends after a day
    assert index[old].signed_in  # older than a day: kept, counted in all
    later = time.time() + clients.UNUSED_SECONDS + 1
    monkeypatch.setattr(clients.time, "time", lambda: later)
    assert await env.provider.get_client(young) is None
    assert await env.provider.get_client(old) is not None


def _pending(sid: str, age: timedelta, **extra: Any) -> SessionInfo:
    created = datetime.now(UTC) - age
    return SessionInfo(
        sid,
        "ha",
        "u1",
        "Jana",
        created,
        created + timedelta(days=30),
        state="pending",
        pairing_hash="a" * 64,
        **extra,
    )


async def test_pending_connectors_end_after_an_hour() -> None:
    store = MemoryAccessStore()
    store.rows["old"] = _pending("old", timedelta(hours=2))
    store.rows["new"] = _pending("new", timedelta(minutes=5))
    store.rows["confirmed"] = replace(
        _pending("confirmed", timedelta(hours=3)), state="confirmed", role="xomtra.Reader"
    )
    store.rows["revoked"] = replace(
        _pending("revoked", timedelta(minutes=2)),
        revoked_at=datetime.now(UTC),
        revoked_by="pairing code",
    )
    audit = MemoryAuditSink()
    verifier = HomeAssistantTokenVerifier(
        ha_url="http://ha.invalid",
        role_map=RoleMap(),
        store=store,
        audit=audit,
        pairing_key=b"k" * 32,
    )
    await verifier.expire_pending()
    assert store.rows["old"].revoked_by == "pending expired"
    assert store.rows["old"].pairing_hash is None
    assert store.rows["new"].revoked_at is None
    assert store.rows["new"].pairing_hash == "a" * 64
    assert store.rows["confirmed"].revoked_at is None
    assert store.rows["revoked"].revoked_by == "pairing code"
    assert store.rows["revoked"].pairing_hash is None
    [record] = [r for r in audit.records if r.tool == "connector:pending_expired"]
    assert record.arguments == {"count": 1}
    # At most once a minute.
    store.rows["later"] = _pending("later", timedelta(hours=2))
    await verifier.expire_pending()
    assert store.rows["later"].revoked_at is None


async def test_a_failing_store_does_not_fail_the_sign_in() -> None:
    from xomtra_mcp.access import AccessStoreError

    class Down(MemoryAccessStore):
        def pending_expire(self) -> int:
            raise AccessStoreError("down")

    verifier = HomeAssistantTokenVerifier(
        ha_url="http://ha.invalid", role_map=RoleMap(), store=Down(), pairing_key=b"k" * 32
    )
    await verifier.expire_pending()  # logged, no error


async def test_a_lost_audit_of_ended_connectors_is_written_later() -> None:
    from xomtra_mcp.audit import AuditError

    class Flaky(MemoryAuditSink):
        down = True

        async def write(self, record: Any) -> None:
            if self.down:
                raise AuditError("down")
            await super().write(record)

    store = MemoryAccessStore()
    store.rows["old"] = _pending("old", timedelta(hours=2))
    audit = Flaky()
    verifier = HomeAssistantTokenVerifier(
        ha_url="http://ha.invalid",
        role_map=RoleMap(),
        store=store,
        audit=audit,
        pairing_key=b"k" * 32,
    )
    await verifier.expire_pending()
    assert store.rows["old"].revoked_by == "pending expired"
    assert audit.records == []
    audit.down = False
    verifier._expire_after = 0.0  # the next minute
    await verifier.expire_pending()
    [record] = [r for r in audit.records if r.tool == "connector:pending_expired"]
    assert record.arguments == {"count": 1}
