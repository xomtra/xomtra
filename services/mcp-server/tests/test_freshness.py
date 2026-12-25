"""How old the data are that a role reads (ADR 135)."""

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest

from hacore.lake import connect_local
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.brief import MAX_SENTENCES, compose
from xomtra_mcp.config import Settings
from xomtra_mcp.data import DataAccess
from xomtra_mcp.freshness import (
    STATES_QUIET_AFTER,
    STATISTICS_AFTER,
    WEEKLY_AFTER,
    Freshness,
    Part,
    describe,
    for_brief,
    judge,
)
from xomtra_mcp.policy import Access, Policy
from xomtra_mcp.server import create_server

from .conftest import EXT, NOW
from .test_data_tools import READER, call, server

ALL_VIEWS = frozenset(
    {"states", "statistics", "catalog_entity", "catalog_finding", "catalog_finding_weekly"}
)


def _access(views: frozenset[str] = ALL_VIEWS, deny: tuple[str, ...] = ()) -> Access:
    return Access(
        roles=("custom",),
        tools=frozenset({"query_sql"}),
        views=views,
        max_rows=100,
        known_views=ALL_VIEWS | {"entities", "catalog_drift"},
        deny_entities=deny,
    )


def _at(shift: timedelta) -> Any:
    return lambda: NOW + shift


# ---- thresholds (point 2) --------------------------------------------------------


def test_quiet_home_with_current_statistics_is_not_stale() -> None:
    now = NOW
    raw = {
        "states": Part("ok", now - timedelta(hours=6)),
        "statistics": Part("ok", now - timedelta(hours=2)),
    }
    parts = judge(raw, now)
    assert parts["states"].status == "ok"
    assert parts["statistics"].status == "ok"
    raw["states"] = Part("ok", now - STATES_QUIET_AFTER - timedelta(minutes=1))
    assert judge(raw, now)["states"].status == "stale"


def test_states_stale_after_two_hours_when_statistics_lag() -> None:
    now = NOW
    raw = {
        "states": Part("ok", now - timedelta(hours=3)),
        "statistics": Part("ok", now - STATISTICS_AFTER - timedelta(minutes=1)),
    }
    parts = judge(raw, now)
    assert parts["statistics"].status == "stale"
    assert parts["states"].status == "stale"


def test_unreadable_statistics_do_not_tighten_the_limit_of_states() -> None:
    """ADR 135 point 2: a failed read is no evidence that the statistics lag."""
    raw = {"states": Part("ok", NOW - timedelta(hours=3)), "statistics": Part("unknown")}
    parts = judge(raw, NOW)
    assert parts["states"].status == "ok"
    assert parts["statistics"].status == "unknown"


def test_a_role_without_statistics_warns_after_twelve_quiet_hours() -> None:
    """Known limit (docs/setup/mcp-tools.md): the times are the role's own (ADR 135
    point 3), so a role that sees only quiet entities and no statistics reads its
    states as stale after 12 h, although the rest of the house is current."""
    raw = {"states": Part("ok", NOW - timedelta(hours=13)), "statistics": Part("not_yet")}
    assert judge(raw, NOW)["states"].status == "stale"
    assert judge({"states": Part("ok", NOW - timedelta(hours=13))}, NOW)["states"].status == (
        "stale"
    )


def test_one_missed_hourly_run_is_not_stale() -> None:
    # period_start is the start of the hour; one missed run at :07 is about 3 h 7 min.
    raw = {"statistics": Part("ok", NOW - timedelta(hours=3, minutes=7))}
    assert judge(raw, NOW)["statistics"].status == "ok"


