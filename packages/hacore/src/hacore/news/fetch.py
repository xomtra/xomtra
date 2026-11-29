"""Download of the news file and its signature (ADR 075 §3, §7).

One fixed HTTPS host, the system CAs (cannot be turned off), no redirects, no cookies,
no ETag or other state from the server, a size cap while reading and a 10 s deadline
for the whole download (both files), not only for each socket operation.
The request carries only the version and edition in the User-Agent and, at most once a
day, ``X-Xomtra-Count: 1``. Proxies come from ``HTTPS_PROXY``/``NO_PROXY``.
"""

from __future__ import annotations

import http.client
import re
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, NoReturn, override

from hacore.news.feed import EDITIONS, MAX_FEED_BYTES
from hacore.news.minisign import MAX_SIGNATURE_BYTES

BASE_URL = "https://news.xomtra.com/v1/"
FEED_URL = BASE_URL + "feed.json"
SIGNATURE_URL = FEED_URL + ".minisig"
TIMEOUT_SECONDS = 10
_UA_VERSION = re.compile(r"\d+\.\d+\.\d+(-[0-9A-Za-z.]+)?", re.ASCII)


class FetchError(RuntimeError):
    """The download failed; ``responded`` says whether a status line arrived."""

    def __init__(self, message: str, *, responded: bool) -> None:
        super().__init__(message)
        self.responded = responded


@dataclass(frozen=True, slots=True)
class Downloaded:
    feed: bytes
    signature: bytes


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    @override
    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> NoReturn:
        raise urllib.error.HTTPError(req.full_url, code, "redirects are not followed", headers, fp)


def opener() -> urllib.request.OpenerDirector:
    context = ssl.create_default_context()  # verifies the certificate and the host name
    return urllib.request.build_opener(
        urllib.request.ProxyHandler(),  # HTTPS_PROXY / NO_PROXY of the environment
        urllib.request.HTTPSHandler(context=context),
        _NoRedirect(),
    )


def user_agent(version: str, edition: str) -> str:
    """``xomtra/<version> (<edition>)``; anything else would add information."""
    if not _UA_VERSION.fullmatch(version) or edition not in EDITIONS:
        raise ValueError("version or edition not allowed in the User-Agent")
    return f"xomtra/{version} ({edition})"


_CHUNK = 16384


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("download deadline exceeded")
    return left


def _read(response: Any, limit: int, deadline: float) -> bytes:
    """At most ``limit + 1`` bytes, checking the deadline between reads.

    ``read1`` of an HTTP response returns as soon as some bytes arrive, so a server that
    drips the body is cut off at the deadline (overshoot at most one socket timeout).
    Anything else (a test double) is read in one call.
    """
    if not isinstance(response, http.client.HTTPResponse):
        _remaining(deadline)
        body: bytes = response.read(limit + 1)
        return body
    parts: list[bytes] = []
    size = 0
    while size <= limit:
        _remaining(deadline)
        chunk = response.read1(min(_CHUNK, limit + 1 - size))
        if not chunk:
            break
        parts.append(chunk)
        size += len(chunk)
    return b"".join(parts)


def _get(
    url: str,
    headers: dict[str, str],
    limit: int,
    open_: urllib.request.OpenerDirector,
    deadline: float,
) -> bytes:
    request = urllib.request.Request(url, headers=headers, method="GET")  # noqa: S310 - fixed https URL
    try:
        timeout = min(TIMEOUT_SECONDS, _remaining(deadline))
        response = open_.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raise FetchError(f"HTTP {exc.code}", responded=True) from None
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
        raise FetchError(type(exc).__name__, responded=False) from None
    # A status line arrived: whatever happens while reading, the request was answered.
    try:
        with response:
            if response.status != 200:
                raise FetchError(f"HTTP {response.status}", responded=True)
            body = _read(response, limit, deadline)
    except (http.client.HTTPException, OSError, ValueError) as exc:
        raise FetchError(type(exc).__name__, responded=True) from None
    if len(body) > limit:
        raise FetchError("response too large", responded=True)
    return body


def download(
    version: str,
    edition: str,
    *,
    count: bool,
    open_: urllib.request.OpenerDirector | None = None,
) -> Downloaded:
    """Both files; only the request of the feed carries the count mark."""
    deadline = time.monotonic() + TIMEOUT_SECONDS
    open_ = open_ or opener()
    headers = {"User-Agent": user_agent(version, edition), "Accept": "application/json"}
    feed_headers = {**headers, "X-Xomtra-Count": "1"} if count else headers
    feed = _get(FEED_URL, feed_headers, MAX_FEED_BYTES, open_, deadline)
    try:
        signature = _get(SIGNATURE_URL, headers, MAX_SIGNATURE_BYTES, open_, deadline)
    except FetchError as exc:
        # The feed request was answered, so a counted attempt has been counted.
        raise FetchError(str(exc), responded=True) from None
    return Downloaded(feed, signature)
