"""The lake keeps every pull, one history of each row, and nothing for longer than agreed."""

import dataclasses
import json
import os
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest

from hacore.lake import connect_local
from spike.common import store
from spike.common.contract import ContractError, Dataset, Row, Sensitivity
from spike.common.store import Keep, Stored, StoreError, Written
from spike.synth.tests.contracts import CLIENTS, INTEGER, JOBS, TEXT, column, dataset

DAY = timedelta(days=1)
T0 = datetime(2026, 1, 10, 3, tzinfo=UTC)
HOSTS = Stored(
    "synth",
    dataset("hosts", "id", column("id"), column("name", TEXT), column("size", optional=True)),
)
RUNS = Stored(
    "synth",
    dataset("runs", "id", column("id"), column("end_utc"), column("status", TEXT)),
    "end_utc",
)

MEMBERS = Stored(
    "synth",
    Dataset(
        "members",
        "cmdb.members",
        ("app", "ci"),
        (column("app", TEXT), column("ci", TEXT), column("role", TEXT, optional=True)),
    ),
)


@pytest.fixture
def lake(tmp_path: Path) -> Iterator[duckdb.DuckDBPyConnection]:
    folder = os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR") or None
    with duckdb.connect(config={"extension_directory": folder} if folder else {}) as con:
        con.install_extension("ducklake")
    con = connect_local(str(tmp_path / "c.ducklake"), f"{tmp_path}/data/", extension_dir=folder)
    yield con
    con.close()


def host(key: int, name: str = "a", size: int | None = 1) -> Row:
    return {"id": key, "name": name} | ({} if size is None else {"size": size})


def run(key: int, end: datetime = T0, status: str = "ok") -> Row:
    return {"id": key, "end_utc": int(end.timestamp()), "status": status}


def lines(con: duckdb.DuckDBPyConnection) -> list[tuple[object, ...]]:
    """Silver of the hosts: id, name, days from T0 to the start and to the end."""
    return con.execute(
        f"SELECT id, name, date_diff('day', ?::TIMESTAMPTZ, _valid_from), "
        f"date_diff('day', ?::TIMESTAMPTZ, _valid_to) FROM {HOSTS.table('silver')} "
        "ORDER BY id, _valid_from",
        [T0, T0],
    ).fetchall()


def count(con: duckdb.DuckDBPyConnection, stored: Stored, layer: str) -> int:
    return store.number(con, f"SELECT count(*) FROM {stored.table(layer)}")


def current(con: duckdb.DuckDBPyConnection, stored: Stored) -> duckdb.DuckDBPyRelation:
    """The rows as the source has them now. Only here: the store gives rows to nobody."""
    where = "" if stored.time else " WHERE _valid_to IS NULL"
    names = store.quoted(list(stored.columns))
    return con.sql(f"SELECT {names} FROM {stored.table('silver')}{where}")


def on_disk(folder: Path) -> str:
    """Every value in every data file, also in those that no table uses any more."""
    with duckdb.connect() as con:
        files = [str(f) for f in folder.rglob("*.parquet")]
        return " ".join(str(con.execute("FROM read_parquet(?)", [f]).fetchall()) for f in files)


def test_a_snapshot_keeps_the_history_of_each_row(lake: duckdb.DuckDBPyConnection) -> None:
    assert store.write(lake, HOSTS, [host(1), host(2), host(3)], T0) == Written(3, 3, 0, 0)
    second = store.write(lake, HOSTS, [host(1), host(2, "b"), host(4)], T0 + DAY)
    assert second == Written(3, 1, 1, 1)
    assert store.write(lake, HOSTS, [host(3, "c"), host(1)], T0 + 2 * DAY) == Written(2, 1, 0, 2)
    assert lines(lake) == [
        (1, "a", 0, None),
        (2, "a", 0, 1),
        (2, "b", 1, 2),
        (3, "a", 0, 1),
        (3, "c", 2, None),
        (4, "a", 1, 2),
    ]
    assert sorted(current(lake, HOSTS).fetchall()) == [(1, "a", 1), (3, "c", 1)]
    assert count(lake, HOSTS, "bronze") == 8


