"""Independent negative tests of the history of the analysis runs (ADR 165 part C).

Written from the decision, not from the implementation: a drop to at most a tenth of the
usual count is suspect until the count returns or an administrator acknowledges it, a
suspect run never moves the reference, too little data is not a zero, the state outlives
the history, and a failed write leaves nothing half done.
"""

from __future__ import annotations

import math
import random
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import duckdb
import numpy as np
import pytest

from hacore import anomalies as an
from hacore import correlations as corr
from hacore import lake as lake_mod
from hacore import run_history as rh
from hacore import significance as sig
from hacore.lake import LAKE_ALIAS
from hacore.maintenance import compact_and_expire
from hacore.migrations import MigrationError, SchemaTooNewError
from hacore.migrations import lake as lake_schema

T0 = datetime(2026, 1, 1, 3, 15, tzinfo=UTC)
NOW = datetime(2026, 6, 1, 12, 30, tzinfo=UTC)
HISTORY = f"{LAKE_ALIAS}.catalog.analysis_history"
GUARD = f"{LAKE_ALIAS}.catalog.analysis_guard"


class Nights:
    """The rule alone, one run a night, with the stored 90 days of history."""

    def __init__(self) -> None:
        self.state = rh.State()
        self.past: list[rh.Past] = []
        self.day = 0
        self.last: tuple[str, int, datetime] | None = None

    @property
    def now(self) -> datetime:
        return T0 + timedelta(days=self.day)

    def run(self, accepted: int, basis: str = "a") -> rh.Verdict:
        self.day += 1
        self.past = [p for p in self.past if p.run_at > self.now - timedelta(rh.HISTORY_DAYS)]
        verdict = rh.judge(self.state, self.past, basis=basis, accepted=accepted, now=self.now)
        self.state = verdict.state
        if verdict.counted:
            self.past.append(rh.Past(self.now, basis, accepted))
        self.last = (basis, accepted, self.now)
        return verdict

    def acknowledge(self) -> None:
        assert self.last is not None
        basis, accepted, at = self.last
        self.state = rh.acknowledge(self.state, basis=basis, accepted=accepted, run_at=at)


# ---- the rule -------------------------------------------------------------------------


def test_the_tenth_is_exact_for_every_reference() -> None:
    """No reference is off by one because of the rounding of ``0.1 * reference``."""
    wrong = []
    for twice in range(2 * rh.MIN_REFERENCE, 40_001):  # medians also end in .5
        state = rh.State(reference=twice / 2, kind=rh.FULL, basis="a")
        limit = twice // 20
        got = [
            rh.judge(state, [], basis="a", accepted=n, now=T0).suspect for n in (limit, limit + 1)
        ]
        if got != [True, False]:
            wrong.append(twice / 2)
    assert wrong == []


def test_random_nights_keep_the_promises_of_the_rule() -> None:
    """Any order of counts, versions, outages and acknowledgements."""
    rng = random.Random(444)  # noqa: S311 - a repeatable test
    suspects = 0
    for _ in range(300):
        nights = Nights()
        for _ in range(60):
            before = nights.state
            accepted = rng.choice([0, 0, 1, 9, 10, 11, 90, 100, 101, 1000, 5000])
            verdict = nights.run(accepted, rng.choice("aaaaab"))
            if verdict.suspect:
                suspects += 1
                assert verdict.reference is not None
                assert verdict.reference >= rh.MIN_REFERENCE
                assert accepted <= verdict.reference / 10
                assert not verdict.counted
                assert verdict.state.reference == verdict.reference
                assert verdict.state.suspect_since == (before.suspect_since or nights.now)
            else:
                assert verdict.state.suspect_since is None
            if accepted:
                assert verdict.state.last_found_at == nights.now
            else:
                assert verdict.state.last_found_at == before.last_found_at
            if rng.random() < 0.03:
                nights.acknowledge()
            if rng.random() < 0.03:
                nights.day += rng.choice([5, 95])
    assert suspects > 1000  # the case the assertions are about did occur


def test_a_suspect_run_does_not_wear_the_reference_down() -> None:
    nights = Nights()
    for _ in range(8):
        nights.run(1000)
    for n in (100, 99, 0) * 40:  # also longer than the history
        assert nights.run(n).suspect
    assert nights.state.reference == 1000
    assert nights.state.kind == rh.FULL


