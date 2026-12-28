"""The connector against the fake API, and against servers that misbehave."""

import contextlib
import http.client
import http.server
import json
import random
import re
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from spike.common.contract import ContractError
from spike.common.source import SourceError
from spike.commvault.client import Limits, ReportApi, TemporaryError
from spike.synth import Shape, make_commcell
from spike.synth.api import BASE, FakeApi, Trouble, made_up_sql, serve
from spike.synth.tests.contracts import ALL, CLIENTS, JOBS
from spike.synth.tests.signing import approve

TOKEN = "synthetic-token-never-in-an-error"
TABLES = make_commcell(Shape(clients=40, days=21))[0]
APPROVED = approve({d.report: made_up_sql(d.name) for d in ALL})
NO_REPORTS = b'{"reports": [], "userHistory": []}'
FAST = Limits(seconds=5, wait=0.0)


@pytest.fixture
def api() -> Iterator[FakeApi]:
    with serve(FakeApi(TABLES, TOKEN)) as running:
        yield running


class PlainApi(ReportApi):
    """The connector without TLS, for the servers of these tests: it has no such way itself."""

    def __init__(self, url: str, *args: Any, **more: Any) -> None:
        super().__init__(url.replace("http://127.0.0.1:", "https://127.0.0.1:"), *args, **more)

    def _connection(self) -> http.client.HTTPConnection:
        return http.client.HTTPConnection(self._host, self._port, timeout=self._limits.seconds)


def client(url: str, limits: Limits = FAST, **more: Any) -> ReportApi:
    kind = PlainApi if url.startswith("http://127.0.0.1:") else ReportApi
    return kind(url, TOKEN, APPROVED, limits=limits, **more)


Reply = Callable[[http.server.BaseHTTPRequestHandler], None]


@contextmanager
def server(reply: Reply, tls: ssl.SSLContext | None = None) -> Iterator[tuple[str, list[str]]]:
    """A server that answers every GET with ``reply``: (its address, the paths asked)."""
    asked: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked.append(self.path)
            reply(self)

        def log_message(self, *_args: Any) -> None:
            pass

    running = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    if tls:
        running.socket = tls.wrap_socket(running.socket, server_side=True)
    threading.Thread(target=running.serve_forever, args=(0.01,), daemon=True).start()
    try:
        yield f"{'https' if tls else 'http'}://127.0.0.1:{running.server_port}", asked
    finally:
        running.shutdown()
        running.server_close()


def send(handler: http.server.BaseHTTPRequestHandler, body: bytes, status: int = 200) -> None:
    handler.send_response(status)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def test_every_report_arrives_whole_and_as_it_was(api: FakeApi) -> None:
    for dataset in ALL:
        pull = client(api.url, Limits(seconds=5, page_rows=37)).pull(dataset)
        assert pull.rows == TABLES[dataset.name]
        assert pull.unknown_columns == []
    assert {method for method, _ in api.requests} == {"GET"}
    paths = {path.split("?")[0].removeprefix(BASE).split("/")[1] for _, path in api.requests}
    assert paths == {"reports", "datasets"}


def test_an_unknown_column_is_dropped_and_reported(api: FakeApi) -> None:
    api.reports["clients"].trouble = Trouble(extra_column=True)
    pull = client(api.url).pull(CLIENTS)
    assert pull.unknown_columns == ["surprise"]
    assert pull.rows == TABLES["clients"]


