"""Data older than its period is nowhere in the lake, also after a deletion that was killed.

Written by another session than the author of ``store.py`` and ``daily.py`` (ADR 104, 140 part
B), before that session read the tests of the author. The rows are looked for where they lie:
in every data file, in every table of the catalog and in every version one can still ask for.
The program is killed with SIGKILL, and days pass by making the lake older, not by shorter
periods, so what is tested are the periods of ``daily``.
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest

from hacore.lake import connect_local, install_extensions
from spike.common import store
from spike.common.contract import Dataset
from spike.common.source import Pull, SourceError
from spike.common.store import Stored
from spike.daily import Job, Report, daily
from spike.synth.tests import contracts

CLIENTS = Stored("commvault", contracts.CLIENTS)
JOBS = Stored("commvault", contracts.JOBS, "end_utc")
CI = Stored("cmdb", contracts.CI)
ALL = (CLIENTS, JOBS, CI)
NOW = datetime(2026, 6, 1, 3, tzinfo=UTC)
DAY = timedelta(days=1)
OLD = "gone-after-its-period"  # part of every text that must not be found
NEW = "still-in-its-period"
# "a daily run is late by two days at most" (``store.expire``)
LATE = 2
ROOT = Path(__file__).parents[3]
type Rows = dict[str, list[dict[str, Any]]]


@pytest.fixture(scope="module", autouse=True)
def _extensions() -> None:
    if not os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR"):
        install_extensions()


def client(number: int, name: str) -> dict[str, Any]:
    texts = dict.fromkeys(("display_name", "host_name", "ip", "os", "owner"), f"{name}-{number}")
    return {"client_id": number, "plan_id": 1} | texts


def job(number: int, end: datetime, status: str) -> dict[str, Any]:
    at = int(end.timestamp())
    known = {"job_id": number, "client_id": 1, "plan_id": 1, "level": "full"}
    return known | {"status": status, "start_utc": at - 60, "end_utc": at}


def item(name: str) -> dict[str, Any]:
    texts = dict.fromkeys(("ci_id", "name", "owner", "status", "description"), name)
    return texts | {"backup_required": True}


def opened(folder: Path) -> duckdb.DuckDBPyConnection:
    catalog = str(folder / "lake.ducklake")
    extensions = os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR")
    return connect_local(catalog, f"{folder}/data/", extension_dir=extensions)


class Given:
    """A connector that gives these rows, or has an outage."""

    def __init__(self, rows: Rows | None) -> None:
        self._rows = rows

    def pull(self, dataset: Dataset) -> Pull:
        if self._rows is None:
            raise SourceError(f"{dataset.name}: no answer")
        return Pull(self._rows[dataset.name], [])


PRESENT: Rows = {
    "clients": [client(n, NEW) for n in (1, *range(10, 30))],
    "jobs": [job(2, NOW - 2 * DAY, NEW)],
    "ci": [item(NEW)],
}


def night(con: Any, at: datetime, rows: Rows | None, datasets: Sequence[Stored] = ALL) -> Report:
    return daily(con, [Job(Given(rows), s) for s in datasets], lambda: at)


def older(folder: Path, by: timedelta = DAY) -> None:
    """As if ``by`` had passed: DuckLake compares its own times with the clock of the computer."""
    with duckdb.connect(str(folder / "lake.ducklake")) as con:
        for table, column in (
            ("ducklake_snapshot", "snapshot_time"),
            ("ducklake_files_scheduled_for_deletion", "schedule_start"),
        ):
            seconds = f"INTERVAL '{int(by.total_seconds())} seconds'"
            con.execute(f"UPDATE {table} SET {column} = {column} - {seconds}")
    for file in (folder / "data").rglob("*"):
        then = file.stat().st_mtime - by.total_seconds()
        os.utime(file, (then, then))


def found(folder: Path, text: str) -> set[str]:
    """Where the text still is. Parquet is compressed, so its files are read, not searched."""
    where = set()
    data = folder / "data"
    with duckdb.connect() as con:
        for file in (f for f in data.rglob("*") if f.is_file()):
            if file.suffix == ".parquet":
                there = str(con.execute("SELECT * FROM read_parquet(?)", [str(file)]).fetchall())
            else:
                there = file.read_bytes().decode("latin-1")
            if text in there:
                where.add(f"file of {file.parent.relative_to(data)}")
    with duckdb.connect(str(folder / "lake.ducklake"), read_only=True) as con:
        for (table,) in con.execute("SELECT table_name FROM duckdb_tables()").fetchall():
            if text in str(con.execute(f"FROM {table}").fetchall()):
                where.add(f"catalog {table}")
        versions = [
            v for (v,) in con.execute("SELECT snapshot_id FROM ducklake_snapshot").fetchall()
        ]
    with opened(folder) as con:
        for version in versions:
            for schema, table in con.execute(
                "SELECT schema_name, table_name FROM duckdb_tables() WHERE database_name = 'lake'"
            ).fetchall():
                try:
                    rows = con.execute(
                        f'FROM lake.{schema}."{table}" AT (VERSION => {version})'
                    ).fetchall()
                except duckdb.CatalogException:  # the table is younger than the version
                    continue
                if text in str(rows):
                    where.add(f"version of {schema}.{table}")
    return where


def filled(folder: Path) -> None:
    """Rows of each kind that were in time a day before ``NOW`` and are too old at it.

    They share their files with rows that stay, and the datasets were pulled all the time."""
    ended = NOW - timedelta(days=365, minutes=1)
    first = {
        "clients": [client(1, OLD), client(2, OLD), *PRESENT["clients"][1:]],
        "jobs": PRESENT["jobs"],
        "ci": [item(OLD), item(NEW)],
    }
    # Client 1 has another name, client 2 and a CI are gone: history that ended then.
    second = PRESENT | {"jobs": [job(1, ended, OLD), *PRESENT["jobs"]]}
    with opened(folder) as con:
        assert night(con, ended - DAY, first).ok
        assert night(con, ended, second).ok
        assert night(con, NOW - 200 * DAY, PRESENT).ok
        assert night(con, NOW - DAY, PRESENT).ok
        for stored in ALL:  # still there, so it is the night at ``NOW`` that has to delete
            assert OLD in str(con.execute(f"FROM {stored.table('silver')}").fetchall())
    older(folder)


def present(folder: Path) -> None:
    """What is not too old is all there: a deletion of everything would pass the rest."""
    with opened(folder) as con:
        for stored in ALL:
            for layer in store.LAYERS:
                rows = con.execute(f"FROM {stored.table(layer)}").fetchall()
                assert rows, (stored.dataset.name, layer)
                assert all(NEW in str(row) for row in rows)


def nights(folder: Path, count: int, rows: Rows | None = PRESENT, first: int = 0) -> None:
    for number in range(first, first + count):
        with opened(folder) as con:
            report = night(con, NOW + number * DAY, rows)
        assert "retention" not in report.failed
        older(folder)


def test_the_search_sees_what_is_there(tmp_path: Path) -> None:
    filled(tmp_path)
    assert {p for p in found(tmp_path, OLD) if "silver" in p} >= {
        f"{kind} of silver{sign}{table}"
        for kind, sign in (("file", "/"), ("version", "."))
        for table in ("commvault__clients", "commvault__jobs", "cmdb__ci")
    }


def test_old_rows_are_in_no_table_version_or_file(tmp_path: Path) -> None:
    filled(tmp_path)
    nights(tmp_path, LATE + 1)
    assert found(tmp_path, OLD) == set()
    present(tmp_path)


def test_no_pull_works_and_old_rows_go_all_the_same(tmp_path: Path) -> None:
    filled(tmp_path)
    nights(tmp_path, LATE + 1, rows=None)
    assert found(tmp_path, OLD) == set()
    present(tmp_path)


def test_bronze_goes_after_30_days_and_silver_stays(tmp_path: Path) -> None:
    began = NOW - timedelta(days=30, minutes=1)
    rows = PRESENT | {"jobs": [job(1, began, OLD)]}
    with opened(tmp_path) as con:
        assert night(con, began, rows, [JOBS]).ok
    older(tmp_path)
    for number in range(LATE + 1):
        with opened(tmp_path) as con:
            assert night(con, NOW + number * DAY, PRESENT, [JOBS]).ok
        older(tmp_path)
    assert found(tmp_path, OLD) == {
        "file of silver/commvault__jobs",
        "version of silver.commvault__jobs",
        "catalog ducklake_file_column_stats",
        "catalog ducklake_table_column_stats",
    }


def test_an_event_goes_by_its_own_time(tmp_path: Path) -> None:
    """It was pulled three weeks ago, but ended a year ago; the day before it was in time."""
    ended = NOW - timedelta(days=365, minutes=1)
    with opened(tmp_path) as con:
        rows = PRESENT | {"jobs": [job(1, ended, OLD), *PRESENT["jobs"]]}
        assert night(con, NOW - 20 * DAY, rows).ok
        assert night(con, NOW - DAY, PRESENT).ok
        there = f"SELECT count(*) FROM {JOBS.table('silver')} WHERE status = '{OLD}'"
        assert con.execute(there).fetchone() == (1,)
        assert night(con, NOW, None).deleted["silver.commvault__jobs"] == 1
        assert con.execute(there).fetchone() == (0,)
        assert con.execute(f"FROM {JOBS.table('silver')}").fetchall()


def test_no_pull_that_ends_by_itself_leaves_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(temporary))
    twice = PRESENT | {"clients": [client(1, OLD), client(1, OLD)]}
    wrong = PRESENT | {"clients": [client(1, OLD) | {"plan_id": "no number"}]}
    with opened(tmp_path) as con:
        assert night(con, NOW, PRESENT).ok
        for number, rows in enumerate((twice, wrong), 1):
            assert set(night(con, NOW + number * DAY, rows).failed) == {"commvault.clients"}
    assert not list(temporary.iterdir())


def test_a_dataset_that_nobody_lists_any_more_goes_too(tmp_path: Path) -> None:
    filled(tmp_path)
    with opened(tmp_path) as con:  # stored a year ago under another name, never pulled since
        renamed = replace(CI, dataset=replace(CI.dataset, name="servers"))
        began = NOW - timedelta(days=366)
        store.write(con, renamed, [item(OLD)], began)
    older(tmp_path)
    nights(tmp_path, LATE + 1)
    assert found(tmp_path, OLD) == set()


class Killed:
    """The connection of a program that is killed before its n-th change of the lake."""

    def __init__(self, con: duckdb.DuckDBPyConnection, before: int) -> None:
        self._con, self._left = con, before
        self.changes: list[str] = []

    def execute(self, sql: str, *more: Any) -> Any:
        if sql.startswith(("DELETE", "CALL", "INSERT", "UPDATE", "COMMIT")):
            self.changes.append(sql)
            if len(self.changes) == self._left:
                os.kill(os.getpid(), signal.SIGKILL)
        return self._con.execute(sql, *more)


CHANGES = 2 * len(ALL) + 7  # a DELETE for each table, the rewrite, and what the core does
PULL_CHANGES = 6  # of a snapshot: the staged rows, the pull, both layers, the ended rows, COMMIT


def test_the_kills_cover_every_change_of_a_deletion(tmp_path: Path) -> None:
    filled(tmp_path)
    with opened(tmp_path) as con:
        watched = Killed(con, -1)
        store.expire(watched, ALL, NOW)  # type: ignore[arg-type]
    assert len(watched.changes) == CHANGES - 1  # the last one: after all of them


def program(what: str, folder: Path, before: int, temporary: Path | None = None) -> int:
    paths = os.pathsep.join([str(ROOT), *filter(None, sys.path)])
    done = subprocess.run(  # noqa: S603
        [sys.executable, __file__, what, str(folder), str(before)],
        env=os.environ | {"PYTHONPATH": paths} | ({"TMPDIR": str(temporary)} if temporary else {}),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode in {0, -signal.SIGKILL}, done.stderr[-2000:]
    return done.returncode


@pytest.mark.parametrize("before", range(1, CHANGES))
def test_a_killed_deletion_is_finished_by_the_next_ones(tmp_path: Path, before: int) -> None:
    filled(tmp_path)
    assert program("expire", tmp_path, before) == -signal.SIGKILL
    older(tmp_path)
    # The night of the kill is lost, so the two days begin with the next one.
    nights(tmp_path, LATE + 1, first=1)
    assert found(tmp_path, OLD) == set()
    present(tmp_path)


def test_the_files_of_a_killed_pull_go(tmp_path: Path) -> None:
    """Rows that were written but never committed are in no table, so no deletion sees them."""
    filled(tmp_path)
    nights(tmp_path, LATE + 1)
    before = set((tmp_path / "data").rglob("*.parquet"))
    (tmp_path / "other").mkdir()
    with opened(tmp_path / "other") as con:
        watched = Killed(con, -1)
        store.write(watched, CLIENTS, [client(9, OLD)], NOW)  # type: ignore[arg-type]
    assert len(watched.changes) == PULL_CHANGES, "a kill is missing below"
    for change in range(1, PULL_CHANGES + 1):
        assert program("write", tmp_path, change) == -signal.SIGKILL
    left = set((tmp_path / "data").rglob("*.parquet")) - before
    assert left, "nothing was left, so this test shows nothing"
    older(tmp_path)
    nights(tmp_path, 1, first=LATE + 1)
    assert not {f for f in left if f.exists()}
    assert found(tmp_path, OLD) == set()


def test_a_pull_killed_while_it_is_staged_leaves_no_rows(tmp_path: Path) -> None:
    """The rows lie there as plain text, with the owners; no retention looks there."""
    lake, temporary = tmp_path / "lake", tmp_path / "temporary"
    lake.mkdir()
    temporary.mkdir()
    assert program("stage", lake, 1, temporary) == -signal.SIGKILL
    files = [f for f in temporary.rglob("*") if f.is_file()]
    for file in files:  # a year later
        os.utime(file, (time.time() - 366 * 86400,) * 2)
    (lake / "data").mkdir(exist_ok=True)
    program("daily", lake, -1, temporary)
    assert not [f for f in temporary.rglob("*") if f.is_file() and OLD in f.read_text("utf-8")]


def test_no_step_of_a_pull_has_its_rows_in_a_file_outside_the_lake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What lies there at any step is what a kill at that step leaves. The engine has memory
    enough here; what it puts aside when it has not is not seen by this test."""
    lake, outside = tmp_path / "lake", tmp_path / "outside"
    lake.mkdir()
    outside.mkdir()
    monkeypatch.chdir(outside)
    monkeypatch.setattr(tempfile, "tempdir", str(outside))
    steps = 0

    class Watched:
        def __init__(self, con: Any) -> None:
            self._con = con

        def look(self) -> None:
            left = [f for f in outside.rglob("*") if f.is_file()]
            assert not [f for f in left if OLD.encode() in f.read_bytes()]

        def execute(self, sql: str, *more: Any) -> Any:
            nonlocal steps
            steps += 1
            self.look()
            done = self._con.execute(sql, *more)
            self.look()
            return done

    with opened(lake) as con:
        store.write(Watched(con), CLIENTS, [client(1, OLD)], NOW)  # type: ignore[arg-type]
    assert steps > PULL_CHANGES


