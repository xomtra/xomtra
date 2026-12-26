"""Independent negative tests of the pages and the list of reports (#443), by another session
than its code.

The transport has its own tests (``test_client_negative.py``). Here a server in the same
process gives the pages, so that all small cases can be tried and not only some.
"""

import itertools
import json
import random
from collections.abc import Callable, Iterable
from dataclasses import replace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from spike.common.contract import Column, ContractError, Dataset, Sensitivity, Type
from spike.common.source import Pull, SourceError
from spike.commvault.client import OVERLAP, Limits, ReportApi
from spike.synth.tests.signing import approve

SQL, SERVER_TEXT = "SELECT 1", "text-of-the-server"
REPORT, DATA = "11111111-2222-3333-4444-555555555555", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
Record = dict[str, Any]


def known(name: str, kind: Type) -> Column:
    return Column(name, kind, Sensitivity.NONE, required=True, confirmed=True, purpose="test")


def things(key: str = "id") -> Dataset:
    columns = (
        known("id", Type.INTEGER),
        known("version", Type.INTEGER),
        known("share", Type.NUMBER),
        known("label", Type.TEXT),
        known("active", Type.BOOLEAN),
    )
    return Dataset("things", "things_report", key, columns)


THINGS = things()


def record(key: Any, version: int = 0) -> Record:
    return {"id": key, "version": version, "share": 0.5, "label": "thing", "active": True}


def records(keys: Iterable[int]) -> list[Record]:
    return [record(key) for key in keys]


class Server(ReportApi):
    """A connector whose server is ``rows``: each page is a slice of them in the order of the
    key. ``between(page number)`` runs before each page but the first."""

    def __init__(
        self, rows: list[Record], page_rows: int = 4, limits: Limits | None = None
    ) -> None:
        whole = replace(limits or Limits(), page_rows=page_rows, tries=1)
        super().__init__("https://127.0.0.1", "token", approve({THINGS.report: SQL}), limits=whole)
        self.rows = rows
        self.offsets: list[int] = []
        self.between: Callable[[int], None] = lambda _number: None
        self.listed: Any = {"reports": [{"reportName": THINGS.report, "guid": REPORT}]}

    def _read(self, target: str) -> bytes:
        url = urlsplit(target)
        if url.path == "/reports":
            return json.dumps(self.listed).encode()
        if url.path == f"/reports/{REPORT}":
            return json.dumps(DEFINITION).encode()
        query = {name: values[0] for name, values in parse_qs(url.query).items()}
        assert query["orderby"] == "id"
        if self.offsets:
            self.between(len(self.offsets))
        self.offsets.append(int(query["offset"]))
        return json.dumps(self.page(self.offsets[-1], int(query["limit"]))).encode()

    def page(self, offset: int, limit: int) -> Record:
        return self.answer(self.ordered()[offset : offset + limit])

    def answer(self, part: list[Record], **more: Any) -> Record:
        columns = [{"name": name} for name in record(0)]
        return {"columns": columns, "totalRecordCount": len(self.rows), "records": part} | more

    def ordered(self) -> list[Record]:
        return sorted(self.rows, key=lambda row: row["id"])


