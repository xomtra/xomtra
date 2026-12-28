"""Independent negative tests of the findings kept after a zero without a reason (ADR 165
points 9, 12 and 13, lake migration 0004).

Written from the decision, not from the implementation: only a suspect zero against a full
reference keeps anything, never longer than seven days after the run that found it, never
unmarked, and neither a failure, a migration nor a restored backup loses a finding.
"""

from __future__ import annotations

import random
import shutil
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest

from hacore import anomalies as an
from hacore import correlations as corr
from hacore import findings as weekly
from hacore import lake as lake_mod
from hacore import run_history as rh
from hacore.kept import in_time
from hacore.lake import LAKE_ALIAS, connect_local
from hacore.maintenance import compact_and_expire
from hacore.migrations import MigrationError, SchemaTooNewError
from hacore.migrations import lake as lake_schema

from . import test_anomalies as house_an
from . import test_correlations as house_corr

NIGHT = datetime(2026, 6, 1, 3, 15, tzinfo=UTC)
WEEK = timedelta(days=7)
JITTER = timedelta(minutes=30)  # a nightly run does not start to the minute
FINDING = f"{LAKE_ALIAS}.catalog.finding"
WEEKLY = f"{LAKE_ALIAS}.catalog.finding_weekly"
GUARD = f"{LAKE_ALIAS}.catalog.analysis_guard"
THRESHOLDS = {"max_q": 0.01}


@pytest.fixture
def plain() -> Iterator[duckdb.DuckDBPyConnection]:
    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")
    con.execute(f"ATTACH ':memory:' AS {LAKE_ALIAS}")
    try:
        yield con
    finally:
        con.close()


class Failing:
    """A connection whose first statement containing ``text`` fails."""

    def __init__(self, con: duckdb.DuckDBPyConnection, text: str) -> None:
        self._con, self._text, self.failed = con, text, False

    def execute(self, sql: str, *args: Any) -> Any:
        if self._text in sql and not self.failed:
            self.failed = True
            raise duckdb.IOException("disk full")
        return self._con.execute(sql, *args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._con, name)


def store(
    con: Any,
    ids: list[str],
    now: datetime,
    *,
    hold: bool = False,
    finding_type: str = "correlation",
    window_days: int = 30,
) -> None:
    corr.write_findings(
        con,
        [
            {"finding_id": i, "entity_id": "sensor.a", "related_entity_id": "sensor.b", "rank": n}
            for n, i in enumerate(ids, start=1)
        ],
        window_days=window_days,
        period_start=now - timedelta(days=window_days),
        period_end=now,
        method="test",
        now=now,
        finding_type=finding_type,
        hold=hold,
    )


def night(
    con: Any,
    ids: list[str],
    now: datetime,
    *,
    finding_type: str = "correlation",
    window_days: int = 30,
    thresholds: dict[str, Any] | None = None,
    slot: str = rh.MAIN,
) -> bool:
    """What a nightly run does with its result: decide, write, record. Whether it kept."""
    layer = rh.Layer(len(ids), tested=5000)
    run: dict[str, Any] = {
        "finding_type": finding_type,
        "window_days": window_days,
        "thresholds": thresholds or THRESHOLDS,
        "now": now,
        "alias": LAKE_ALIAS,
        "slot": slot,
    }
    hold = rh.holds(con, layer, **run)
    store(con, ids, now, hold=hold, finding_type=finding_type, window_days=window_days)
    rh.record(con, [layer], **run)
    return hold


def stored(
    con: duckdb.DuckDBPyConnection, finding_type: str = "correlation", window_days: int = 30
) -> dict[str, tuple[bool | None, datetime | None]]:
    rows = con.execute(
        f"SELECT finding_id, stale, last_confirmed_at FROM {FINDING} "
        "WHERE finding_type = ? AND window_days = ?",
        [finding_type, window_days],
    ).fetchall()
    assert len({r[0] for r in rows}) == len(rows), "a finding is stored twice"
    return {i: (stale, at) for i, stale, at in rows}


IDS = [f"f{n}" for n in range(12)]


