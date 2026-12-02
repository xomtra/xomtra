"""Independent negative tests of the news download, schedule and store (ADR 075 §3, §6-§9).

Written by a different session than the code (ADR 104), from ADR 075 and the public API
of PR 1b: ``hacore.news.attempt``, ``hacore.news.fetch.download``/``user_agent``,
``hacore.news.schedule`` and ``hacore.news.store.PostgresNewsStore``.

The network tests run the real opener of ``fetch`` against a local HTTPS server that
answers for ``news.xomtra.com`` through a local CONNECT proxy (``HTTPS_PROXY``), with a
throwaway CA trusted through ``SSL_CERT_FILE``. So what is checked is what leaves the
process: the request line, every header, the CONNECT target, redirects and TLS.
Files are signed with throwaway keys by a small minisign signer written from the format.

A test marked ``xfail(strict=True)`` is a finding: it fails today and must start passing
once the code is fixed (then the marker goes).
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import re
import select
import socket
import socketserver
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from cryptography.x509.oid import NameOID

from hacore import news
from hacore.news import fetch, schedule
from hacore.news.feed import MAX_FEED_BYTES, Trust, accept, trust_after
from hacore.news.minisign import MAX_SIGNATURE_BYTES, PublicKey, public_key
from hacore.news.schedule import State

HOST = "news.xomtra.com"
NOW = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
# The User-Agent the Worker counts (ADR 075 §8); anything else would add information.
SERVER_UA = re.compile(
    r"xomtra/\d+\.\d+\.\d+(-[0-9A-Za-z.]+)? \((addon|compose|compose-light)\)", re.ASCII
)
# Headers a request may carry: ADR 075 §7 plus what HTTP/1.1 itself needs.
ALLOWED_HEADERS = {"host", "user-agent", "accept", "accept-encoding", "connection"}
MARKER = "zz-secret-marker-9f3"


# --- minisign signer, written from the format ---------------------------------------


@dataclass
class SecretKey:
    name: str
    key_id: bytes = field(default_factory=lambda: os.urandom(8))
    sk: Ed25519PrivateKey = field(default_factory=Ed25519PrivateKey.generate)

    def pinned(self) -> PublicKey:
        raw = self.sk.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        return public_key(self.name, base64.b64encode(b"Ed" + self.key_id + raw).decode())

    def sign(self, message: bytes, comment: str) -> bytes:
        sig = self.sk.sign(hashlib.blake2b(message, digest_size=64).digest())
        line = base64.b64encode(b"ED" + self.key_id + sig).decode()
        glob = base64.b64encode(self.sk.sign(sig + comment.encode())).decode()
        return f"untrusted comment: x\n{line}\ntrusted comment: {comment}\n{glob}\n".encode()


K1, K2 = SecretKey("k1"), SecretKey("k2")
KEYS = {k.key_id: k.pinned() for k in (K1, K2)}


def iso(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def doc(seq: int, *, title: str = "Hello", item_id: str = "n-1", **over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "type": "xomtra-news",
        "schema": 1,
        "seq": seq,
        "issued": iso(NOW - timedelta(hours=1)),
        "expires": iso(NOW + timedelta(days=7)),
        "latest": {"stable": "0.12.0"},
        "items": [
            {
                "id": item_id,
                "severity": "info",
                "editions": ["addon", "compose"],
                "versions": ">=0.10.0",
                "published": iso(NOW - timedelta(hours=1)),
                "expires": iso(NOW + timedelta(days=30)),
                "title": {"en": title},
                "body_md": {"en": "Body"},
            }
        ],
    }
    base.update(over)
    return base


def signed(d: dict[str, Any], key: SecretKey = K1, comment: str | None = None) -> Files:
    data = json.dumps(d).encode()
    return Files(data, key.sign(data, comment or f"xomtra-news-v1 seq={d['seq']}"))


@dataclass(frozen=True)
class Files:
    feed: bytes
    signature: bytes


# --- local TLS server for news.xomtra.com behind a CONNECT proxy ---------------------


@dataclass
class Reply:
    status: int = 200
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    drip: float = 0.0  # seconds between body bytes
    hang: bool = False  # never answer


@dataclass
class Seen:
    method: str
    path: str
    headers: list[tuple[str, str]]


def _pki(tmp: Path, names: list[str]) -> tuple[Path, Path, Path]:
    """A CA and a leaf for ``names``; returns (ca.pem, leaf.pem, leaf.key)."""

    def key() -> ec.EllipticCurvePrivateKey:
        return ec.generate_private_key(ec.SECP256R1())

    now = datetime.now(UTC)
    ca_key, leaf_key = key(), key()
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test ca")])
    ca_ski = x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key())
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(False, False, False, False, False, True, True, False, False),
            critical=True,
        )
        .add_extension(ca_ski, critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    leaf = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])]))
        .issuer_name(ca_name)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=2))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski), False
        )
        .add_extension(x509.ExtendedKeyUsage([x509.OID_SERVER_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    tag = uuid.uuid4().hex[:6]
    paths = tmp / f"ca-{tag}.pem", tmp / f"leaf-{tag}.pem", tmp / f"leaf-{tag}.key"
    paths[0].write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    paths[1].write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    paths[2].write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return paths


class Net:
    """The HTTPS server, the proxy and what both saw."""

    def __init__(self, tmp: Path, names: list[str]) -> None:
        self.ca, cert, key = _pki(tmp, names)
        self.seen: list[Seen] = []
        self.connects: list[tuple[str, list[str]]] = []
        self.routes: dict[str, Reply] = {}
        net = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                net.seen.append(Seen("GET", self.path, list(self.headers.items())))
                reply = net.routes.get(self.path, Reply(404))
                if reply.hang:
                    time.sleep(5)
                    return
                self.send_response(reply.status)
                for k, v in reply.headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(reply.body)))
                self.end_headers()
                if reply.drip:
                    for b in reply.body:
                        self.wfile.write(bytes([b]))
                        self.wfile.flush()
                        time.sleep(reply.drip)
                else:
                    self.wfile.write(reply.body)

            do_POST = do_HEAD = do_GET  # noqa: N815 - recorded, then answered alike

        self.https = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(cert, key)
        self.https.socket = ctx.wrap_socket(self.https.socket, server_side=True)
        upstream = ("127.0.0.1", int(self.https.server_address[1]))

        class Proxy(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                head = b""
                while b"\r\n\r\n" not in head:
                    chunk = self.request.recv(4096)
                    if not chunk:
                        return
                    head += chunk
                lines = head.split(b"\r\n\r\n")[0].decode("latin-1").split("\r\n")
                method, target, _ = lines[0].split(" ", 2)
                net.connects.append((f"{method} {target}", lines[1:]))
                if method != "CONNECT":
                    self.request.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                    return
                up = socket.create_connection(upstream)
                self.request.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                socks = [self.request, up]
                try:
                    while True:
                        ready, _, _ = select.select(socks, [], [], 10)
                        if not ready:
                            return
                        for s in ready:
                            data = s.recv(65536)
                            if not data:
                                return
                            (up if s is self.request else self.request).sendall(data)
                except OSError:  # the client gave up (refused certificate, timeout)
                    return
                finally:
                    up.close()

        class ProxyServer(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.https.daemon_threads = True
        self.proxy = ProxyServer(("127.0.0.1", 0), Proxy)
        for srv in (self.https, self.proxy):
            threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()

    def close(self) -> None:
        for srv in (self.https, self.proxy):
            srv.shutdown()
            srv.server_close()

    def serve(self, files: Files, **feed_reply: Any) -> None:
        self.routes["/v1/feed.json"] = Reply(body=files.feed, **feed_reply)
        self.routes["/v1/feed.json.minisig"] = Reply(body=files.signature)

    def header(self, n: int, name: str) -> list[str]:
        return [v for k, v in self.seen[n].headers if k.lower() == name.lower()]


def _env(monkeypatch: pytest.MonkeyPatch, net: Net, ca: Path | None = None) -> None:
    proxy = f"http://127.0.0.1:{net.proxy.server_address[1]}"
    for name in ("HTTPS_PROXY", "https_proxy"):
        monkeypatch.setenv(name, proxy)
    for name in ("NO_PROXY", "no_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SSL_CERT_FILE", str(ca or net.ca))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)


@pytest.fixture
def net(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Net]:
    n = Net(tmp_path, [HOST])
    _env(monkeypatch, n)
    try:
        yield n
    finally:
        n.close()


GOOD = signed(doc(5))


# --- 1. What leaves the process (ADR 075 §7) ----------------------------------------


def test_control_download_through_proxy_and_tls(net: Net) -> None:
    net.serve(GOOD)
    got = fetch.download("0.12.0", "addon", count=True)
    assert (got.feed, got.signature) == (GOOD.feed, GOOD.signature)
    assert [s.path for s in net.seen] == ["/v1/feed.json", "/v1/feed.json.minisig"]


@pytest.mark.parametrize("count", [True, False])
def test_request_carries_only_version_edition_and_count(net: Net, count: bool) -> None:
    net.serve(GOOD)
    fetch.download("0.12.0-rc.1", "compose", count=count)
    for n, seen in enumerate(net.seen):
        names = {k.lower() for k, _ in seen.headers}
        allowed = ALLOWED_HEADERS | ({"x-xomtra-count"} if count and n == 0 else set())
        assert names <= allowed, names - allowed
        assert "?" not in seen.path
        assert "#" not in seen.path
        assert net.header(n, "Host") == [HOST]
        (ua,) = net.header(n, "User-Agent")
        assert SERVER_UA.fullmatch(ua)
        assert ua == "xomtra/0.12.0-rc.1 (compose)"
        everything = seen.path + "".join(k + v for k, v in seen.headers)
        assert not re.search(r"[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}", everything)
    assert net.header(0, "X-Xomtra-Count") == (["1"] if count else [])
    assert net.header(1, "X-Xomtra-Count") == []  # never on the signature


def test_count_disabled_never_sends_the_mark_over_days(net: Net) -> None:
    net.serve(GOOD)
    store = MemoryStore()
    state = State(first_due=NOW - timedelta(days=1))
    for day in range(5):
        for hour in (1, 9, 20):
            now = NOW.replace(hour=hour) + timedelta(days=day)
            news.attempt(
                store,
                state,
                now,
                version="0.12.0",
                edition="addon",
                count_enabled=False,
                keys=KEYS,
            )
    assert net.seen
    assert all(not net.header(n, "X-Xomtra-Count") for n in range(len(net.seen)))


def test_server_state_is_never_sent_back(net: Net) -> None:
    headers = {"Set-Cookie": "sid=abc; Path=/", "ETag": '"v1-abc"', "Last-Modified": "x"}
    net.routes["/v1/feed.json"] = Reply(body=GOOD.feed, headers=headers)
    net.routes["/v1/feed.json.minisig"] = Reply(body=GOOD.signature, headers=headers)
    fetch.download("0.12.0", "addon", count=False)
    fetch.download("0.12.0", "addon", count=False)
    for seen in net.seen:
        names = {k.lower() for k, _ in seen.headers}
        assert not names & {"cookie", "if-none-match", "if-modified-since", "authorization"}


def test_proxy_sees_only_the_fixed_host(net: Net) -> None:
    net.serve(GOOD)
    fetch.download("0.12.0", "addon", count=True)
    assert {c for c, _ in net.connects} == {f"CONNECT {HOST}:443"}
    for _, lines in net.connects:  # nothing of the request goes to the proxy in clear
        assert not any(re.match(r"(user-agent|x-xomtra)", h, re.I) for h in lines)


@pytest.mark.parametrize(
    "version",
    [
        "0.12.0\n",
        "0.12.0\r\nX-Id: 1",
        "0.12.0 (addon) id=1",
        "0.12",
        "v0.12.0",
        "0.12.0+abc",
    ],
)
def test_user_agent_refuses_anything_but_version(version: str) -> None:
    with pytest.raises(ValueError, match="not allowed"):
        fetch.user_agent(version, "addon")


@pytest.mark.parametrize("edition", ["Addon", "addon ", "addon\n", "", "compose-lite", "hass"])
def test_user_agent_refuses_unknown_edition(edition: str) -> None:
    with pytest.raises(ValueError, match="not allowed"):
        fetch.user_agent("0.12.0", edition)


def test_trailing_newline_version_never_reaches_the_wire(net: Net) -> None:
    net.serve(GOOD)
    with pytest.raises((ValueError, fetch.FetchError)):
        fetch.download("0.12.0\n", "addon", count=True)
    assert net.seen == []


def test_importing_the_channel_sends_nothing() -> None:
    """A fresh interpreter: importing every module of the channel opens no connection."""
    code = (
        "import socket\n"
        "def no(*a, **k): raise SystemExit('connection attempted')\n"
        "socket.socket.connect = no\n"
        "socket.create_connection = no\n"
        "socket.getaddrinfo = no\n"
        "import hacore.news, hacore.news.fetch, hacore.news.schedule, hacore.news.store\n"
        "import hacore.news.keys\n"
        "hacore.news.keys.pinned()\n"
    )
    done = subprocess.run(  # noqa: S603 - fixed code, this interpreter
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False
    )
    assert done.returncode == 0, done.stderr


# --- 2. Redirects, TLS, size and time (ADR 075 §3, §9) ------------------------------


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize(
    "location",
    ["https://evil.example/v1/feed.json", "http://news.xomtra.com/v1/feed.json", "/v1/other.json"],
)
def test_redirect_is_not_followed(net: Net, status: int, location: str) -> None:
    net.routes["/v1/feed.json"] = Reply(status, headers={"Location": location})
    net.routes["/v1/other.json"] = Reply(body=GOOD.feed)
    with pytest.raises(fetch.FetchError) as exc:
        fetch.download("0.12.0", "addon", count=False)
    assert exc.value.responded
    assert [s.path for s in net.seen] == ["/v1/feed.json"]
    assert {c for c, _ in net.connects} == {f"CONNECT {HOST}:443"}


def test_redirect_of_the_signature_is_not_followed(net: Net) -> None:
    net.routes["/v1/feed.json"] = Reply(body=GOOD.feed)
    net.routes["/v1/feed.json.minisig"] = Reply(302, headers={"Location": "/v1/feed.json"})
    with pytest.raises(fetch.FetchError):
        fetch.download("0.12.0", "addon", count=False)
    assert [s.path for s in net.seen] == ["/v1/feed.json", "/v1/feed.json.minisig"]


@pytest.mark.parametrize("status", [201, 203, 204, 206, 304, 404, 429, 500, 503])
def test_status_other_than_200_is_a_failure(net: Net, status: int) -> None:
    net.routes["/v1/feed.json"] = Reply(status, body=GOOD.feed if status != 204 else b"")
    net.routes["/v1/feed.json.minisig"] = Reply(body=GOOD.signature)
    with pytest.raises(fetch.FetchError) as exc:
        fetch.download("0.12.0", "addon", count=False)
    assert exc.value.responded


def test_certificate_for_another_host_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = Net(tmp_path, ["evil.example"])
    _env(monkeypatch, other)
    other.serve(GOOD)
    try:
        with pytest.raises(fetch.FetchError) as exc:
            fetch.download("0.12.0", "addon", count=True)
        assert not exc.value.responded
        assert other.seen == []  # no request went through
    finally:
        other.close()


def test_certificate_of_an_untrusted_ca_is_refused(
    net: Net, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    foreign_ca, _, _ = _pki(tmp_path, [HOST])
    _env(monkeypatch, net, ca=foreign_ca)
    net.serve(GOOD)
    with pytest.raises(fetch.FetchError) as exc:
        fetch.download("0.12.0", "addon", count=True)
    assert not exc.value.responded
    assert net.seen == []


def test_certificate_check_does_not_depend_on_the_environment(
    net: Net, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Variables that turn checks off elsewhere must not here (ADR 075 §3: cannot be off)."""
    foreign_ca, _, _ = _pki(tmp_path, [HOST])
    _env(monkeypatch, net, ca=foreign_ca)
    for name, value in [
        ("PYTHONHTTPSVERIFY", "0"),
        ("CURL_CA_BUNDLE", ""),
        ("REQUESTS_CA_BUNDLE", str(net.ca)),
    ]:
        monkeypatch.setenv(name, value)
    net.serve(GOOD)
    with pytest.raises(fetch.FetchError):
        fetch.download("0.12.0", "addon", count=False)


