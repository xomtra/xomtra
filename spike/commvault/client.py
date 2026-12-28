"""Reads reports of the backup server over its REST API, and nothing else (ADR 137, 139).

- It can only send ``GET``, only to three paths, and follows no redirect: the token goes to
  the one host that was configured.
- HTTPS with a verified certificate; a self-signed one is trusted by giving it as the CA
  file. There is no switch to turn the check off, and no plain HTTP.
- Answers are limited in size, time and rows, and so is a whole pull; all is checked
  against a contract. A pull is all or nothing.
- A server runs the report anew for each page, so rows can come and go in between. The pages
  overlap and are in the order of the key: a row that is there the whole time is never missed.
- Only a report whose SQL has the fingerprint of the signed list is read (``signed.py``), and
  it must be the same report, with the same whole definition of its data, after the last page.
- No error holds the token, an address or text of the server.
"""

import contextlib
import http.client
import json
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Any, Never
from urllib.parse import urlencode, urlsplit

from spike.common.contract import Dataset, Row, Type
from spike.common.signed import Approved
from spike.common.source import Pull, SourceError

GUID = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
TOKEN = re.compile(r"[\x21-\x7e]+")
ID = GUID.pattern
PATHS = re.compile(rf"/reports|/reports/{ID}|/datasets/{ID}/data")
AGAIN = {429, 502, 503, 504}
OK = 200
OVERLAP = 100  # rows of a page that are read again with the next one


class TemporaryError(SourceError):
    """Worth another try."""


@dataclass(frozen=True)
class Limits:
    seconds: float = 60.0  # to connect, and then for one whole answer
    pull_seconds: float = 3600.0  # no new page is asked for after it
    tries: int = 3
    wait: float = 2.0  # before the second try, doubled for each other
    page_rows: int = 1000  # at least two, or the pages could not overlap
    rows: int = 2_000_000
    page_bytes: int = 50_000_000
    pull_bytes: int = 1_000_000_000
    unknown_columns: int = 100

    def __post_init__(self) -> None:
        if self.page_rows < 2:
            raise ValueError("a page must have at least two rows")


@dataclass(frozen=True)
class Source:
    """An approved report as the server has it now, with all that decides what its SQL reads."""

    report: str
    dataset: str
    definition: dict[str, Any]


