"""Negative tests of the lake maintenance (xomtra#137): no file a snapshot still needs
may leave the storage.

Written by another session than the fix, as ADR 104 asks. The invariant: after any
number of ``compact_and_expire`` runs, the live snapshot and every snapshot younger
than the snapshot retention read exactly what they read when they were written, and a
catalog dumped by a backup still finds its files during ``CLEANUP_GRACE``.

A missing Parquet file shows as an IO error on reading, so the checks read every
column of every remembered version (``count(*)`` alone may come from the catalog).
Time goes forward by moving the catalog's timestamps back (snapshot times, schedule
starts), the way the fix's own test does.
"""

from __future__ import annotations

import functools
import shutil
import threading
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import duckdb
import pytest

from hacore import bronze, maintenance
from hacore.lake import connect_local

META = "__ducklake_metadata_lake"
TABLE = "lake.t.x"
WEEK = timedelta(days=7)
ZERO = timedelta(0)

Digest = tuple[int, int, int]


# --- helpers ------------------------------------------------------------------------


def _create(lake: duckdb.DuckDBPyConnection) -> None:
    lake.execute(f"CREATE SCHEMA lake.t; CREATE TABLE {TABLE} (h INT, v VARCHAR)")


def _snapshot(con: duckdb.DuckDBPyConnection) -> int:
    row = con.execute("SELECT max(snapshot_id) FROM ducklake_snapshots('lake')").fetchone()
    assert row is not None
    return int(row[0])


def _versions(con: duckdb.DuckDBPyConnection) -> set[int]:
    rows = con.execute("SELECT snapshot_id FROM ducklake_snapshots('lake')").fetchall()
    return {int(r[0]) for r in rows}


def _digest(con: duckdb.DuckDBPyConnection, version: int | None = None) -> Digest:
    at = f" AT (VERSION => {version})" if version is not None else ""
    row = con.execute(
        f"SELECT count(*), coalesce(sum(length(v)), 0), coalesce(sum(h), 0) FROM {TABLE}{at}"
    ).fetchone()
    assert row is not None
    return int(row[0]), int(row[1]), int(row[2])


def _remember(con: duckdb.DuckDBPyConnection, seen: dict[int, Digest]) -> None:
    seen[_snapshot(con)] = _digest(con)


def _insert(con: duckdb.DuckDBPyConnection, start: int, stop: int, width: int = 1) -> None:
    con.execute(
        f"INSERT INTO {TABLE} SELECT h, repeat('x', 40) FROM range({start}, {stop}) "
        f"AS r(h), range({width})"
    )


def _stream(con: duckdb.DuckDBPyConnection, seen: dict[int, Digest], n: int = 12) -> None:
    """The live stream: many small inserts, which merge_adjacent_files then merges."""
    for i in range(n):
        _insert(con, i * 10, i * 10 + 5)
        _remember(con, seen)


def _lookback(con: duckdb.DuckDBPyConnection, seen: dict[int, Digest], n: int = 12) -> None:
    """The hourly SQLMesh model: delete the last hours and insert them again."""
    for hour in range(n):
        con.execute(f"DELETE FROM {TABLE} WHERE h >= {hour - 3}")
        _insert(con, max(hour - 3, 0), hour + 1, width=20)
        _remember(con, seen)


def _retention(con: duckdb.DuckDBPyConnection, seen: dict[int, Digest], n: int = 12) -> None:
    """A big write, then retention deletes most of it (rewrite_data_files rewrites it)."""
    _insert(con, 0, 400, width=5)
    _remember(con, seen)
    for cut in range(1, n):
        con.execute(f"DELETE FROM {TABLE} WHERE h < {cut * 30}")
        _remember(con, seen)


HISTORIES: dict[str, Callable[[duckdb.DuckDBPyConnection, dict[int, Digest]], None]] = {
    "stream": _stream,
    "lookback": _lookback,
    "retention": _retention,
}


def _age_snapshots(con: duckdb.DuckDBPyConnection, by: timedelta, upto: int | None = None) -> None:
    where = f" WHERE snapshot_id <= {upto}" if upto is not None else ""
    con.execute(
        f"UPDATE {META}.ducklake_snapshot SET snapshot_time = snapshot_time "
        f"- INTERVAL '{int(by.total_seconds())} seconds'{where}"
    )


def _age_scheduled(con: duckdb.DuckDBPyConnection, by: timedelta) -> None:
    con.execute(
        f"UPDATE {META}.ducklake_files_scheduled_for_deletion "
        f"SET schedule_start = schedule_start - INTERVAL '{int(by.total_seconds())} seconds'"
    )