def test_the_state_without_its_history_still_judges() -> None:
    state = rh.State(reference=1000.0, kind=rh.FULL, basis="a")
    assert rh.judge(state, [], basis="a", accepted=0, now=T0).suspect
    assert rh.judge(state, [], basis="b", accepted=0, now=T0).suspect


def test_an_acknowledged_drop_is_not_undone_by_the_older_runs() -> None:
    nights = Nights()
    for _ in range(10):
        nights.run(1000)
    nights.run(50)
    nights.acknowledge()
    for _ in range(5):
        assert not nights.run(50).suspect
    assert nights.state.reference == 50
    assert nights.run(5).suspect


def test_zeros_after_an_acknowledged_zero_build_no_reference() -> None:
    nights = Nights()
    for _ in range(10):
        nights.run(1000)
    nights.run(0)
    nights.acknowledge()
    for _ in range(10):
        verdict = nights.run(0)
        assert (verdict.suspect, verdict.counted, verdict.reference) == (False, False, None)
    nights.run(400)
    assert nights.state.reference == 400  # not the median with the zeros


def test_back_on_its_own_basis_the_reference_is_not_a_previous_one() -> None:
    nights = Nights()
    for _ in range(10):
        nights.run(1000)
    nights.run(50)
    nights.acknowledge()
    nights.run(0, "b")
    assert nights.state.kind == rh.PREVIOUS
    nights.run(0, "a")
    assert nights.state.basis == "a"
    assert nights.state.kind != rh.PREVIOUS


@pytest.mark.parametrize("size", [0, 1, 9, 10, 11])
def test_a_small_null_sample_is_stored_without_a_made_up_tenth(size: int) -> None:
    null = sig.Null(np.arange(size, dtype=float), math.inf, 0.0, 1.0)
    layer = rh.Layer.judged_by(null, accepted=0, tested=5)
    assert layer.null_size == size
    assert layer.null_max == (size - 1 if size else None)
    assert layer.null_tenth == (size - 10 if size >= 10 else None)


# ---- the tables: migration and writes --------------------------------------------------


def write(
    con: duckdb.DuckDBPyConnection, day: int, accepted: int, **kw: Any
) -> dict[int, rh.Verdict]:
    args: dict[str, Any] = {
        "finding_type": "correlation",
        "window_days": 365,
        "thresholds": {"max_q": 0.01},
        "now": T0 + timedelta(days=day),
        "alias": LAKE_ALIAS,
    }
    return rh.record(con, [rh.Layer(accepted, tested=5000)], **(args | kw))


def dump(con: duckdb.DuckDBPyConnection) -> tuple[list[Any], list[Any]]:
    return (
        con.execute(f"SELECT * FROM {HISTORY} ORDER BY ALL").fetchall(),
        con.execute(f"SELECT * FROM {GUARD} ORDER BY ALL").fetchall(),
    )


def lake_tables(con: duckdb.DuckDBPyConnection) -> set[str]:
    rows = con.execute(
        "SELECT table_name FROM duckdb_tables() WHERE database_name = ?", [LAKE_ALIAS]
    ).fetchall()
    return {t for (t,) in rows}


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


@pytest.mark.parametrize("text", ["analysis_history", "analysis_guard", "INSERT INTO"])
def test_a_failed_migration_leaves_version_two_and_can_be_repeated(
    lake: duckdb.DuckDBPyConnection, text: str
) -> None:
    lake_schema.migrate(lake, LAKE_ALIAS, lake_schema.STEPS[:2], version="old")
    broken: Any = Failing(lake, text)
    with pytest.raises(MigrationError, match=r"0003_analysis_history.*version 2.*disk full"):
        lake_schema.migrate(broken, LAKE_ALIAS, version="new")
    assert broken.failed
    assert lake_schema.current_version(lake, LAKE_ALIAS) == 2
    assert not {"analysis_history", "analysis_guard"} & lake_tables(lake)
    assert lake_schema.migrate(lake, LAKE_ALIAS, version="new") == [
        "0003_analysis_history",
        "0004_stale_findings",
    ]
    assert lake_schema.migrate(lake, LAKE_ALIAS, version="new") == []


def test_the_migration_keeps_rows_already_written(lake: duckdb.DuckDBPyConnection) -> None:
    """The nightly run creates the tables too, so they can be there before the step."""
    lake_schema.migrate(lake, LAKE_ALIAS, lake_schema.STEPS[:2], version="old")
    write(lake, 0, 1000)
    before = dump(lake)
    lake_schema.migrate(lake, LAKE_ALIAS, version="new")
    assert dump(lake) == before