def usual(con: Any, nights: int = 4, **kw: Any) -> datetime:
    """Nights with the usual findings; the time of the last one."""
    for day in range(nights):
        night(con, IDS, NIGHT + timedelta(days=day), **kw)
    return NIGHT + timedelta(days=nights - 1)


# ---- the rule: what may stay, how long and with which mark --------------------------------


def test_random_nights_never_show_a_kept_finding_as_a_current_one(
    plain: duckdb.DuckDBPyConnection,
) -> None:
    """Any order of zeros, drops, usual nights, outages, new thresholds and confirmations,
    against a model that remembers which run found what."""
    rng = random.Random(1653)  # noqa: S311 - a repeatable test
    kept_nights = removed_nights = 0
    now = NIGHT
    model: dict[str, datetime] = {}
    zero_at: datetime | None = None
    for step in range(260):
        now += timedelta(days=rng.choice([1] * 12 + [3, 8, 100]), minutes=rng.randint(-9, 9))
        thresholds = {"max_q": rng.choice([0.01] * 12 + [0.05])}
        n = rng.choice([0, 0, 0, 0, 1, 12, 12, 12, 12])
        ids = [f"f{rng.randint(0, 3)}-{k}" for k in range(n)]
        if zero_at is not None and rng.random() < 0.1:
            rh.apply_acknowledgements(
                plain, [rh.Acknowledgement("correlation", rh.MAIN, 0, zero_at)], now=now
            )
        hold = night(plain, ids, now, thresholds=thresholds)
        ((suspect, kind),) = plain.execute(
            f"SELECT h.suspect, g.kind FROM {LAKE_ALIAS}.catalog.analysis_history AS h, "
            f"{GUARD} AS g WHERE h.run_at = ?",
            [now],
        ).fetchall()
        # The decision made before the write is the one the admin GUI warns about.
        assert hold == (n == 0 and suspect and kind == rh.FULL), step
        if n:
            model = dict.fromkeys(ids, now)
        elif hold:
            before = len(model)
            model = {i: at for i, at in model.items() if now - at < WEEK - JITTER}
            kept_nights += bool(model)
            removed_nights += len(model) < before
        else:
            model = {}
        zero_at = now if suspect else None
        assert stored(plain) == {i: (n == 0, at) for i, at in model.items()}, step
    assert kept_nights > 20
    assert removed_nights >= 3


def test_repeated_zeros_do_not_renew_the_week(plain: duckdb.DuckDBPyConnection) -> None:
    last = usual(plain)
    for hours in range(12, 24 * 12, 12):  # two runs a day
        now = last + timedelta(hours=hours)
        assert night(plain, [], now)
        kept = stored(plain)
        assert all(mark == (True, last) for mark in kept.values())
        if now - last >= WEEK:
            assert kept == {}
        if now - last <= timedelta(days=6):
            assert set(kept) == set(IDS)


def test_a_drop_between_two_zeros_keeps_only_what_the_drop_found(
    plain: duckdb.DuckDBPyConnection,
) -> None:
    last = usual(plain)
    night(plain, [], last + timedelta(days=1))
    drop = last + timedelta(days=2)
    night(plain, ["f0"], drop)
    assert stored(plain) == {"f0": (False, drop)}
    assert night(plain, [], last + timedelta(days=3))
    assert stored(plain) == {"f0": (True, drop)}


def test_a_long_series_of_zeros_does_not_bring_anything_back(
    plain: duckdb.DuckDBPyConnection,
) -> None:
    last = usual(plain)
    for day in range(1, 121):  # beyond the 90 days of history
        night(plain, [], last + timedelta(days=day))
    assert stored(plain) == {}
    back = last + timedelta(days=121)
    night(plain, ["f0"], back)
    assert stored(plain) == {"f0": (False, back)}


def test_an_outage_longer_than_a_week_keeps_nothing(plain: duckdb.DuckDBPyConnection) -> None:
    last = usual(plain)
    assert night(plain, [], last + timedelta(days=8))
    assert stored(plain) == {}


@pytest.mark.parametrize("nights", [0, 1, 2])
def test_without_a_full_reference_a_zero_removes_the_findings(
    plain: duckdb.DuckDBPyConnection, nights: int
) -> None:
    if nights:
        usual(plain, nights)
    else:
        store(plain, IDS, NIGHT - timedelta(days=1))
    assert not night(plain, [], NIGHT + timedelta(days=nights))
    assert stored(plain) == {}