def test_describe_is_fixed_text_rounded() -> None:
    parts = {
        "statistics": Part("stale", NOW - timedelta(hours=5, minutes=20)),
        "states": Part("stale", NOW - timedelta(days=14), beyond=True),
        "analysis": Part("ok", NOW - timedelta(hours=3)),
    }
    out = describe(parts, NOW)
    assert out["status"] == "stale"
    assert out["parts"]["statistics"] == {"status": "stale", "age": "5 hours"}
    assert out["parts"]["states"]["age"] == "more than 14 days"
    assert out["note"] == (
        "Data may be out of date: no new state change was stored for more than 14 days; "
        "no new hourly statistics were stored for 5 hours."
    )
    assert "T" not in str(out["parts"])  # no timestamps, only rounded ages


def test_describe_stale_also_names_unchecked_parts() -> None:
    out = describe(
        {"states": Part("stale", NOW - timedelta(hours=5)), "catalog": Part("unknown")}, NOW
    )
    assert out["status"] == "stale"
    assert out["note"] == (
        "Data may be out of date: no new state change was stored for 5 hours."
        " For other parts it could not be checked."
    )


def test_describe_unknown_and_not_yet() -> None:
    out = describe({"states": Part("unknown"), "analysis": Part("not_yet")}, NOW)
    assert out["status"] == "unknown"
    assert out["note"] == "How current the data are could not be checked."
    assert describe({"analysis": Part("not_yet")}, NOW) == {
        "status": "ok",
        "parts": {"analysis": {"status": "not_yet"}},
    }


# ---- reading through the role's views (point 3) ----------------------------------


def test_fresh_lake_is_ok_and_no_field(data: DataAccess) -> None:
    fresh = Freshness(data, clock=_at(timedelta(minutes=1)))
    parts = fresh.parts(_access())
    assert set(parts) == {"states", "statistics", "analysis", "catalog", "weekly"}
    assert {p.status for p in parts.values()} == {"ok"}
    assert fresh.field(_access(), ("states", "statistics", "analysis")) is None


def test_times_come_only_from_rows_the_role_sees(data: DataAccess) -> None:
    clock = _at(timedelta(minutes=1))
    everything = Freshness(data, clock=clock).parts(_access())["states"]
    hidden = Freshness(data, clock=clock).parts(_access(deny=("binary_sensor.*", "person.*")))[
        "states"
    ]
    # The door (hidden here) changed at NOW; the role sees only sensor.temp an hour earlier.
    assert everything.last == NOW
    assert hidden.last == NOW - timedelta(hours=1)


def test_times_of_views_outside_the_role_are_left_out(data: DataAccess) -> None:
    fresh = Freshness(data, clock=_at(timedelta(days=3)))
    parts = fresh.parts(_access(views=frozenset({"states"})))
    assert set(parts) == {"states"}
    field = fresh.field(_access(views=frozenset({"states"})), ("states", "analysis"))
    assert field is not None
    assert set(field["parts"]) == {"states"}


def test_lagging_lake_fills_the_field(data: DataAccess) -> None:
    fresh = Freshness(data, clock=_at(timedelta(hours=40)))
    field = fresh.field(_access(), ("analysis",))
    assert field is not None
    assert field["status"] == "stale"
    assert field["note"].startswith("Data may be out of date: the daily analysis has not run")


def test_values_from_the_future_are_ignored(data: DataAccess) -> None:
    # Seen from a day earlier, every row of the last day lies in the future.
    clock = _at(timedelta(days=-1))
    states = Freshness(data, clock=clock).parts(_access())["states"]
    assert states.status == "ok"
    assert states.last is not None
    assert states.last <= clock() + timedelta(minutes=5)
    assert states.last < NOW - timedelta(hours=23)


def test_empty_lake_is_not_yet(tmp_path: Path) -> None:
    catalog, path = str(tmp_path / "c.ducklake"), str(tmp_path / "data") + "/"
    connect_local(catalog, path, extension_dir=EXT).close()
    empty = DataAccess.local(catalog, path, extension_dir=EXT)
    try:
        parts = Freshness(empty).parts(_access())
    finally:
        empty.close()
    assert {p.status for p in parts.values()} == {"not_yet"}
    assert describe(parts, NOW)["status"] == "ok"


