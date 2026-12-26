"""Independent negative tests of the connector (#350), by another session than its code.

Everything runs over TLS against raw sockets, so no test needs a connector without TLS and
a server can break HTTP in any way. A strict xfail is an open finding: the marker goes with
the fix, the test stays as it is.
"""

import contextlib
import inspect
import json
import random
import re
import socket
import ssl
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path
from typing import Any, ClassVar

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import NameOID

from spike.common.contract import Column, ContractError, Dataset, Sensitivity, Type
from spike.common.source import Pull, SourceError
from spike.commvault.client import Limits, ReportApi
from spike.synth.tests.signing import approve

TOKEN = "token-that-must-stay-here"
SERVER_TEXT = "text-of-the-server"
REPORT, DATA = "11111111-2222-3333-4444-555555555555", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
OTHER_REPORT, OTHER_DATA = REPORT.replace("1", "9"), DATA.replace("a", "9")
QUICK = Limits(seconds=5, wait=0.0, tries=1)


def known(name: str, kind: Type, required: bool = True) -> Column:
    return Column(name, kind, Sensitivity.NONE, required, confirmed=True, purpose="test")


THINGS = Dataset(
    "things",
    "things_report",
    "id",
    (
        known("id", Type.INTEGER),
        known("label", Type.TEXT),
        known("size", Type.NUMBER, required=False),
        Column("password", Type.TEXT, Sensitivity.SECRET_ADJACENT),
    ),
)
ROWS: list[dict[str, Any]] = [{"id": n, "label": f"thing {n}", "size": n / 2} for n in range(1, 7)]
COLUMNS = [{"name": name} for name in ("id", "label", "size")]

Script = Callable[[ssl.SSLSocket, str], None]