def test_a_key_of_two_columns(lake: duckdb.DuckDBPyConnection) -> None:
    def member(app: str, ci: str, **more: str) -> Row:
        return {"app": app, "ci": ci} | more

    first = [member("a", "x"), member("a", "y"), member("b", "x")]
    assert store.write(lake, MEMBERS, first, T0) == Written(3, 3, 0, 0)
    second = [member("a", "x"), member("a", "y", role="db"), member("b", "z")]
    assert store.write(lake, MEMBERS, second, T0 + DAY) == Written(3, 1, 1, 1)
    now = current(lake, MEMBERS).order("app, ci").fetchall()
    assert now == [("a", "x", None), ("a", "y", "db"), ("b", "z", None)]
    assert count(lake, MEMBERS, "silver") == 5
    for wrong in ([member("a", "x")] * 2, [{"app": "a"}], [{"ci": "x"}]):
        with pytest.raises(StoreError, match="missing or there twice"):
            store.write(lake, MEMBERS, wrong, T0 + 2 * DAY)


def test_a_value_that_disappears_is_a_change(lake: duckdb.DuckDBPyConnection) -> None:
    store.write(lake, HOSTS, [host(1, size=None)], T0)
    assert store.write(lake, HOSTS, [host(1, size=None)], T0 + DAY) == Written(1, 0, 0, 0)
    assert store.write(lake, HOSTS, [host(1)], T0 + 2 * DAY).changed == 1
    assert store.write(lake, HOSTS, [host(1, size=None)], T0 + 3 * DAY).changed == 1


def test_an_event_is_there_once_in_its_last_form(lake: duckdb.DuckDBPyConnection) -> None:
    store.write(lake, RUNS, [run(1), run(2, status="running")], T0)
    # The next pull has a later window: a run that is not in it stays.
    again = store.write(lake, RUNS, [run(2), run(3)], T0 + DAY)
    assert again == Written(2, 1, 1, 0)
    rows = current(lake, RUNS).fetchall()
    assert sorted((r[0], r[2]) for r in rows) == [(1, "ok"), (2, "ok"), (3, "ok")]
    assert store.write(lake, RUNS, [], T0 + 2 * DAY) == Written(0, 0, 0, 0)


@pytest.mark.parametrize("stored", [HOSTS, RUNS])
def test_the_same_pull_again_changes_nothing(
    lake: duckdb.DuckDBPyConnection, stored: Stored
) -> None:
    rows = [host(1)] if stored is HOSTS else [run(1)]
    store.write(lake, stored, rows, T0)
    assert store.write(lake, stored, rows, T0) == Written(1, 0, 0, 0)
    assert (count(lake, stored, "bronze"), count(lake, stored, "silver")) == (1, 1)
    with pytest.raises(StoreError, match="newer pull"):
        store.write(lake, stored, rows, T0 - DAY)


def test_another_pull_with_the_same_time_is_refused(lake: duckdb.DuckDBPyConnection) -> None:
    first = [host(1), host(2, size=None)]
    store.write(lake, HOSTS, first, T0)
    # As many rows, but not the same ones: silence would lose them.
    for other in ([host(1), host(3)], [host(1, "b"), host(2, size=None)], [host(1), host(2)]):
        with pytest.raises(StoreError, match="another pull"):
            store.write(lake, HOSTS, other, T0)
    assert store.write(lake, HOSTS, first[::-1], T0) == Written(2, 0, 0, 0)
    assert count(lake, HOSTS, "bronze") == count(lake, HOSTS, "silver") == 2
    # The rows of the pull are gone, so nobody can say that it is the same one.
    store.expire(lake, [HOSTS], T0 + 40 * DAY)
    with pytest.raises(StoreError, match="another pull"):
        store.write(lake, HOSTS, first, T0)


def test_an_empty_snapshot_does_not_end_every_row(lake: duckdb.DuckDBPyConnection) -> None:
    assert store.write(lake, HOSTS, [], T0) == Written(0, 0, 0, 0)
    with pytest.raises(StoreError, match="another pull with this time"):
        store.write(lake, HOSTS, [host(1)], T0)
    store.write(lake, HOSTS, [host(1)], T0 + DAY)
    with pytest.raises(StoreError, match="empty snapshot"):
        store.write(lake, HOSTS, [], T0 + 2 * DAY)
    assert lines(lake) == [(1, "a", 1, None)]