def _awaiting(con: duckdb.DuckDBPyConnection) -> int:
    sql = f"SELECT count(*) FROM {META}.ducklake_files_scheduled_for_deletion"
    row = con.execute(sql).fetchone()
    return int(row[0]) if row else 0


def _nights(con: duckdb.DuckDBPyConnection, n: int, retention: timedelta = WEEK) -> None:
    """``n`` daily runs: each a day after the previous one for the scheduled files."""
    for _ in range(n):
        maintenance.compact_and_expire(con, retention)
        _age_scheduled(con, timedelta(days=1))


def _assert_readable(con: duckdb.DuckDBPyConnection, seen: dict[int, Digest]) -> None:
    for version, digest in sorted(seen.items()):
        assert _digest(con, version) == digest, f"snapshot {version}"


# --- the live snapshot ----------------------------------------------------------------


@pytest.mark.parametrize("history", sorted(HISTORIES))
def test_live_snapshot_survives_when_every_older_snapshot_expires(
    lake: duckdb.DuckDBPyConnection, history: str
) -> None:
    """A clock far ahead (or retention 0) expires everything but the live snapshot; its
    files must stay, also with no grace and over repeated runs."""
    _create(lake)
    seen: dict[int, Digest] = {}
    HISTORIES[history](lake, seen)
    live = _digest(lake)
    for _ in range(3):
        maintenance.compact_and_expire(lake, ZERO, cleanup_grace=ZERO)
        assert _digest(lake) == live
    assert _awaiting(lake) == 0


# --- snapshots in the retention window --------------------------------------------------


@pytest.mark.parametrize("grace", [maintenance.CLEANUP_GRACE, ZERO], ids=["grace", "no-grace"])
@pytest.mark.parametrize("history", sorted(HISTORIES))
def test_snapshots_younger_than_retention_survive(
    lake: duckdb.DuckDBPyConnection, history: str, grace: timedelta
) -> None:
    """Half of the history is older than the retention, half younger. After several
    nights every younger snapshot reads as written, whatever merge, rewrite and
    cleanup did to the files of the older half."""
    _create(lake)
    old: dict[int, Digest] = {}
    HISTORIES[history](lake, old)
    _age_snapshots(lake, timedelta(days=8))
    young: dict[int, Digest] = {}
    HISTORIES[history](lake, young)
    for _ in range(3):
        maintenance.compact_and_expire(lake, WEEK, cleanup_grace=grace)
        _age_scheduled(lake, timedelta(days=1))
        _assert_readable(lake, young)
    assert set(young) <= _versions(lake)


def test_snapshot_just_inside_the_window_survives_merge(
    lake: duckdb.DuckDBPyConnection,
) -> None:
    """Snapshots 6.5 days old (half a day inside the window) whose small files the
    merge replaces: the files the merge replaced must wait for those snapshots."""
    _create(lake)
    seen: dict[int, Digest] = {}
    _stream(lake, seen)
    _age_snapshots(lake, timedelta(days=6, hours=12))
    _nights(lake, 3)
    _assert_readable(lake, seen)


def test_merged_file_rewritten_again_keeps_time_travel(
    lake: duckdb.DuckDBPyConnection,
) -> None:
    """merge_adjacent_files rewrites an already merged file again (lake-rust, test B).
    Each round of stream and night replaces the previous merge result; all versions
    of the week stay readable."""
    _create(lake)
    seen: dict[int, Digest] = {}
    for day in range(5):
        for i in range(6):
            base = 1000 * day + 10 * i
            _insert(lake, base, base + 5)
            _remember(lake, seen)
        maintenance.compact_and_expire(lake, WEEK)
        _age_scheduled(lake, timedelta(days=1))
        _assert_readable(lake, seen)


# --- concurrency with the stream --------------------------------------------------------


def test_write_in_flight_during_maintenance_is_kept(lake: duckdb.DuckDBPyConnection) -> None:
    """The stream has written its Parquet file but not committed when the maintenance
    runs (with the shortest allowed retention, 1 day). Its rows must arrive: the
    uncommitted file is not an orphan to delete, and a conflict is retried."""
    _create(lake)
    seen: dict[int, Digest] = {}
    _stream(lake, seen)
    _age_snapshots(lake, timedelta(days=2))
    before = _digest(lake)

    writer = lake.cursor()
    writer.execute("BEGIN")
    _insert(writer, 5000, 5100)
    maintenance.compact_and_expire(lake, timedelta(days=1), cleanup_grace=ZERO)
    try:
        writer.execute("COMMIT")
    except duckdb.TransactionException as err:
        assert "onflict" in str(err)  # noqa: PT017
        writer.execute("ROLLBACK")
        bronze.with_conflict_retry(lambda: _insert(writer, 5000, 5100))
    writer.close()

    rows, length, total = _digest(lake)
    assert rows == before[0] + 100
    assert length == before[1] + 100 * 40
    assert total == before[2] + sum(range(5000, 5100))
    maintenance.compact_and_expire(lake, timedelta(days=1), cleanup_grace=ZERO)
    assert _digest(lake) == (rows, length, total)