@pytest.mark.parametrize(
    ("path", "limit"),
    [("/v1/feed.json", MAX_FEED_BYTES), ("/v1/feed.json.minisig", MAX_SIGNATURE_BYTES)],
)
def test_response_over_the_cap_is_refused(net: Net, path: str, limit: int) -> None:
    net.serve(GOOD)
    net.routes[path] = Reply(body=b"x" * (limit + 1))
    with pytest.raises(fetch.FetchError, match="too large"):
        fetch.download("0.12.0", "addon", count=False)


def test_response_at_the_cap_is_read(net: Net) -> None:
    net.serve(Files(b"x" * MAX_FEED_BYTES, b"s" * MAX_SIGNATURE_BYTES))
    got = fetch.download("0.12.0", "addon", count=False)
    assert len(got.feed) == MAX_FEED_BYTES
    assert len(got.signature) == MAX_SIGNATURE_BYTES


def test_silent_server_times_out(net: Net, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fetch, "TIMEOUT_SECONDS", 1)
    net.routes["/v1/feed.json"] = Reply(hang=True)
    start = time.monotonic()
    with pytest.raises(fetch.FetchError) as exc:
        fetch.download("0.12.0", "addon", count=True)
    assert time.monotonic() - start < 3
    assert not exc.value.responded  # no status line: the mark goes again


