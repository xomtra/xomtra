"""A fake of the REST API of the backup server: gives the synthetic tables as reports.

It answers as the real one does, as far as a connector sees it: the header ``Authtoken``,
the list of reports (name to GUID), the definition of a report (GUID of its dataset) and
pages of the data. What makes a connector fail in practice is here on purpose:

- every server has other GUIDs, so only the name of a report is stable;
- a field without a value is missing from the record;
- an error of the SQL is an answer with status 200 and ``failures``;
- the list of reports is in an object next to other things;
- each page has another ``cacheId``, so nothing says that two are of one run of the report.

``Trouble`` adds answers that a connector has to survive or refuse. Only for tests: it
listens on the loopback address and keeps every request in ``requests``.
"""

import json
import random
import ssl
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from spike.synth.commcell import Row, Tables

BASE = "/commandcenter/api/cr/reportsplusengine"
PREFIX = "xomtra_syn_"  # names of our own reports
PAGE = 100  # rows of a page without ``limit``


@dataclass
class Trouble:
    """What goes wrong with one report."""

    sql_error: bool = False
    unavailable: int = 0  # this many requests for data get a 503 first
    delay: float = 0.0  # seconds before the data
    extra_column: bool = False  # a column that no contract knows
    wrong_type: bool = False  # text in the first number of each record
    ignore_limit: bool = False  # all rows in every answer
    padding: int = 0  # bytes of text added to each record
    short: bool = False  # the last row is counted but never there


@dataclass
class Report:
    name: str
    guid: str
    dataset: str
    rows: list[Row]
    sql: str
    trouble: Trouble = field(default_factory=Trouble)


def made_up_sql(table: str) -> str:
    """The SQL of a report is ours too, no table of a vendor is in it."""
    return f"SELECT *\nFROM synthetic_{table}\nWHERE visible = 1"


def column_type(rows: list[Row], name: str) -> str:
    value = next(row[name] for row in rows if name in row)
    return {bool: "Boolean", int: "Long"}.get(type(value), "String")


class FakeApi:
    def __init__(self, tables: Tables, token: str, seed: int = 1) -> None:
        rng = random.Random(f"api-{seed}")  # noqa: S311 (GUIDs of test data)
        self.token, self.requests = token, list[tuple[str, str]]()
        self.reports = {
            table: Report(
                PREFIX + table,
                str(uuid.UUID(int=rng.getrandbits(128), version=4)),
                str(uuid.UUID(int=rng.getrandbits(128), version=4)),
                rows,
                made_up_sql(table),
            )
            for table, rows in tables.items()
        }
        self.url = ""

    def answer(self, target: str) -> tuple[int, Any]:
        """(status, body) of a GET with a valid token"""
        url = urlsplit(target)
        query = {k: v[-1] for k, v in parse_qs(url.query).items()}
        if not url.path.startswith(BASE + "/"):
            return 404, {"errorMessage": "not found"}
        match url.path.removeprefix(BASE).strip("/").split("/"):
            case ["reports"]:
                listed = [
                    {"reportName": r.name, "reportId": n, "guid": r.guid}
                    for n, r in enumerate(self.reports.values(), 1)
                ]
                return 200, {"reports": listed, "userHistory": []}
            case ["reports", guid]:
                for report in self.reports.values():
                    if report.guid == guid:
                        return 200, definition(report)
            case ["datasets", guid, "data"]:
                for report in self.reports.values():
                    if report.dataset == guid:
                        return self.data(report, query)
        return 404, {"errorMessage": "not found"}

    def data(self, report: Report, query: dict[str, str]) -> tuple[int, Any]:
        trouble = report.trouble
        time.sleep(trouble.delay)
        if trouble.unavailable:
            trouble.unavailable -= 1
            return 503, {"errorMessage": "unavailable"}
        names = list(dict.fromkeys(name for row in report.rows for name in row))
        order = query.get("orderby", "")
        try:
            offset, limit = int(query.get("offset", 0)), int(query.get("limit", PAGE))
        except ValueError:
            offset = limit = -1
        if trouble.sql_error or offset < 0 or limit < 1 or (order and order not in names):
            empty = envelope(offset, limit, 0, [], [])
            return 200, empty | {"failures": {"server": "Bad Request"}}
        rows = report.rows
        if order:
            rows = sorted(rows, key=lambda r: (order in r, r.get(order, 0)))
        total = len(rows)
        if trouble.short:
            rows = rows[:-1]
        page = rows if trouble.ignore_limit else rows[offset : offset + limit]
        columns = [{"name": n, "type": column_type(rows, n), "dataField": n} for n in names]
        records = [spoil(dict(row), trouble) for row in page]
        if trouble.extra_column:
            columns.append({"name": "surprise", "type": "String", "dataField": "surprise"})
        return 200, envelope(offset, limit, total, columns, records)


def envelope(
    offset: int, limit: int, total: int, columns: list[Row], records: list[Row]
) -> dict[str, Any]:
    return {
        "cacheId": str(uuid.uuid4()),
        "offset": offset,
        "limit": limit,
        "totalRecordCount": total,
        "columns": columns,
        "records": records,
    }


def spoil(record: Row, trouble: Trouble) -> Row:
    if trouble.wrong_type:
        name = next((k for k, v in record.items() if type(v) is int), None)
        if name:
            record[name] = "not a number"
    if trouble.extra_column:
        record["surprise"] = "a value nobody asked for"
    if trouble.padding:
        text = next((k for k, v in record.items() if type(v) is str), None)
        if text:
            record[text] += "x" * trouble.padding
    return record


def definition(report: Report) -> dict[str, Any]:
    dataset = {"dataSetName": report.name, "dataSetGuid": report.dataset}
    item = {
        "guid": report.dataset,
        "dataSet": dataset,
        "GetOperation": {"parameters": [], "sqlText": report.sql},
    }
    return {
        "guid": report.guid,
        "report": {"customReportName": report.name},
        "pages": [{"dataSets": {"dataSet": [item]}}],
    }


@contextmanager
def serve(api: FakeApi, tls: ssl.SSLContext | None = None) -> Iterator[FakeApi]:
    """The API on a free port of the loopback address; ``api.url`` is its base."""

    class Handler(BaseHTTPRequestHandler):
        def handle_any(self) -> None:
            api.requests.append((self.command, self.path))
            if self.headers.get("Authtoken") != api.token:
                status, body = 401, {"errorMessage": "access denied"}
            elif self.command != "GET":
                status, body = 405, {"errorMessage": "read only"}
            else:
                status, body = api.answer(self.path)
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = handle_any  # noqa: N815

        def log_message(self, *_args: Any) -> None:
            """Nothing: the requests are in ``api.requests``."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    if tls:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    api.url = f"{'https' if tls else 'http'}://127.0.0.1:{server.server_port}{BASE}"
    try:
        yield api
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