def certificate(folder: Path, name: str, start: int = -1) -> tuple[Path, ssl.SSLContext]:
    """A self-signed certificate for 127.0.0.1, valid for two days from day ``start``."""
    key = ec.generate_private_key(ec.SECP256R1())
    owner = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"{name}.example.org")])
    first = datetime.now(UTC) + timedelta(days=start)
    address = x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))])
    key_id = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    issuer_id = x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(key_id)
    signed = (
        x509.CertificateBuilder(owner, owner, key.public_key(), x509.random_serial_number())
        .not_valid_before(first)
        .not_valid_after(first + timedelta(days=2))
        .add_extension(address, critical=False)
        .add_extension(key_id, critical=False)
        .add_extension(issuer_id, critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert, both = folder / f"{name}.pem", folder / f"{name}-key.pem"
    cert.write_bytes(signed.public_bytes(Encoding.PEM))
    secret = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    both.write_bytes(secret + cert.read_bytes())
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(both)
    return cert, context


@pytest.fixture(scope="module")
def tls(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, ssl.SSLContext]:
    return certificate(tmp_path_factory.mktemp("tls"), "backup")


@contextlib.contextmanager
def listen(handle: Callable[[socket.socket], None]) -> Iterator[int]:
    """Every connection to the port goes to ``handle`` in a thread of its own."""
    listener = socket.create_server(("127.0.0.1", 0))

    def one(connection: socket.socket) -> None:
        # The client may go away early, which is what most tests want.
        with connection, contextlib.suppress(OSError):
            handle(connection)

    def run() -> None:
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            connection.settimeout(10)
            threading.Thread(target=one, args=(connection,), daemon=True).start()

    threading.Thread(target=run, daemon=True).start()
    try:
        yield listener.getsockname()[1]
    finally:
        listener.shutdown(socket.SHUT_RDWR)
        listener.close()


@contextlib.contextmanager
def serve(context: ssl.SSLContext, script: Script) -> Iterator[tuple[str, list[str]]]:
    """An HTTPS server that answers with ``script``: (its address, the raw requests)."""
    requests: list[str] = []

    def handle(plain: socket.socket) -> None:
        with context.wrap_socket(plain, server_side=True) as connection:
            data = b""
            while b"\r\n\r\n" not in data:
                more = connection.recv(65536)
                if not more:
                    return
                data += more
            requests.append(data.decode("latin-1"))
            script(connection, requests[-1].split(" ")[1])

    with listen(handle) as port:
        yield f"https://127.0.0.1:{port}", requests


def reply(body: Any, status: str = "200 OK", headers: str = "") -> bytes:
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    head = f"HTTP/1.1 {status}\r\n{headers}Content-Length: {len(data)}\r\n\r\n"
    return head.encode("latin-1") + data


SQL = "SELECT 1"
APPROVED = approve({THINGS.report: SQL})


def listing(*names: Any, guids: tuple[Any, ...] = (REPORT, OTHER_REPORT)) -> dict[str, Any]:
    """The list of reports as the server gives it."""
    listed = [{"reportName": n, "guid": g} for n, g in zip(names or [THINGS.report], guids)]  # noqa: B905
    return {"reports": listed, "userHistory": []}


def definition(report: str = REPORT) -> dict[str, Any]:
    return {
        "guid": report,
        "report": {"customReportName": THINGS.report},
        "pages": [
            {
                "dataSets": {
                    "dataSet": [
                        {
                            "guid": DATA,
                            "dataSet": {"dataSetGuid": DATA},
                            "GetOperation": {"sqlText": SQL},
                        }
                    ]
                }
            }
        ],
    }


def number(target: str, name: str) -> int:
    found = re.search(rf"[?&]{name}=(\d+)", target)
    assert found
    return int(found[1])


def page(target: str, rows: list[dict[str, Any]], **more: Any) -> dict[str, Any]:
    offset = number(target, "offset")
    part = rows[offset : offset + number(target, "limit")]
    whole = {"cacheId": "one", "columns": COLUMNS, "totalRecordCount": len(rows), "records": part}
    return whole | more


def good(target: str) -> Any:
    if target.endswith("/reports"):
        return listing()
    return page(target, ROWS) if "/data?" in target else definition(target.rsplit("/", 1)[1])


def data_only(answer: Script) -> Script:
    """A good server until the rows are asked for."""

    def script(connection: ssl.SSLSocket, target: str) -> None:
        if "/data?" in target:
            answer(connection, target)
        else:
            connection.sendall(reply(good(target)))

    return script


def client(url: str, tls: tuple[Path, ssl.SSLContext], limits: Limits = QUICK) -> ReportApi:
    return ReportApi(url, TOKEN, APPROVED, ca_file=tls[0], limits=limits)


# ---- the token -----------------------------------------------------------------------------


def test_nothing_but_the_expected_requests_leaves_the_connector(
    tls: tuple[Path, ssl.SSLContext],
) -> None:
    with serve(tls[1], lambda c, t: c.sendall(reply(good(t)))) as (url, requests):
        pull = client(url + "/base/", tls, Limits(seconds=5, page_rows=4)).pull(THINGS)
    assert pull == Pull(ROWS, [])
    lines = [request.split("\r\n")[0] for request in requests]
    query = "format=object&orderby=id&offset={}&limit=4"
    look_up = ["GET /base/reports HTTP/1.1", f"GET /base/reports/{REPORT} HTTP/1.1"]
    assert lines == [
        *look_up,
        f"GET /base/datasets/{DATA}/data?{query.format(0)} HTTP/1.1",
        f"GET /base/datasets/{DATA}/data?{query.format(2)} HTTP/1.1",
        *look_up,  # still the same report
    ]
    for request in requests:
        head, body = request.split("\r\n\r\n")
        headers = dict(line.split(": ") for line in head.split("\r\n")[1:])
        assert set(headers) == {"Host", "Accept-Encoding", "Authtoken", "Accept"}
        assert headers["Authtoken"] == TOKEN
        assert request.count(TOKEN) == 1
        assert body == ""


STATUSES = [201, 204, 206, 300, 303, 304, 305, 400, 401, 403, 404, 407, 418, 429, 500, 503, 599]


@pytest.mark.parametrize("status", STATUSES)
def test_an_error_repeats_neither_the_token_nor_the_server(
    tls: tuple[Path, ssl.SSLContext], status: int
) -> None:
    """The server sends the token back in every place it has."""

    def script(connection: ssl.SSLSocket, target: str) -> None:
        echo = f"Location: {target}?{TOKEN}\r\nX-{SERVER_TEXT}: {TOKEN}\r\n"
        connection.sendall(reply({SERVER_TEXT: TOKEN}, f"{status} {SERVER_TEXT} {TOKEN}", echo))

    with serve(tls[1], script) as (url, requests):
        with pytest.raises(SourceError) as err:
            client(url, tls).pull(THINGS)
        assert len(requests) == 1
    text = "".join(traceback.format_exception(err.value))
    assert str(status) in str(err.value)
    for secret in (TOKEN, SERVER_TEXT, url, "127.0.0.1"):
        assert secret not in text


def test_a_server_without_tls_never_sees_the_token() -> None:
    seen = bytearray()

    def plain(connection: socket.socket) -> None:
        seen.extend(connection.recv(65536))
        connection.sendall(reply(listing()))

    with listen(plain) as port, pytest.raises(SourceError):
        ReportApi(f"https://127.0.0.1:{port}", TOKEN, APPROVED, limits=QUICK).pull(THINGS)
    assert seen[:1] == b"\x16"  # the start of a TLS handshake
    assert TOKEN.encode() not in seen


@pytest.mark.parametrize("variable", ["SSL_CERT_FILE", "PYTHONHTTPSVERIFY", "REQUESTS_CA_BUNDLE"])
def test_the_environment_cannot_widen_a_given_certificate(
    tls: tuple[Path, ssl.SSLContext],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variable: str,
) -> None:
    other = certificate(tmp_path, "other")
    monkeypatch.setenv(variable, "0" if variable == "PYTHONHTTPSVERIFY" else str(other[0]))
    with serve(other[1], lambda c, t: c.sendall(reply(good(t)))) as (url, requests):
        with pytest.raises(SourceError, match="not trusted"):
            client(url, tls).pull(THINGS)
        assert requests == []


@pytest.mark.parametrize("start", [-9, 7])
def test_a_certificate_out_of_its_time_is_refused_even_when_given(
    tmp_path: Path, start: int
) -> None:
    old = certificate(tmp_path, "old", start)
    with serve(old[1], lambda c, t: c.sendall(reply(good(t)))) as (url, requests):
        with pytest.raises(SourceError, match="not trusted"):
            client(url, old).pull(THINGS)
        assert requests == []


@pytest.mark.parametrize(
    "url",
    [
        "HTTP://127.0.0.1/api",
        "\thttp://127.0.0.1/api",
        "ht\ntp://127.0.0.1/api",
        "//127.0.0.1/api",
        "httpss://127.0.0.1/api",
        "https:/127.0.0.1/api",
        "https:127.0.0.1",
        "",
    ],
)
def test_no_spelling_of_an_address_turns_tls_off(url: str) -> None:
    with pytest.raises(ValueError, match="address of the backup server"):
        ReportApi(url, TOKEN, APPROVED)


def test_the_connector_offers_no_option_about_tls() -> None:
    options = list(inspect.signature(ReportApi).parameters)
    assert options == ["base_url", "token", "approved", "ca_file", "limits", "sleep"]


@pytest.mark.parametrize("way", ["subclass", "instance"])
def test_the_connector_has_no_way_to_send_the_token_in_the_clear(way: str) -> None:
    seen = bytearray()

    def plain(connection: socket.socket) -> None:
        seen.extend(connection.recv(65536))

    with listen(plain) as port:
        try:
            if way == "subclass":
                kind = type("Plain", (ReportApi,), {"_scheme": "http"})
                api = kind(f"http://127.0.0.1:{port}", TOKEN, APPROVED, limits=QUICK)
            else:
                api = ReportApi(f"https://127.0.0.1:{port}", TOKEN, APPROVED, limits=QUICK)
                vars(api)["_tls"] = None
            api.pull(THINGS)
        except (ValueError, SourceError):
            pass
    assert TOKEN.encode() not in seen


def test_a_connection_that_is_hung_up_never_goes_on_in_the_clear(
    tls: tuple[Path, ssl.SSLContext],
) -> None:
    """``SSLSocket.shutdown`` drops the TLS first: a write next to it would be plain text."""

    class Watched(ssl.SSLSocket):
        dropped: ClassVar[list[bool]] = []

        def shutdown(self, how: int) -> None:
            self.dropped.append(True)
            super().shutdown(how)

    api = ReportApi("https://127.0.0.1:1", TOKEN, APPROVED, ca_file=tls[0], limits=QUICK)
    api._tls.sslsocket_class = Watched
    stop = threading.Event()

    def wait(_connection: ssl.SSLSocket, _target: str) -> None:
        stop.wait(5)

    with serve(tls[1], wait) as (url, requests):
        api._port = int(url.rsplit(":", 1)[1])
        api._limits = Limits(seconds=0.3, tries=1)
        with pytest.raises(SourceError):
            api.pull(THINGS)
        stop.set()
    assert len(requests) == 1
    assert Watched.dropped == []


@pytest.mark.parametrize("what", ["token", "text"])
def test_an_error_carries_nothing_for_a_verbose_log(
    tls: tuple[Path, ssl.SSLContext], what: str
) -> None:
    """Loggers can print local variables, and the causes that ``from None`` only hides."""
    body = reply(SERVER_TEXT.encode(), "500 no" if what == "token" else "200 OK")
    script: Script = lambda c, _t: c.sendall(body)  # noqa: E731
    with serve(tls[1], script) as (url, _), pytest.raises(SourceError) as err:
        client(url, tls).pull(THINGS)
    if what == "token":
        # Only the frames of the connector: this test has the token itself.
        shown = traceback.TracebackException.from_exception(err.value, capture_locals=True)
        frames = [f for f in shown.stack if f.filename.endswith("client.py") and f.locals]
        assert frames
        assert TOKEN not in str([f.locals for f in frames])
    else:
        assert SERVER_TEXT not in str(vars(err.value.__context__ or err.value))


@pytest.mark.parametrize("where", ["path", "host"])
def test_an_address_that_cannot_be_sent_is_a_clear_error(
    tls: tuple[Path, ssl.SSLContext], where: str
) -> None:
    with serve(tls[1], lambda c, t: c.sendall(reply(good(t)))) as (url, _):
        address = url + "/\u00e1" if where == "path" else f"https://{'a' * 70}.example.org"
        with pytest.raises((ValueError, SourceError)) as err:
            client(address, tls).pull(THINGS)
    assert not isinstance(err.value, UnicodeError)


# ---- time and size -------------------------------------------------------------------------

CHUNKED = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"


@pytest.mark.parametrize(
    ("first", "again"),
    [
        pytest.param(b"HTTP/1.1 200 ", b"O", id="status"),
        pytest.param(b"HTTP/1.1 200 OK\r\nX-A: ", b"a", id="header"),
        pytest.param(b"", b"HTTP/1.1 100 Continue\r\n\r\n", id="continue"),
        pytest.param(CHUNKED + b"2;", b"a", id="chunk-extension"),
        pytest.param(CHUNKED + b"0\r\n", b"X: a\r\n", id="trailer"),
        pytest.param(CHUNKED, b"1\r\n \r\n", id="chunks"),
        pytest.param(b"HTTP/1.1 200 OK\r\n\r\n", b" ", id="body"),
    ],
)
def test_a_slow_answer_ends_in_time_wherever_it_is_slow(
    tls: tuple[Path, ssl.SSLContext], first: bytes, again: bytes
) -> None:
    stop = threading.Event()

    def drip(connection: ssl.SSLSocket, _target: str) -> None:
        connection.sendall(first)
        end = time.monotonic() + 4  # without this the connector would wait for ever
        while time.monotonic() < end and not stop.wait(0.05):
            connection.sendall(again)

    with serve(tls[1], drip) as (url, _):
        start = time.monotonic()
        with pytest.raises(SourceError):
            client(url, tls, Limits(seconds=0.5, tries=1)).pull(THINGS)
        took = time.monotonic() - start
        stop.set()
    assert took < 2.5


@pytest.mark.parametrize("framing", ["length", "chunked", "close"])
def test_an_endless_answer_stops_at_the_limit(
    tls: tuple[Path, ssl.SSLContext], framing: str
) -> None:
    sent = 0
    done = threading.Event()

    def flood(connection: ssl.SSLSocket, _target: str) -> None:
        nonlocal sent
        block = b" " * 0x10000
        head = {"length": b"Content-Length: 9999999999\r\n", "close": b""}
        chunked = framing == "chunked"
        first = CHUNKED if chunked else b"HTTP/1.1 200 OK\r\n" + head[framing] + b"\r\n"
        try:
            connection.sendall(first)
            while sent < 200_000_000:
                connection.sendall(b"10000\r\n" + block + b"\r\n" if chunked else block)
                sent += len(block)
        finally:
            done.set()

    with serve(tls[1], flood) as (url, _):
        with pytest.raises(SourceError, match="larger than allowed"):
            client(url, tls, Limits(seconds=20, tries=1, page_bytes=1_000_000)).pull(THINGS)
        assert done.wait(10)
    assert sent < 50_000_000  # the rest is what the sockets hold


def test_the_size_limit_is_exact(tls: tuple[Path, ssl.SSLContext]) -> None:
    body = json.dumps(page("?offset=0&limit=9", ROWS)).encode()
    size = max(len(body), len(json.dumps(definition())))
    assert size == len(body)
    with serve(tls[1], data_only(lambda c, _t: c.sendall(reply(body)))) as (url, _):
        limits = Limits(seconds=5, tries=1, page_bytes=size)
        assert client(url, tls, limits).pull(THINGS).rows == ROWS
        with pytest.raises(SourceError, match="larger than allowed"):
            client(url, tls, Limits(seconds=5, tries=1, page_bytes=size - 1)).pull(THINGS)


def test_a_whole_pull_has_a_size_and_a_time(tls: tuple[Path, ssl.SSLContext]) -> None:
    """Five answers of two rows each, none of them too large or too slow."""

    def script(connection: ssl.SSLSocket, target: str) -> None:
        time.sleep(0.2)
        connection.sendall(reply(page(target, ROWS)))

    size = len(json.dumps(page("?offset=0&limit=2", ROWS)))
    with serve(tls[1], data_only(script)) as (url, requests):
        assert client(url, tls, Limits(seconds=5, tries=1, page_rows=2)).pull(THINGS).rows == ROWS
        for limits in (
            Limits(seconds=5, tries=1, page_rows=2, pull_bytes=3 * size),
            Limits(seconds=5, tries=1, page_rows=2, pull_seconds=0.5),
        ):
            requests.clear()
            with pytest.raises(SourceError, match="pull"):
                client(url, tls, limits).pull(THINGS)
            assert len(requests) < 8


# ---- damaged answers -----------------------------------------------------------------------


@pytest.mark.parametrize("framing", ["length", "chunked", "close"])
def test_no_cut_of_an_answer_gives_fewer_rows(
    tls: tuple[Path, ssl.SSLContext], framing: str
) -> None:
    body = json.dumps(page("?offset=0&limit=9", ROWS)).encode()
    cuts = list(range(0, len(body), 13))

    def script(connection: ssl.SSLSocket, _target: str) -> None:
        cut = cuts.pop()
        part = body[:cut]
        if framing == "length":
            connection.sendall(reply(body)[: -(len(body) - cut)])
        elif framing == "chunked":
            connection.sendall(CHUNKED + b"%x\r\n" % len(body) + part)
        else:
            connection.sendall(b"HTTP/1.1 200 OK\r\n\r\n" + part)

    with serve(tls[1], data_only(script)) as (url, _):
        while cuts:
            with pytest.raises(SourceError):
                client(url, tls).pull(THINGS)


def test_an_answer_shorter_than_it_says_is_refused_even_if_it_is_json(
    tls: tuple[Path, ssl.SSLContext],
) -> None:
    def script(connection: ssl.SSLSocket, target: str) -> None:
        body = json.dumps(good(target)).encode()
        connection.sendall(reply(body + b" " * 9)[:-9])

    with serve(tls[1], data_only(script)) as (url, _), pytest.raises(SourceError):
        client(url, tls).pull(THINGS)


def test_no_number_of_json_is_accepted_that_json_does_not_have(
    tls: tuple[Path, ssl.SSLContext],
) -> None:
    """Also where nobody would read it: the answer as a whole is not JSON."""
    rows = [ROWS[0] | {"surprise": float("nan")}]

    def script(connection: ssl.SSLSocket, target: str) -> None:
        connection.sendall(reply(page(target, rows)))

    with serve(tls[1], data_only(script)) as (url, _), pytest.raises(SourceError, match="JSON"):
        client(url, tls).pull(THINGS)


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        SERVER_TEXT.encode() + b"\r\n",
        b"HTTP/1.1 " + SERVER_TEXT.encode() + b"\r\n\r\n",
        b"HTTP/1.1 abc OK\r\n\r\n",
        b"HTTP/1.1 99999 OK\r\n\r\n",
        b"HTTP/1.1 200 OK\r\n" + b"X: y\r\n" * 200 + b"\r\n[]",
        b"HTTP/1.1 200 OK\r\nX: " + b"y" * 70_000 + b"\r\n\r\n[]",
        b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\n\r\n[]",
        CHUNKED + b"zz\r\n[]\r\n0\r\n\r\n",
        CHUNKED + b"-5\r\n[]\r\n0\r\n\r\n",
        reply(b"\x1f\x8b\x08\x00", headers="Content-Encoding: gzip\r\n"),
        reply(b'[{"guid": ' + b"9" * 5000 + b"}]"),
        reply(b'{"a":' * 50_000),
        reply(b"[] []"),
        reply(b"[Infinity]"),
    ],
)
def test_broken_http_or_json_is_one_kind_of_error(
    tls: tuple[Path, ssl.SSLContext], raw: bytes
) -> None:
    script: Script = lambda c, _t: c.sendall(raw)  # noqa: E731
    with serve(tls[1], script) as (url, _), pytest.raises(SourceError) as err:
        client(url, tls).pull(THINGS)
    assert SERVER_TEXT not in str(err.value)