def test_stream_in_parallel_with_maintenance_loses_nothing(
    lake: duckdb.DuckDBPyConnection,
) -> None:
    """A thread writes like the stream (with the stream's conflict retry) while the
    main thread runs the maintenance again and again. Every committed row stays."""
    _create(lake)
    seen: dict[int, Digest] = {}
    _stream(lake, seen, n=4)
    _age_snapshots(lake, timedelta(days=2))
    start = _digest(lake)
    errors: list[BaseException] = []
    written: list[int] = []

    def stream() -> None:
        cur = lake.cursor()
        try:
            for i in range(40):
                base = 10_000 + 10 * i
                bronze.with_conflict_retry(functools.partial(_insert, cur, base, base + 3))
                written.append(base)
        except BaseException as err:
            errors.append(err)
        finally:
            cur.close()

    thread = threading.Thread(target=stream)
    thread.start()
    maint = lake.cursor()
    try:
        while thread.is_alive():
            bronze.with_conflict_retry(
                lambda: maintenance.compact_and_expire(maint, timedelta(days=1), cleanup_grace=ZERO)
            )
            _age_snapshots(maint, timedelta(days=2))
    finally:
        thread.join()
        maint.close()
    assert not errors
    maintenance.compact_and_expire(lake, timedelta(days=1), cleanup_grace=ZERO)
    rows, _, total = _digest(lake)
    assert rows == start[0] + 3 * len(written)
    assert total == start[2] + sum(3 * b + 3 for b in written)


# --- a backup in the grace --------------------------------------------------------------