def test_dripping_server_is_cut_off(net: Net, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fetch, "TIMEOUT_SECONDS", 1)
    net.serve(Files(b"x" * 10, GOOD.signature), drip=0.4)  # 4 s in all, 0.4 s per byte
    start = time.monotonic()
    with pytest.raises(fetch.FetchError):
        fetch.download("0.12.0", "addon", count=False)
    assert time.monotonic() - start < 2.5


def test_plain_http_is_never_used() -> None:
    assert fetch.FEED_URL.startswith(f"https://{HOST}/")
    assert fetch.SIGNATURE_URL.startswith(f"https://{HOST}/")
    handlers = getattr(fetch.opener(), "handlers")  # noqa: B009
    assert not any(isinstance(h, urllib.request.HTTPCookieProcessor) for h in handlers)
    redirects = [h for h in handlers if isinstance(h, urllib.request.HTTPRedirectHandler)]
    assert redirects  # a refusing one replaces the default
    assert all(
        type(h).redirect_request is not urllib.request.HTTPRedirectHandler.redirect_request
        for h in redirects
    )


# --- 3. One attempt: verification, rollback, revocation (ADR 075 §3, §9) -------------


class MemoryStore:
    """The NewsStore protocol in memory, like PostgresNewsStore (load + save_attempt)."""

    def __init__(self) -> None:
        self.state: State | None = None
        self.trust = Trust()
        self.feed: Any = None
        self.results: list[str] = []

    def load(self, initial: State) -> tuple[State, Trust]:
        if self.state is None:
            self.state = initial
        return self.state, self.trust

    def save_attempt(
        self, state: State, now: datetime, result: str, feed: Any = None, **_: Any
    ) -> None:
        self.state = state
        self.results.append(result)
        if feed is not None:
            self.feed = feed
            self.trust = trust_after(self.trust, feed)


class FakeResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status, self._body = status, body

    def read(self, n: int = -1) -> bytes:
        return self._body if n < 0 else self._body[:n]

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *a: Any) -> None:
        pass


class FakeOpener:
    """Answers like news.xomtra.com would; records the requests."""

    def __init__(self, files: Files | None = None, fail: Exception | None = None) -> None:
        self.files, self.fail = files, fail
        self.requests: list[Any] = []

    def open(self, request: Any, timeout: float) -> FakeResponse:
        self.requests.append(request)
        if self.fail is not None:
            raise self.fail
        assert self.files is not None
        sig = request.full_url.endswith(".minisig")
        return FakeResponse(200, self.files.signature if sig else self.files.feed)

    def count_marks(self) -> int:
        return sum(1 for r in self.requests if r.get_header("X-xomtra-count") == "1")


def run(
    store: Any,
    files: Files | None = None,
    *,
    now: datetime = NOW,
    fail: Exception | None = None,
    count: bool = True,
) -> tuple[str, FakeOpener]:
    opener = FakeOpener(files, fail)
    _, result = news.attempt(
        store,
        State(first_due=NOW - timedelta(days=1)),
        now,
        version="0.12.0",
        edition="addon",
        count_enabled=count,
        keys=KEYS,
        open_=opener,  # type: ignore[arg-type]
    )
    return result, opener