ODD: list[Any] = [
    None,
    True,
    0,
    -1,
    7,
    1.5,
    "",
    "x",
    [],
    {},
    [[]],
    [None],
    {"name": "id"},
    2**70,
    "\ud800",
]


def places(value: Any, path: tuple[Any, ...] = ()) -> Iterator[tuple[Any, ...]]:
    yield path
    if isinstance(value, dict | list):
        for key in value if isinstance(value, dict) else range(len(value)):
            yield from places(value[key], (*path, key))


def damage(value: Any, rng: random.Random) -> Any:
    """The answer with one place replaced, removed or doubled."""
    path = rng.choice(list(places(value)))
    if not path:
        return rng.choice(ODD)
    value = json.loads(json.dumps(value))
    inner = value
    for key in path[:-1]:
        inner = inner[key]
    how = rng.choice(["replace", "replace", "remove", "double"])
    if how == "remove":
        del inner[path[-1]]
    elif how == "double" and isinstance(inner, list):
        inner.append(inner[path[-1]])
    else:
        inner[path[-1]] = rng.choice(ODD)
    return value


@pytest.mark.parametrize("seed", range(12))
def test_random_damage_gives_an_error_or_rows_of_the_contract(
    tls: tuple[Path, ssl.SSLContext], seed: int
) -> None:
    rng = random.Random(seed)  # noqa: S311 (test data)
    victim, failed = "", list[str]()

    def script(connection: ssl.SSLSocket, target: str) -> None:
        kind = "list" if target.endswith("/reports") else "data" if "/data?" in target else "guid"
        body = good(target)
        connection.sendall(reply(damage(body, rng) if kind == victim else body))

    with serve(tls[1], script) as (url, _):
        for _ in range(25):
            victim = rng.choice(["list", "guid", "data", "data", "data"])
            try:
                pull = client(url, tls).pull(THINGS)
            except (SourceError, ContractError) as err:
                failed.append(str(err))
                continue
            ids = [row["id"] for row in pull.rows]
            assert len(set(ids)) == len(ids)
            for row in pull.rows:
                assert set(row) <= {"id", "label", "size"}
                assert type(row["id"]) is int
                assert type(row["label"]) is str
                assert type(row.get("size", 0)) in (int, float)
    assert failed
    assert TOKEN not in "".join(failed)