@pytest.mark.parametrize(
    ("trouble", "limits", "error"),
    [
        (Trouble(sql_error=True), FAST, "failed on the server"),
        (Trouble(ignore_limit=True), Limits(seconds=5, page_rows=7), "than asked for"),
        (Trouble(padding=20_000), FAST, "too large"),
        (Trouble(padding=9_000), Limits(seconds=5, page_bytes=100_000), "larger than allowed"),
        (Trouble(wrong_type=True), FAST, "clients.client_id: not integer"),
        (Trouble(), Limits(seconds=5, rows=39), "more rows than allowed"),
        (Trouble(), Limits(seconds=5, page_rows=7, pull_seconds=0), "pull took too long"),
        (Trouble(), Limits(seconds=5, page_rows=7, pull_bytes=3000), "pull is larger"),
        (Trouble(extra_column=True), Limits(seconds=5, unknown_columns=0), "too many unknown"),
        (Trouble(unavailable=3), FAST, "status 503"),
        (Trouble(delay=0.5), Limits(seconds=0.1, tries=1), "no answer from the server"),
    ],
)
def test_a_bad_answer_gives_an_error_and_no_row(
    api: FakeApi, trouble: Trouble, limits: Limits, error: str
) -> None:
    api.reports["clients"].trouble = trouble
    with pytest.raises((SourceError, ContractError), match=error) as err:
        client(api.url, limits).pull(CLIENTS)
    assert TOKEN not in repr(err.value)


def test_a_short_outage_is_waited_for_longer_each_time(api: FakeApi) -> None:
    api.reports["jobs"].trouble = Trouble(unavailable=2)
    waits: list[float] = []
    pull = client(api.url, Limits(seconds=5, wait=3), sleep=waits.append).pull(JOBS)
    assert len(pull.rows) == len(TABLES["jobs"])
    assert waits == [3, 6]


def test_a_wrong_token_is_not_tried_again(api: FakeApi) -> None:
    with pytest.raises(SourceError, match="status 401"):
        PlainApi(api.url, "wrong", APPROVED, limits=FAST).pull(JOBS)
    assert len(api.requests) == 1


def test_a_report_that_is_missing_or_there_twice_is_refused(api: FakeApi) -> None:
    api.reports["plans"].name = api.reports["jobs"].name
    with pytest.raises(SourceError, match="2 reports"):
        client(api.url).pull(JOBS)
    api.reports["plans"].name = api.reports["jobs"].name = "other"
    with pytest.raises(SourceError, match="0 reports"):
        client(api.url).pull(JOBS)