class _Broken:
    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.reads = 0

    @contextmanager
    def role_cursor(self, access: Access) -> Iterator[Any]:
        self.reads += 1
        raise self.error
        yield  # pragma: no cover


@pytest.mark.parametrize("error", [duckdb.IOException("down"), OSError("gone"), KeyError("x")])
def test_any_read_failure_is_unknown_and_cached(error: Exception) -> None:
    source = _Broken(error)
    fresh = Freshness(source)
    for _ in range(2):
        field = fresh.field(_access(), ("states",))
        assert field is not None
        assert field["status"] == "unknown"
    assert source.reads == 1  # the second call comes from the cache


class _Halt(BaseException):
    """Not an Exception: ends the reading thread past every except Exception."""


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_read_ended_by_a_base_exception_leaves_no_flight() -> None:
    source = _Broken(_Halt())
    fresh = Freshness(source, timeout=1)
    for reads in (1, 2):
        started = time.monotonic()
        assert {p.status for p in fresh.parts(_access()).values()} == {"unknown"}
        assert time.monotonic() - started < 1
        assert source.reads == reads  # nothing cached, nothing left waiting


class _Stuck:
    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    @contextmanager
    def role_cursor(self, access: Access) -> Iterator[Any]:
        self.entered.set()
        self.release.wait(10)  # stuck where the interrupt does not reach
        raise duckdb.IOException("late")
        yield  # pragma: no cover


def test_waiting_for_a_stuck_read_is_bounded() -> None:
    # Stuck before the query (preparing the cursor): the first caller and every later
    # one get unknown within the limit; the read fills the cache when it ends.
    source = _Stuck()
    fresh = Freshness(source, timeout=0.2)
    for _ in range(2):
        started = time.monotonic()
        parts = fresh.parts(_access())
        assert time.monotonic() - started < 2
        assert {p.status for p in parts.values()} == {"unknown"}
    assert source.entered.wait(5)
    source.release.set()


class _Cursor:
    """Answers the fixed statements of Freshness._one from a table of times."""

    def __init__(self, newest: dict[str, Any], past: bool = True) -> None:
        self.newest = newest
        self.past = past
        self.row: Any = None
        self.rows: list[Any] = []

    def execute(self, sql: str, params: Any = None) -> "_Cursor":
        if "duckdb_views" in sql:
            self.row = (1,)
            return self
        source = next(
            v
            for v in (
                "statistics",
                "analysis_run",
                "catalog_finding_weekly",
                "catalog_entity",
                "states",
            )
            if v in sql
        )
        value = self.newest.get(source)
        if isinstance(value, Exception):
            raise value
        if "GROUP BY finding_type" in sql:  # the run times: both parts at that time
            self.rows = [] if value is None else [("correlation", value), ("anomaly", value)]
        elif sql.startswith("SELECT max("):
            self.row = (value,)
        elif "<= $until" in sql:
            self.row = (1,) if self.past else None
        else:
            self.row = (1,)
        return self

    def fetchone(self) -> Any:
        return self.row

    def fetchall(self) -> Any:
        return self.rows

    def interrupt(self) -> None:
        pass


class _Slow(_Cursor):
    """Each statement takes a while and only an interrupt ends it."""

    def __init__(self) -> None:
        super().__init__({})
        self.interrupted = threading.Event()
        self.statements = 0

    def execute(self, sql: str, params: Any = None) -> "_Cursor":
        if "duckdb_views" in sql:
            return super().execute(sql, params)
        self.statements += 1
        self.interrupted.clear()
        if self.interrupted.wait(5):
            raise duckdb.InterruptException("interrupted")
        return super().execute(sql, params)  # pragma: no cover

    def interrupt(self) -> None:
        self.interrupted.set()