def test_the_older_version_refuses_the_lake_and_changes_nothing(
    lake: duckdb.DuckDBPyConnection,
) -> None:
    lake_schema.migrate(lake, LAKE_ALIAS, version="new")
    write(lake, 0, 1000)
    before = dump(lake)
    with pytest.raises(SchemaTooNewError):
        lake_schema.migrate(lake, LAKE_ALIAS, lake_schema.STEPS[:2], version="old")
    assert dump(lake) == before
    assert lake_schema.current_version(lake, LAKE_ALIAS) == lake_schema.LATEST


def test_a_wiped_lake_forgets_the_reference_of_the_old_house(
    lake: duckdb.DuckDBPyConnection,
) -> None:
    for day in range(4):
        write(lake, day, 1000)
    lake_mod.wipe(lake)
    lake_schema.migrate(lake, LAKE_ALIAS, version="t")
    assert dump(lake) == ([], [])
    verdict = write(lake, 5, 0)[rh.ALL_LAYERS]
    assert (verdict.suspect, verdict.reference) == (False, None)


def test_the_reference_survives_the_maintenance_of_the_lake(
    lake: duckdb.DuckDBPyConnection,
) -> None:
    for day in range(4):
        write(lake, day, 1000)
    before = dump(lake)
    compact_and_expire(lake, snapshot_retention=timedelta(0))
    assert dump(lake) == before
    assert write(lake, 5, 0)[rh.ALL_LAYERS].suspect


@pytest.mark.parametrize(
    "text",
    [
        f"INSERT INTO {HISTORY}",
        f"DELETE FROM {GUARD}",
        f"INSERT INTO {GUARD}",
        f"DELETE FROM {HISTORY}",
        "COMMIT",
    ],
)
def test_a_failure_at_any_statement_changes_neither_table(
    lake: duckdb.DuckDBPyConnection, text: str
) -> None:
    for day in range(4):
        write(lake, day, 1000)
    before = dump(lake)
    broken: Any = Failing(lake, text)
    with pytest.raises(duckdb.IOException, match="disk full"):
        write(broken, 100, 0)
    assert broken.failed
    assert dump(lake) == before
    # No transaction stays open and the next run is judged as if nothing had happened.
    verdict = write(lake, 100, 0)[rh.ALL_LAYERS]
    assert (verdict.suspect, verdict.reference) == (True, 1000)
    assert len(dump(lake)[1]) == 1


def test_a_refused_commit_reports_its_own_error(lake: duckdb.DuckDBPyConnection) -> None:
    """DuckLake refuses the commit when another run wrote the tables meanwhile, and ends
    the transaction itself."""
    other = lake.cursor()

    class Overtaken:
        def execute(self, sql: str, *args: Any) -> Any:
            if sql == "COMMIT":
                write(other, 1, 900)
            return lake.execute(sql, *args)

    write(lake, 0, 1000)
    overtaken: Any = Overtaken()
    with pytest.raises(duckdb.Error) as err:
        write(overtaken, 2, 0)
    assert [r[0] for r in stored(lake, "accepted")] == [900, 1000]  # only the other run
    assert "conflict" in str(err.value)


# ---- the nightly runs -------------------------------------------------------------------


@pytest.fixture
def plain() -> Iterator[duckdb.DuckDBPyConnection]:
    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")
    con.execute("ATTACH ':memory:' AS lake")
    try:
        yield con
    finally:
        con.close()


def seed(con: duckdb.DuckDBPyConnection, days: int, *, seed: int = 7) -> None:
    """Hourly history: b follows a, c follows b, the rest is noise and a level change."""
    rng = np.random.default_rng(seed)
    n = days * 24
    a = np.convolve(rng.normal(size=n + 2), [1, 0.7, 0.5], "valid")
    b = np.roll(a, 2) + 0.4 * rng.normal(size=n)
    level = rng.normal(size=n)
    level[-10 * 24 :] += 8
    series = {
        "sensor.secret_a": a,
        "sensor.secret_b": b,
        "sensor.secret_c": np.roll(b, 1) + 0.4 * rng.normal(size=n),
        "sensor.secret_level": level,
        "sensor.secret_noise": rng.normal(size=n),
        "sensor.secret_outside": 10 + rng.normal(size=n),
    }
    con.execute("CREATE SCHEMA lake.silver")
    con.execute(
        "CREATE TABLE lake.silver.statistics (statistic_id VARCHAR, period VARCHAR, "
        "period_start TIMESTAMPTZ, mean DOUBLE, min DOUBLE, max DOUBLE, state DOUBLE, "
        "sum DOUBLE, last_reset TIMESTAMPTZ, source VARCHAR)"
    )
    con.execute(
        "CREATE TABLE lake.silver.entities "
        "(entity_id VARCHAR, device_id VARCHAR, label_ids VARCHAR[])"
    )
    hours = [NOW.replace(minute=0) - timedelta(hours=n - i) for i in range(n)]
    for name, values in series.items():
        con.execute(
            "INSERT INTO lake.silver.statistics (statistic_id, period, period_start, mean) "
            "SELECT ?, 'hour', unnest(?), unnest(?)",
            [name, hours, values.tolist()],
        )