@pytest.mark.parametrize("change", ["twice", "gone", "grown"])
def test_rows_that_change_between_pages_are_refused(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    real = api.data

    def data(report: Any, query: dict[str, str]) -> tuple[int, Any]:
        status, body = real(report, query)
        if query["offset"] != "0":
            if change == "twice":
                body["records"][-1] = dict(TABLES["clients"][0])
            if change == "gone":
                body["records"] = []
            if change == "grown":
                body["totalRecordCount"] += 1
        return status, body

    monkeypatch.setattr(api, "data", data)
    with pytest.raises(SourceError, match=r"there twice|rows are missing|changed between"):
        client(api.url, Limits(seconds=5, page_rows=30)).pull(CLIENTS)


@pytest.mark.parametrize("value", ["../../users", "x", "", None, 5, "a" * 36, ["a"]])
def test_only_a_guid_of_the_server_gets_into_a_path(value: Any) -> None:
    body = json.dumps({"reports": [{"reportName": CLIENTS.report, "guid": value}]}).encode()
    with server(lambda h: send(h, body)) as (url, asked):
        with pytest.raises(SourceError, match="other than a GUID"):
            client(url).pull(CLIENTS)
        assert asked == ["/reports"]


@pytest.mark.parametrize("body", [b"", b"<html>", b"[NaN]", b"[" * 100_000, b"\xff", b"{}", b"[1]"])
def test_nonsense_instead_of_json_is_refused(body: bytes) -> None:
    with server(lambda h: send(h, body)) as (url, _), pytest.raises(SourceError):
        client(url).pull(CLIENTS)


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_the_token_does_not_follow_a_redirect(status: int) -> None:
    with server(lambda h: send(h, NO_REPORTS)) as (other, stolen):

        def redirect(handler: http.server.BaseHTTPRequestHandler) -> None:
            handler.send_response(status)
            handler.send_header("Location", other + "/reports")
            handler.send_header("Content-Length", "0")
            handler.end_headers()

        with server(redirect) as (url, _), pytest.raises(SourceError, match=str(status)):
            client(url).pull(CLIENTS)
        assert stolen == []


def test_an_answer_that_drips_or_ends_early_is_given_up() -> None:
    def drip(handler: http.server.BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.end_headers()
        with contextlib.suppress(OSError):
            for _ in range(40):
                handler.wfile.write(b" ")
                time.sleep(0.05)

    def cut(handler: http.server.BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.send_header("Content-Length", "100")
        handler.end_headers()
        handler.wfile.write(NO_REPORTS)

    with server(drip) as (url, _), pytest.raises(TemporaryError, match="too long"):
        client(url, Limits(seconds=0.3, tries=1)).pull(CLIENTS)

    def drip_header(handler: http.server.BaseHTTPRequestHandler) -> None:
        with contextlib.suppress(OSError):
            for byte in b"HTTP/1.1 200 OK\r\nX-Slow: " + b"x" * 40:
                handler.wfile.write(bytes([byte]))
                time.sleep(0.05)

    begin = time.monotonic()
    with server(drip_header) as (url, _), pytest.raises(TemporaryError):
        client(url, Limits(seconds=0.3, tries=1)).pull(CLIENTS)
    assert time.monotonic() - begin < 1.5
    with server(cut) as (url, _), pytest.raises(TemporaryError):
        client(url, Limits(seconds=5, tries=1)).pull(CLIENTS)


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, ssl.SSLContext]:
    """A self-signed certificate for 127.0.0.1 and a server that uses it."""
    folder = tmp_path_factory.mktemp("tls")
    cert, key = folder / "cert.pem", folder / "key.pem"
    command = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2"]
    command += ["-subj", "/CN=backup.example.org", "-addext", "subjectAltName=IP:127.0.0.1"]
    command += ["-keyout", str(key), "-out", str(cert)]
    subprocess.run(command, check=True, capture_output=True)  # noqa: S603
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    return cert, context


def test_only_a_certificate_that_was_given_is_trusted(
    certificate: tuple[Path, ssl.SSLContext],
) -> None:
    cert, context = certificate
    with server(lambda h: send(h, NO_REPORTS), context) as (url, asked):
        with pytest.raises(SourceError, match="not trusted"):
            client(url).pull(CLIENTS)
        assert asked == []
        with pytest.raises(SourceError, match="0 reports"):
            client(url, ca_file=cert).pull(CLIENTS)
        # The right certificate under another name is not enough.
        with pytest.raises(SourceError, match="not trusted"):
            client(url.replace("127.0.0.1", "localhost"), ca_file=cert).pull(CLIENTS)
        assert len(asked) == 1


@pytest.mark.parametrize(
    "url",
    [
        "http://backup.example.org/api",
        "http://localhost/api",
        "http://127.0.0.1/api",
        "http://[::1]/api",
        "http://127.0.0.1.example.org/api",
        "http://127.0.0.1@backup.example.org/api",
        "ftp://backup.example.org",
        "backup.example.org",
        "https:///api",
        "https://user:word@backup.example.org",
        "https://backup.example.org/api?x=1",
    ],
)
def test_an_address_that_would_leak_the_token_is_refused(url: str) -> None:
    with pytest.raises(ValueError, match="address of the backup server"):
        ReportApi(url, TOKEN, APPROVED)


@pytest.mark.parametrize("token", ["", " ", "a b", "a\r\nX-Other: 1", "a\r", "a\n", "ž"])
def test_a_token_cannot_carry_another_header(token: str) -> None:
    with pytest.raises(ValueError, match="the token is empty") as err:
        ReportApi("https://backup.example.org", token, APPROVED)
    assert str(err.value) == "the token is empty or has characters that no token has"


def test_the_token_is_not_in_the_text_of_the_client() -> None:
    api = client("https://backup.example.org/api")
    assert TOKEN not in f"{api!r} {api}"


def test_a_slow_answer_over_tls_is_given_up_too(certificate: tuple[Path, ssl.SSLContext]) -> None:
    cert, context = certificate

    def drip(handler: http.server.BaseHTTPRequestHandler) -> None:
        with contextlib.suppress(OSError):
            for byte in b"HTTP/1.1 200 OK\r\nX-Slow: " + b"x" * 40:
                handler.wfile.write(bytes([byte]))
                time.sleep(0.05)

    begin = time.monotonic()
    with server(drip, context) as (url, _), pytest.raises(TemporaryError):
        client(url, Limits(seconds=0.3, tries=1), ca_file=cert).pull(CLIENTS)
    assert time.monotonic() - begin < 1.5


def test_the_classes_of_the_synthetic_columns() -> None:
    """The data is ours, so all is confirmed; a column added later has to be listed here."""
    personal = [(d.name, c.name) for d in ALL for c in d.columns if c.sensitivity == "pii"]
    assert personal == [("clients", "owner")]
    assert [len(d.columns) for d in ALL] == [7, 4, 10, 4]


def test_no_text_of_the_server_stays_behind_an_error() -> None:
    text = b"words-of-the-server"

    def odd_status(handler: http.server.BaseHTTPRequestHandler) -> None:
        handler.wfile.write(text + b"\r\n\r\n")

    for reply in (odd_status, lambda h: send(h, text)):
        with server(reply) as (url, _), pytest.raises(SourceError) as err:
            client(url, Limits(seconds=5, tries=1)).pull(CLIENTS)
        assert err.value.__context__ is None
        assert err.value.__cause__ is None


def test_an_ipv6_address_keeps_its_last_part() -> None:
    connection = client("https://[2001:db8::1]/api")._connection()
    assert (connection.host, connection.port) == ("2001:db8::1", 443)


def test_only_the_rehearsal_reads_the_rows() -> None:
    """They hold personal and unclassified columns. Who adds a reader adds its check of
    access (ADR 137, 140) and the reader to this list. The rehearsal makes its own sources, and
    a test run asks the lake of the rehearsal; what it imports by name are questions."""
    root = Path(__file__).parents[2]
    readers = {
        str(file.relative_to(root))
        for file in root.rglob("*.py")
        if "tests" not in file.parts
        and file.parent != root / "commvault"
        and re.search(r"import.*commvault|commvault.*import|import_module", file.read_text())
    }
    assert readers == {"evaluation/trial.py", "rehearsal.py"}


def test_a_proxy_of_the_environment_gets_nothing(
    certificate: tuple[Path, ssl.SSLContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the real connection: a proxy would be asked by CONNECT, so listen below HTTP."""
    cert, context = certificate
    with socket.create_server(("127.0.0.1", 0)) as proxy:
        proxy.setblocking(False)
        address = f"http://127.0.0.1:{proxy.getsockname()[1]}"
        for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
            monkeypatch.setenv(name, address)
        with server(lambda h: send(h, NO_REPORTS), context) as (url, asked):
            with pytest.raises(SourceError, match="0 reports"):
                ReportApi(url, TOKEN, APPROVED, ca_file=cert, limits=FAST).pull(CLIENTS)
            assert asked == ["/reports"]
        with pytest.raises(BlockingIOError):
            proxy.accept()


@pytest.mark.parametrize(
    "path", ["", "/", "/users", "/reports/", "/reports/x", "/reports/../users", "/reports?x=1"]
)
def test_no_other_path_is_asked_for(api: FakeApi, path: str) -> None:
    with pytest.raises(ValueError, match="does not read this path"):
        client(api.url)._fetch(path)
    assert api.requests == []


def test_a_slow_handshake_is_given_up() -> None:
    """The start of a TLS record that announces 80 bytes, which then come one by one."""
    done = threading.Event()

    def drip(listener: socket.socket) -> None:
        connected, _ = listener.accept()
        with connected, contextlib.suppress(OSError):
            connected.sendall(b"\x16\x03\x03\x00\x50")
            while not done.wait(0.05):
                connected.sendall(b"\x02")

    with socket.create_server(("127.0.0.1", 0)) as listener:
        thread = threading.Thread(target=drip, args=(listener,), daemon=True)
        thread.start()
        begin = time.monotonic()
        url = f"https://127.0.0.1:{listener.getsockname()[1]}"
        with pytest.raises(TemporaryError):
            client(url, Limits(seconds=0.3, tries=1)).pull(CLIENTS)
        assert time.monotonic() - begin < 1.5
        done.set()
        thread.join()


def between_the_pages(api: FakeApi, monkeypatch: pytest.MonkeyPatch, change: Any) -> list[int]:
    """``change(rows)`` before each page but the first; the offsets asked for."""
    real, offsets = api.data, list[int]()

    def data(report: Any, query: dict[str, str]) -> tuple[int, Any]:
        if offsets:
            report.rows = change(report.rows)
        offsets.append(int(query["offset"]))
        return real(report, query)

    monkeypatch.setattr(api, "data", data)
    return offsets


def client_row(number: int) -> dict[str, Any]:
    return TABLES["clients"][0] | {"client_id": number}


@pytest.mark.parametrize("seed", range(30))
def test_a_row_that_is_there_the_whole_time_is_never_missed(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    """Rows come, go and change everywhere between the pages. The server does not say so.

    Fewer go at once than the pages overlap, so each of these pulls has to end well."""
    rng = random.Random(seed)  # noqa: S311 (test data)
    api.reports["clients"].rows = [client_row(10 * n) for n in range(1, 201)]
    always = {row["client_id"] for row in api.reports["clients"].rows}
    ever = {(row["client_id"], row["plan_id"]) for row in api.reports["clients"].rows}

    def change(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        gone = rng.sample(range(len(rows)), rng.randrange(6))
        kept = [row for n, row in enumerate(rows) if n not in gone]
        there = {row["client_id"] for row in kept}
        new = {rng.randrange(2200) for _ in range(rng.randrange(6))} - there
        always.intersection_update(there)
        kept = [r | {"plan_id": rng.randrange(1000)} if rng.random() < 0.1 else r for r in kept]
        rows = kept + [client_row(n) for n in new]
        ever.update((row["client_id"], row["plan_id"]) for row in rows)
        return rows

    between_the_pages(api, monkeypatch, change)
    pull = client(api.url, Limits(seconds=5, page_rows=16)).pull(CLIENTS)
    found = [row["client_id"] for row in pull.rows]
    assert found == sorted(set(found))
    assert always <= set(found)
    assert {(row["client_id"], row["plan_id"]) for row in pull.rows} <= ever


@pytest.mark.parametrize(("gone", "whole"), [(0, True), (14, True), (15, False)])
def test_fewer_rows_may_go_than_the_pages_overlap(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch, gone: int, whole: bool
) -> None:
    api.reports["clients"].rows = [client_row(n) for n in range(1, 61)]
    changes = iter([gone])
    offsets = between_the_pages(api, monkeypatch, lambda rows: rows[next(changes, 0) :])
    pages = client(api.url, Limits(seconds=5, page_rows=30))
    if whole:
        assert [r["client_id"] for r in pages.pull(CLIENTS).rows] == list(range(1, 61))
    else:
        with pytest.raises(SourceError, match="changed between the pages"):
            pages.pull(CLIENTS)
    assert offsets[:2] == [0, 15]


def test_a_row_that_changes_in_the_overlap_keeps_its_first_copy_until_the_next_pull(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whole, never a part of each copy."""
    old = [client_row(n) | {"plan_id": 1, "os": "old"} for n in range(1, 41)]
    new = [row | {"plan_id": 2, "os": "new"} for row in old]
    api.reports["clients"].rows = old
    offsets = between_the_pages(api, monkeypatch, lambda _: new)
    pages = client(api.url, Limits(seconds=5, page_rows=30))
    first, second = (
        [(row["plan_id"], row["os"]) for row in pages.pull(CLIENTS).rows] for _ in range(2)
    )
    assert offsets == [0, 15, 0, 15]
    assert first == [(1, "old")] * 30 + [(2, "new")] * 10
    assert second == [(2, "new")] * 40


def test_pages_that_could_not_overlap_are_refused() -> None:
    with pytest.raises(ValueError, match="at least two rows"):
        Limits(page_rows=1)


def test_the_pages_overlap_by_a_hundred_rows_at_most(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    api.reports["clients"].rows = [client_row(n) for n in range(1, 1951)]
    offsets = between_the_pages(api, monkeypatch, lambda rows: rows)
    assert len(client(api.url).pull(CLIENTS).rows) == 1950
    assert offsets == [0, 900, 1800]


def test_a_server_that_does_not_go_on_is_left(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first page again and again."""
    real, asked = api.data, list[str]()

    def data(report: Any, query: dict[str, str]) -> tuple[int, Any]:
        asked.append(query["offset"])
        return real(report, query | {"offset": "0"})

    monkeypatch.setattr(api, "data", data)
    with pytest.raises(SourceError, match="changed between"):
        client(api.url, Limits(seconds=5, page_rows=16)).pull(CLIENTS)
    assert len(asked) == 2


def test_a_server_that_does_not_order_the_rows_is_refused(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = api.data
    monkeypatch.setattr(api, "data", lambda report, query: real(report, query | {"orderby": ""}))
    api.reports["clients"].rows = TABLES["clients"][::-1]
    with pytest.raises(SourceError, match="not in its order"):
        client(api.url).pull(CLIENTS)


@pytest.mark.parametrize("key", ["display_name", ("client_id", "plan_id")])
def test_a_key_the_server_may_order_another_way_is_refused(api: FakeApi, key: Any) -> None:
    with pytest.raises(ValueError, match="one column of integers"):
        client(api.url).pull(replace(CLIENTS, key=key))
    assert api.requests == []


@pytest.mark.parametrize(
    "body", [b"[]", b'[{"reportName": "x"}]', b"{}", b'{"reports": {}}', b'{"reports": null}']
)
def test_another_shape_of_the_list_is_not_taken_for_an_empty_one(body: bytes) -> None:
    with server(lambda h: send(h, body)) as (url, asked):
        with pytest.raises(SourceError, match="gave no list of reports"):
            client(url).pull(CLIENTS)
        assert asked == ["/reports"]


def test_the_environment_cannot_ask_for_the_keys_of_the_connection(
    certificate: tuple[Path, ssl.SSLContext], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cert, context = certificate
    log = tmp_path / "keys"
    monkeypatch.setenv("SSLKEYLOGFILE", str(log))
    refused = pytest.raises(SourceError, match="0 reports")
    with server(lambda h: send(h, NO_REPORTS), context) as (url, _), refused:
        client(url, ca_file=cert).pull(CLIENTS)
    assert "SECRET" not in (log.read_text() if log.exists() else "")


@pytest.mark.parametrize(
    "sql",
    [
        "",
        made_up_sql("clients") + " OR 1 = 1",
        made_up_sql("clients").replace("\n", " "),
        "\ud800",
        None,
        5,
    ],
)
def test_a_report_with_other_sql_is_not_read(api: FakeApi, sql: Any) -> None:
    api.reports["clients"].sql = sql
    with pytest.raises(SourceError, match="not the approved one"):
        client(api.url).pull(CLIENTS)
    assert not any("/datasets/" in path for _, path in api.requests)


def test_a_report_that_nobody_approved_is_not_even_looked_for(api: FakeApi) -> None:
    with pytest.raises(SourceError, match="not on the list"):
        PlainApi(api.url, TOKEN, approve({}), limits=FAST).pull(CLIENTS)
    assert api.requests == []


def test_a_report_changed_during_the_pull_gives_no_row(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = api.data

    def data(report: Any, query: dict[str, str]) -> tuple[int, Any]:
        report.sql = "SELECT 1"
        return real(report, query)

    monkeypatch.setattr(api, "data", data)
    with pytest.raises(SourceError, match="not the approved one"):
        client(api.url).pull(CLIENTS)


def change_definition(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch, change: Callable[[dict[str, Any]], object]
) -> None:
    real = api.answer

    def answer(target: str) -> tuple[int, Any]:
        status, body = real(target)
        if isinstance(body, dict) and "pages" in body:
            change(body)
        return status, body

    monkeypatch.setattr(api, "answer", answer)


def only_dataset(definition: dict[str, Any]) -> Any:
    return definition["pages"][0]["dataSets"]["dataSet"][0]


@pytest.mark.parametrize(
    "drop",
    [
        lambda d: d.pop("guid"),
        lambda d: d.pop("report"),
        lambda d: d["report"].pop("customReportName"),
        lambda d: only_dataset(d).pop("guid"),
        lambda d: only_dataset(d)["dataSet"].pop("dataSetGuid"),
        lambda d: only_dataset(d).pop("GetOperation"),
        lambda d: d.update(report=None),
        lambda d: d.update(report=[]),
    ],
)
def test_a_definition_that_does_not_say_what_it_is_is_refused(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch, drop: Callable[[dict[str, Any]], object]
) -> None:
    change_definition(api, monkeypatch, drop)
    with pytest.raises(SourceError, match="not complete"):
        client(api.url).pull(CLIENTS)
    assert not any("/datasets/" in path for _, path in api.requests)


@pytest.mark.parametrize(
    "change",
    [
        lambda s: s["GetOperation"].update(parameters=[{"name": "days", "value": "1"}]),
        lambda s: s["dataSet"].update(databaseName="other"),
        lambda s: s.update(queryPlan={"offline": True}),
    ],
)
def test_no_other_part_of_the_dataset_may_change_during_the_pull(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch, change: Callable[[Any], object]
) -> None:
    def later(definition: dict[str, Any]) -> None:
        if any("/datasets/" in path for _, path in api.requests):
            change(only_dataset(definition))

    change_definition(api, monkeypatch, later)
    with pytest.raises(SourceError, match="replaced during the pull"):
        client(api.url).pull(CLIENTS)


def test_a_report_is_ordered_by_one_column(api: FakeApi) -> None:
    two = replace(CLIENTS, key=("client_id", "plan_id"))
    with pytest.raises(ValueError, match="must be one column"):
        client(api.url).pull(two)
    assert api.requests == []


def test_a_list_that_nobody_signed_is_not_taken() -> None:
    unsigned: Any = {CLIENTS.report: "0" * 64}
    with pytest.raises(TypeError, match="signed list"):
        ReportApi("https://backup.example.org", TOKEN, unsigned)


def test_a_change_undone_before_the_end_is_not_seen(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A known limit, in SECURITY.md: only the start and the end of a pull are compared. Who
    can do this can change reports, and the account of the connector must not be able to."""
    real, report = api.data, api.reports["clients"]
    approved, asked = report.sql, []

    def data(report: Any, query: dict[str, str]) -> tuple[int, Any]:
        report.sql = "SELECT 1"
        answer = real(report, query)
        report.sql = approved
        asked.append(query)
        return answer

    monkeypatch.setattr(api, "data", data)
    assert client(api.url).pull(CLIENTS).rows
    assert asked