def test_the_limit_ends_every_part_not_only_the_first() -> None:
    slow = _Slow()
    started = time.monotonic()
    parts = Freshness(_Fake(slow), timeout=0.2)._read(_access())
    assert time.monotonic() - started < 2
    assert {p.status for p in parts.values()} == {"unknown"}
    assert slow.statements == len(parts)


def test_weekly_reads_the_newest_snapshot_the_role_sees() -> None:
    """Known limit (docs/setup/mcp-tools.md): the weekly time is the newest snapshot of
    the findings the role sees, so a role without a finding in the last one reads it
    as older."""
    old = NOW - WEEKLY_AFTER - timedelta(hours=1)
    cursor = _Cursor({"catalog_finding_weekly": old})
    assert Freshness(_Fake(cursor), clock=_at(timedelta(0))).parts(_access())["weekly"] == (
        Part("stale", old)
    )


class _Fake:
    def __init__(self, cursor: _Cursor) -> None:
        self.cursor = cursor

    @contextmanager
    def role_cursor(self, access: Access) -> Iterator[Any]:
        yield self.cursor


def test_one_failing_part_keeps_the_others() -> None:
    old = NOW - timedelta(days=2)
    cursor = _Cursor({"states": old, "statistics": duckdb.IOException("x"), "analysis_run": old})
    parts = Freshness(_Fake(cursor), clock=_at(timedelta(0))).parts(_access())
    assert parts["statistics"].status == "unknown"
    assert parts["states"] == Part("stale", old)
    assert parts["analysis"] == Part("stale", old)


def test_only_future_times_read_unknown() -> None:
    cursor = _Cursor({"states": None}, past=False)
    parts = Freshness(_Fake(cursor), clock=_at(timedelta(0))).parts(_access())
    assert parts["states"].status == "unknown"


def test_missing_time_column_is_unknown_except_in_the_run_record() -> None:
    cursor = _Cursor(
        {
            "states": duckdb.BinderException("no column"),
            "analysis_run": duckdb.BinderException(
                'Binder Error: Referenced column "finding_type" not found in FROM clause!'
            ),
        }
    )
    parts = Freshness(_Fake(cursor), clock=_at(timedelta(0))).parts(_access())
    assert parts["states"].status == "unknown"
    assert parts["analysis"].status == "not_yet"


def test_hidden_time_column_leaves_the_part_out_and_has_its_own_cache() -> None:
    cursor = _Cursor({"states": NOW, "statistics": NOW})
    fresh = Freshness(_Fake(cursor), clock=_at(timedelta(0)))
    assert "states" in fresh.parts(_access())
    hidden = Access(
        roles=("custom",),
        tools=frozenset({"query_sql"}),
        views=ALL_VIEWS,
        max_rows=100,
        known_views=ALL_VIEWS,
        hidden_columns=frozenset({("states", "last_updated")}),
    )
    assert "states" not in fresh.parts(hidden)
    assert "statistics" in fresh.parts(hidden)


def test_renamed_run_time_of_the_run_record_is_unknown() -> None:
    cursor = _Cursor(
        {
            "analysis_run": duckdb.BinderException(
                'Binder Error: Referenced column "run_at" not found in FROM clause!\n'
                'Candidate bindings: "renamed", "finding_type"\n\nLINE 1: ... finding_type = ...'
            )
        }
    )
    parts = Freshness(_Fake(cursor), clock=_at(timedelta(0))).parts(_access())
    assert parts["analysis"].status == "unknown"


def test_a_missing_table_is_unknown_except_the_run_record() -> None:
    cursor = _Cursor(
        {
            "states": duckdb.CatalogException("no table"),
            "analysis_run": duckdb.CatalogException("no table"),
        }
    )
    parts = Freshness(_Fake(cursor), clock=_at(timedelta(0))).parts(_access())
    assert parts["states"].status == "unknown"
    assert parts["analysis"].status == "not_yet"