def test_control_attempt_accepts_and_stores() -> None:
    store = MemoryStore()
    assert run(store, signed(doc(5)))[0] == "ok seq=5 key=k1"
    assert store.trust.max_seq == {"k1": 5}


@pytest.mark.parametrize(
    "files",
    [
        Files(json.dumps(doc(9)).encode(), signed(doc(5)).signature),  # other file
        Files(signed(doc(9)).feed + b" ", signed(doc(9)).signature),  # changed byte
        signed(doc(9), comment="xomtra-news-v1 seq=10"),  # comment not bound
        signed(doc(9), comment="xomtra-other-v1 seq=9"),  # other domain
        signed(doc(9), key=SecretKey("k1")),  # unpinned key
        Files(signed(doc(9)).feed, b""),  # no signature
    ],
    ids=["other-file", "changed-byte", "seq-mismatch", "domain", "unpinned", "empty-sig"],
)
def test_unverified_file_changes_nothing(files: Files) -> None:
    store = MemoryStore()
    run(store, signed(doc(5, title="Old")))
    before = (store.trust, store.feed)
    result, _ = run(store, files)
    assert result.startswith("refused:")
    assert (store.trust, store.feed) == before


@pytest.mark.parametrize("seq", [1, 4])
def test_downgrade_to_an_older_seq_is_refused(seq: int) -> None:
    store = MemoryStore()
    run(store, signed(doc(5, title="New")))
    result, _ = run(store, signed(doc(seq, title="Old")))
    assert result.startswith("refused:")
    assert store.feed.seq == 5
    assert store.feed.items[0].title["en"] == "New"


def test_replay_of_the_same_file_is_harmless_but_same_seq_other_bytes_is_refused() -> None:
    store = MemoryStore()
    run(store, signed(doc(5)))
    assert run(store, signed(doc(5)))[0].startswith("ok")
    assert run(store, signed(doc(5, title="Swapped")))[0].startswith("refused:")
    assert store.feed.items[0].title["en"] == "Hello"


def test_frozen_or_expired_file_is_refused() -> None:
    store = MemoryStore()
    run(store, signed(doc(5)))
    stale = doc(6, issued=iso(NOW - timedelta(days=10)), expires=iso(NOW - timedelta(seconds=1)))
    long = doc(7, issued=iso(NOW - timedelta(hours=1)), expires=iso(NOW + timedelta(days=15)))
    future = doc(8, issued=iso(NOW + timedelta(minutes=6)), expires=iso(NOW + timedelta(days=2)))
    for d in (stale, long, future):
        assert run(store, signed(d))[0].startswith("refused:")
    assert store.feed.seq == 5


def test_revocation_of_k1_holds_for_any_later_k1_file() -> None:
    store = MemoryStore()
    run(store, signed(doc(5)))
    assert run(store, signed(doc(1, revoked_keys=["k1"]), key=K2))[0].startswith("ok")
    for seq in (6, 10**6):
        assert run(store, signed(doc(seq, title="Attacker")))[0].startswith("refused:")
    assert store.feed.key_name == "k2"


@pytest.mark.parametrize(
    ("key", "revoked"), [(K1, ["k2"]), (K1, ["k1"]), (K2, ["k2"]), (K2, ["k1", "k2"])]
)
def test_only_k2_may_revoke_and_only_k1(key: SecretKey, revoked: list[str]) -> None:
    store = MemoryStore()
    assert run(store, signed(doc(3, revoked_keys=revoked), key=key))[0].startswith("refused:")
    assert store.trust.revoked == frozenset()


def test_duplicate_id_keeps_the_first_even_if_it_expired() -> None:
    d = doc(5)
    first = dict(
        d["items"][0],
        expires=iso(NOW - timedelta(minutes=1)),
        published=iso(NOW - timedelta(days=2)),
    )
    second = dict(d["items"][0], title={"en": "Swapped"})
    store = MemoryStore()
    run(store, signed(doc(5, items=[first, second])))
    assert store.feed.items == ()


def test_result_names_the_rule_never_the_content(caplog: pytest.LogCaptureFixture) -> None:
    store = MemoryStore()
    bad = [
        signed(doc(5, title=MARKER, type=MARKER)),
        signed(doc(5, title=MARKER), comment=f"xomtra-news-v1 seq=5 {MARKER}x"),
        Files(MARKER.encode(), signed(doc(5)).signature),
    ]
    for files in bad:
        run(store, files)
    run(store, None, fail=urllib.error.HTTPError(MARKER, 500, MARKER, None, None))  # type: ignore[arg-type]
    run(store, None, fail=OSError(MARKER))
    # Each attempt is stored first as "attempt started" (fail-closed, #162), then its result.
    assert [r for r in store.results if r != "attempt started"] == store.results[1::2]
    assert len(store.results[1::2]) == 5
    for result in store.results:
        assert MARKER not in result
        assert len(result) <= 80
    assert MARKER not in caplog.text


class ReadOnlyStore(MemoryStore):
    """Reads work, writes are refused (disk full, a lost grant on news.feed_state)."""

    def save_attempt(
        self, state: State, now: datetime, result: str, feed: Any = None, **_: Any
    ) -> None:
        raise RuntimeError("could not extend file: No space left on device")