DEFINITION = {
    "guid": REPORT,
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


def keys(pull: Pull) -> list[int]:
    return [row["id"] for row in pull.rows]


def pulled(server: Server) -> Pull | None:
    """None when the connector refused, which is always safe: nothing is stored."""
    try:
        return server.pull(THINGS)
    except SourceError:
        return None


# ---- rows that come and go -----------------------------------------------------------------


@pytest.mark.parametrize("page_rows", [2, 3, 4, 5])
def test_no_change_between_two_pages_loses_a_row_that_stays(page_rows: int) -> None:
    """Every way in which any of 6 rows go and any of 7 others come, before the second page."""
    before = [10, 20, 30, 40, 50, 60]
    places = [5, 15, 25, 35, 45, 55, 65]
    changes = [
        (set(gone), came)
        for gone in subsets(before)
        for came in subsets(places)
        if len(gone) + len(came) <= 5
    ]
    whole, after = 0, list[Record]()
    server = Server([], page_rows)

    def change(number: int) -> None:
        if number == 1:
            server.rows = after

    server.between = change
    for gone, came in changes:
        server.rows, server.offsets = records(before), []
        after = records([*(k for k in before if k not in gone), *came])
        pull = pulled(server)
        if pull is None:
            continue
        whole += 1
        found = keys(pull)
        assert found == sorted(set(found)), (gone, came)
        assert set(before) - gone <= set(found), (gone, came)
        assert set(found) <= {*before, *came}, (gone, came)
    assert whole > len(changes) / 10  # or the test would pass by refusing


def subsets(values: list[int]) -> list[tuple[int, ...]]:
    return [s for n in range(len(values) + 1) for s in itertools.combinations(values, n)]


@pytest.mark.parametrize("seed", range(8))
def test_large_pages_lose_nothing_when_rows_go_where_it_hurts_most(seed: int) -> None:
    """Pages of the real size. Up to 99 rows go before each one, all in front of the last row
    that was read, and every row has another version for each page."""
    rng = random.Random(seed)  # noqa: S311 (test data)
    server = Server(records(range(0, 40_000, 10)), Limits().page_rows)
    always, version = {row["id"] for row in server.rows}, 0
    seen: set[tuple[int, int]] = {(row["id"], 0) for row in server.rows}

    def change(_number: int) -> None:
        nonlocal version
        version += 1
        read = server.offsets[-1] + Limits().page_rows
        rows = server.ordered()
        gone = set(rng.sample(range(read), rng.choice([0, 50, OVERLAP - 1])))
        kept = [row["id"] for n, row in enumerate(rows) if n not in gone]
        always.intersection_update(kept)
        new = {10 * rng.randrange(4000) + rng.randrange(1, 10) for _ in range(rng.randrange(50))}
        server.rows = [record(key, version) for key in {*kept, *new}]
        seen.update((row["id"], version) for row in server.rows)

    server.between = change
    pull = server.pull(THINGS)
    found = keys(pull)
    assert version >= 4
    assert found == sorted(set(found))
    assert always <= set(found)
    assert {(row["id"], row["version"]) for row in pull.rows} <= seen


@pytest.mark.parametrize(
    ("change", "whole"),
    [
        pytest.param(lambda rows: rows[OVERLAP - 1 :], True, id="99-gone"),
        pytest.param(lambda rows: rows[OVERLAP:], False, id="100-gone"),
        pytest.param(lambda rows: records(range(-899, 0)) + rows, True, id="899-came"),
        pytest.param(lambda rows: records(range(-900, 0)) + rows, False, id="900-came"),
        pytest.param(lambda _rows: [], False, id="all-gone"),
        pytest.param(lambda _rows: records(range(5000, 7000)), False, id="all-others"),
    ],
)
def test_the_border_of_what_may_change_before_a_page(
    change: Callable[[list[Record]], list[Record]], whole: bool
) -> None:
    server = Server(records(range(2000)), Limits().page_rows)

    def once(number: int) -> None:
        if number == 1:
            server.rows = change(server.rows)

    server.between = once
    pull = pulled(server)
    assert (pull is not None) == whole
    if pull:
        assert set(range(2000)) <= set(keys(pull))


@pytest.mark.parametrize("gone", [1, 2, 3, 4, 5])
def test_rows_that_go_at_the_end_never_cut_what_stays(gone: int) -> None:
    server = Server(records(range(9)), 4)
    server.between = lambda _number: setattr(server, "rows", records(range(9 - gone)))
    pull = pulled(server)
    assert pull is None or set(range(9 - gone)) <= set(keys(pull))


def test_a_report_that_always_grows_ends_at_the_limit_of_rows() -> None:
    server = Server(records(range(10)), 4, Limits(rows=60))
    server.between = lambda _number: server.rows.extend(
        records(range(len(server.rows), len(server.rows) + 4))
    )
    with pytest.raises(SourceError, match="more rows than allowed"):
        server.pull(THINGS)
    assert len(server.offsets) < 40


def test_a_server_that_gives_one_new_row_a_page_does_not_go_on_for_ever() -> None:
    """New rows in front push the others back, so that each page has only one to add."""
    server = Server(records(range(1000)), 4, Limits(pull_bytes=20_000))
    server.between = lambda number: server.rows.append(record(-number))
    with pytest.raises(SourceError, match="the pull is larger than allowed"):
        server.pull(THINGS)
    assert len(server.offsets) < 60


# ---- a server that does not do what it was asked -------------------------------------------


@pytest.mark.parametrize("page_rows", range(2, 14))
@pytest.mark.parametrize(
    "order",
    [
        pytest.param(lambda row: str(row["id"]), id="as-text"),
        pytest.param(lambda row: -row["id"], id="falling"),
        pytest.param(lambda row: (abs(row["id"] - 15), row["id"]), id="by-size"),
        pytest.param(lambda row: row["id"] % 2, id="another-column"),
    ],
)
def test_another_order_of_the_rows_is_refused(
    page_rows: int, order: Callable[[Record], Any]
) -> None:
    class Other(Server):
        def ordered(self) -> list[Record]:
            return sorted(self.rows, key=order)

    assert pulled(Other(records(range(1, 31)), page_rows)) is None


class SortsEachPage(Server):
    """Cuts the page out of the rows as they lie there and orders only what it has cut."""

    def page(self, offset: int, limit: int) -> Record:
        part = self.rows[offset : offset + limit]
        return self.answer(sorted(part, key=lambda row: row["id"]))


def test_rows_that_a_server_orders_only_inside_a_page_are_not_lost() -> None:
    """Nothing changes during the pull. Row 3 lies behind row 10 and comes with page two."""
    server = SortsEachPage(records([1, 2, 9, 10, 3, 11]), 4)
    pull = pulled(server)
    assert pull is None or set(keys(pull)) == {1, 2, 3, 9, 10, 11}


@pytest.mark.parametrize("cap", [1, 2, 3])
def test_a_server_that_gives_smaller_pages_than_asked_for_is_refused(cap: int) -> None:
    class Capped(Server):
        def page(self, offset: int, limit: int) -> Record:
            return super().page(offset, min(limit, cap))

    assert pulled(Capped(records(range(9)), 4)) is None


@pytest.mark.parametrize("shift", [-3, -1, 1, 2, 5])
def test_a_server_that_counts_the_offset_another_way_loses_no_row(shift: int) -> None:
    class Shifted(Server):
        def page(self, offset: int, limit: int) -> Record:
            return super().page(max(offset + shift, 0), limit)

    pull = pulled(Shifted(records(range(20)), 6))
    assert pull is None or keys(pull) == list(range(20))


def test_a_count_that_falls_to_the_end_of_a_page_does_not_end_the_report() -> None:
    """The rows are all there, only the number is wrong: 14 of 20 would look deleted."""

    class Miscounts(Server):
        def page(self, offset: int, limit: int) -> Record:
            part = super().page(offset, limit)
            return part | ({"totalRecordCount": offset + limit} if offset else {})

    pull = pulled(Miscounts(records(range(20)), 4))
    assert pull is None or keys(pull) == list(range(20))


# ---- a fault in the rows that are read twice -----------------------------------------------

BAD_KEYS: list[Any] = [None, True, 2.0, "2", [2], 2**63, SERVER_TEXT]


@pytest.mark.parametrize("place", [0, 1, 2, 3], ids=["overlap", "last-seen", "new", "end"])
@pytest.mark.parametrize("key", BAD_KEYS)
def test_a_key_of_a_later_page_that_is_none_refuses_the_pull(place: int, key: Any) -> None:
    """Also where the row would be dropped as one that was read before."""

    class Damaged(Server):
        def page(self, offset: int, limit: int) -> Record:
            found = super().page(offset, limit)
            if offset:
                found["records"][place] = record(key)
            return found

    with pytest.raises(ContractError) as err:
        Damaged(records(range(6)), 4).pull(THINGS)
    assert SERVER_TEXT not in str(err.value)


@pytest.mark.parametrize("place", [0, 1])
def test_a_damaged_row_is_refused_though_it_was_read_before(place: int) -> None:
    class Damaged(Server):
        def page(self, offset: int, limit: int) -> Record:
            found = super().page(offset, limit)
            if offset:
                found["records"][place]["label"] = 5
            return found

    with pytest.raises(ContractError):
        Damaged(records(range(6)), 4).pull(THINGS)


def test_a_row_that_is_read_twice_is_the_one_that_was_read_first() -> None:
    """Or a row of an early page could be younger than those next to it in the same page."""
    server = Server(records(range(6)), 4)
    server.between = lambda number: setattr(server, "rows", [record(n, number) for n in range(6)])
    versions = [row["version"] for row in server.pull(THINGS).rows]
    assert server.offsets == [0, 2]
    assert versions == [0, 0, 0, 0, 1, 1]


@pytest.mark.parametrize("double", range(6))
def test_a_key_that_two_rows_share_is_refused_wherever_the_pages_end(double: int) -> None:
    for page_rows in range(2, 9):
        assert pulled(Server(records([*range(6), double]), page_rows)) is None


def test_the_smallest_and_the_largest_key_keep_their_place() -> None:
    ends = [-(2**63), -1, 0, 1, 2**53, 2**53 + 1, 2**63 - 1]
    for page_rows in range(2, 9):
        assert keys(Server(records(ends), page_rows).pull(THINGS)) == ends


@pytest.mark.parametrize("key", ["share", "label", "active"])
def test_a_key_that_is_no_integer_causes_no_request(key: str) -> None:
    server = Server(records(range(3)))
    server.listed = SERVER_TEXT  # would be another error
    with pytest.raises(ValueError, match="one column of integers"):
        server.pull(things(key))


@pytest.mark.parametrize("page_rows", [1, 0, -1, -1000])
def test_no_setting_leaves_the_pages_without_an_overlap(page_rows: int) -> None:
    with pytest.raises(ValueError, match="at least two rows"):
        Limits(page_rows=page_rows)


# ---- the list of reports -------------------------------------------------------------------

ENTRY = {"reportName": THINGS.report, "guid": REPORT}


@pytest.mark.parametrize(
    "listed",
    [
        [ENTRY],
        [{"reports": [ENTRY]}],
        {"reports": {"reports": [ENTRY]}},
        {"reports": ENTRY},
        {"reports": {REPORT: ENTRY}},
        {"reports": json.dumps([ENTRY])},
        {"Reports": [ENTRY]},
        {"reports ": [ENTRY]},
        {"userHistory": [ENTRY]},
        {"reports": None, "userHistory": [ENTRY]},
        {"reports": False},
        {"reports": 0},
        {"errorMessage": SERVER_TEXT},
        SERVER_TEXT,
        None,
    ],
)
def test_a_list_of_another_shape_is_an_error_of_its_own(listed: Any) -> None:
    server = Server(records(range(3)))
    server.listed = listed
    with pytest.raises(SourceError) as err:
        server.pull(THINGS)
    assert str(err.value) == "things_report: the server gave no list of reports"
    assert server.offsets == []


@pytest.mark.parametrize(
    ("listed", "count"),
    [
        ({"reports": [], "userHistory": [ENTRY]}, 0),
        ({"reports": [[ENTRY]]}, 0),
        ({"reports": [{"report": ENTRY}]}, 0),
        ({"reports": [THINGS.report, REPORT]}, 0),
        ({"reports": [ENTRY, ENTRY]}, 2),
    ],
)
def test_only_the_list_itself_names_a_report(listed: Any, count: int) -> None:
    server = Server(records(range(3)))
    server.listed = listed
    with pytest.raises(SourceError, match=f": {count} reports with this name"):
        server.pull(THINGS)
    assert server.offsets == []


def test_the_history_of_a_user_does_not_count_as_a_second_report() -> None:
    server = Server(records(range(6)))
    server.listed = {"reports": [ENTRY], "userHistory": [ENTRY, {"reportName": SERVER_TEXT}]}
    assert keys(server.pull(THINGS)) == list(range(6))


def test_a_list_that_loses_its_shape_during_the_pull_gives_no_row() -> None:
    server = Server(records(range(6)))
    server.between = lambda _number: setattr(server, "listed", [ENTRY])
    with pytest.raises(SourceError, match="gave no list of reports"):
        server.pull(THINGS)
    assert len(server.offsets) == 2
