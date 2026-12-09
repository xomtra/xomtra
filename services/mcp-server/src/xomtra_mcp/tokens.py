"""Personal access tokens for the local access mode (ADR 056, ADR 059).

A user issues a token in the admin GUI (description, expiry) and sees it once. Like a
long-lived token of Home Assistant, a token has the role of the user who issued it
(ADR 097 B), checked at every call: a lower role, a removed or deactivated user take
effect within 30 seconds. ``role`` is the token's cap: ``xomtra.Reader`` limits it,
``xomtra.Admin`` does not. Tokens from before (no user) keep their fixed role.

Only its SHA-256 hash is stored, in the schema ``access`` of the audit database:

* the MCP server's role may only call ``access.verify_token(hash)`` (SECURITY DEFINER),
  which returns the token's id, owner and role in force if it is valid and records the
  last use;
* the admin GUI's role may list, insert and revoke tokens, never delete them.

Tokens look like ``xmt_<id>_<secret>``: the prefix lets secret scanners recognise them,
the id appears in the audit and the GUI, the secret has 256 bits.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import secrets
import socket
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from fastmcp.server.auth import TokenVerificationError, TokenVerifier
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.dependencies import get_http_request

from xomtra_mcp.access import capped

PREFIX = "xmt_"
IDP = "token"
VERIFY_CACHE_SECONDS = 30
# Bounds of the verification cache (ADR 126 E, L5 of #296): entries in all, and store
# calls per token and minute (a token used from many addresses then reuses its last
# result instead of a database write per address). Once that result is older than the
# cache time, one call renews it, so a token makes at most 12 store calls a minute.
VERIFY_CACHE_MAX = 1000
STORE_CALLS_PER_MINUTE = 10


def new_token() -> tuple[str, str]:
    """(token id, full token)."""
    token_id = secrets.token_hex(6)
    return token_id, f"{PREFIX}{token_id}_{secrets.token_urlsafe(32)}"


def token_hash(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


@dataclass(slots=True)
class TokenInfo:
    id: str
    owner: str
    description: str
    role: str
    created_at: datetime
    created_by: str | None = None
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    revoked_by: str | None = None
    last_used_at: datetime | None = None
    # The user who issued it (ADR 097 B); None: a token from before, with a fixed role.
    user_principal: str | None = None
    # The role in force, as verify() found it (the user's role, at most ``role``).
    effective_role: str | None = None
    # The client address of the last use (ADR 126 O16), as the MCP server saw it.
    last_ip: str | None = None

    def active(self, now: datetime | None = None) -> bool:
        now = now or datetime.now(UTC)
        return self.revoked_at is None and (self.expires_at is None or self.expires_at > now)


class TokenStoreError(RuntimeError):
    """The token store is unavailable."""


class TokenStore(Protocol):
    def verify(self, digest: bytes, client_ip: str | None = None) -> TokenInfo | None: ...

    def issue(
        self,
        *,
        owner: str,
        description: str,
        role: str,
        created_by: str | None,
        expires_at: datetime | None,
        user_principal: str | None = None,
    ) -> tuple[TokenInfo, str]: ...

    def list(self, user_principal: str | None = None) -> list[TokenInfo]: ...

    def revoke(self, token_id: str, revoked_by: str | None) -> bool: ...


@dataclass
class MemoryTokenStore:
    """In-memory store (tests, local development)."""

    tokens: dict[bytes, TokenInfo] = field(default_factory=dict)
    # The role of a user now (e.g. MemoryAccessStore.owner_role); None: every
    # user has the token's own role.
    role_of: Any = None

    def verify(self, digest: bytes, client_ip: str | None = None) -> TokenInfo | None:
        info = self.tokens.get(digest)
        if info is None or not info.active():
            return None
        info.last_used_at = datetime.now(UTC)
        info.last_ip = client_ip or info.last_ip
        role: str | None = info.role
        if info.user_principal is not None and self.role_of is not None:
            role = capped(self.role_of(info.user_principal), info.role)
        return replace(info, effective_role=role)

    def issue(
        self,
        *,
        owner: str,
        description: str,
        role: str,
        created_by: str | None,
        expires_at: datetime | None,
        user_principal: str | None = None,
    ) -> tuple[TokenInfo, str]:
        token_id, token = new_token()
        info = TokenInfo(
            id=token_id,
            owner=owner,
            description=description,
            role=role,
            created_at=datetime.now(UTC),
            created_by=created_by,
            expires_at=expires_at,
            user_principal=user_principal,
        )
        self.tokens[token_hash(token)] = info
        return replace(info), token

    def list(self, user_principal: str | None = None) -> list[TokenInfo]:
        return sorted(
            (
                replace(i)
                for i in self.tokens.values()
                if user_principal is None or i.user_principal == user_principal
            ),
            key=lambda i: i.created_at,
            reverse=True,
        )

    def revoke(self, token_id: str, revoked_by: str | None) -> bool:
        for info in self.tokens.values():
            if info.id == token_id and info.revoked_at is None:
                info.revoked_at, info.revoked_by = datetime.now(UTC), revoked_by
                return True
        return False


COLUMNS = (
    "id, owner, description, role, created_at, created_by, expires_at, revoked_at, "
    "revoked_by, last_used_at, user_principal"
)
# The page MCP tokens also shows the address of the last use (audit migration 0014).
LISTED = COLUMNS + ", NULL, host(last_ip)"


class PostgresTokenStore:
    """``access.token`` in the audit database (psycopg2, one connection, serialised)."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._conn: Any = None
        self._lock = threading.Lock()

    def _run(self, sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        import psycopg2  # noqa: PLC0415 - only needed with the database store

        with self._lock:
            for attempt in (1, 2):
                try:
                    if self._conn is None or self._conn.closed:
                        self._conn = psycopg2.connect(self._dsn, connect_timeout=5)
                        self._conn.autocommit = True
                    with self._conn.cursor() as cur:
                        cur.execute(sql, params)
                        return list(cur.fetchall()) if cur.description else []
                except psycopg2.OperationalError as err:
                    self._conn = None
                    if attempt == 2:
                        raise TokenStoreError("Token store unavailable") from err
                except psycopg2.Error as err:
                    raise TokenStoreError("Token store error") from err
        return []  # pragma: no cover - loop always returns or raises

    @staticmethod
    def _info(row: tuple[Any, ...]) -> TokenInfo:
        return TokenInfo(*row)

    def verify(self, digest: bytes, client_ip: str | None = None) -> TokenInfo | None:
        rows = self._run(
            f"SELECT {COLUMNS}, effective_role FROM access.verify_token(%s, %s::inet)",
            (digest, valid_ip(client_ip)),
        )
        return self._info(rows[0]) if rows else None

    def issue(
        self,
        *,
        owner: str,
        description: str,
        role: str,
        created_by: str | None,
        expires_at: datetime | None,
        user_principal: str | None = None,
    ) -> tuple[TokenInfo, str]:
        token_id, token = new_token()
        rows = self._run(
            "INSERT INTO access.token (id, token_hash, owner, description, role, created_by, "
            f"expires_at, user_principal) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
            f"RETURNING {COLUMNS}",
            (
                token_id,
                token_hash(token),
                owner,
                description,
                role,
                created_by,
                expires_at,
                user_principal,
            ),
        )
        return self._info(rows[0]), token

    def list(self, user_principal: str | None = None) -> list[TokenInfo]:
        if user_principal is None:
            rows = self._run(f"SELECT {LISTED} FROM access.token ORDER BY created_at DESC", ())
        else:
            rows = self._run(
                f"SELECT {LISTED} FROM access.token WHERE user_principal = %s "
                "ORDER BY created_at DESC",
                (user_principal,),
            )
        return [self._info(r) for r in rows]

    def revoke(self, token_id: str, revoked_by: str | None) -> bool:
        rows = self._run(
            "UPDATE access.token SET revoked_at = now(), revoked_by = %s "
            "WHERE id = %s AND revoked_at IS NULL RETURNING id",
            (revoked_by, token_id),
        )
        return bool(rows)


def valid_ip(value: str | None) -> str | None:
    """A client address as Postgres takes it, or None (never an error on a bad value):
    without an IPv6 zone, an IPv4-mapped IPv6 address as the IPv4 one."""
    if not value:
        return None
    try:
        ip = ipaddress.ip_address(value.strip().split("%", 1)[0])
    except ValueError:
        return None
    mapped = getattr(ip, "ipv4_mapped", None)
    return str(mapped or ip)


def forwarded_client(
    peer: str | None, forwarded: str | None, proxies: frozenset[str]
) -> str | None:
    """The client address: the peer's, or, when the peer is the trusted proxy (Caddy in
    compose), the last entry of the X-Forwarded-For that proxy sets itself; any other
    peer cannot set the address."""
    peer = valid_ip(peer)
    if peer is None or peer not in proxies:
        return peer
    return valid_ip((forwarded or "").split(",")[-1])


def client_ip(proxies: frozenset[str] = frozenset()) -> str | None:
    """The client address of the HTTP request being authenticated, if there is one."""
    try:
        request = get_http_request()
    except RuntimeError:
        return None
    peer = request.client.host if request.client else None
    return forwarded_client(peer, request.headers.get("x-forwarded-for"), proxies)


class TrustedProxy:
    """The addresses of the proxy whose X-Forwarded-For gives the client address, looked
    up by name at most once a minute; a failed lookup trusts no one (for 5 s)."""

    def __init__(self, name: str | None) -> None:
        self.name = name
        self._found: tuple[float, frozenset[str]] = (0.0, frozenset())
        # Concurrent requests wait for one lookup instead of each starting its own (N299-1).
        self._lookup = asyncio.Lock()

    async def addresses(self) -> frozenset[str]:
        if not self.name:
            return frozenset()
        if self._found[0] > time.monotonic():
            return self._found[1]
        async with self._lookup:
            return await self._look_up()

    async def _look_up(self) -> frozenset[str]:
        now = time.monotonic()
        if self._found[0] > now:
            return self._found[1]  # found while this request waited
        try:
            infos = await asyncio.to_thread(socket.getaddrinfo, self.name, None)
            found = frozenset(ip for i in infos if (ip := valid_ip(str(i[4][0]))))
        except OSError:
            found = frozenset()
        # A failed lookup is tried again after 5 s, not a minute: meanwhile every request
        # counts under the proxy's own address (review of #299, L1).
        self._found = (now + (60 if found else 5), found)
        return found


def expiry(days: int | None, now: datetime | None = None) -> datetime | None:
    return None if not days else (now or datetime.now(UTC)) + timedelta(days=days)


class PersonalTokenVerifier(TokenVerifier):
    """Bearer tokens of the local access mode, checked against the store (cached 30 s)."""

    def __init__(
        self,
        store: TokenStore,
        cache_seconds: int = VERIFY_CACHE_SECONDS,
        trusted_proxy: str | None = None,
    ) -> None:
        super().__init__()
        self.store = store
        self.cache_seconds = cache_seconds
        # The proxy whose X-Forwarded-For gives the client address.
        self.trusted_proxy = trusted_proxy
        self._proxy = TrustedProxy(trusted_proxy)
        # Every entry lasts as long, so insertion order is the order of expiry.
        self._cache: OrderedDict[tuple[bytes, str | None], tuple[float, AccessToken | None]]
        self._cache = OrderedDict()
        self._latest: OrderedDict[bytes, tuple[float, AccessToken | None]] = OrderedDict()
        self._calls: OrderedDict[bytes, list[float]] = OrderedDict()
        self._clock = time.monotonic

    async def _proxy_addresses(self) -> frozenset[str]:
        return await self._proxy.addresses()

    def _spent(self, digest: bytes, now: float) -> bool:
        """True once a token has made its store calls of the minute."""
        window = self._calls.get(digest)
        return window is not None and window[0] > now and window[1] >= STORE_CALLS_PER_MINUTE

    def _count(self, digest: bytes, now: float) -> None:
        """Counts a store call of a token (every one, review round 1 of #299)."""
        window = self._calls.get(digest)
        if window is None or window[0] <= now:
            _put(self._calls, digest, [now + 60, 1], now)
        else:
            window[1] += 1

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token.startswith(PREFIX):
            return None
        digest = token_hash(token)
        ip = client_ip(await self._proxy_addresses())
        now = self._clock()
        # Per address: a use from another address reaches the store and is recorded.
        cached = self._cache.get((digest, ip))
        if cached and cached[0] > now:
            return cached[1]
        latest = self._latest.get(digest)
        if latest and latest[0] > now and self._spent(digest, now):
            # Another address of a token over its budget: its last result, unrecorded.
            return latest[1]
        # Counted before the store is called, so concurrent requests share the budget.
        self._count(digest, now)
        try:
            info = await asyncio.to_thread(self.store.verify, digest, ip)
        except TokenStoreError as err:
            raise TokenVerificationError("Token store unavailable") from err
        result = None
        if info is not None:
            role = info.effective_role
            # No role in force (user removed, deactivated or waiting): only whoami.
            result = AccessToken(
                token=token,
                client_id=f"token:{info.id}",
                scopes=[],
                expires_at=int(info.expires_at.timestamp()) if info.expires_at else None,
                subject=f"token:{info.id}",
                claims={
                    "sub": f"token:{info.id}",
                    "name": info.description,
                    "preferred_username": info.owner,
                    "roles": [role] if role else [],
                    "idp": IDP,
                },
            )
        entry = (now + self.cache_seconds, result)
        _put(self._cache, (digest, ip), entry, now)
        _put(self._latest, digest, entry, now)
        return result


def _put(cache: OrderedDict[Any, Any], key: Any, value: Any, now: float) -> None:
    cache.pop(key, None)
    _bounded(cache, now)
    cache[key] = value


def _bounded(cache: OrderedDict[Any, Any], now: float) -> None:
    """Room for one more entry: drop expired ones from the front, then the oldest."""
    while cache and (len(cache) >= VERIFY_CACHE_MAX or _ends(next(iter(cache.values()))) <= now):
        cache.popitem(last=False)


def _ends(value: Any) -> float:
    return float(value[0])
