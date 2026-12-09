"""Independent negative tests of the registration caps and of the end of pending
connectors (ADR 126 E, limits table, E7, E8, E13; RM-043 PR 4b-2, xomtra#301).

Written by another session than the change (ADR 104), from ADR 126 E and the
description of #301. What must hold:

* one network (IPv4 /24, IPv6 /48) holds at most 20 registrations without a sign-in,
  whatever it does: other /64s of its /48, other hosts of its /24, the IPv4-mapped form,
  a forged ``X-Forwarded-For`` (from a peer that is not the trusted proxy, or prepended
  in front of the entry Caddy appends), a burst of concurrent registrations;
* the whole store holds at most 200 registrations; a full store frees only the oldest
  registration without a sign-in, never one that signed in; every stored client is
  counted, so every stored client is under the cap and the 24 h removal;
* a refused registration leaves nothing: no client, no mark, no audit of a registration;
* pending connectors end through the verifier at most once a minute, never touch a
  confirmed connector, and a failing store or audit never fails the request.

Findings are strict xfails (N301-n). Pins of accepted behaviour say so.
"""

from __future__ import annotations

import asyncio
import socket
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from fastmcp.server.http import RequestContextMiddleware
from pydantic import SecretStr
from starlette.applications import Starlette
from starlette.middleware import Middleware

from xomtra_mcp import clients
from xomtra_mcp.access import AccessStoreError, MemoryAccessStore, SessionInfo
from xomtra_mcp.audit import AuditError, MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.guidelines import Guidelines
from xomtra_mcp.ha_auth import HomeAssistantProvider, HomeAssistantTokenVerifier, RoleMap
from xomtra_mcp.reader_filter import CachedReaderFilter
from xomtra_mcp.server import create_server
from xomtra_mcp.tokens import MemoryTokenStore

BASE = "https://xomtra.example.com"
CLAUDE = "https://claude.ai/api/mcp/auth_callback"
CADDY = "172.18.0.5"
OTHER_CONTAINER = "172.18.0.9"
BODY = {"redirect_uris": [CLAUDE], "token_endpoint_auth_method": "none"}


class Env:
    """A provider behind the real client address (no patched ``client_ip``): the peer of
    each request is set on the ASGI transport, the proxy name resolves only to Caddy, and
    the request context is set as by FastMCP's http app (RequestContextMiddleware). The
    request limits of #299 are left out here, so that only the caps are tested; one test
    at the end goes through the app create_server builds."""

    def __init__(self, provider: HomeAssistantProvider, app: Starlette) -> None:
        self.provider = provider
        self.app = app
        self.audit: MemoryAuditSink = provider._audit  # type: ignore[assignment]

    async def register(self, peer: str, forwarded: str | None = None) -> httpx2.Response:
        headers = {"x-forwarded-for": forwarded} if forwarded is not None else {}
        transport = httpx2.ASGITransport(app=self.app, client=(peer, 4711))
        async with httpx2.AsyncClient(transport=transport, base_url=BASE) as http:
            return await http.post("/register", json=BODY, headers=headers)

    async def ok(self, peer: str, forwarded: str | None = None) -> str:
        response = await self.register(peer, forwarded)
        assert response.status_code == 201, response.text
        return str(response.json()["client_id"])

    async def index(self) -> dict[str, Any]:
        return dict((await self.provider._load_index()).clients)

    async def stored(self, client_id: str) -> bool:
        return await self.provider._client_store.get(key=client_id) is not None

    def registered_audits(self) -> int:
        return sum(1 for r in self.audit.records if r.tool == "connector:register")


@asynccontextmanager
async def _env(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Env]:
    def lookup(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host != "caddy":
            raise OSError(f"no lookup of {host!r} in tests")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (CADDY, 0))]

    monkeypatch.setattr("xomtra_mcp.tokens.socket.getaddrinfo", lookup)
    provider = HomeAssistantProvider(
        base_url=BASE,
        ha_url="http://ha.invalid",
        ha_auth_url="http://ha.invalid",
        jwt_signing_key="k" * 40,
        role_map=RoleMap(),
        audit=MemoryAuditSink(),
        trusted_proxy="caddy",
    )
    app = Starlette(
        routes=provider.get_routes(mcp_path="/mcp"),
        middleware=[Middleware(RequestContextMiddleware)],
    )
    yield Env(provider, app)