def test_a_failed_write_leaves_nothing(
    lake: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.write(lake, HOSTS, [host(1)], T0)
    with pytest.raises(StoreError, match="there twice"):
        store.write(lake, HOSTS, [host(2), host(2)], T0 + DAY)
    with pytest.raises(StoreError) as caught:
        store.write(lake, HOSTS, [{"id": "secret-value", "name": "a"}], T0 + DAY)
    assert "secret-value" not in str(caught.value)
    assert caught.value.__suppress_context__

    real = store.merge

    def broken(*args: object) -> Written:
        real(*args)  # type: ignore[arg-type]
        raise RuntimeError("the process ends before the commit")

    monkeypatch.setattr(store, "merge", broken)
    with pytest.raises(RuntimeError):
        store.write(lake, HOSTS, [host(2)], T0 + DAY)
    assert lines(lake) == [(1, "a", 0, None)]
    assert count(lake, HOSTS, "bronze") == 1


def test_odd_texts_and_numbers_come_back_the_same(lake: duckdb.DuckDBPyConnection) -> None:
    texts = ["", "'); DROP TABLE x; --", 'ř\u202e\n\t"', "null", "2026-01-01", "x" * 10_000, "\0a"]
    rows = [host(i, t, 2**63 - 1 - i) for i, t in enumerate(texts)]
    store.write(lake, HOSTS, rows, T0)
    assert sorted(current(lake, HOSTS).fetchall()) == [tuple(r.values()) for r in rows]
    assert store.write(lake, HOSTS, rows, T0 + DAY).changed == 0


def test_old_rows_leave_the_tables_and_the_files(
    lake: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    store.write(lake, HOSTS, [host(1, "stays"), host(2, "ended-old"), host(3, "ended-new")], T0)
    store.write(lake, HOSTS, [host(1, "stays"), host(3, "ended-new")], T0 + DAY)
    store.write(lake, HOSTS, [host(1, "stays")], T0 + 20 * DAY)
    store.write(
        lake, RUNS, [run(1, T0, "run-old"), run(2, T0 + 20 * DAY, "run-new")], T0 + 20 * DAY
    )
    assert "ended-old" in on_disk(tmp_path)

    keep, none = Keep(5 * DAY, 10 * DAY), timedelta(0)
    now = T0 + 22 * DAY
    deleted = store.expire(lake, [HOSTS, RUNS], now, keep=keep, snapshots=none, grace=none)
    assert deleted == {
        "bronze.synth__hosts": 5,
        "silver.synth__hosts": 1,
        "bronze.synth__runs": 0,
        "silver.synth__runs": 1,
    }
    assert [line[1] for line in lines(lake)] == ["stays", "ended-new"]
    assert [r[2] for r in current(lake, RUNS).fetchall()] == ["run-new"]
    # The run is still in the last pull, which is kept for its own time.
    store.expire(lake, [HOSTS, RUNS], now + 4 * DAY, keep=keep, snapshots=none, grace=none)
    left = on_disk(tmp_path)
    kept = {v: v in left for v in ("stays", "run-new", "ended-old", "run-old")}
    assert kept == {"stays": True, "run-new": True, "ended-old": False, "run-old": False}


@pytest.mark.parametrize("stored", [HOSTS, RUNS])
def test_an_older_pull_is_refused_after_the_newest_expired(
    lake: duckdb.DuckDBPyConnection, stored: Stored
) -> None:
    rows = [host(1)] if stored is HOSTS else [run(1)]
    store.write(lake, stored, rows, T0)
    store.write(lake, stored, rows, T0 + 2 * DAY)
    store.expire(lake, [stored], T0 + 40 * DAY)
    assert count(lake, stored, "bronze") == 0
    with pytest.raises(StoreError, match="newer pull"):
        store.write(lake, stored, rows, T0 + DAY)


def test_what_nobody_lists_any_more_is_deleted_too(lake: duckdb.DuckDBPyConnection) -> None:
    store.write(lake, HOSTS, [host(1), host(2)], T0)
    store.write(lake, HOSTS, [host(1)], T0 + DAY)
    store.write(lake, RUNS, [run(1, T0 + 9999 * DAY)], T0)

    def left() -> list[int]:
        return [count(lake, s, layer) for s in (HOSTS, RUNS) for layer in ("bronze", "silver")]

    # The ended row goes a year after its end, a current one a year after the last pull.
    store.expire(lake, [], T0 + 366 * DAY)
    assert left() == [0, 2, 0, 0]
    store.expire(lake, [], T0 + 366 * DAY + timedelta(hours=1))
    assert left() == [0, 0, 0, 0]


def test_a_current_row_stays_while_it_is_pulled(lake: duckdb.DuckDBPyConnection) -> None:
    store.write(lake, HOSTS, [host(1)], T0)
    store.write(lake, HOSTS, [host(1)], T0 + 300 * DAY)
    assert store.expire(lake, [HOSTS], T0 + 500 * DAY)["silver.synth__hosts"] == 0


def test_a_contract_that_changed_does_not_stop_the_deletion(
    lake: duckdb.DuckDBPyConnection,
) -> None:
    store.write(lake, HOSTS, [host(1)], T0)
    store.write(lake, RUNS, [run(1)], T0)
    other = dataclasses.replace(HOSTS, dataset=dataset("hosts", "id", column("id")))
    late = dataclasses.replace(
        RUNS, dataset=dataset("runs", "id", column("id"), column("at_utc")), time="at_utc"
    )
    deleted = store.expire(lake, [other, late], T0 + 400 * DAY)
    assert deleted == {
        "bronze.synth__hosts": 1,
        "bronze.synth__runs": 1,
        "silver.synth__hosts": 1,
        "silver.synth__runs": 1,
    }


def test_an_empty_lake_can_be_cleaned(lake: duckdb.DuckDBPyConnection) -> None:
    assert store.expire(lake, [HOSTS, RUNS], T0) == {}


def test_an_event_from_the_future_does_not_stay_for_ever(lake: duckdb.DuckDBPyConnection) -> None:
    store.write(lake, RUNS, [run(1, T0 + 9999 * DAY)], T0)
    assert store.expire(lake, [RUNS], T0 + 364 * DAY)["silver.synth__runs"] == 0
    assert store.expire(lake, [RUNS], T0 + 366 * DAY)["silver.synth__runs"] == 1


def test_a_changed_contract(lake: duckdb.DuckDBPyConnection) -> None:
    store.write(lake, HOSTS, [host(1)], T0)
    more = dataclasses.replace(HOSTS.dataset, columns=(*HOSTS.dataset.columns, column("os", TEXT)))
    wider = dataclasses.replace(HOSTS, dataset=more)
    assert store.write(lake, wider, [host(1) | {"os": "linux"}], T0 + DAY).changed == 1
    # A column that is not loaded any more is data somebody must remove, not hide.
    with pytest.raises(StoreError, match="do not fit the contract: os"):
        store.write(lake, HOSTS, [host(1)], T0 + 2 * DAY)


class Watched:
    """The connection, with the values that were given to the engine."""

    def __init__(self, con: duckdb.DuckDBPyConnection) -> None:
        self._con = con
        self.given: list[str] = []

    def execute(self, sql: str, *more: Any) -> Any:
        self.given.append(f"{sql} {more}")
        return self._con.execute(sql, *more)


def test_the_rows_of_a_pull_are_in_no_file_of_their_own(
    lake: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A killed process could not delete it, and it would hold the rows as plain text."""

    def refused(*_: object, **__: object) -> None:
        raise AssertionError("a file was made")

    for name in ("mkstemp", "NamedTemporaryFile", "TemporaryFile", "TemporaryDirectory"):
        monkeypatch.setattr(tempfile, name, refused)
    monkeypatch.setattr("builtins.open", refused)
    assert store.write(lake, HOSTS, [host(1)], T0).new == 1


def test_every_value_arrives_as_it_was(lake: duckdb.DuckDBPyConnection) -> None:
    """Also in a pull that goes to the engine in more than one part."""
    texts = ["null", "5", '{"a": 1}', "", " x ", '\\ "\n\x00\U0001f600', "2026-01-01"]
    rows = [host(n, texts[n % len(texts)], None) for n in range(store.STAGED + 3)]
    rows += [host(2**63 - 1, "x", -(2**63)), host(-(2**63), "x", 0)]
    assert store.write(lake, HOSTS, rows, T0).new == len(rows)
    stored = lake.execute(f"SELECT id, name, size FROM {HOSTS.table('silver')}").fetchall()
    assert set(stored) == {(r["id"], r["name"], r.get("size")) for r in rows}


def test_an_event_that_is_too_old_is_not_kept(lake: duckdb.DuckDBPyConnection) -> None:
    """The first second that stays, the last that does not, and one that is corrected."""
    limit = T0 - Keep().silver
    second = timedelta(seconds=1)
    rows = [run(1, limit), run(2, limit - second), run(3, T0)]
    assert store.write(lake, RUNS, rows, T0) == Written(3, 2, 0, 0)
    ids = f"SELECT id FROM {RUNS.table('silver')} ORDER BY id"
    assert lake.execute(ids).fetchall() == [(1,), (3,)]
    assert store.expire(lake, [RUNS], T0)["silver.synth__runs"] == 0  # both draw the same line
    late = T0 + timedelta(minutes=1)
    assert store.write(lake, RUNS, [run(3, limit - DAY)], late) == Written(1, 0, 1, 0)
    assert lake.execute(ids).fetchall() == [(1,)]
    short = Keep(silver=DAY)
    assert store.write(lake, RUNS, [run(4, T0 - 2 * DAY)], late + DAY, keep=short).new == 0
    raw = f"SELECT count(*) FROM {RUNS.table('bronze')}"
    assert lake.execute(raw).fetchone() == (5,)  # raw rows go by the time they were loaded


@pytest.mark.parametrize("foreign", ["'some-value' AS a", "'2020-01-01' AS _loaded_at"])
def test_a_foreign_table_does_not_stop_the_deletion(
    lake: duckdb.DuckDBPyConnection, foreign: str
) -> None:
    store.write(lake, HOSTS, [host(1)], T0)
    lake.execute(f"CREATE TABLE lake.bronze.aaa AS SELECT {foreign}")
    with pytest.raises(StoreError, match=r"without a time in _loaded_at: bronze\.aaa$"):
        store.expire(lake, [HOSTS], T0 + timedelta(days=400))
    for layer in store.LAYERS:
        assert lake.execute(f"SELECT count(*) FROM {HOSTS.table(layer)}").fetchone() == (0,)
    assert lake.execute("SELECT count(*) FROM lake.bronze.aaa").fetchone() == (1,)


def test_a_secret_column_has_no_place(lake: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    hidden = dataclasses.replace(column("token", TEXT), sensitivity=Sensitivity.SECRET_ADJACENT)
    stored = Stored(
        "synth",
        dataclasses.replace(HOSTS.dataset, columns=(*HOSTS.dataset.columns, hidden)),
    )
    assert "token" not in stored.columns
    watched = Watched(lake)
    # Also when a caller forgets the check of the contract, which would drop the value.
    row = host(1, "seen-value") | {"token": "secret-value"}
    store.write(watched, stored, [row], T0)  # type: ignore[arg-type]
    for text in ("".join(watched.given), on_disk(tmp_path)):
        assert "seen-value" in text
        assert "secret-value" not in text
    for layer in store.LAYERS:
        assert "secret-value" not in str(lake.sql(f"FROM {stored.table(layer)}").fetchall())


def test_only_the_server_reads_the_store() -> None:
    """The tables hold personal data. The server shows the confirmed columns that are none;
    another reader is a decision of its own. The daily run shows none, the rehearsal reads
    only what it made itself, and the evaluation stores synthetic rows only."""
    spike = Path(store.__file__).parents[1]
    readers = {
        str(file.relative_to(spike))
        for file in spike.rglob("*.py")
        if "tests" not in file.parts
        and any(w in file.read_text(encoding="utf-8") for w in ("common.store", "import store"))
    }
    assert readers == {
        "daily.py",
        "evaluation/backups.py",
        "rehearsal.py",
        "server/data.py",
        "server/server.py",
    }


@pytest.mark.parametrize(
    ("source", "name", "time"),
    [
        ('a"b', "x", None),
        ("a__b", "x", None),
        ("a", "x y", None),
        ("a", "x", "name"),
        ("a", "x", "no"),
    ],
)
def test_a_wrong_description_is_refused(source: str, name: str, time: str | None) -> None:
    columns = (column("id"), column("name", TEXT))
    with pytest.raises(ContractError):
        Stored(source, Dataset(name, "r", "id", columns), time)
    with pytest.raises(ContractError):
        Stored("a", Dataset("x", "r", "id", (*columns, column("_valid_to", INTEGER))))


def test_the_tables_of_the_synthetic_source(lake: duckdb.DuckDBPyConnection) -> None:
    client = {c.name: 1 if c.type is INTEGER else "x" for c in CLIENTS.columns}
    job = {c.name: 1 if c.type is INTEGER else "x" for c in JOBS.columns}
    assert store.write(lake, Stored("synth", CLIENTS), [client], T0).new == 1
    assert current(lake, Stored("synth", CLIENTS)).fetchall() == [tuple(client.values())]
    job["end_utc"] = int(T0.timestamp())
    jobs = Stored("synth", JOBS, "end_utc")
    assert store.write(lake, jobs, [json.loads(json.dumps(job))], T0).new == 1