def correlate(con: duckdb.DuckDBPyConnection, window: int = 60, **kw: Any) -> None:
    limit = kw.pop("limit", None)
    params = corr.CorrelationParams(
        window_days=window, max_lag=4, outside_temp="sensor.secret_outside", **kw
    )
    corr.run(con, params, now=NOW, limit=limit)


def stored(con: duckdb.DuckDBPyConnection, columns: str) -> list[Any]:
    return con.execute(f"SELECT {columns} FROM {HISTORY} ORDER BY ALL").fetchall()


def test_no_entity_name_reaches_the_tables(plain: duckdb.DuckDBPyConnection) -> None:
    seed(plain, 70)
    correlate(plain)
    an.run(plain, an.AnomalyParams(outside_temp="sensor.secret_outside"), now=NOW)
    assert "secret" in str(plain.execute("SELECT * FROM lake.catalog.finding").fetchall())
    history, guard = dump(plain)
    assert {r[0] for r in history} == {"correlation", "anomaly", "change_point"}
    assert "secret" not in str(history) + str(guard)
    assert "sensor" not in str(history) + str(guard)


def test_a_failed_history_keeps_the_new_findings_and_fails_the_run(
    plain: duckdb.DuckDBPyConnection,
) -> None:
    seed(plain, 70)
    rh.ensure_schema(plain, LAKE_ALIAS)
    plain.execute(f"ALTER TABLE {GUARD} DROP COLUMN counts_from")
    with pytest.raises(duckdb.Error, match="counts_from"):
        correlate(plain)
    found = plain.execute("SELECT count(*) FROM lake.catalog.finding").fetchone()
    assert found is not None
    assert found[0] > 0
    assert dump(plain) == ([], [])


def test_correlations_without_common_hours_are_no_zero(plain: duckdb.DuckDBPyConnection) -> None:
    seed(plain, 5)
    correlate(plain)
    correlate(plain, max_series=1)
    assert "analysis_history" not in lake_tables(plain) or stored(plain, "*") == []


def test_two_shorter_windows_do_not_judge_each_other(plain: duckdb.DuckDBPyConnection) -> None:
    """``XOMTRA_CORRELATION_WINDOWS_DAYS=[365, 90, 30]``, as ``tasks.find_correlations``
    runs it. The relations of this house ended a month ago: the 90 days hold them, the
    30 days never did, so their zero is usual and no drop."""
    seed(plain, 90)
    plain.execute("DELETE FROM lake.silver.statistics WHERE statistic_id < 'sensor.secret_d'")
    rng = np.random.default_rng(3)
    common = rng.normal(size=90 * 24)
    common[-31 * 24 :] = 0
    hours = [NOW.replace(minute=0) - timedelta(hours=90 * 24 - i) for i in range(90 * 24)]
    for k in range(7):
        plain.execute(
            "INSERT INTO lake.silver.statistics (statistic_id, period, period_start, mean) "
            "SELECT ?, 'hour', unnest(?), unnest(?)",
            [f"sensor.old_{k}", hours, (2 * common + rng.normal(size=90 * 24)).tolist()],
        )
    for days in (90, 30):
        slot = rh.slot_of(days, [365, 90, 30])
        limit = corr.WindowLimit(mode="auto", reason=corr.CONFIGURED_WINDOW, slot=slot)
        correlate(plain, days, limit=limit)
    (short, long) = stored(plain, "window_days, accepted, suspect")
    assert long[0] == 90
    assert long[1] > 10 * short[1]  # the case the test is about
    assert (short[0], short[2]) == (30, False)