# ---- the pages -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"failures": {SERVER_TEXT: SERVER_TEXT}},
        {"totalRecordCount": 4},
        {"totalRecordCount": True},
        {"totalRecordCount": 6.0},
        {"totalRecordCount": -1},
        {"columns": [{"name": "id"}, {"name": "label"}]},
        {"columns": None},
        {"records": ROWS[:3]},
        {"records": ROWS[2:]},
        {"records": [{"id": 4, "label": 4}]},
        {"records": [{"id": 4}]},
        {"records": [SERVER_TEXT]},
        {"records": {"id": 4}},
    ],
)
def test_a_fault_of_a_later_page_drops_the_whole_pull(
    tls: tuple[Path, ssl.SSLContext], change: dict[str, Any]
) -> None:
    def script(connection: ssl.SSLSocket, target: str) -> None:
        late = number(target, "offset") > 0
        connection.sendall(reply(page(target, ROWS, **(change if late else {}))))

    limits, errors = Limits(seconds=5, tries=1, page_rows=3), (SourceError, ContractError)
    with serve(tls[1], data_only(script)) as (url, _), pytest.raises(errors) as err:
        client(url, tls, limits).pull(THINGS)
    assert SERVER_TEXT not in str(err.value)


@pytest.mark.parametrize(
    ("count", "rows"), [(True, 1), (1.0, 1), ("1", 1), (None, 0), (-1, 0), (0, 1), (2, 1)]
)
def test_a_count_that_is_none_is_not_a_short_report(
    tls: tuple[Path, ssl.SSLContext], count: Any, rows: int
) -> None:
    def script(connection: ssl.SSLSocket, target: str) -> None:
        connection.sendall(reply(page(target, ROWS[:rows], totalRecordCount=count)))

    with serve(tls[1], data_only(script)) as (url, requests):
        with pytest.raises(SourceError):
            client(url, tls, Limits(seconds=5, tries=1, pull_seconds=2)).pull(THINGS)
        assert len(requests) <= 4  # an empty page is not asked for again and again


