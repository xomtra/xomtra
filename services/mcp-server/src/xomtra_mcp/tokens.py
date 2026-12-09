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


def client_ip(proxies: frozenset[str] = frozenset()) -> str | None:
    """The client address of the HTTP request being authenticated, if there is one: its
    peer, or, when the peer is the trusted proxy (Caddy in compose), the last entry of
    the X-Forwarded-For that proxy sets itself; any other peer cannot set the address."""
    try:
        request = get_http_request()
    except RuntimeError:
        return None
    peer = valid_ip(request.client.host) if request.client else None
    if peer is None or peer not in proxies:
        return peer
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[-1]
    return valid_ip(forwarded)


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
        # The host name of the proxy whose X-Forwarded-For gives the client address.
        self.trusted_proxy = trusted_proxy
        self._proxies: tuple[float, frozenset[str]] = (0.0, frozenset())
        self._cache: dict[tuple[bytes, str | None], tuple[float, AccessToken | None]] = {}

    async def _proxy_addresses(self) -> frozenset[str]:
        """The addresses of the trusted proxy, looked up at most once a minute; a failed
        lookup trusts no one (the peer's own address is recorded)."""
        if not self.trusted_proxy:
            return frozenset()
        now = time.monotonic()
        if self._proxies[0] > now:
            return self._proxies[1]
        try:
            infos = await asyncio.to_thread(socket.getaddrinfo, self.trusted_proxy, None)
            found = frozenset(ip for i in infos if (ip := valid_ip(str(i[4][0]))))
        except OSError:
            found = frozenset()
        self._proxies = (now + 60, found)
        return found

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token.startswith(PREFIX):
            return None
        digest = token_hash(token)
        ip = client_ip(await self._proxy_addresses())
        now = time.monotonic()
        # Per address: a use from another address reaches the store and is recorded.
        cached = self._cache.get((digest, ip))
        if cached and cached[0] > now:
            return cached[1]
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
        if len(self._cache) > 1000:
            self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
        self._cache[(digest, ip)] = (now + self.cache_seconds, result)
        return result