@pytest.fixture
async def env(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Env]:
    async with _env(monkeypatch) as e:
        yield e


class SlowAudit(MemoryAuditSink):
    """An audit of a registration that takes time, as the Postgres audit does (a round
    trip in a thread); other records are written at once."""

    async def write(self, record: Any) -> None:
        if record.tool == "connector:register":
            await asyncio.sleep(0.05)
        await super().write(record)


def _later(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    then = time.time() + seconds
    monkeypatch.setattr("xomtra_mcp.clients.time.time", lambda: then)


def _removed(env: Env, reason: str | None = None) -> list[str]:
    return [
        str(r.client_id)
        for r in env.audit.records
        if r.tool == "connector:register_removed"
        and (reason is None or r.arguments.get("reason") == reason)
    ]


async def _networks(env: Env) -> dict[str, int]:
    found: dict[str, int] = {}
    for entry in (await env.index()).values():
        found[entry.network] = found.get(entry.network, 0) + 1
    return found


# --- one network: /48, /24, mapped form, forged X-Forwarded-For -----------------------
# Since 63524fa a full network frees its own oldest unused registration (network_full,
# the owner's choice) instead of refusing. What must hold: a network never holds more
# than 20 unused, and never frees a registration of another network.


async def test_rotating_slash64_inside_one_slash48_frees_only_its_own(env: Env) -> None:
    other = await env.ok("2001:db8:8::1")  # the neighbouring /48
    first = [await env.ok(f"2001:db8:7:{i:x}::1") for i in range(20)]
    newest = await env.ok("2001:db8:7:ffff::2")
    assert await _networks(env) == {"2001:db8:7::/48": 20, "2001:db8:8::/48": 1}
    assert _removed(env) == [first[0]]
    assert _removed(env, "network_full") == [first[0]]
    index = await env.index()
    assert other in index
    assert newest in index
    assert not await env.stored(first[0])


async def test_ipv4_mapped_form_counts_under_the_ipv4_slash24(env: Env) -> None:
    first = [await env.ok(f"192.0.2.{i + 1}") for i in range(20)]
    await env.ok("::ffff:192.0.2.99")
    assert _removed(env, "network_full") == [first[0]]
    # Mapped addresses of different /24s are different networks (not one ::/48).
    await env.ok("::ffff:198.51.100.1")
    await env.ok("::ffff:203.0.113.1")
    networks = await _networks(env)
    assert "::/48" not in networks
    assert networks == {"192.0.2.0/24": 20, "198.51.100.0/24": 1, "203.0.113.0/24": 1}


async def test_forwarded_for_from_another_container_cannot_free_others(env: Env) -> None:
    """E8: only the trusted proxy may name the client; any other peer counts as itself,
    so naming other networks frees nothing of theirs."""
    victim = await env.ok(CADDY, forwarded="198.51.100.7")
    for _ in range(40):
        await env.ok(OTHER_CONTAINER, forwarded="198.51.100.7")
    assert await _networks(env) == {"198.51.100.0/24": 1, "172.18.0.0/24": 20}
    assert victim in await env.index()
    assert await env.provider.get_client(victim) is not None


async def test_forwarded_for_from_far_away_cannot_free_others(env: Env) -> None:
    victim = await env.ok("198.51.100.7")
    for i in range(30):
        await env.ok("203.0.113.66", forwarded=f"198.51.100.{i}")
    assert victim in await env.index()
    assert (await _networks(env))["203.0.113.0/24"] == 20


async def test_entries_prepended_in_front_of_caddys_own_do_not_count(env: Env) -> None:
    """Caddy appends the real address last; whatever the client sent before it is noise."""
    victim = await env.ok(CADDY, forwarded="203.0.113.5")
    for i in range(30):
        await env.ok(CADDY, forwarded=f"203.0.113.{i}, 198.51.100.7")
    assert await _networks(env) == {"203.0.113.0/24": 1, "198.51.100.0/24": 20}
    assert victim in await env.index()


@pytest.mark.parametrize("forwarded", ["", "not-an-address", "fe80::1%eth0", " , ", "999.1.1.1"])
async def test_a_bad_forwarded_value_is_never_a_server_error(env: Env, forwarded: str) -> None:
    response = await env.register(CADDY, forwarded=forwarded)
    assert response.status_code in (201, 400)


async def test_unreadable_client_addresses_share_one_bucket(env: Env) -> None:
    """Pin: without a client address every registration counts in one network
    ('unknown'), so garbage in X-Forwarded-For cannot open fresh networks."""
    victim = await env.ok(CADDY, forwarded="198.51.100.7")
    for i in range(25):
        await env.ok(CADDY, forwarded=f"garbage-{i}")
    assert await _networks(env) == {"198.51.100.0/24": 1, "unknown": 20}
    assert victim in await env.index()


async def test_a_full_network_never_frees_a_signed_in_registration(env: Env) -> None:
    mine = await env.ok("192.0.2.1")
    await env.provider._signed_in(mine)
    for i in range(45):
        await env.ok(f"192.0.2.{i + 2}")
    assert mine in await env.index()
    assert mine not in _removed(env)
    assert await env.provider.get_client(mine) is not None
    assert len(await env.index()) == 21  # 20 unused + the signed-in one


async def test_signed_in_registrations_do_not_fill_the_network_cap(env: Env) -> None:
    ids = [await env.ok(f"192.0.2.{i + 1}") for i in range(20)]
    for cid in ids:
        await env.provider._signed_in(cid)
    await env.ok("192.0.2.100")
    assert _removed(env) == []


async def test_concurrent_burst_from_one_network_keeps_twenty(env: Env) -> None:
    victim = await env.ok("198.51.100.1")
    results = await asyncio.gather(*(env.register(f"192.0.2.{i + 1}") for i in range(60)))
    assert all(r.status_code == 201 for r in results)
    networks = await _networks(env)
    assert networks == {"192.0.2.0/24": 20, "198.51.100.0/24": 1}
    assert victim in await env.index()


async def test_a_refused_registration_leaves_nothing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A registration refused at the cap in all (every registration signed in)."""
    monkeypatch.setattr(clients, "IN_ALL", 2)
    for address in ("192.0.2.1", "198.51.100.1"):
        await env.provider._signed_in(await env.ok(address))
    audits = len(env.audit.records)
    refused = await env.register("203.0.113.1")
    assert refused.status_code == 400
    assert "client_id" not in refused.text
    assert len(env.audit.records) == audits  # not audited as registered, nothing removed
    assert len(await env.index()) == 2


# --- the whole store -------------------------------------------------------------------


async def test_a_flood_from_many_networks_never_evicts_a_signed_in_registration(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(clients, "IN_ALL", 10)
    mine = await env.ok("192.0.2.1")
    await env.provider._signed_in(mine)
    for i in range(40):
        await env.ok(f"2001:db8:{i:x}::1")
    index = await env.index()
    assert mine in index
    assert len(index) == 10
    assert await env.provider.get_client(mine) is not None
    # A newcomer still gets in: the oldest unused gives way.
    await env.ok("198.51.100.1")


async def test_eviction_removes_the_client_and_audits_store_full(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(clients, "IN_ALL", 3)
    ids = [await env.ok(f"2001:db8:{i}::1") for i in range(6)]
    for cid in ids[:3]:
        assert not await env.stored(cid)
        assert await env.provider._marks().get(key=cid) is None
        assert await env.provider.get_client(cid) is None
    assert _removed(env) == ids[:3]
    assert _removed(env, "store_full") == ids[:3]


async def _freed_while_audited(env: Env, monkeypatch: pytest.MonkeyPatch, full: str) -> str:
    """Registration A is admitted and is being audited (as the Postgres audit takes a
    round trip); registration B arrives meanwhile and frees the oldest unused
    registration, which is A: by the cap in all (cap 1) or by its network (cap 1). A
    then finishes. The id of A."""
    monkeypatch.setattr(clients, full, 1)
    env.provider._audit = env.audit = SlowAudit()
    second_address = "2001:db8:2::1" if full == "IN_ALL" else "2001:db8:1::2"
    first, second = await asyncio.gather(
        env.register("2001:db8:1::1"), _after(0.002, env.register(second_address))
    )
    assert first.status_code == second.status_code == 201
    freed = str(first.json()["client_id"])
    assert freed in _removed(env)
    return freed


async def _after(delay: float, coro: Any) -> Any:
    await asyncio.sleep(delay)
    return await coro


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="N301-1: a registration freed (store_full, network_full) while it is still "
    "being audited is stored after it was freed: a client outside the index, so outside "
    "both caps until its first use, usable although its removal was audited",
)
@pytest.mark.parametrize("full", ["IN_ALL", "PER_NETWORK"])
async def test_a_registration_freed_while_audited_is_not_stored(
    env: Env, monkeypatch: pytest.MonkeyPatch, full: str
) -> None:
    freed = await _freed_while_audited(env, monkeypatch, full)
    assert not await env.stored(freed)
    assert await env.provider.get_client(freed) is None


async def test_n301_1_precondition_the_freed_registration_works(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pins today's state that N301-1 describes, so the xfails above fail for that reason
    only. Remove with the fix."""
    freed = await _freed_while_audited(env, monkeypatch, "PER_NETWORK")
    assert await env.stored(freed)
    assert await env.provider.get_client(freed) is not None


async def test_an_orphaned_registration_is_counted_at_its_first_use(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mitigation of N301-1 in 845e5a9 (_adopt): its first use counts it, and unused it
    ends after a day."""
    freed = await _freed_while_audited(env, monkeypatch, "PER_NETWORK")
    assert await env.provider.get_client(freed) is not None
    assert freed in await env.index()
    _later(monkeypatch, clients.UNUSED_SECONDS + 60)
    assert await env.provider.get_client(freed) is None
    assert not await env.stored(freed)


async def test_a_registration_without_its_mark_leaves_no_index_entry(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N301-2 (found on bb843dd), fixed in 845e5a9."""

    async def down(*_: Any, **__: Any) -> None:
        raise RuntimeError("store down")

    monkeypatch.setattr(env.provider._marks(), "put", down)
    assert (await env.register("192.0.2.1")).status_code == 400
    assert await env.index() == {}


async def test_a_client_that_cannot_be_stored_leaves_no_index_entry(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*_: Any, **__: Any) -> None:
        raise RuntimeError("store down")

    monkeypatch.setattr(env.provider._client_store, "put", down)
    with pytest.raises(RuntimeError):
        await env.register("192.0.2.1")
    assert await env.index() == {}


async def test_a_corrupt_index_refuses_and_is_not_overwritten(env: Env) -> None:
    await env.ok("192.0.2.1")
    garbage = {"clients": {"x": {"network": 5}}}
    await env.provider._client_storage.put(
        key=clients.INDEX_KEY, value=garbage, collection="xomtra-client-index"
    )
    refused = await env.register("198.51.100.1")
    assert refused.status_code == 400
    raw = await env.provider._client_storage.get(
        key=clients.INDEX_KEY, collection="xomtra-client-index"
    )
    assert raw == garbage


# --- the end of signed-in registrations (N301-3, found on bb843dd, fixed in 63524fa) ----


async def test_signed_in_registrations_do_not_block_registration_for_ever(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(clients, "IN_ALL", 3)
    ids = [await env.ok(f"2001:db8:{i}::1") for i in range(3)]
    for cid in ids:
        await env.provider._signed_in(cid)
    assert (await env.register("198.51.100.1")).status_code == 400
    _later(monkeypatch, env.provider._kept_seconds + 60)
    assert (await env.register("198.51.100.1")).status_code == 201
    assert _removed(env, "sign_in_expired") == ids


async def test_a_signed_in_registration_lives_as_long_as_its_refresh_token(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert env.provider._kept_seconds == env.provider._verifier.session_days * 86400
    cid = await env.ok("192.0.2.1")
    await env.provider._signed_in(cid)
    _later(monkeypatch, env.provider._kept_seconds - 3600)
    assert await env.provider.get_client(cid) is not None
    await env.ok("198.51.100.1")  # the next registration's pruning keeps it too
    assert cid in await env.index()
    _later(monkeypatch, env.provider._kept_seconds + 60)
    assert await env.provider.get_client(cid) is None
    assert not await env.stored(cid)


async def test_a_new_sign_in_extends_a_refresh_does_not(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new code exchange issues a new refresh token (a new lifetime); a refresh keeps
    the expiry of the sign-in (fallback expiry fixed from the sign-in, ADR 081), so it
    does not extend the registration either."""
    cid = await env.ok("192.0.2.1")
    await env.provider._signed_in(cid)
    first = (await env.index())[cid].signed_in_at
    _later(monkeypatch, 3600)
    await env.provider._signed_in(cid, refreshed=True)
    assert (await env.index())[cid].signed_in_at == first
    await env.provider._signed_in(cid)
    assert (await env.index())[cid].signed_in_at > first


async def test_a_refresh_records_a_lost_sign_in(env: Env) -> None:
    cid = await env.ok("192.0.2.1")
    await env.provider._signed_in(cid, refreshed=True)
    assert (await env.index())[cid].signed_in


# --- the 24 h removal -----------------------------------------------------------------


async def test_an_unused_registration_cannot_be_used_after_a_day(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    cid = await env.ok("192.0.2.1")
    _later(monkeypatch, clients.UNUSED_SECONDS + 1)
    assert await env.provider.get_client(cid) is None
    assert not await env.stored(cid)
    assert cid not in await env.index()
    # A second use writes nothing more.
    assert await env.provider.get_client(cid) is None
    assert _removed(env) == [cid]
    assert _removed(env, "unused_24h") == [cid]


async def test_just_under_a_day_an_unused_registration_still_works(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    cid = await env.ok("192.0.2.1")
    _later(monkeypatch, clients.UNUSED_SECONDS - 60)
    assert await env.provider.get_client(cid) is not None


async def test_a_stale_network_frees_its_slots_for_a_new_registration(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(20):
        await env.ok(f"192.0.2.{i + 1}")
    _later(monkeypatch, clients.UNUSED_SECONDS + 1)
    await env.ok("192.0.2.50")
    assert len(await env.index()) == 1
    assert len(_removed(env, "unused_24h")) == 20


async def test_the_index_cannot_be_reached_by_a_client_id(env: Env) -> None:
    """The index lives under a fixed key in its own collection: a client id equal to
    that key is no client and the index is no client record."""
    assert await env.provider.get_client(clients.INDEX_KEY) is None
    await env.ok("192.0.2.1")
    assert await env.provider.get_client(clients.INDEX_KEY) is None


# --- pending connectors ----------------------------------------------------------------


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
        pairing_hash="b" * 64,
        **extra,
    )


def _verifier(store: MemoryAccessStore, audit: Any = None) -> HomeAssistantTokenVerifier:
    return HomeAssistantTokenVerifier(
        ha_url="http://ha.invalid",
        role_map=RoleMap(),
        store=store,
        audit=audit if audit is not None else MemoryAuditSink(),
        pairing_key=b"k" * 32,
    )


async def test_expiry_never_touches_confirmed_admin_or_young_sessions() -> None:
    store = MemoryAccessStore()
    store.rows["confirmed"] = replace(
        _pending("confirmed", timedelta(days=3)), state="confirmed", role="xomtra.Reader"
    )
    store.rows["admin"] = replace(_pending("admin", timedelta(days=3)), kind="admin")
    store.rows["young"] = _pending("young", timedelta(minutes=59))
    before = {k: replace(v) for k, v in store.rows.items()}
    await _verifier(store).expire_pending()
    assert store.rows == before


async def test_concurrent_requests_end_pending_connectors_once() -> None:
    calls = 0

    class Counting(MemoryAccessStore):
        def pending_expire(self) -> int:
            nonlocal calls
            calls += 1
            return super().pending_expire()

    store = Counting()
    store.rows["old"] = _pending("old", timedelta(hours=2))
    audit = MemoryAuditSink()
    verifier = _verifier(store, audit)
    await asyncio.gather(*(verifier.expire_pending() for _ in range(50)))
    assert calls == 1
    assert [r.arguments for r in audit.records if r.tool == "connector:pending_expired"] == [
        {"count": 1}
    ]


async def test_a_random_bearer_ends_pending_connectors_at_most_once_a_minute() -> None:
    """Unauthenticated requests reach user_claims; the work they cause stays bounded."""
    calls = 0

    class Counting(MemoryAccessStore):
        def pending_expire(self) -> int:
            nonlocal calls
            calls += 1
            return 0

    verifier = _verifier(Counting())

    async def no_ha(*_: Any, **__: Any) -> None:
        return None

    verifier.checked_claims = no_ha  # type: ignore[method-assign,assignment]
    for i in range(20):
        assert await verifier.user_claims(f"random-{i}") is None
    assert calls == 1


async def test_a_failed_audit_of_expiry_does_not_fail_the_request() -> None:
    class Down(MemoryAuditSink):
        async def write(self, record: Any) -> None:
            raise AuditError("down")

    store = MemoryAccessStore()
    store.rows["old"] = _pending("old", timedelta(hours=2))
    await _verifier(store, Down()).expire_pending()
    assert store.rows["old"].revoked_by == "pending expired"


async def test_a_failing_store_is_tried_again_after_a_minute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    class Flaky(MemoryAccessStore):
        def pending_expire(self) -> int:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise AccessStoreError("down")
            return super().pending_expire()

    store = Flaky()
    store.rows["old"] = _pending("old", timedelta(hours=2))
    verifier = _verifier(store)
    await verifier.expire_pending()
    await verifier.expire_pending()
    assert calls == 1  # not hammered while down
    verifier._expire_after = 0.0  # a minute later
    await verifier.expire_pending()
    assert calls == 2
    assert store.rows["old"].revoked_by == "pending expired"


async def test_an_unexpected_store_error_is_not_swallowed_into_success() -> None:
    """Pin: only AccessStoreError is caught; the Postgres store wraps every driver error
    into it (PostgresAccessStore._run), so nothing else reaches here in production."""

    class Broken(MemoryAccessStore):
        def pending_expire(self) -> int:
            raise ValueError("bug")

    with pytest.raises(ValueError, match="bug"):
        await _verifier(Broken()).expire_pending()


# --- through the app create_server builds ------------------------------------------------


class StubData:
    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *_a, **_k: {}


async def test_the_served_app_counts_registrations_per_client_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End to end (Caddy as the trusted proxy, request limits of #299 on): one /64 each,
    so no request limit applies; the 21st registration of a /48 frees that /48's oldest,
    never the registration of another client, also not through a forged
    X-Forwarded-For from a peer that is not Caddy."""

    def lookup(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host != "caddy":
            raise OSError(f"no lookup of {host!r} in tests")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (CADDY, 0))]

    monkeypatch.setattr("xomtra_mcp.tokens.socket.getaddrinfo", lookup)
    settings = Settings(
        auth_mode="ha",
        access_mode="public",
        base_url=BASE,  # type: ignore[arg-type]
        ha_url="http://ha.invalid:8123",
        jwt_signing_key=SecretStr("k" * 40),
        audit_pg_host="postgres",
        audit_pg_password=SecretStr("pw"),
        trusted_proxy="caddy",
    )
    audit = MemoryAuditSink()
    app = create_server(
        settings,
        data=StubData(),  # type: ignore[arg-type]
        audit=audit,
        tokens=MemoryTokenStore(),
        access=MemoryAccessStore(),
        guidelines=Guidelines(None),
        reader_filter=CachedReaderFilter(dict),
    ).http_app()

    async def register(peer: str, forwarded: str | None = None) -> int:
        headers = {"x-forwarded-for": forwarded} if forwarded else {}
        transport = httpx2.ASGITransport(app=app, client=(peer, 4711))
        async with httpx2.AsyncClient(transport=transport, base_url=BASE) as http:
            return (await http.post("/register", json=BODY, headers=headers)).status_code

    async with app.router.lifespan_context(app):
        assert await register(CADDY, "203.0.113.7") == 201  # someone else
        for i in range(25):
            assert await register(CADDY, f"2001:db8:5:{i:x}::1") == 201
        # Not Caddy: its X-Forwarded-For names nobody, the peer's own /48 counts.
        for i in range(25):
            assert await register(f"2001:db8:9:{i:x}::1", "203.0.113.7") == 201
        removed = [r for r in audit.records if r.tool == "connector:register_removed"]
        assert [r.arguments["reason"] for r in removed] == ["network_full"] * 10
        registered = [r for r in audit.records if r.tool == "connector:register"]
        assert registered[0].client_id not in {r.client_id for r in removed}