class ReportApi:
    def __init__(
        self,
        base_url: str,
        token: str,
        approved: Approved,
        *,
        ca_file: Path | None = None,
        limits: Limits | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        url = urlsplit(base_url)
        if url.scheme != "https":
            raise ValueError("the address of the backup server must start with https://")
        if not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError("the address of the backup server must be a host and a path only")
        if not sendable(url.hostname, url.path):
            raise ValueError("the address of the backup server has characters it cannot have")
        if not TOKEN.fullmatch(token):
            raise ValueError("the token is empty or has characters that no token has")
        self._host, self._port, self._base = url.hostname, url.port or 443, url.path.rstrip("/")
        self._token, self._limits, self._sleep = token, limits or Limits(), sleep
        if not isinstance(approved, Approved):
            raise TypeError("the approved reports must come from a signed list")
        self._approved = approved
        self._tls = ssl.create_default_context(cafile=ca_file)
        # Or SSLKEYLOGFILE would write the keys to a file (typeshed does not know the None).
        self._tls.keylog_filename = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return "ReportApi(...)"

    def pull(self, dataset: Dataset) -> Pull:
        """Every row of the report, checked, or an error and no row."""
        key = only_key(dataset)
        source = self._approved_source(dataset.report)
        path = f"/datasets/{source.dataset}/data"
        limits, pull = self._limits, Pull()
        end = time.monotonic() + limits.pull_seconds
        size = offset = counted = 0
        overlap = min(OVERLAP, limits.page_rows // 2)
        rows: dict[int, Row] = {}
        last: int | None = None
        while True:
            if time.monotonic() > end:
                raise SourceError(f"{dataset.name}: the pull took too long")
            query = {
                "format": "object",
                "orderby": key,
                "offset": offset,
                "limit": limits.page_rows,
            }
            data = self._fetch(path, query)
            size += len(data)
            if size > limits.pull_bytes:
                raise SourceError(f"{dataset.name}: the pull is larger than allowed")
            page = parse(data)
            count, names, records = envelope(page, dataset.name)
            if count > limits.rows:
                raise SourceError(f"{dataset.name}: more rows than allowed")
            if count < counted - overlap:  # or a wrong number would end the report too soon
                raise SourceError(f"{dataset.name}: the report changed between the pages")
            counted = count
            asked = min(limits.page_rows, max(count - offset, 0))
            if len(records) > asked:
                raise SourceError(f"{dataset.name}: more rows in an answer than asked for")
            if len(records) < asked:
                raise SourceError(f"{dataset.name}: rows are missing")
            dataset.check_columns(names)
            offered = [*names, *(name for r in records if isinstance(r, dict) for name in r)]
            pull.unknown_columns = sorted({*pull.unknown_columns, *dataset.unknown(offered)})
            if len(pull.unknown_columns) > limits.unknown_columns:
                raise SourceError(f"{dataset.name}: too many unknown columns")
            cleaned = [dataset.clean(r) for r in records]
            last = check_order([row[key] for row in cleaned], last, dataset.name)
            for row in cleaned:  # also one before the last key, or it would look deleted
                rows.setdefault(row[key], row)
            if len(rows) > limits.rows:
                raise SourceError(f"{dataset.name}: more rows than allowed")
            offset += len(records)
            if offset >= count:
                break
            offset -= overlap
        if self._approved_source(dataset.report) != source:
            raise SourceError(f"{dataset.name}: the report was replaced during the pull")
        pull.rows = [rows[one] for one in sorted(rows)]
        return pull

    def _approved_source(self, report: str) -> Source:
        """GUIDs differ on every server: from the name of an approved report to its only dataset."""
        if report not in self._approved:
            raise SourceError(f"{report}: not on the list of approved reports")
        answer = self._get("/reports")
        listed = answer.get("reports") if isinstance(answer, dict) else None
        if not isinstance(listed, list):
            raise SourceError(f"{report}: the server gave no list of reports")
        found = [
            r.get("guid") for r in listed if isinstance(r, dict) and r.get("reportName") == report
        ]
        if len(found) != 1:
            raise SourceError(f"{report}: {len(found)} reports with this name, expected one")
        own = guid(found[0], report)
        definition = self._get(f"/reports/{own}")
        try:
            if (definition["guid"], definition["report"]["customReportName"]) != (own, report):
                raise SourceError(f"{report}: the server gave the definition of another report")
            sets = [d for page in definition["pages"] for d in page["dataSets"]["dataSet"]]
            datasets = [(d["dataSet"]["dataSetGuid"], d["GetOperation"]["sqlText"]) for d in sets]
            ids = [d["guid"] for d in sets]
        except (KeyError, TypeError):
            raise SourceError(f"{report}: its definition is not complete") from None
        if len(datasets) != 1:
            raise SourceError(f"{report}: {len(datasets)} datasets with SQL, expected one")
        dataset, sql = datasets[0]
        if ids[0] != dataset:
            raise SourceError(f"{report}: its dataset has two different ids")
        if not self._approved.allows(report, sql):
            raise SourceError(f"{report}: its SQL is not the approved one")
        return Source(own, guid(dataset, report), sets[0])

    def _get(self, path: str) -> Any:
        return parse(self._fetch(path))

    def _fetch(self, path: str, query: dict[str, Any] | None = None) -> bytes:
        if not PATHS.fullmatch(path):
            raise ValueError("the connector does not read this path")
        target = self._base + path + (f"?{urlencode(query)}" if query else "")
        for attempt in range(1, self._limits.tries + 1):
            try:
                return self._read(target)
            except TemporaryError:
                if attempt == self._limits.tries:
                    raise
            self._sleep(self._limits.wait * 2 ** (attempt - 1))
        raise SourceError("no try is allowed")

    def _connection(self) -> http.client.HTTPConnection:
        return http.client.HTTPSConnection(
            self._host, self._port, timeout=self._limits.seconds, context=self._tls
        )

    def _read(self, target: str) -> bytes:
        problem: SourceError
        try:
            return self._answer(target)
        except ssl.SSLCertVerificationError:
            problem = SourceError("the certificate of the server is not trusted")
        except (OSError, http.client.HTTPException) as err:
            problem = TemporaryError(f"no answer from the server ({type(err).__name__})")
        # Raised here and not above: the first error can hold text of the server.
        raise problem

    def _answer(self, target: str) -> bytes:
        end = time.monotonic() + self._limits.seconds
        connection = self._connection()
        watch: threading.Timer | None = None
        try:
            connection.connect()
            # The timeout of a socket starts again with each byte, this one does not.
            watch = threading.Timer(end - time.monotonic(), hang_up, [connection.sock])
            watch.daemon = True
            watch.start()
            if time.monotonic() >= end:
                raise TemporaryError("the connection took too long")
            # Not in a variable: a log of an error can show those.
            connection.request(
                "GET", target, headers={"Authtoken": self._token, "Accept": "application/json"}
            )
            answer = connection.getresponse()
            if answer.status in AGAIN:
                raise TemporaryError(f"the server answered with status {answer.status}")
            if answer.status != OK:
                raise SourceError(f"the server answered with status {answer.status}")
            data = bytearray()
            while chunk := answer.read1(65536):
                data += chunk
                if len(data) > self._limits.page_bytes:
                    raise SourceError("the answer is larger than allowed")
            if time.monotonic() >= end:
                raise TemporaryError("the answer took too long")
            if answer.length:
                raise TemporaryError("the answer ended too early")
            return bytes(data)
        finally:
            if watch:
                watch.cancel()
            connection.close()


def only_key(dataset: Dataset) -> str:
    """Whether the server can order the pages by two columns is not known, and a text has
    another order there than here."""
    numbers = {c.name for c in dataset.columns if c.type is Type.INTEGER}
    if len(dataset.keys) != 1 or dataset.keys[0] not in numbers:
        raise ValueError(f"{dataset.name}: the key of a report must be one column of integers")
    return dataset.keys[0]


def hang_up(connected: socket.socket) -> None:
    with contextlib.suppress(OSError):
        # Of the socket below, so that the TLS layer stays as it is until it is closed.
        socket.socket.shutdown(connected, socket.SHUT_RDWR)


def envelope(page: Any, name: str) -> tuple[int, list[Any], list[Any]]:
    """The number of rows of the report, the names of its columns and the rows of the page."""
    if not isinstance(page, dict) or page.get("failures"):
        raise SourceError(f"{name}: the report failed on the server")
    count, records = page.get("totalRecordCount"), page.get("records")
    if type(count) is not int or not isinstance(records, list) or count < 0:
        raise SourceError(f"{name}: the answer has no rows or no count")
    columns = page.get("columns")
    if not isinstance(columns, list) or not all(isinstance(c, dict) for c in columns):
        raise SourceError(f"{name}: the answer has no columns")
    return count, [c.get("name") for c in columns], records


def check_order(keys: list[int], last: int | None, name: str) -> int | None:
    """The keys of a page and the last one of the pages before it: the last one now.

    A page that starts behind the last key: so many rows went that one may be missed. One
    that ends before it: the server does not go on."""
    if any(one >= other for one, other in pairwise(keys)):
        raise SourceError(f"{name}: a key is there twice or not in its order")
    if last is not None and (keys[0] > last or keys[-1] <= last):
        raise SourceError(f"{name}: the report changed between the pages")
    return keys[-1] if keys else None


def sendable(host: str, path: str) -> bool:
    with contextlib.suppress(UnicodeError):
        host.encode("idna")
        return path.isascii() and path.isprintable() and " " not in path
    return False


def guid(value: Any, report: str) -> str:
    if not isinstance(value, str) or not GUID.fullmatch(value):
        raise SourceError(f"{report}: the server gave something other than a GUID")
    return value


def no_number(_text: str) -> Never:
    raise ValueError


def parse(data: bytes) -> Any:
    with contextlib.suppress(ValueError, RecursionError):
        return json.loads(data, parse_constant=no_number)
    raise SourceError("the answer is not valid JSON")