def test_older_run_record_without_the_column_is_not_yet(tmp_path: Path) -> None:
    catalog, path = str(tmp_path / "c.ducklake"), str(tmp_path / "data") + "/"
    con = connect_local(catalog, path, extension_dir=EXT)
    try:
        con.execute("CREATE SCHEMA lake.catalog")
        con.execute(
            "CREATE TABLE lake.catalog.finding (entity_id VARCHAR, related_entity_id VARCHAR)"
        )
        con.execute(
            "CREATE TABLE lake.catalog.analysis_run (window_days INTEGER, run_at TIMESTAMPTZ)"
        )
    finally:
        con.close()
    lake = DataAccess.local(catalog, path, extension_dir=EXT)
    try:
        parts = Freshness(lake).parts(_access())
    finally:
        lake.close()
    assert parts["analysis"].status == "not_yet"


# ---- MCP (point 5) and get_brief (point 6) ---------------------------------------


async def test_server_info_carries_freshness_of_the_role(data: DataAccess) -> None:
    result = await call(server(data, READER), "server_info")
    assert result["data_freshness"]["status"] == "ok"
    assert "states" in result["data_freshness"]["parts"]


async def test_data_tool_has_no_field_while_current(data: DataAccess) -> None:
    result = await call(server(data, READER), "query_sql", sql="SELECT 1 AS x")
    assert "data_freshness" not in result


def test_brief_warnings_always_fit() -> None:
    findings = [{"finding_type": "anomaly", "entity_name": f"E{i}", "score": 3.0} for i in range(5)]
    sentences = compose(
        findings,
        {"anomaly": 5},
        period="day",
        last_run=NOW - timedelta(days=3),
        now=NOW,
        states_age=timedelta(hours=5),
    )
    assert len(sentences) <= MAX_SENTENCES
    assert sentences[-2] == "The last analysis ran 3 days ago, so this may be out of date."
    assert sentences[-1] == "Home data may be out of date: nothing new was stored for 5 hours."


def test_brief_warning_takes_the_place_of_ask_for_details() -> None:
    """The speech stays short (ADR 135 point 6): with a warning the hint to ask for the
    rest gives way, as it already did for a stale analysis."""
    findings = [{"finding_type": "anomaly", "entity_name": f"E{i}", "score": 3.0} for i in range(5)]
    counts = {"anomaly": 5}
    plain = compose(findings, counts, period="day", last_run=NOW, now=NOW)
    assert plain[-1] == "Ask for details to hear the rest."
    warned = compose(
        findings, counts, period="day", last_run=NOW, now=NOW, states_age=timedelta(hours=5)
    )
    assert "Ask for details to hear the rest." not in warned
    assert warned[:-1] == plain[: len(warned) - 1]
    assert warned[-1] == "Home data may be out of date: nothing new was stored for 5 hours."


def test_brief_without_warnings_unchanged() -> None:
    sentences = compose([], {}, period="day", last_run=NOW, now=NOW)
    assert sentences == ["Nothing new or unusual in the last day."]


def test_brief_says_when_freshness_is_unknown() -> None:
    sentences = compose(None, {}, period="day", last_run=None, now=NOW, states_unknown=True)
    assert sentences[-1] == "It could not be checked how current the home data are."


def test_brief_says_more_than_beyond_the_window() -> None:
    sentences = compose(
        None,
        {},
        period="day",
        last_run=None,
        now=NOW,
        states_age=timedelta(days=14),
        states_beyond=True,
    )
    assert sentences[-1].endswith("nothing new was stored for more than 14 days.")


def _policy_server(data: DataAccess, grant: dict[str, Any], shift: timedelta) -> Any:
    settings = Settings(auth_mode="none", host="127.0.0.1", dev_roles=["custom"])  # type: ignore[arg-type]
    return create_server(
        settings,
        data=data,
        audit=MemoryAuditSink(),
        policy=Policy.parse({"roles": {"custom": grant}}),
        freshness=Freshness(data, clock=_at(shift)),
    )