def test_a_report_that_grows_between_the_pages_is_read_to_its_new_end(
    tls: tuple[Path, ssl.SSLContext],
) -> None:
    def script(connection: ssl.SSLSocket, target: str) -> None:
        connection.sendall(reply(page(target, ROWS if number(target, "offset") else ROWS[:5])))

    with serve(tls[1], data_only(script)) as (url, _):
        pull = client(url, tls, Limits(seconds=5, tries=1, page_rows=3)).pull(THINGS)
    assert pull.rows == ROWS


@pytest.mark.parametrize("lost", [0, 1, 3, 5])
def test_a_page_with_a_row_less_than_the_server_counts_is_refused(
    tls: tuple[Path, ssl.SSLContext], lost: int
) -> None:
    def script(connection: ssl.SSLSocket, target: str) -> None:
        body = page(target, ROWS)
        body["records"] = [r for r in body["records"] if r != ROWS[lost]]
        connection.sendall(reply(body))

    with serve(tls[1], data_only(script)) as (url, _), pytest.raises(SourceError, match="missing"):
        client(url, tls, Limits(seconds=5, tries=1, page_rows=3)).pull(THINGS)


def test_a_row_that_moves_between_the_pages_is_not_lost(
    tls: tuple[Path, ssl.SSLContext],
) -> None:
    """One row goes and another comes: the count stays, no key is there twice."""
    after = [*ROWS[1:], {"id": 7, "label": "thing 7", "size": 3.5}]

    def script(connection: ssl.SSLSocket, target: str) -> None:
        late = number(target, "offset") > 0
        rows, run = (after, "two") if late else (ROWS, "one")
        connection.sendall(reply(page(target, rows, cacheId=run)))

    with serve(tls[1], data_only(script)) as (url, _):
        try:
            pull = client(url, tls, Limits(seconds=5, tries=1, page_rows=3)).pull(THINGS)
        except SourceError:
            return
    assert pull.rows in (ROWS, after)


