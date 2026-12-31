"""Independent negative tests of a key of more than one column, by another session than its code.

Two rows must never pass as one, and one never as two: the first loses a server of an
application, the second keeps one that is gone.
"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import duckdb
import pytest

from spike.common import store
from spike.common.contract import Column, ContractError, Dataset, Row, Sensitivity
from spike.common.store import Stored, StoreError, Written
from spike.commvault.client import only_key
from spike.synth.tests.contracts import TEXT, column

T0 = datetime(2026, 1, 10, 3, tzinfo=UTC)
DAY = timedelta(days=1)
COLUMNS = (column("app", TEXT), column("ci", TEXT), column("role", TEXT, optional=True))
PAIRS = Stored("synth", Dataset("pairs", "x.pairs", ("app", "ci"), COLUMNS))
SEEN = Stored(
    "synth", Dataset("seen", "x.seen", ("app", "end_utc"), (*COLUMNS, column("end_utc"))), "end_utc"
)


@pytest.fixture
def lake() -> Iterator[duckdb.DuckDBPyConnection]:
    with duckdb.connect() as con:
        con.execute("ATTACH ':memory:' AS lake")
        yield con


def pair(app: str, ci: str, **more: Any) -> Row:
    return {"app": app, "ci": ci} | more


def now(con: duckdb.DuckDBPyConnection) -> set[tuple[Any, ...]]:
    table = PAIRS.table("silver")
    return set(con.execute(f"SELECT app, ci FROM {table} WHERE _valid_to IS NULL").fetchall())


# ---- the contract --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [(), "", ("",), ("app", "app"), ("app", "nothing"), ("app", "APP"), ("app", "role"),
     ("app", "secret"), "app, ci", ("app, ci",)],
)  # fmt: skip
def test_a_key_that_cannot_tell_rows_apart_is_refused(key: Any) -> None:
    secret = Column("secret", TEXT, Sensitivity.SECRET_ADJACENT, required=True)
    with pytest.raises(ContractError, match="the key must be"):
        Dataset("pairs", "x", key, (*COLUMNS, secret))


def test_each_part_of_a_key_is_required_in_each_row() -> None:
    for row in ({"app": "a"}, {"ci": "x"}, pair("a", None), pair(None, "x")):  # type: ignore[arg-type]
        with pytest.raises(ContractError, match="a value is missing"):
            PAIRS.dataset.clean(row)


def test_a_report_of_the_backup_server_takes_one_column() -> None:
    """The pages would come in an order that lets rows fall between them."""
    with pytest.raises(ValueError, match="must be one column"):
        only_key(PAIRS.dataset)
    with pytest.raises(ValueError, match="of integers"):  # a server may order texts another way
        only_key(Dataset("one", "x", ("app",), COLUMNS))
    assert only_key(Dataset("one", "x", ("end_utc",), (*COLUMNS, column("end_utc")))) == "end_utc"


# ---- the store -----------------------------------------------------------------------------

ALIKE = [
    pair("a", "bc"), pair("ab", "c"), pair("abc", ""), pair("", "abc"),
    pair("x", "y"), pair("y", "x"), pair("X", "y"), pair("x ", "y"),
    pair("a, b", "c"), pair("a", "b, c"), pair("'a'", "b"), pair("a", "'b'"),
    pair("NULL", "x"), pair("(a", "b)"), pair("\u00e9", "x"), pair("e\u0301", "x"),
]  # fmt: skip


def test_keys_that_look_alike_stay_apart(lake: duckdb.DuckDBPyConnection) -> None:
    assert store.write(lake, PAIRS, ALIKE, T0) == Written(len(ALIKE), len(ALIKE), 0, 0)
    assert store.write(lake, PAIRS, ALIKE[::-1], T0 + DAY) == Written(len(ALIKE), 0, 0, 0)
    for days, lost in enumerate(ALIKE, 2):
        rest = [row for row in ALIKE if row is not lost]
        assert store.write(lake, PAIRS, rest, T0 + 2 * days * DAY).gone == 1
        assert now(lake) == {(r["app"], r["ci"]) for r in rest}
        assert store.write(lake, PAIRS, ALIKE, T0 + (2 * days + 1) * DAY).new == 1


@pytest.mark.parametrize(
    "rows",
    [
        [pair("a", "x"), pair("a", "x")],
        [pair("a", "x", role="db"), pair("a", "x", role="web")],
        [pair("a", "x"), {"app": "a"}],
        [{"app": "a"}, {"ci": "x"}],
        [{}, pair("a", "x")],
        [{"role": "db"}],
    ],
)
def test_a_pull_with_a_bad_key_changes_nothing(
    lake: duckdb.DuckDBPyConnection, rows: list[Row]
) -> None:
    store.write(lake, PAIRS, [pair("secret-app", "x")], T0)
    with pytest.raises(StoreError, match="a key is missing or there twice") as caught:
        store.write(lake, PAIRS, rows, T0 + DAY)
    assert str(caught.value) == "pairs: a key is missing or there twice"
    assert now(lake) == {("secret-app", "x")}
    pulls = lake.execute("SELECT count(*) FROM lake.bronze._pulls").fetchone()
    assert pulls == (1,)
    assert store.write(lake, PAIRS, [pair("secret-app", "x")], T0 + DAY).changed == 0


def test_the_same_pull_again_is_known_by_the_whole_row(lake: duckdb.DuckDBPyConnection) -> None:
    store.write(lake, PAIRS, [pair("a", "x"), pair("b", "y")], T0)
    assert store.write(lake, PAIRS, [pair("b", "y"), pair("a", "x")], T0) == Written(2, 0, 0, 0)
    with pytest.raises(StoreError, match="another pull with this time"):
        store.write(lake, PAIRS, [pair("a", "y"), pair("b", "x")], T0)


def test_an_event_is_replaced_by_its_whole_key(lake: duckdb.DuckDBPyConnection) -> None:
    def event(app: str, end: int, role: str) -> Row:
        return pair(app, "x", role=role, end_utc=begin + end)

    begin = int(T0.timestamp())

    first = [event("a", 1, "old"), event("a", 2, "old"), event("b", 1, "old")]
    store.write(lake, SEEN, first, T0)
    again = [event("a", 1, "new"), event("b", 2, "new")]
    assert store.write(lake, SEEN, again, T0 + DAY) == Written(2, 1, 1, 0)
    kept = lake.execute(
        f"SELECT app, end_utc - {begin}, role FROM {SEEN.table('silver')}"
    ).fetchall()
    assert sorted(kept) == [("a", 1, "new"), ("a", 2, "old"), ("b", 1, "old"), ("b", 2, "new")]


def test_a_connector_compares_the_whole_key() -> None:
    """Only the whole key tells whether the database sent a row twice."""
    keys = [PAIRS.dataset.key_of(row) for row in ALIKE]
    assert len(set(keys)) == len(ALIKE)
    assert PAIRS.dataset.key_of(pair("a", "x", role="db")) == ("a", "x")