def test_backup_catalog_finds_its_files_during_the_grace(
    lake: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    """docs/setup/backup.md: the catalog is dumped first, the files copied after. Every
    snapshot of the dumped catalog must still find its files while the copy runs, even
    if the night expires those snapshots right after the dump; the grace covers 12 h."""
    _create(lake)
    seen: dict[int, Digest] = {}
    _lookback(lake, seen)
    _stream(lake, seen)
    lake.execute(f"CHECKPOINT {META}")
    dump = tmp_path / "backup.ducklake"
    shutil.copyfile(tmp_path / "catalog.ducklake", dump)

    # The night after the dump expires every old snapshot, the next run 11 h later.
    maintenance.compact_and_expire(lake, ZERO)
    _age_scheduled(lake, timedelta(hours=11))
    maintenance.compact_and_expire(lake, ZERO)
    assert _awaiting(lake) > 0

    restored = connect_local(str(dump), str(tmp_path / "data") + "/", read_only=True)
    try:
        _assert_readable(restored, seen)
    finally:
        restored.close()


# --- repeated runs and a run that dies --------------------------------------------------


def test_repeated_runs_on_the_same_night(lake: duckdb.DuckDBPyConnection) -> None:
    """A retried job runs the maintenance several times in a row: nothing of the window
    goes, and the scheduled files wait for the grace instead of the second run."""
    _create(lake)
    seen: dict[int, Digest] = {}
    _lookback(lake, seen)
    _age_snapshots(lake, timedelta(days=8), upto=max(seen) - 4)
    young = {v: d for v, d in seen.items() if v > max(seen) - 4}
    maintenance.compact_and_expire(lake, WEEK)
    scheduled = _awaiting(lake)
    for _ in range(3):
        maintenance.compact_and_expire(lake, WEEK)
        _assert_readable(lake, young)
    assert _awaiting(lake) >= scheduled


class _DiesAt:
    """A connection that dies when the maintenance reaches one of its calls."""

    def __init__(self, con: duckdb.DuckDBPyConnection, call: str) -> None:
        self._con = con
        self._call = call

    def execute(self, sql: str, *args: Any) -> duckdb.DuckDBPyConnection:
        if self._call in sql:
            raise RuntimeError(f"killed at {self._call}")
        return self._con.execute(sql, *args)


@pytest.mark.parametrize(
    "call",
    [
        "ducklake_merge_adjacent_files",
        "ducklake_rewrite_data_files",
        "ducklake_expire_snapshots",
        "ducklake_cleanup_old_files",
        "ducklake_delete_orphaned_files",
    ],
)
def test_run_killed_midway_then_next_run(lake: duckdb.DuckDBPyConnection, call: str) -> None:
    """A run killed between its steps (memory, restart) leaves a lake the next run
    finishes, and the window stays readable."""
    _create(lake)
    old: dict[int, Digest] = {}
    _retention(lake, old)
    _age_snapshots(lake, timedelta(days=8))
    young: dict[int, Digest] = {}
    _stream(lake, young)
    with pytest.raises(RuntimeError, match="killed"):
        maintenance.compact_and_expire(cast(duckdb.DuckDBPyConnection, _DiesAt(lake, call)), WEEK)
    _assert_readable(lake, young)
    _nights(lake, 2)
    _assert_readable(lake, young)
    assert _awaiting(lake) == 0


def test_cleanup_killed_after_deleting_some_files(
    lake: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    """Killed inside ducklake_cleanup_old_files: some scheduled files are gone from the
    storage, their catalog rows are not. The next run must not get stuck on them (the
    lake would grow without end) and must not touch the window."""
    _create(lake)
    seen: dict[int, Digest] = {}
    _lookback(lake, seen)
    _age_snapshots(lake, timedelta(days=8), upto=max(seen) - 3)
    young = {v: d for v, d in seen.items() if v > max(seen) - 3}
    maintenance.compact_and_expire(lake, WEEK)
    names = lake.execute(
        f"SELECT path FROM {META}.ducklake_files_scheduled_for_deletion"
    ).fetchall()
    assert names
    on_disk = {p.name: p for p in (tmp_path / "data").rglob("*.parquet")}
    gone = [on_disk[Path(n[0]).name] for n in names[: len(names) // 2 + 1]]
    for path in gone:
        path.unlink()
    # The next night, after the grace: it deletes the rest and drops all the rows.
    _age_scheduled(lake, timedelta(days=1))
    maintenance.compact_and_expire(lake, WEEK)
    assert _awaiting(lake) == 0
    _assert_readable(lake, young)


# --- clocks and time zones --------------------------------------------------------------


@pytest.mark.parametrize(
    ("write_zone", "run_zone"),
    [
        ("Pacific/Kiritimati", "Etc/GMT+12"),
        ("Etc/GMT+12", "Pacific/Kiritimati"),
        ("Europe/Prague", "America/Adak"),
    ],
)
def test_session_time_zone_does_not_shift_the_windows(
    lake: duckdb.DuckDBPyConnection, write_zone: str, run_zone: str
) -> None:
    """The services set UTC, a manual session (diagnostics, a restored backup) may not.
    26 hours between the zones must neither expire a snapshot 6.5 days old nor end
    the 12-hour grace of a file scheduled a moment ago."""
    _create(lake)
    lake.execute(f"SET TimeZone = '{write_zone}'")
    seen: dict[int, Digest] = {}
    _stream(lake, seen)
    _age_snapshots(lake, timedelta(days=6, hours=12))
    lake.execute(f"SET TimeZone = '{run_zone}'")
    maintenance.compact_and_expire(lake, WEEK)
    assert set(seen) <= _versions(lake)
    _assert_readable(lake, seen)

    # Expire all but the live snapshot now; the next run (a moment later) keeps the files.
    maintenance.compact_and_expire(lake, ZERO)
    scheduled = _awaiting(lake)
    assert scheduled > 0
    lake.execute(f"SET TimeZone = '{write_zone}'")
    maintenance.compact_and_expire(lake, ZERO)
    assert _awaiting(lake) >= scheduled


def test_clock_set_back_keeps_files_in_grace(lake: duckdb.DuckDBPyConnection) -> None:
    """After NTP sets the clock back, the schedule start lies in the future; such files
    wait (older_than compares with now), they are not deleted early."""
    _create(lake)
    seen: dict[int, Digest] = {}
    _lookback(lake, seen)
    maintenance.compact_and_expire(lake, ZERO)
    scheduled = _awaiting(lake)
    assert scheduled > 0
    _age_scheduled(lake, -timedelta(days=1))  # scheduled "tomorrow"
    maintenance.compact_and_expire(lake, ZERO, cleanup_grace=ZERO)
    assert _awaiting(lake) >= scheduled
    _assert_readable(lake, {max(seen): seen[max(seen)]})
