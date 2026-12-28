"""The fake API: what a connector relies on, and the troubles it has to meet."""

import json
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any

import pytest

from spike.synth import Shape, make_commcell
from spike.synth.api import BASE, FakeApi, Trouble, serve

TOKEN = "synthetic-token"
TABLES = make_commcell(Shape(clients=40, days=21))[0]


@pytest.fixture
def api() -> Iterator[FakeApi]:
    with serve(FakeApi(TABLES, TOKEN)) as running:
        yield running


def call(
    api: FakeApi, path: str, token: str | None = TOKEN, method: str = "GET"
) -> tuple[int, Any]:
    headers = {"Authtoken": token} if token else {}
    request = urllib.request.Request(api.url + path, headers=headers, method=method)  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=10) as answer:  # noqa: S310
            return answer.status, json.load(answer)
    except urllib.error.HTTPError as err:
        return err.code, json.load(err)


def data(api: FakeApi, table: str, query: str = "") -> tuple[int, Any]:
    """By name to the GUID of the report, to its dataset, to the data."""
    listed = {r["reportName"]: r["guid"] for r in call(api, "/reports")[1]["reports"]}
    definition = call(api, f"/reports/{listed['xomtra_syn_' + table]}")[1]
    dataset = definition["pages"][0]["dataSets"]["dataSet"][0]["guid"]
    return call(api, f"/datasets/{dataset}/data?format=object{query}")


@pytest.mark.parametrize("token", [None, "", "wrong"])
def test_without_the_token_nothing_is_given(api: FakeApi, token: str | None) -> None:
    for path in ("/reports", f"/datasets/{api.reports['jobs'].dataset}/data"):
        assert call(api, path, token) == (401, {"errorMessage": "access denied"})


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_only_reading_works_and_every_request_is_kept(api: FakeApi, method: str) -> None:
    assert call(api, "/reports", method=method)[0] == 405
    assert [m for m, _ in api.requests] == [method]


def test_pages_give_every_row_once(api: FakeApi) -> None:
    rows: list[Any] = []
    for _ in range(20):
        status, body = data(api, "jobs", f"&orderby=job_id&limit=250&offset={len(rows)}")
        assert (status, "failures" in body) == (200, False)
        rows += body["records"]
        if len(rows) >= body["totalRecordCount"]:
            break
    else:
        pytest.fail("no end of the pages")
    assert rows == TABLES["jobs"]
    assert len(rows) > 500
    assert data(api, "jobs", f"&offset={len(rows)}")[1]["records"] == []


def test_a_missing_value_is_a_missing_field_but_a_known_column(api: FakeApi) -> None:
    body = data(api, "jobs", "&limit=1000")[1]
    columns = {c["name"]: c["type"] for c in body["columns"]}
    assert columns["failure_code"] == "Long"
    assert columns["status"] == "String"
    assert any("failure_code" not in r for r in body["records"])
    assert any("failure_code" in r for r in body["records"])


def test_every_server_has_other_guids_and_the_same_names() -> None:
    one, two = FakeApi(TABLES, TOKEN, seed=1), FakeApi(TABLES, TOKEN, seed=2)
    assert [r.name for r in one.reports.values()] == [r.name for r in two.reports.values()]
    guids = [g for a in (one, two) for r in a.reports.values() for g in (r.guid, r.dataset)]
    assert len(set(guids)) == len(guids)


@pytest.mark.parametrize("query", ["", "&orderby=nothing", "&limit=0", "&offset=-1", "&limit=x"])
def test_an_error_of_the_query_is_a_200_with_failures(api: FakeApi, query: str) -> None:
    api.reports["jobs"].trouble = Trouble(sql_error=not query)
    status, body = data(api, "jobs", query)
    assert status == 200
    assert body["failures"]
    assert (body["columns"], body["records"], body["totalRecordCount"]) == ([], [], 0)


def test_an_unknown_path_or_guid_is_not_found(api: FakeApi) -> None:
    for path in ("/", "/reports/x", "/datasets/x/data", "/reports/x/deploy", "/other"):
        assert call(api, path)[0] == 404
    # A connector with a wrong base must not work here and fail on a real server.
    root = api.url.removesuffix(BASE)
    for base in (root, root + "/api", root + BASE + "x", root + "/x" + BASE):
        api.url = base
        assert call(api, "/reports")[0] == 404


def test_troubles(api: FakeApi) -> None:
    clients = api.reports["clients"]
    clients.trouble = Trouble(unavailable=2)
    assert [data(api, "clients")[0] for _ in range(3)] == [503, 503, 200]
    clients.trouble = Trouble(extra_column=True, wrong_type=True)
    body = data(api, "clients", "&limit=1")[1]
    assert body["columns"][-1]["name"] == "surprise"
    assert "surprise" in body["records"][0]
    assert body["records"][0]["client_id"] == "not a number"
    clients.trouble = Trouble(ignore_limit=True, padding=1000)
    body = data(api, "clients", "&limit=1")[1]
    assert len(body["records"]) == 40
    assert len(json.dumps(body)) > 40_000
    clients.trouble = Trouble(delay=0.2)
    before = time.monotonic()
    data(api, "clients")
    assert time.monotonic() - before >= 0.2
    assert "surprise" not in TABLES["clients"][0]  # the tables themselves stay as they were