def test_a_row_that_is_there_twice_in_one_page_is_refused(
    tls: tuple[Path, ssl.SSLContext],
) -> None:
    text, asked = refused(tls, lambda t: page(t, [ROWS[0], *ROWS]) if "/data?" in t else good(t))
    assert text == "things: a key is there twice or not in its order"
    assert asked == 1


def test_the_limit_of_rows_is_for_all_pages_together(tls: tuple[Path, ssl.SSLContext]) -> None:
    """No page counts more than six rows, but one went and another came in between."""
    after = [*ROWS[1:], {"id": 7, "label": "thing 7", "size": 3.5}]

    def script(connection: ssl.SSLSocket, target: str) -> None:
        connection.sendall(reply(page(target, after if number(target, "offset") else ROWS)))

    limits = Limits(seconds=5, tries=1, page_rows=4, rows=7)
    with serve(tls[1], data_only(script)) as (url, _):
        assert client(url, tls, limits).pull(THINGS).rows == [*ROWS, after[-1]]
        with pytest.raises(SourceError, match="more rows than allowed"):
            client(url, tls, replace(limits, rows=6)).pull(THINGS)


def test_pages_without_a_cache_id_are_joined_by_their_rows_only(
    tls: tuple[Path, ssl.SSLContext],
) -> None:
    after = [*ROWS[1:], {"id": 7, "label": "thing 7", "size": 3.5}]

    def script(connection: ssl.SSLSocket, target: str) -> None:
        body = page(target, after if number(target, "offset") else ROWS)
        del body["cacheId"]
        connection.sendall(reply(body))

    with serve(tls[1], data_only(script)) as (url, _):
        try:
            pull = client(url, tls, Limits(seconds=5, tries=1, page_rows=3)).pull(THINGS)
        except SourceError:
            return
    assert pull.rows in (ROWS, after)


def test_a_secret_next_to_the_data_is_nowhere_in_the_result(
    tls: tuple[Path, ssl.SSLContext],
) -> None:
    rows = [row | {"password": SERVER_TEXT, "PASSWORD": SERVER_TEXT} for row in ROWS]
    names = [*COLUMNS, {"name": "password"}, {"name": SERVER_TEXT + "; drop"}]

    def script(connection: ssl.SSLSocket, target: str) -> None:
        connection.sendall(reply(page(target, rows, columns=names)))

    with serve(tls[1], data_only(script)) as (url, _):
        pull = client(url, tls).pull(THINGS)
    assert pull == Pull(ROWS, ["(invalid)", "PASSWORD"])
    assert SERVER_TEXT not in repr(pull)


@pytest.mark.parametrize("where", ["report", "dataset"])
@pytest.mark.parametrize(
    "value",
    [
        REPORT + "/../../users",
        REPORT + "\n",
        REPORT + "?x=1",
        REPORT.replace("1", "\uff11"),
        "{" + REPORT + "}",
        REPORT.replace("-", ""),
        {"guid": REPORT},
        True,
    ],
)
def test_no_other_path_comes_from_a_guid_of_the_server(
    tls: tuple[Path, ssl.SSLContext], where: str, value: Any
) -> None:
    sets = [{"guid": value, "dataSet": {"dataSetGuid": value}, "GetOperation": {"sqlText": SQL}}]

    def script(connection: ssl.SSLSocket, target: str) -> None:
        if target.endswith("/reports"):
            guid = value if where == "report" else REPORT
            connection.sendall(reply(listing(guids=(guid,))))
        else:
            connection.sendall(reply(pages(sets)))

    with serve(tls[1], script) as (url, requests):
        with pytest.raises(SourceError, match="other than a GUID"):
            client(url, tls).pull(THINGS)
        assert len(requests) == (1 if where == "report" else 2)


# ---- only approved reports (#359) ----------------------------------------------------------


OTHER_SQL = "SELECT text_of_the_server"


def item(sql: Any = SQL, dataset: str = DATA) -> dict[str, Any]:
    return {"guid": dataset, "dataSet": {"dataSetGuid": dataset}, "GetOperation": {"sqlText": sql}}


def pages(*items: list[Any]) -> dict[str, Any]:
    """A definition with one page for each list of datasets."""
    found = [{"dataSets": {"dataSet": sets}} for sets in items]
    return definition() | {"pages": found}