async def test_restricted_role_gets_only_the_times_of_its_views(data: DataAccess) -> None:
    grant = {"tools": ["server_info", "query_sql"], "views": ["states"], "max_rows": 10}
    srv = _policy_server(data, grant, timedelta(hours=40))
    info = await call(srv, "server_info")
    assert set(info["data_freshness"]["parts"]) == {"states"}
    result = await call(srv, "query_sql", sql="SELECT count(*) AS n FROM states")
    # The analysis is stale too (40 h), but the role may not read the findings.
    assert set(result["data_freshness"]["parts"]) == {"states"}
    assert "analysis" not in result["data_freshness"]["note"]


async def test_tools_stamp_only_the_parts_they_rely_on(data: DataAccess) -> None:
    grant = {
        "tools": ["query_sql", "get_findings", "get_timeseries", "get_brief"],
        "views": sorted(ALL_VIEWS | {"entities", "statistics_meta"}),
        "max_rows": 100,
    }
    srv = _policy_server(data, grant, timedelta(hours=40))
    sql = await call(srv, "query_sql", sql="SELECT 1 AS x")
    assert set(sql["data_freshness"]["parts"]) == {"states", "statistics", "analysis"}
    findings = await call(srv, "get_findings")
    assert set(findings["data_freshness"]["parts"]) == {"analysis"}
    closed = (NOW - timedelta(hours=30)).isoformat()
    past = await call(srv, "get_timeseries", entity_id="sensor.temp", start="3d", end=closed)
    assert "data_freshness" not in past
    open_ = await call(srv, "get_timeseries", entity_id="sensor.temp", start="1d")
    # Only the source the values came from (ADR 135 point 5).
    source = "statistics" if open_["source"].startswith("statistics") else "states"
    assert set(open_["data_freshness"]["parts"]) == {source}
    brief = await call(srv, "get_brief")
    assert "data_freshness" not in brief
    assert brief["sentences"][-1].startswith("Home data may be out of date")


class _Parts(Freshness):
    def __init__(self, data: Any, parts: dict[str, Part]) -> None:
        super().__init__(data, clock=_at(timedelta(0)))
        self._fixed = parts

    def parts(self, access: Access) -> dict[str, Part]:
        return dict(self._fixed)


async def test_brief_says_unchecked_when_the_statistics_cannot_be_read(
    data: DataAccess,
) -> None:
    """ADR 135 point 2: whether 2 h or 12 h applies depends on the statistics."""
    settings = Settings(auth_mode="none", host="127.0.0.1", dev_roles=READER)  # type: ignore[arg-type]
    unchecked = "It could not be checked how current the home data are."
    for stats, said in (("unknown", True), ("ok", False)):
        fresh = _Parts(
            data,
            {"states": Part("ok", NOW - timedelta(hours=3)), "statistics": Part(stats, NOW)},
        )
        srv = create_server(settings, data=data, audit=MemoryAuditSink(), freshness=fresh)
        brief = await call(srv, "get_brief")
        assert (unchecked in brief["sentences"]) is said


def test_for_brief() -> None:
    old = NOW - timedelta(hours=3)
    stale = {"states": Part("stale", old), "statistics": Part("unknown")}
    assert for_brief(stale, NOW) == (timedelta(hours=3), False, False)
    assert for_brief({"states": Part("ok", old), "statistics": Part("unknown")}, NOW)[2]
    assert for_brief({"states": Part("unknown")}, NOW)[2]
    assert not for_brief({"states": Part("ok", old), "statistics": Part("ok", NOW)}, NOW)[2]
    assert for_brief({"statistics": Part("unknown")}, NOW) == (None, False, False)


@pytest.mark.parametrize("hours", [1, 49])
def test_brief_states_age_units(hours: int) -> None:
    sentences = compose(
        None, {}, period="day", last_run=None, now=NOW, states_age=timedelta(hours=hours)
    )
    unit = "1 hour" if hours == 1 else "2 days"
    assert sentences[-1].endswith(f"for {unit}.")