def test_nothing_is_downloaded_when_the_state_cannot_be_stored() -> None:
    """Fail-closed (maintainer 2026-12-01, #162): no request and no count mark."""
    for _ in range(5):  # as after five restarts
        result, opener = run(ReadOnlyStore(), signed(doc(5)))
        assert result == "store failed"
        assert opener.requests == []


def test_the_attempt_is_stored_before_the_request() -> None:
    """A crash during the download leaves the count mark spent and a retry scheduled."""
    store = MemoryStore()
    opener = FakeOpener(signed(doc(5)))
    seen: list[tuple[str, int, State]] = []
    save = store.save_attempt

    def recording(state: State, now: datetime, result: str, feed: Any = None, **kw: Any) -> None:
        seen.append((result, len(opener.requests), state))  # requests made so far
        save(state, now, result, feed, **kw)

    store.save_attempt = recording  # type: ignore[method-assign]
    news.attempt(
        store,
        State(first_due=NOW - timedelta(days=1)),
        NOW,
        version="0.12.0",
        edition="addon",
        count_enabled=True,
        keys=KEYS,
        open_=opener,  # type: ignore[arg-type]
    )
    (first, before, claimed), (last, after, _) = seen
    assert (first, before) == ("attempt started", 0)  # stored before any request
    assert claimed.counted_day == NOW.date()
    assert claimed.retry_at is not None
    assert (last, after) == ("ok seq=5 key=k1", 2)


def test_unexpected_error_does_not_leave_the_attempt() -> None:
    store = MemoryStore()
    result, _ = run(store, None, fail=RuntimeError(MARKER))
    # The stored result names no content; the local log keeps the traceback of an
    # internal error on purpose (it is not the audit, ADR 075 §9 speaks of the audit).
    assert result == "refused: internal error"
    assert store.state is not None
    assert store.state.failures == 1


# --- 4. Count mark and schedule (ADR 075 §8, §9) -------------------------------------


def test_count_mark_once_a_day_once_answered() -> None:
    store = MemoryStore()
    _, o1 = run(store, None, fail=urllib.error.HTTPError("u", 503, "x", None, None))  # type: ignore[arg-type]
    _, o2 = run(store, signed(doc(5)), now=NOW + timedelta(hours=1))
    assert (o1.count_marks(), o2.count_marks()) == (1, 0)  # 503 had a status line
    _, o3 = run(store, signed(doc(6)), now=NOW + timedelta(days=1))
    assert o3.count_marks() == 1


def test_count_mark_repeats_while_nobody_answered() -> None:
    store = MemoryStore()
    for minutes in (0, 15, 75):
        _, o = run(store, None, now=NOW + timedelta(minutes=minutes), fail=OSError("down"))
        assert o.count_marks() == 1


@pytest.mark.parametrize("seed", range(40))
def test_no_attempt_before_first_due_and_window_kept(seed: int) -> None:
    import random

    rng = random.Random(seed)  # noqa: S311 - reproducible schedule
    start = datetime(2026, 12, 1, tzinfo=UTC) + timedelta(seconds=rng.uniform(0, 86400))
    state = schedule.first_state(start, rng)
    assert timedelta(hours=1) <= state.first_due - start <= timedelta(hours=24)
    now = start
    for _ in range(30):
        state, at = schedule.next_attempt(state, now, rng)
        assert at >= state.first_due
        assert at >= now - timedelta(seconds=1)
        now = at
        state = schedule.after_attempt(
            state, now, ok=rng.random() < 0.5, responded=True, marked=True
        )


@pytest.mark.parametrize("restart", [False, True])
def test_at_most_four_attempts_a_day_even_with_restarts(restart: bool) -> None:
    """Down all day: 1 + 3 retries a UTC day (ADR 075 §8), not a storm after restarts."""
    import random

    rng = random.Random(7)  # noqa: S311 - reproducible schedule
    state = State(first_due=datetime(2026, 11, 30, tzinfo=UTC))
    now = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    per_day: dict[date, int] = {}
    while now < datetime(2026, 12, 6, tzinfo=UTC):
        if restart:  # the slot lives only in memory
            state = replace(state, slot=None, slot_day=None)
        state, at = schedule.next_attempt(state, now, rng)
        if at.date() != now.date() and at > now:
            now = at
            continue
        now = max(now, at)
        per_day[now.date()] = per_day.get(now.date(), 0) + 1
        state = schedule.after_attempt(state, now, ok=False, responded=False, marked=True)
        now += timedelta(seconds=1)
    assert sorted(per_day) == [date(2026, 12, d) for d in range(1, 6)]  # every day tried
    assert max(per_day.values()) <= 4


@pytest.mark.parametrize("seed", range(20))
def test_daily_time_is_drawn_anew(seed: int) -> None:
    import random

    rng = random.Random(seed)  # noqa: S311 - reproducible schedule
    slots = set()
    state = State(first_due=datetime(2026, 11, 1, tzinfo=UTC))
    for day in range(5):
        now = datetime(2026, 12, 1 + day, 0, 0, tzinfo=UTC)
        state, at = schedule.next_attempt(state, now, rng)
        assert datetime.combine(now.date(), schedule.WINDOW_START, UTC) <= at
        assert at <= now.replace(hour=23, minute=30)
        slots.add(at.time().replace(microsecond=0))
    assert len(slots) == 5