def refused(tls: tuple[Path, ssl.SSLContext], answer: Callable[[str], Any]) -> tuple[str, int]:
    """No row came: the error and how many times the server was asked for data."""
    with serve(tls[1], lambda c, t: c.sendall(reply(answer(t)))) as (url, requests):
        with pytest.raises(SourceError) as err:
            client(url, tls, Limits(seconds=5, tries=1, page_rows=4)).pull(THINGS)
        asked = sum("/data?" in request for request in requests)
    text = "".join(traceback.format_exception(err.value))
    for secret in (OTHER_SQL, DATA, OTHER_DATA, REPORT, TOKEN, url):
        assert secret not in text
    return str(err.value), asked


@pytest.mark.parametrize(
    "found",
    [
        pages([item(OTHER_SQL)]),
        pages([item(), item(OTHER_SQL, OTHER_DATA)]),
        pages([item(OTHER_SQL, OTHER_DATA), item()]),
        pages([item(), item()]),
        pages([item()], [item(OTHER_SQL, OTHER_DATA)]),
        pages([item(), {"guid": OTHER_DATA, "dataSet": {"dataSetGuid": OTHER_DATA}}]),
        pages([item(), None]),
        pages([{"guid": DATA, "dataSet": {"dataSetGuid": DATA}}]),
        pages([{"guid": DATA, "dataSet": {"dataSetGuid": DATA}, "sqlText": SQL}]),
        pages([{"guid": DATA, "dataSet": {"dataSetGuid": DATA}, "GetOperation": None}]),
        pages(
            [{"guid": DATA, "dataSet": {"dataSetGuid": DATA}, "GetOperation": [{"sqlText": SQL}]}]
        ),
        pages([{"guid": DATA, "dataSet": {"dataSetGuid": DATA}, "GetOperation": {"SqlText": SQL}}]),
        pages([{"GetOperation": {"sqlText": SQL}}]),
        pages([{"dataSet": {"dataSetGuid": DATA}, "GetOperation": {"sqlText": SQL}}]),
        pages([item([SQL])]),
        pages([item({"text": SQL})]),
        pages([item(None)]),
        pages([]),
        pages(),
        definition() | {"pages": [*pages([item()])["pages"], None]},
        definition() | {"pages": pages([item()])},
        definition() | {"pages": None},
        definition() | {"pages": [], "sqlText": SQL},
        [pages([item()])],
        None,
        SQL,
    ],
)
def test_no_data_is_asked_for_without_exactly_the_approved_sql(
    tls: tuple[Path, ssl.SSLContext], found: Any
) -> None:
    text, asked = refused(tls, lambda t: listing() if t.endswith("/reports") else found)
    assert re.fullmatch(
        r"things_report: (its SQL is not the approved one|\d datasets with SQL, expected one"
        r"|its definition is not complete)",
        text,
    )
    assert asked == 0


@pytest.mark.parametrize(
    "names",
    [
        [],
        ["things_report "],
        ["Things_report"],
        ["things_report\u200b"],
        ["\uff54hings_report"],
        [["things_report"]],
        [None],
        ["things_report", "things_report"],
    ],
)
def test_a_report_is_found_only_by_its_exact_name_and_only_once(
    tls: tuple[Path, ssl.SSLContext], names: list[Any]
) -> None:
    listed = listing(*names) if names else {"reports": []}
    text, asked = refused(tls, lambda t: listed if t.endswith("/reports") else good(t))
    count = 2 if len(names) == 2 else 0
    assert text == f"things_report: {count} reports with this name, expected one"
    assert asked == 0


@pytest.mark.parametrize("names", [[], ["things"], ["things_report_2"], ["Things_report"]])
def test_a_report_that_is_not_on_the_list_causes_no_request(
    tls: tuple[Path, ssl.SSLContext], names: list[str]
) -> None:
    approved = approve(dict.fromkeys(names, SQL))
    with serve(tls[1], lambda c, t: c.sendall(reply(good(t)))) as (url, requests):
        with pytest.raises(SourceError, match="not on the list of approved reports"):
            ReportApi(url, TOKEN, approved, ca_file=tls[0], limits=QUICK).pull(THINGS)
        assert requests == []


def test_the_approved_sql_of_another_report_is_refused(tls: tuple[Path, ssl.SSLContext]) -> None:
    """Both are approved, the server gives one under the name of the other."""
    approved = approve({THINGS.report: SQL, "other_report": OTHER_SQL})

    def script(connection: ssl.SSLSocket, target: str) -> None:
        body = good(target) if target.endswith("/reports") else pages([item(OTHER_SQL)])
        connection.sendall(reply(body))

    with serve(tls[1], script) as (url, requests):
        with pytest.raises(SourceError, match="not the approved one"):
            ReportApi(url, TOKEN, approved, ca_file=tls[0], limits=QUICK).pull(THINGS)
        assert len(requests) == 2


CHANGED: dict[str, tuple[Any, Any]] = {
    "other sql": (listing(), pages([item(OTHER_SQL)])),
    "other dataset": (listing(), pages([item(dataset=OTHER_DATA)])),
    "one more dataset": (listing(), pages([item(), item(OTHER_SQL, OTHER_DATA)])),
    "no sql": (listing(), pages([{"guid": DATA, "dataSet": {"dataSetGuid": DATA}}])),
    "gone": ({"reports": []}, pages([item()])),
    "one more report": (listing(THINGS.report, THINGS.report), pages([item()])),
    "no list": ({"errorMessage": SERVER_TEXT}, pages([item()])),
    "no definition": (listing(), {"errorMessage": SERVER_TEXT}),
}