def test_a_full_reference_below_ten_keeps_nothing(plain: duckdb.DuckDBPyConnection) -> None:
    for day in range(6):
        night(plain, IDS[:9], NIGHT + timedelta(days=day))
    assert not night(plain, [], NIGHT + timedelta(days=6))
    assert stored(plain) == {}


def test_a_confirmed_zero_removes_what_was_kept(plain: duckdb.DuckDBPyConnection) -> None:
    last = usual(plain)
    zero = last + timedelta(days=1)
    night(plain, [], zero)
    assert len(stored(plain)) == len(IDS)
    ack = rh.Acknowledgement("correlation", rh.MAIN, rh.ALL_LAYERS, zero)
    assert rh.apply_acknowledgements(plain, [ack], now=zero + timedelta(hours=5)) == 1
    assert not night(plain, [], zero + timedelta(days=1))
    assert stored(plain) == {}


def test_a_new_version_of_the_calculation_keeps_nothing_of_the_old_one(
    plain: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    last = usual(plain)
    monkeypatch.setitem(rh.CALCULATION, "correlation", rh.CALCULATION["correlation"] + 1)
    assert not night(plain, [], last + timedelta(days=1))
    assert stored(plain) == {}


def test_the_zero_of_one_window_or_type_marks_nothing_else(
    plain: duckdb.DuckDBPyConnection,
) -> None:
    last = usual(plain)
    usual(plain, window_days=90, slot="configured-1")
    usual(plain, finding_type="anomaly", window_days=30)
    night(plain, [], last + timedelta(days=1), window_days=90, slot="configured-1")
    assert set(stored(plain, window_days=90).values()) == {(True, last)}
    assert set(stored(plain).values()) == {(False, last)}
    assert set(stored(plain, "anomaly").values()) == {(False, last)}


def test_the_same_run_repeated_after_a_failure_changes_nothing(
    plain: duckdb.DuckDBPyConnection,
) -> None:
    """The step failed after it wrote the findings and runs again, before the history."""
    last = usual(plain)
    now = last + timedelta(days=1)
    store(plain, [], now, hold=True)
    before = stored(plain)
    assert night(plain, [], now + timedelta(minutes=5))
    assert stored(plain) == before


def test_no_finding_stays_longer_than_seven_days_whenever_it_was_found(
    plain: duckdb.DuckDBPyConnection,
) -> None:
    too_long = {}
    for hours in range(1, 24):
        plain.execute(f"DROP SCHEMA IF EXISTS {LAKE_ALIAS}.catalog CASCADE")
        last = usual(plain)
        found = last + timedelta(hours=hours)
        night(plain, IDS, found)
        for day in range(1, 10):
            now = last + timedelta(days=day)
            if now <= found:
                continue
            # What the run left is shown until the next one or until the readers hide it.
            night(plain, [], now)
            until = now + timedelta(days=1)
            shown = plain.execute(
                f"SELECT count(*) FROM {FINDING} WHERE {in_time('$until::TIMESTAMPTZ')}",
                {"until": until},
            ).fetchone()
            if shown != (0,) and until - found > WEEK:
                too_long[hours] = (until - found).total_seconds() / 86400
    assert too_long == {}


def test_a_run_with_a_clock_in_the_future_does_not_keep_its_findings_for_years(
    plain: duckdb.DuckDBPyConnection,
) -> None:
    last = usual(plain)
    night(plain, IDS, datetime(2031, 1, 1, tzinfo=UTC))
    for day in range(1, 15):
        night(plain, [], last + timedelta(days=day))
    assert stored(plain) == {}


# ---- the whole run --------------------------------------------------------------------------


def full_reference(
    con: duckdb.DuckDBPyConnection,
    finding_type: str,
    window_days: int,
    thresholds: dict[str, Any],
    before: datetime,
) -> None:
    for days in (3, 2, 1):
        rh.record(
            con,
            [rh.Layer(500)],
            finding_type=finding_type,
            window_days=window_days,
            thresholds=thresholds,
            now=before - timedelta(days=days),
            alias=LAKE_ALIAS,
        )


def corr_zero(con: duckdb.DuckDBPyConnection) -> corr.CorrelationParams:
    """Parameters that find nothing in the house of test_correlations, where they usually
    found many pairs, after a run that found some."""
    house_corr.seed(con)
    corr.run(con, house_corr.params(), now=house_corr.NOW)
    p = house_corr.params(min_r=0.9999)
    names = ("max_lag", "max_q", "min_coverage", "min_r")
    thresholds = {k: getattr(p, k) for k in names}
    full_reference(con, "correlation", p.window_days, thresholds, house_corr.NOW)
    return p


def test_too_little_data_does_not_keep_the_findings_beyond_the_week(
    plain: duckdb.DuckDBPyConnection,
) -> None:
    p = corr_zero(plain)
    now = house_corr.NOW + timedelta(days=1)
    corr.run(plain, p, now=now)
    assert {r["stale"] for r in house_corr.findings(plain)} == {True}
    # Home Assistant stops delivering statistics; the analysis still runs every night.
    plain.execute("DELETE FROM lake.silver.statistics")
    plain.execute("DELETE FROM lake.silver.states")
    for day in range(2, 30):
        result = corr.run(plain, p, now=house_corr.NOW + timedelta(days=day))
        assert "not enough data in the window" in result.notes
    assert house_corr.findings(plain) == []


def test_an_entity_taken_out_of_the_analysis_is_not_kept(
    plain: duckdb.DuckDBPyConnection,
) -> None:
    p = corr_zero(plain)
    plain.execute(
        "UPDATE lake.silver.entities SET label_ids = ['xomtra_no_analysis'] "
        "WHERE entity_id = 'sensor.a'"
    )
    corr.run(plain, p, now=house_corr.NOW + timedelta(days=1))
    after = house_corr.findings(plain)
    assert after, "the zero was held"
    assert not [r for r in after if "sensor.a" in (r["entity_id"], r["related_entity_id"])]


def test_an_undone_dismissal_shows_a_kept_finding_again(
    plain: duckdb.DuckDBPyConnection,
) -> None:
    last = usual(plain)
    dismissal = weekly.Dismissal("correlation", "sensor.a", "sensor.b")
    night(plain, [], last + timedelta(days=1))
    assert weekly.apply_dismissals(plain, [dismissal]) == len(IDS)
    # Undone in the admin GUI: the next run gets no dismissal.
    night(plain, [], last + timedelta(days=2))
    weekly.apply_dismissals(plain, [])
    hidden = plain.execute(f"SELECT DISTINCT coalesce(hidden, FALSE) FROM {FINDING}").fetchall()
    assert hidden == [(False,)]


def test_a_dismissal_reaches_a_kept_finding(plain: duckdb.DuckDBPyConnection) -> None:
    last = usual(plain)
    dismissal = weekly.Dismissal("correlation", "sensor.b", "sensor.a")
    for day in (1, 2):
        night(plain, [], last + timedelta(days=day))
        weekly.apply_dismissals(plain, [dismissal])
        rows = plain.execute(f"SELECT flags, hidden, stale FROM {FINDING}").fetchall()
        assert rows == [([weekly.DISMISSED], True, True)] * len(IDS)


def test_an_unreadable_reference_does_not_stop_the_other_findings(
    plain: duckdb.DuckDBPyConnection,
) -> None:
    """A failure of the history must not cost findings (#444). The run may fail after."""
    house_an.seed(plain)
    broken: Any = Failing(plain, "analysis_guard WHERE")
    with pytest.raises(duckdb.IOException, match="disk full"):
        an.run(broken, house_an.params(method="v2", min_effect_z=1e6), now=house_an.NOW)
    assert broken.failed
    assert house_an.rows(plain, "change_point")


# ---- failures while writing ---------------------------------------------------------------


@pytest.mark.parametrize(
    "text", ["INSERT INTO", f"DELETE FROM {FINDING}", f"UPDATE {FINDING}", "COMMIT"]
)
def test_a_failure_while_keeping_changes_no_finding(
    lake: duckdb.DuckDBPyConnection, text: str
) -> None:
    last = usual(lake)
    before = lake.execute(f"SELECT * FROM {FINDING} ORDER BY finding_id").fetchall()
    broken: Any = Failing(lake, text)
    with pytest.raises(duckdb.IOException, match="disk full"):
        store(broken, [], last + timedelta(days=1), hold=True)
    assert broken.failed
    assert lake.execute(f"SELECT * FROM {FINDING} ORDER BY finding_id").fetchall() == before
    store(lake, [], last + timedelta(days=1), hold=True)  # no transaction stayed open
    assert set(stored(lake).values()) == {(True, last)}


def test_a_dismissal_and_the_maintenance_keep_the_marks(lake: duckdb.DuckDBPyConnection) -> None:
    last = usual(lake)
    night(lake, [], last + timedelta(days=1))
    weekly.snapshot_week(lake, now=last + timedelta(days=1))
    compact_and_expire(lake, snapshot_retention=timedelta(0))
    assert set(stored(lake).values()) == {(True, last)}
    assert lake.execute(
        f"SELECT count(*), bool_and(stale), max(last_confirmed_at) FROM {WEEKLY}"
    ).fetchone() == (len(IDS), True, last)


# ---- migration 0004, backup and restore ----------------------------------------------------

NEW_COLUMNS = ("stale", "last_confirmed_at")


def as_version_3(con: duckdb.DuckDBPyConnection) -> None:
    """The lake of the version before: schema 3, findings and a snapshot without marks."""
    lake_schema.migrate(con, LAKE_ALIAS, lake_schema.STEPS[:3], version="old")
    usual(con)
    weekly.snapshot_week(con, now=NIGHT + timedelta(days=3))
    for table in (FINDING, WEEKLY):
        for column in NEW_COLUMNS:
            con.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    assert lake_schema.current_version(con, LAKE_ALIAS) == 3
    assert not set(NEW_COLUMNS) & columns(con, "finding")


def columns(con: duckdb.DuckDBPyConnection, table: str) -> set[str]:
    rows = con.execute(
        "SELECT column_name FROM duckdb_columns() WHERE database_name = ? AND table_name = ?",
        [LAKE_ALIAS, table],
    ).fetchall()
    return {c for (c,) in rows}


def old_rows(con: duckdb.DuckDBPyConnection) -> list[list[Any]]:
    out = []
    for table in (FINDING, WEEKLY):
        name = table.rpartition(".")[2]
        cols = ", ".join(sorted(columns(con, name) - set(NEW_COLUMNS)))
        out.append(con.execute(f"SELECT {cols} FROM {table} ORDER BY finding_id").fetchall())
    return out


def test_the_migration_loses_and_marks_no_finding(lake: duckdb.DuckDBPyConnection) -> None:
    as_version_3(lake)
    before = old_rows(lake)
    assert [len(t) for t in before] == [len(IDS), len(IDS)]
    assert lake_schema.migrate(lake, LAKE_ALIAS, version="new") == ["0004_stale_findings"]
    assert old_rows(lake) == before
    for table in (FINDING, WEEKLY):
        assert lake.execute(
            f"SELECT count(*) FROM {table} WHERE stale OR last_confirmed_at IS NOT NULL"
        ).fetchone() == (0,)
    assert lake_schema.migrate(lake, LAKE_ALIAS, version="new") == []


@pytest.mark.parametrize(
    "text",
    [
        f"{FINDING} ADD COLUMN IF NOT EXISTS stale",
        f"{FINDING} ADD COLUMN IF NOT EXISTS last_confirmed_at",
        f"{WEEKLY} ADD COLUMN IF NOT EXISTS stale",
        f"{WEEKLY} ADD COLUMN IF NOT EXISTS last_confirmed_at",
        "INSERT INTO",
        "COMMIT",
    ],
)
def test_a_failed_migration_leaves_version_three_whole(
    lake: duckdb.DuckDBPyConnection, text: str
) -> None:
    as_version_3(lake)
    before = old_rows(lake)
    broken: Any = Failing(lake, text)
    with pytest.raises(MigrationError, match=r"0004_stale_findings.*version 3.*disk full"):
        lake_schema.migrate(broken, LAKE_ALIAS, version="new")
    assert broken.failed
    assert lake_schema.current_version(lake, LAKE_ALIAS) == 3
    assert not set(NEW_COLUMNS) & (columns(lake, "finding") | columns(lake, "finding_weekly"))
    assert lake_schema.migrate(lake, LAKE_ALIAS, version="new") == ["0004_stale_findings"]
    assert old_rows(lake) == before


def test_columns_already_added_by_a_writer_keep_their_values(
    lake: duckdb.DuckDBPyConnection,
) -> None:
    """The writers add missing columns too, so a run can come before the step."""
    lake_schema.migrate(lake, LAKE_ALIAS, lake_schema.STEPS[:3], version="old")
    last = usual(lake)
    night(lake, [], last + timedelta(days=1))
    lake_schema.migrate(lake, LAKE_ALIAS, version="new")
    assert set(stored(lake).values()) == {(True, last)}


def test_the_older_version_refuses_a_lake_with_kept_findings(
    lake: duckdb.DuckDBPyConnection,
) -> None:
    """An older version would show the kept findings as current ones."""
    lake_schema.migrate(lake, LAKE_ALIAS, version="new")
    last = usual(lake)
    night(lake, [], last + timedelta(days=1))
    with pytest.raises(SchemaTooNewError):
        lake_schema.migrate(lake, LAKE_ALIAS, lake_schema.STEPS[:3], version="old")
    assert set(stored(lake).values()) == {(True, last)}


def test_the_first_zero_after_the_upgrade_keeps_the_findings_of_the_old_version(
    lake: duckdb.DuckDBPyConnection,
) -> None:
    as_version_3(lake)
    lake_schema.migrate(lake, LAKE_ALIAS, version="new")
    last = NIGHT + timedelta(days=3)
    assert night(lake, [], last + timedelta(days=1))
    assert stored(lake) == dict.fromkeys(IDS, (True, last))
    assert night(lake, [], last + timedelta(days=7))
    assert stored(lake) == {}


def test_a_wiped_lake_keeps_nothing_of_the_old_house(lake: duckdb.DuckDBPyConnection) -> None:
    last = usual(lake)
    night(lake, [], last + timedelta(days=1))
    lake_mod.wipe(lake)
    lake_schema.migrate(lake, LAKE_ALIAS, version="t")
    assert not night(lake, [], last + timedelta(days=2))
    assert stored(lake) == {}


@pytest.mark.parametrize("version", [3, 4])
@pytest.mark.parametrize("days", [1, 20])
def test_a_restored_backup(tmp_path: Path, version: int, days: int) -> None:
    """A cold copy of the lake, of the version before or with kept findings, started again
    after ``days``: nothing is lost, and the first zero counts the week from the run that
    found the findings, not from the restore."""

    def open_at(path: Path) -> duckdb.DuckDBPyConnection:
        # The catalog stores the data path, so the restored copy is opened at the original.
        return connect_local(str(path / "c.ducklake"), str(tmp_path / "live" / "data") + "/")

    live, backup = tmp_path / "live", tmp_path / "backup"
    live.mkdir()
    con = open_at(live)
    last = NIGHT + timedelta(days=3)
    if version == 3:
        as_version_3(con)
    else:
        lake_schema.migrate(con, LAKE_ALIAS, version="new")
        usual(con)
        night(con, [], last + timedelta(hours=12))
    con.close()
    shutil.copytree(live, backup)
    con = open_at(live)
    lake_schema.migrate(con, LAKE_ALIAS, version="new")
    con.execute(f"DELETE FROM {FINDING}")
    con.close()
    shutil.rmtree(live)
    shutil.copytree(backup, live)

    con = open_at(live)
    try:
        applied = lake_schema.migrate(con, LAKE_ALIAS, version="new")
        assert applied == (["0004_stale_findings"] if version == 3 else [])
        expected = (None, None) if version == 3 else (True, last)
        assert stored(con) == dict.fromkeys(IDS, expected)
        assert night(con, [], last + timedelta(days=days))
        assert stored(con) == (dict.fromkeys(IDS, (True, last)) if days == 1 else {})
    finally:
        con.close()