def test_no_thread_left_reads_unknown_and_tries_again(monkeypatch: pytest.MonkeyPatch) -> None:
    cursor = _Cursor({"states": NOW, "statistics": NOW})
    fresh = Freshness(_Fake(cursor), clock=_at(timedelta(0)))

    def refuse(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as m:
        m.setattr(threading.Thread, "start", refuse)
        started = time.monotonic()
        assert {p.status for p in fresh.parts(_access()).values()} == {"unknown"}
        assert time.monotonic() - started < 1
    # Nothing was left behind: the next call reads again.
    assert fresh.parts(_access())["states"].status == "ok"


# ---- part 1b: run records of every required part, admin cards and banner -------------


def test_analysis_age_is_the_oldest_required_part(tmp_path: Path) -> None:
    from hacore import correlations

    catalog, path = str(tmp_path / "c.ducklake"), str(tmp_path / "data") + "/"
    con = connect_local(catalog, path, extension_dir=EXT)
    try:
        correlations.ensure_schema(con)
        correlations.record_done(
            con, finding_type="anomaly", window_days=28, now=NOW - timedelta(days=3)
        )
        correlations.record_done(
            con, finding_type="anomaly", window_days=28, now=NOW - timedelta(days=2)
        )
        con.execute(
            "INSERT INTO lake.catalog.analysis_run (finding_type, window_days, run_at) "
            "VALUES ('correlation', 365, ?)",
            [NOW - timedelta(hours=1)],
        )
        rows = con.execute(
            "SELECT count(*) FROM lake.catalog.analysis_run WHERE finding_type = 'anomaly'"
        ).fetchone()
        assert rows == (1,)  # record_done replaces its own row
    finally:
        con.close()
    lake = DataAccess.local(catalog, path, extension_dir=EXT)
    try:
        part = Freshness(lake, clock=_at(timedelta(0))).parts(_access())["analysis"]
    finally:
        lake.close()
    assert part.status == "stale"  # correlations an hour ago, anomalies 2 days ago
    assert part.last == NOW - timedelta(days=2)


def test_cards_say_why_there_is_no_time() -> None:
    from xomtra_mcp.admin.app import freshness_card

    assert freshness_card("X", None) == ("X", "unknown", "")
    assert freshness_card("X", Part("not_yet")) == ("X", "not yet", "")
    assert freshness_card("X", Part("ok", NOW)) == ("X", NOW.isoformat(), "ok")
    old = Part("stale", datetime.now(UTC) - timedelta(days=14), beyond=True)
    assert freshness_card("X", old) == ("X", "older than 14 days", "bad")


def test_banner_only_for_admins_with_stale_data() -> None:
    from dataclasses import replace

    from xomtra_mcp.admin import view
    from xomtra_mcp.admin.html import page

    token = view.current.set(replace(view.View(), admin=True, stale=("processing", "analysis")))
    try:
        html = page("Overview", "<p>x</p>", "admin")
    finally:
        view.current.reset(token)
    assert "The data are not current." in html
    assert "New data from Home Assistant are not processed." in html
    assert "docs/setup/troubleshooting.md" in html
    token = view.current.set(replace(view.View(), admin=False, stale=("analysis",)))
    try:
        assert "The data are not current." not in page("My assistants", "", "u")
    finally:
        view.current.reset(token)
    assert "The data are not current." not in page("Overview", "", "admin")


def test_peek_never_waits_and_fills_the_cache_in_the_background() -> None:
    cursor = _Cursor({"states": NOW})
    fresh = Freshness(_Fake(cursor), clock=_at(timedelta(0)))
    assert fresh.peek(_access()) is None
    deadline = time.monotonic() + 5
    while (parts := fresh.peek(_access())) is None:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert parts["states"].status == "ok"


def test_a_required_part_without_a_run_is_unknown(tmp_path: Path) -> None:
    """Only the correlations ran: the anomalies cannot hide behind them."""
    from hacore import correlations

    catalog, path = str(tmp_path / "c.ducklake"), str(tmp_path / "data") + "/"
    con = connect_local(catalog, path, extension_dir=EXT)
    try:
        correlations.ensure_schema(con)
        con.execute(
            "INSERT INTO lake.catalog.analysis_run (finding_type, window_days, run_at) "
            "VALUES ('correlation', 365, ?)",
            [NOW - timedelta(hours=1)],
        )
    finally:
        con.close()
    lake = DataAccess.local(catalog, path, extension_dir=EXT)
    try:
        part = Freshness(lake, clock=_at(timedelta(0))).parts(_access())["analysis"]
    finally:
        lake.close()
    assert part.status == "unknown"


def test_stale_causes_only_for_admins() -> None:
    from types import SimpleNamespace

    from xomtra_mcp.admin.app import ADMIN, AdminApp

    class Peeks:
        def __init__(self) -> None:
            self.calls = 0

        def peek(self, access: Any) -> dict[str, Part]:
            self.calls += 1
            return {"states": Part("stale", NOW), "catalog": Part("stale", NOW)}

    fresh = Peeks()
    app: Any = SimpleNamespace(freshness=fresh)
    for role in (None, "xomtra.Reader", "xomtra.Assistant"):
        assert AdminApp._stale_causes(app, role) == ()
    assert fresh.calls == 0  # other roles start no read
    assert AdminApp._stale_causes(app, ADMIN) == ("processing", "analysis")
    assert AdminApp._stale_causes(SimpleNamespace(freshness=None), ADMIN) == ()


def test_analysis_part_keeps_a_known_old_part_stale() -> None:
    from xomtra_mcp.freshness import ANALYSIS_AFTER, analysis_part

    old = NOW - ANALYSIS_AFTER - timedelta(days=4)
    assert analysis_part([], NOW) is None
    assert analysis_part([("correlation", old)], NOW) == Part("ok", old)  # judged stale
    assert judge({"analysis": Part("ok", old)}, NOW)["analysis"].status == "stale"
    recent = NOW - timedelta(hours=1)
    assert analysis_part([("correlation", recent)], NOW) == Part("unknown")
    both = [("correlation", recent), ("anomaly", NOW - timedelta(hours=2))]
    assert analysis_part(both, NOW) == Part("ok", NOW - timedelta(hours=2))


def test_peek_forgets_an_entry_expired_long_ago(monkeypatch: pytest.MonkeyPatch) -> None:
    from xomtra_mcp import freshness as mod

    cursor = _Cursor({"states": NOW})
    fresh = Freshness(_Fake(cursor), clock=_at(timedelta(0)), ttl=0.01)
    fresh.parts(_access())
    time.sleep(0.05)
    assert fresh.peek(_access()) is not None  # expired, still within the grace
    monkeypatch.setattr(mod, "PEEK_GRACE", 0.0)
    assert fresh.peek(_access()) is None


def test_state_change_without_a_reading_stays_bad() -> None:
    from xomtra_mcp.admin.app import state_change_class

    old = (NOW - timedelta(hours=1)).isoformat()
    assert state_change_class((NOW - timedelta(minutes=5)).isoformat(), {}, NOW) == "ok"
    assert state_change_class(old, {}, NOW) == "bad"  # first visit, nothing read yet
    assert state_change_class(old, {"states": Part("unknown")}, NOW) == "bad"
    assert state_change_class(old, {"states": Part("stale", NOW)}, NOW) == "bad"
    assert state_change_class(old, {"states": Part("ok", NOW)}, NOW) == "warn"
    assert state_change_class(None, {"states": Part("ok", NOW)}, NOW) == "bad"