@pytest.mark.parametrize("change", CHANGED)
@pytest.mark.parametrize("after", [1, 2])
def test_a_report_that_changes_while_it_is_read_gives_no_row(
    tls: tuple[Path, ssl.SSLContext], change: str, after: int
) -> None:
    """All pages are good; the change comes after the first or after the last one."""
    read: list[str] = []

    def answer(target: str) -> Any:
        if "/data?" in target:
            read.append(target)
        elif len(read) >= after:
            return CHANGED[change][0 if target.endswith("/reports") else 1]
        return good(target)

    _, asked = refused(tls, answer)
    assert asked == 2


def test_a_report_without_rows_is_compared_again_too(tls: tuple[Path, ssl.SSLContext]) -> None:
    """Or "nothing there" could be what another SQL says."""
    read: list[str] = []

    def answer(target: str) -> Any:
        if "/data?" in target:
            read.append(target)
            return page(target, [])
        return (
            pages([item(OTHER_SQL)]) if read and not target.endswith("/reports") else good(target)
        )

    text, asked = refused(tls, answer)
    assert text == "things_report: its SQL is not the approved one"
    assert asked == 1


@pytest.mark.parametrize("status", ["401 No", "404 No", "500 No", "503 No"])
def test_a_report_that_cannot_be_compared_again_gives_no_row(
    tls: tuple[Path, ssl.SSLContext], status: str
) -> None:
    read: list[str] = []

    def script(connection: ssl.SSLSocket, target: str) -> None:
        if "/data?" in target:
            read.append(target)
            connection.sendall(reply(good(target)))
        else:
            connection.sendall(reply({}, status) if read else reply(good(target)))

    with serve(tls[1], script) as (url, _), pytest.raises(SourceError, match=status[:3]):
        client(url, tls).pull(THINGS)
    assert len(read) == 1


@pytest.mark.parametrize("approved", [None, {}, {THINGS.report: SQL}, [THINGS.report], True])
def test_the_connector_takes_nothing_but_a_signed_list(approved: Any) -> None:
    with pytest.raises(TypeError, match="signed list"):
        ReportApi("https://127.0.0.1", TOKEN, approved)


def whole() -> dict[str, Any]:
    """A definition with the fields that decide what the SQL reads."""
    found = pages([item()])
    found["pages"][0]["dataSets"]["dataSet"][0] |= {
        "guid": DATA,
        "endpoint": "DATABASE",
        "databaseName": "synthetic",
        "dataSources": [{"connectionType": "LOCAL"}],
        "queryPlan": {"offline": False, "versions": []},
    }
    return found | {"guid": REPORT, "report": {"customReportName": THINGS.report}}


def changed(*path: str, to: Any) -> dict[str, Any]:
    """The whole definition with one other field in its dataset."""
    found = whole()
    place = found["pages"][0]["dataSets"]["dataSet"][0]
    for name in path[:-1]:
        place = place[name]
    place[path[-1]] = to
    return found


def test_a_whole_definition_is_read(tls: tuple[Path, ssl.SSLContext]) -> None:
    """So that what is refused below is refused for its change."""

    def script(connection: ssl.SSLSocket, target: str) -> None:
        connection.sendall(reply(whole() if target.endswith(REPORT) else good(target)))

    with serve(tls[1], script) as (url, _):
        assert client(url, tls).pull(THINGS) == Pull(ROWS, [])


@pytest.mark.parametrize(
    "after",
    [
        changed("databaseName", to="another"),
        changed("dataSources", to=[{"connectionType": "REMOTE"}]),
        changed("endpoint", to="HTTP"),
        changed("GetOperation", "parameters", to=[{"name": "x", "defaultValue": "1"}]),
        changed("queryPlan", "versions", to=[{"sqlText": OTHER_SQL}]),
        changed("something new", to=1),
        pages([item()]),
    ],
)
def test_no_other_part_of_the_dataset_changes_while_it_is_read(
    tls: tuple[Path, ssl.SSLContext], after: Any
) -> None:
    read: list[str] = []

    def answer(target: str) -> Any:
        if "/data?" in target:
            read.append(target)
        if target.endswith("/reports") or "/data?" in target:
            return good(target)
        return after if read else whole()

    text, asked = refused(tls, answer)
    assert text == "things: the report was replaced during the pull"
    assert asked == 2


def test_another_report_with_the_same_dataset_is_another_report(
    tls: tuple[Path, ssl.SSLContext],
) -> None:
    read: list[str] = []

    def answer(target: str) -> Any:
        if "/data?" in target:
            read.append(target)
        if target.endswith("/reports") and read:
            return listing(guids=(OTHER_REPORT,))
        return good(target)

    text, asked = refused(tls, answer)
    assert text == "things: the report was replaced during the pull"
    assert asked == 2


@pytest.mark.parametrize(
    ("found", "problem"),
    [
        (whole() | {"guid": OTHER_REPORT}, "definition of another report"),
        (whole() | {"guid": None}, "definition of another report"),
        (whole() | {"report": {"customReportName": "another"}}, "definition of another report"),
        (whole() | {"report": {"customReportName": None}}, "definition of another report"),
        (whole() | {"report": None}, "not complete"),
        (whole() | {"report": [THINGS.report]}, "not complete"),
        (changed("guid", to=OTHER_DATA), "two different ids"),
        (changed("guid", to=None), "two different ids"),
    ],
)
def test_a_definition_that_contradicts_itself_is_refused(
    tls: tuple[Path, ssl.SSLContext], found: Any, problem: str
) -> None:
    text, asked = refused(tls, lambda t: found if t.endswith(REPORT) else good(t))
    assert problem in text
    assert asked == 0