# --- 5. Schema news: grants, idempotence, store (migration audit/0004) --------------

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
needs_pg = pytest.mark.skipif(not DSN, reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser)")
ROLES = {"audit_user": "neg_audit", "audit_admin_user": "neg_audit_admin", "ops_user": "neg_ops"}


@pytest.fixture
def pg() -> Iterator[tuple[Callable[[], Any], str]]:
    psycopg2 = pytest.importorskip("psycopg2")
    from hacore import migrations as mig

    assert DSN
    name = f"neg_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        for role in ROLES.values():
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if not cur.fetchone():
                cur.execute(f"CREATE ROLE {role}")
        cur.execute(f"CREATE DATABASE {name}")
        cur.execute(f"GRANT CREATE ON DATABASE {name} TO neg_ops")

    def connect() -> Any:
        return psycopg2.connect(DSN, dbname=name)

    with closing(connect()) as conn:
        mig.migrate(conn, mig.load("audit"), _params(name), _quote, version="test")
    try:
        yield connect, name
    finally:
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _params(db: str) -> Any:
    from hacore import migrations as mig

    return mig.Params({**ROLES, "audit_db": db}, {"audit_retention_days": 90})


def _rows(connect: Callable[[], Any], sql: str, args: tuple[Any, ...] = ()) -> list[Any]:
    with closing(connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(sql, args)
        return list(cur.fetchall()) if cur.description else []


def _grants(connect: Callable[[], Any]) -> list[Any]:
    return _rows(
        connect,
        "SELECT grantee, table_name, privilege_type FROM information_schema.role_table_grants "
        "WHERE table_schema = 'news' ORDER BY 1, 2, 3",
    )


@pytest.mark.postgres
@needs_pg
def test_no_role_but_the_admin_reaches_schema_news(pg: tuple[Any, str]) -> None:
    connect, _ = pg
    others = [ROLES["audit_user"], ROLES["ops_user"], "public"]
    for role in others:
        assert _rows(connect, "SELECT has_schema_privilege(%s, 'news', 'USAGE')", (role,)) == [
            (False,)
        ], role
    objects = _rows(
        connect,
        "SELECT c.oid::regclass::text FROM pg_class c JOIN pg_namespace n ON n.oid = "
        "c.relnamespace WHERE n.nspname = 'news'",
    )
    assert len(objects) >= 4
    for (obj,) in objects:
        for role in others:
            for priv in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES"):
                fn = "has_sequence_privilege" if obj.endswith("_seq") else "has_table_privilege"
                if fn == "has_sequence_privilege" and priv not in ("SELECT", "UPDATE"):
                    continue
                assert _rows(connect, f"SELECT {fn}(%s, %s, %s)", (role, obj, priv)) == [
                    (False,)
                ], (role, obj, priv)
    grantees = {g for g, _, _ in _grants(connect)}
    assert grantees <= {"postgres", ROLES["audit_admin_user"]}


@pytest.mark.postgres
@needs_pg
def test_admin_cannot_undo_a_revocation_or_rewrite_the_owner(pg: tuple[Any, str]) -> None:
    connect, _ = pg
    a = ROLES["audit_admin_user"]
    for table, priv in [
        ("news.revoked_key", "DELETE"),
        ("news.revoked_key", "UPDATE"),
        ("news.revoked_key", "TRUNCATE"),
        ("news.key_state", "DELETE"),
        ("news.key_state", "TRUNCATE"),
        ("news.feed_state", "DELETE"),
    ]:
        assert _rows(connect, "SELECT has_table_privilege(%s, %s, %s)", (a, table, priv)) == [
            (False,)
        ], (table, priv)
    assert _rows(connect, "SELECT has_schema_privilege(%s, 'news', 'CREATE')", (a,)) == [(False,)]


@pytest.mark.postgres
@needs_pg
def test_migration_is_idempotent(pg: tuple[Any, str]) -> None:
    from hacore import migrations as mig

    connect, db = pg
    before = _grants(connect)
    with closing(connect()) as conn:
        assert mig.migrate(conn, mig.load("audit"), _params(db), _quote, version="t") is not None
    (step,) = [m for m in mig.load("audit").migrations if m.label == "0004_news"]
    sql = _params(db).render(step.sql, _quote)
    for _ in range(2):  # the file itself, run again by hand, changes nothing either
        _rows(connect, sql)
    assert _grants(connect) == before


@pytest.mark.postgres
@needs_pg
@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("id", "a\n"),
        ("id", "A-1"),
        ("id", "x" * 65),
        ("severity", "urgent"),
        ("versions", "1" * 201),
    ],
)
def test_item_table_refuses_what_accept_refuses(
    pg: tuple[Any, str], column: str, value: str
) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    connect, _ = pg
    row = {"id": "ok-1", "severity": "info", "versions": ">=0.1.0"}
    row[column] = value
    with pytest.raises(psycopg2.errors.CheckViolation):
        _rows(
            connect,
            "INSERT INTO news.item (id, severity, editions, versions, published, expires, "
            "title, body_md) VALUES (%s, %s, '{addon}', %s, now(), now(), '{}', '{}')",
            (row["id"], row["severity"], row["versions"]),
        )


def _pg_attempt(connect: Callable[[], Any], files: Files, now: datetime = NOW) -> str:
    from hacore.news.store import PostgresNewsStore

    return run(PostgresNewsStore(connect), files, now=now)[0]


