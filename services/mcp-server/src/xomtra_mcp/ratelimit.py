"""Request limits of the public MCP server (ADR 126 E, E7; RM-043 PR 4b-1).

Counted per client network (IPv4 /32, IPv6 /64), in memory, in a fixed window that starts
with the first request of a network:

* ``/register`` 5 per hour, ``/token`` 30 per minute, ``/authorize`` with ``/consent``
  30 per minute: every request counts;
* ``/mcp`` without a valid token 60 per minute: only answers 401 count (a request counts
  when it comes in and is given back unless it ends in 401, so concurrent requests are
  limited too). A network over the limit gets 429 before its bearer is verified when it
  sends anything but a bearer shaped like a JWT, so a flood of wrong ``xmt_`` tokens no
  longer reaches the token store (L6 of #285). A JWT-shaped bearer (a connector's)
  always reaches authentication, whose signature check needs no store: a network
  shared by many users (Claude's servers) cannot lock out a valid connector (review M1).

A refusal is 429 with ``Retry-After``; the log names the limit and the network, never a
token. The client address is the peer's, or the last ``X-Forwarded-For`` entry when the
peer is the trusted proxy (the same rule as the last address of a token). The middleware
runs before FastMCP's authentication: ``limit_requests`` puts it first in the auth
provider's middleware. The counters of each limit are capped, the oldest window goes
first, so memory stays bounded however many networks ask.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import math
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, MutableMapping
from dataclasses import dataclass
from typing import Any

from starlette.middleware import Middleware

from xomtra_mcp.tokens import TrustedProxy, forwarded_client

logger = logging.getLogger(__name__)

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

MAX_NETWORKS = 10_000  # counters kept per limit


@dataclass(frozen=True)
class Limit:
    name: str
    count: int
    seconds: int
    only_unauthorized: bool = False


REGISTER = Limit("register", 5, 3600)
TOKEN = Limit("token", 30, 60)
BROWSER = Limit("authorize", 30, 60)
MCP = Limit("mcp_unauthorized", 60, 60, only_unauthorized=True)


def limit_for(path: str) -> Limit | None:
    if path == "/register":
        return REGISTER
    if path == "/token":
        return TOKEN
    if path in {"/authorize", "/consent"}:
        return BROWSER
    if path == "/mcp" or path.startswith("/mcp/"):
        return MCP
    return None


def network(address: str | None) -> str:
    """The key a limit counts by: an IPv4 address, or the /64 of an IPv6 address."""
    if address is None:
        return "unknown"
    ip = ipaddress.ip_address(address)
    if ip.version == 6:
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


class Counters:
    """Fixed windows per network for one limit, at most ``cap`` of them."""

    def __init__(self, limit: Limit, cap: int = MAX_NETWORKS) -> None:
        self.limit = limit
        self.cap = cap
        # Every window lasts as long, so insertion order is the order of their ends.
        self._windows: OrderedDict[str, list[float]] = OrderedDict()

    def _window(self, key: str, now: float) -> list[float] | None:
        window = self._windows.get(key)
        if window is not None and window[0] <= now:
            del self._windows[key]
            return None
        return window

    def give_back(self, key: str, now: float) -> None:
        window = self._window(key, now)
        if window is not None and window[1] > 0:
            window[1] -= 1

    def first_refusal(self, key: str, now: float) -> bool:
        """True once per window: a refusal is logged once, not for every request."""
        window = self._window(key, now)
        if window is None or len(window) > 2:
            return False
        window.append(1.0)
        return True

    def retry_after(self, key: str, now: float) -> int | None:
        """Seconds until the network may ask again, or None while it is under the limit."""
        window = self._window(key, now)
        if window is None or window[1] < self.limit.count:
            return None
        return max(1, math.ceil(window[0] - now))

    def add(self, key: str, now: float) -> None:
        window = self._window(key, now)
        if window is not None:
            window[1] += 1
            return
        while self._windows and (
            len(self._windows) >= self.cap or next(iter(self._windows.values()))[0] <= now
        ):
            self._windows.popitem(last=False)
        self._windows[key] = [now + self.limit.seconds, 1]

    def __len__(self) -> int:
        return len(self._windows)


class RateLimit:
    """ASGI middleware with the limits above."""

    def __init__(
        self,
        app: ASGIApp,
        proxy: TrustedProxy | None = None,
        clock: Callable[[], float] = time.monotonic,
        cap: int = MAX_NETWORKS,
    ) -> None:
        self.app = app
        self.proxy = proxy or TrustedProxy(None)
        self.clock = clock
        self.counters = {
            limit.name: Counters(limit, cap) for limit in (REGISTER, TOKEN, BROWSER, MCP)
        }

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        limit = limit_for(scope.get("path", "")) if scope["type"] == "http" else None
        if limit is None:
            await self.app(scope, receive, send)
            return
        key = network(await self._client(scope))
        counters = self.counters[limit.name]
        now = self.clock()
        wait = counters.retry_after(key, now)
        if wait is not None and (not limit.only_unauthorized or _lockable(scope)):
            if counters.first_refusal(key, now):
                logger.warning("Request limit %s reached for %s", limit.name, key)
            await _too_many(send, wait)
            return
        counters.add(key, now)
        if not limit.only_unauthorized:
            await self.app(scope, receive, send)
            return
        answered = False

        async def counting(message: Message) -> None:
            nonlocal answered
            if message["type"] == "http.response.start":
                answered = True
                if message["status"] != 401:
                    counters.give_back(key, self.clock())
            await send(message)

        try:
            await self.app(scope, receive, counting)
        finally:
            if not answered:
                counters.give_back(key, self.clock())

    async def _client(self, scope: Scope) -> str | None:
        client = scope.get("client")
        peer = client[0] if client else None
        forwarded = None
        for name, value in scope.get("headers", []):
            if name == b"x-forwarded-for":
                forwarded = value.decode("latin-1")
        return forwarded_client(peer, forwarded, await self.proxy.addresses())


_JWT = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


def _lockable(scope: Scope) -> bool:
    """True for a request on /mcp that a refused network may not even have checked: no
    bearer, a personal ``xmt_`` token or any other string. Only a bearer shaped like a
    JWT (three base64url parts, a connector's token) still reaches authentication, whose
    signature check needs no store (review round 1 of #299)."""
    values = [v for n, v in scope.get("headers", []) if n == b"authorization"]
    if len(values) != 1:
        return True
    scheme, _, token = bytes(values[0]).decode("latin-1").partition(" ")
    token = token.strip()
    jwt = scheme.lower() == "bearer" and _JWT.fullmatch(token) is not None
    return not jwt or token.startswith("xmt_")


async def _too_many(send: Send, retry_after: int) -> None:
    body = json.dumps(
        {"error": "rate_limited", "error_description": "Too many requests, try again later."}
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 429,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"retry-after", str(retry_after).encode()),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


def limit_requests(auth: Any, trusted_proxy: str | None) -> None:
    """Put the limits first in the middleware of an auth provider, before the bearer is
    verified (FastMCP adds an app's own middleware only after authentication)."""
    provided = auth.get_middleware

    def get_middleware() -> list[Middleware]:
        limits = Middleware(RateLimit, proxy=TrustedProxy(trusted_proxy))
        return [limits, *provided()]

    auth.get_middleware = get_middleware