def test_an_old_event_that_the_source_still_gives_does_not_stay(tmp_path: Path) -> None:
    """The age of an event is that of the event (ADR 140 part B), not of the last pull."""
    rows = PRESENT | {"jobs": [job(1, NOW - timedelta(days=500), OLD), *PRESENT["jobs"]]}
    nights(tmp_path, LATE + 1, rows)
    with opened(tmp_path) as con:
        old = con.execute(f"SELECT count(*) FROM {JOBS.table('silver')} WHERE status = '{OLD}'")
        assert old.fetchone() == (0,)


def test_a_shorter_period_holds_for_the_pull_of_the_daily_run_too(tmp_path: Path) -> None:
    keep = store.Keep(silver=timedelta(days=30))
    rows = {"jobs": [job(1, NOW - timedelta(days=40), OLD), job(2, NOW - 2 * DAY, NEW)]}
    with opened(tmp_path) as con:
        report = daily(con, [Job(Given(rows), JOBS)], lambda: NOW, keep=keep)
        assert report.ok
        assert con.execute(f"SELECT status FROM {JOBS.table('silver')}").fetchall() == [(NEW,)]


def test_a_refused_pull_leaves_no_rows_in_the_connection(tmp_path: Path) -> None:
    rows = [client(n, OLD) for n in range(store.STAGED)] + [client(-1, OLD) | {"plan_id": "x"}]
    with opened(tmp_path) as con:
        with pytest.raises(store.StoreError):
            store.write(con, CLIENTS, rows, NOW)
        names = con.execute("SELECT table_name FROM duckdb_tables() WHERE temporary").fetchall()
        assert names == []


def _stage(con: Any) -> None:
    kill: Callable[..., Any] = lambda *_, **__: os.kill(os.getpid(), signal.SIGKILL)  # noqa: E731

    class Before:
        def execute(self, sql: str, *more: Any) -> Any:
            return kill() if "INSERT INTO _pull" in sql else con.execute(sql, *more)

    store.write(Before(), CLIENTS, [client(1, OLD)], NOW)  # type: ignore[arg-type]


if __name__ == "__main__":
    what, folder, before = sys.argv[1], Path(sys.argv[2]), int(sys.argv[3])
    with opened(folder) as lake_:
        if what == "stage":
            _stage(lake_)
        elif what == "write":
            late = NOW + timedelta(days=20)
            store.write(Killed(lake_, before), CLIENTS, [client(9, OLD)], late)  # type: ignore[arg-type]
        elif what == "expire":
            store.expire(Killed(lake_, before), ALL, NOW)  # type: ignore[arg-type]
        else:
            print(json.dumps(night(lake_, NOW, PRESENT).failed), tempfile.gettempdir())