@pytest.mark.postgres
@needs_pg
def test_rollback_and_revocation_survive_a_restart(pg: tuple[Any, str]) -> None:
    connect, _ = pg
    assert _pg_attempt(connect, signed(doc(5))).startswith("ok")
    assert _pg_attempt(connect, signed(doc(1, revoked_keys=["k1"]), key=K2)).startswith("ok")
    # A new store object (a restart of the admin) still refuses k1 and old k2 files.
    assert _pg_attempt(connect, signed(doc(99))) == "refused: signed by a revoked key"
    assert _pg_attempt(connect, signed(doc(2, title="New"), key=K2)).startswith("ok")
    assert _pg_attempt(connect, signed(doc(1), key=K2)).startswith("refused:")
    assert _rows(connect, "SELECT key_name FROM news.revoked_key") == [("k1",)]
    assert _rows(connect, "SELECT title->>'en' FROM news.item") == [("New",)]


@pytest.mark.postgres
@needs_pg
def test_refused_file_leaves_items_and_trust(pg: tuple[Any, str]) -> None:
    connect, _ = pg
    _pg_attempt(connect, signed(doc(5)))
    before = (
        _rows(connect, "SELECT * FROM news.key_state"),
        _rows(connect, "SELECT id FROM news.item"),
    )
    assert _pg_attempt(connect, Files(signed(doc(6)).feed + b"\n", signed(doc(6)).signature)) == (
        "refused: signature does not match"
    )
    assert (
        _rows(connect, "SELECT * FROM news.key_state"),
        _rows(connect, "SELECT id FROM news.item"),
    ) == before
    assert _rows(connect, "SELECT last_result FROM news.feed_state") == [
        ("refused: signature does not match",)
    ]


@pytest.mark.postgres
@needs_pg
def test_count_mark_survives_a_restart(pg: tuple[Any, str]) -> None:
    from hacore.news.store import PostgresNewsStore

    connect, _ = pg
    _, o1 = run(PostgresNewsStore(connect), signed(doc(5)))
    _, o2 = run(PostgresNewsStore(connect), signed(doc(5)), now=NOW + timedelta(hours=3))
    assert (o1.count_marks(), o2.count_marks()) == (1, 0)


def _stale_save(connect: Callable[[], Any], first: Files, stale: Files) -> None:
    """Two attempts that overlap (the daily one and a manual check): both load, the one
    with the newer file saves first, the other one after it."""
    from hacore.news.store import PostgresNewsStore

    a, b = PostgresNewsStore(connect), PostgresNewsStore(connect)
    initial = State(first_due=NOW - timedelta(days=1))
    sa, ta = a.load(initial)
    sb, tb = b.load(initial)
    fa = accept(first.feed, first.signature, KEYS, ta, NOW)
    fb = accept(stale.feed, stale.signature, KEYS, tb, NOW)
    a.save_attempt(sa, NOW, "ok", fa)
    # Refusing the late save is fine; storing it is not (checked in the database).
    with suppress(Exception):
        b.save_attempt(sb, NOW, "ok", fb)


@pytest.mark.postgres
@needs_pg
def test_overlapping_attempts_never_lower_the_seq(pg: tuple[Any, str]) -> None:
    connect, _ = pg
    _pg_attempt(connect, signed(doc(5)))
    _stale_save(connect, signed(doc(7, title="New")), signed(doc(6, title="Old")))
    assert _rows(connect, "SELECT max_seq FROM news.key_state WHERE key_name = 'k1'") == [(7,)]
    assert _rows(connect, "SELECT title->>'en' FROM news.item") == [("New",)]


@pytest.mark.postgres
@needs_pg
def test_overlapping_attempt_cannot_store_a_revoked_key_file(pg: tuple[Any, str]) -> None:
    connect, _ = pg
    _stale_save(
        connect, signed(doc(1, revoked_keys=["k1"]), key=K2), signed(doc(6, title="Attacker"))
    )
    assert _rows(connect, "SELECT key_name FROM news.feed_state") == [("k2",)]
    assert _rows(connect, "SELECT title->>'en' FROM news.item") != [("Attacker",)]


@pytest.mark.postgres
@needs_pg
def test_the_claim_of_postgres_refuses_a_changed_schedule(pg: tuple[Any, str]) -> None:
    """PostgresNewsStore.save_attempt(expected=...) itself: a schedule stored by another
    process since the load means StaleAttemptError and an unchanged row (#215 review)."""
    from hacore.news.store import PostgresNewsStore, StaleAttemptError

    connect, _ = pg
    store = PostgresNewsStore(connect)
    loaded, _ = store.load(State(first_due=NOW - timedelta(days=1)))
    other = State(first_due=loaded.first_due, done_day=NOW.date())  # another process finished
    store.save_attempt(other, NOW, "ok seq=5 key=k1")
    claim = State(first_due=loaded.first_due, failures=1, failure_day=NOW.date())
    with pytest.raises(StaleAttemptError):
        store.save_attempt(claim, NOW, "attempt started", expected=loaded)
    assert store.load(loaded)[0] == other
    # with the current schedule as expected the claim is stored
    store.save_attempt(claim, NOW, "attempt started", expected=other)
    assert store.load(loaded)[0] == claim
