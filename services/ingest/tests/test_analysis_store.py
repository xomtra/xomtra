from datetime import UTC, datetime

import duckdb
import pytest
from pydantic import SecretStr

from hacore.analysis_settings import BY_KEY, REMOVED_KEYS, SPECS, STORED_BY_KEY, parse_stored
from xomtra_ingest import analysis_store
from xomtra_ingest.settings import IngestSettings


def test_specs_match_ingest_settings() -> None:
    """Every key the admin GUI may store exists in the ingest settings with the same
    default, and every value the GUI accepts at its bounds the ingest accepts too."""
    s = IngestSettings()
    for spec in SPECS:
        assert spec.key in IngestSettings.model_fields, spec.key
        assert getattr(s, spec.key) == spec.default, spec.key
        for edge in (spec.lo, spec.hi):
            if edge is None or spec.kind in ("bool", "choice"):
                continue
            value = (
                spec.default
                if (edge == spec.lo and spec.lo_open) or (edge == spec.hi and spec.hi_open)
                else edge
            )
            IngestSettings(**{spec.key: value})  # does not raise


def test_spec_parse() -> None:
    top = BY_KEY["correlation_top"]
    assert top.parse("50") == 50
    for bad in ("0", "1001", "x", "nan"):
        with pytest.raises(ValueError, match="correlation_top"):
            top.parse(bad)
    with pytest.raises(ValueError, match="whole number"):
        top.parse("50.5")
    assert BY_KEY["anomalies_enabled"].parse("off") is False
    with pytest.raises(ValueError, match="one of"):
        BY_KEY["analysis_window"].parse("45")


def test_parse_stored_skips_unknown_invalid_and_removed() -> None:
    values, problems = parse_stored(
        [("anomaly_top", 40), ("ha_token", "x"), ("correlation_top", 0), ("anomaly_max_q", 0.2)]
    )
    assert values == {"anomaly_top": 40}
    assert len(problems) == 3
    assert any("anomaly_max_q" in p and "ADR 113" in p for p in problems)


def test_the_statistical_parameters_are_not_stored() -> None:
    # ADR 113: fixed core (ADR 090); the admin GUI cannot store them
    for key in ("correlation_max_q", "correlation_min_r", "anomaly_max_q", "anomaly_z_cap"):
        assert key not in STORED_BY_KEY
        assert key in REMOVED_KEYS


def test_stored_values_win_over_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XOMTRA_CORRELATION_TOP", "30")
    monkeypatch.setenv("XOMTRA_ANOMALY_MAX_Q", "0.1")
    s = IngestSettings()
    out = analysis_store.with_overrides(s, {"correlation_top": 50, "ha_token": "x"})  # type: ignore[dict-item]
    assert out.correlation_top == 50
    assert out.anomaly_max_q == 0.1  # environment, not stored
    assert out.ha_token.get_secret_value() == s.ha_token.get_secret_value()
    # a statistical value stored before ADR 113 is not applied
    kept = analysis_store.with_overrides(s, {"anomaly_max_q": 0.5})
    assert kept.anomaly_max_q == 0.1
    assert analysis_store.with_overrides(s, {}) is s


def test_stored_rows_of_removed_keys_do_not_reach_the_analysis(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """ADR 113 on the path the ingest uses: rows from the store, parse_stored, the
    settings of the run."""
    monkeypatch.setenv("XOMTRA_ANOMALY_Z", "4.5")
    rows = [("anomaly_max_q", 0.5), ("anomaly_z", 2.0), ("correlation_top", 40)]
    monkeypatch.setattr(analysis_store, "_query", lambda *_a: rows)
    s = IngestSettings()
    out = analysis_store.with_overrides(s)
    assert out.correlation_top == 40  # an operational setting still applies
    assert out.anomaly_max_q == s.anomaly_max_q  # the default
    assert out.anomaly_z == 4.5  # the environment, not the stored 2.0
    assert "no longer set in the admin GUI (ADR 113)" in caplog.text


def test_no_database_means_no_overrides() -> None:
    assert analysis_store.load_overrides(IngestSettings(ops_pg_password=SecretStr(""))) == {}
    assert analysis_store.load_overrides(IngestSettings(analysis_settings_db="")) == {}


def test_unreachable_database_falls_back(caplog: pytest.LogCaptureFixture) -> None:
    s = IngestSettings(ops_pg_host="127.0.0.1", ops_pg_port=1, ops_pg_password=SecretStr("x"))
    assert analysis_store.load_overrides(s) == {}
    assert "using the environment" in caplog.text


def test_no_database_means_no_dismissals() -> None:
    assert analysis_store.load_dismissals(IngestSettings(ops_pg_password=SecretStr(""))) == []


def test_stored_retention_wins_over_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR 094: a retention period stored in the admin GUI wins over the environment;
    the GUI's bounds are accepted by the ingest."""
    from hacore.analysis_settings import RETENTION_SPECS

    monkeypatch.setenv("XOMTRA_EDITION", "lite")
    monkeypatch.setenv("XOMTRA_STATISTICS_5MIN_RETENTION_DAYS", "60")
    s = IngestSettings(edition="lite")
    out = analysis_store.with_overrides(s, {"states_retention_days": 30})
    assert out.states_retention_days == 30
    assert out.statistics_5min_retention_days == 60
    assert out.retention.states.days == 30
    for spec in RETENTION_SPECS:
        assert spec.key in IngestSettings.model_fields
        for edge in (spec.lo, spec.hi):
            IngestSettings(**{spec.key: int(edge)})  # type: ignore[arg-type]
    values, problems = parse_stored([("states_retention_days", 0), ("states_retention_days", 30)])
    assert values == {"states_retention_days": 30}
    assert len(problems) == 1


def test_correlation_windows_by_the_memory_budget() -> None:
    from xomtra_ingest import tasks

    lite = IngestSettings(edition="lite")
    # few series: both default windows
    windows, choice = tasks.correlation_windows(lite, 80, 8192)
    assert windows == [365, 30]
    assert (choice.mode, choice.budget_mib, choice.over_safe_limit) == ("auto", 1024, False)
    # 1000 series in 1 GiB: the long window shrinks (ADR 078 table), 30 days stays
    windows, choice = tasks.correlation_windows(lite, 1000, 8192)
    assert windows[-1] == 30
    assert 30 < windows[0] < 365
    # far too many series: only 30 days and the longest series that fit
    windows, choice = tasks.correlation_windows(lite, 5000, 8192)
    assert windows == [30]
    assert choice.max_series < 5000
    # a fixed window is kept, with the warning when it does not fit
    fixed = IngestSettings(edition="lite", analysis_window="365")
    windows, choice = tasks.correlation_windows(fixed, 1000, 8192)
    assert windows == [365, 30]
    assert choice.mode == "fixed"
    assert choice.over_safe_limit


def test_correlation_windows_follow_the_past_nights() -> None:
    from hacore.analysis_window import PastRun
    from xomtra_ingest import tasks

    lite = IngestSettings(edition="lite")
    # 80 series fit 365 days, but last night peaked over 90 % at 180 days: 120
    windows, choice = tasks.correlation_windows(
        lite, 80, 8192, history=[PastRun(180, "auto", 1024, 1000)]
    )
    assert windows == [120, 30]
    assert "90 %" in choice.reason
    # seven calm nights at 120: one step up, never above the table
    calm = [PastRun(120, "auto", 1024, 300)] * 7
    assert tasks.correlation_windows(lite, 80, 8192, history=calm)[0] == [180, 30]
    # a fixed window ignores the history, but the nights after OOM shorten it too
    fixed = IngestSettings(edition="lite", analysis_window="365")
    hot = [PastRun(30, "auto", 1024, 1000)]
    assert tasks.correlation_windows(fixed, 80, 8192, history=hot)[0] == [365, 30]
    windows, choice = tasks.correlation_windows(fixed, 80, 8192, step_down=1)
    assert windows == [270, 30]
    assert "started shorter" in choice.reason
    # 30 days cannot get shorter
    assert tasks.correlation_windows(lite, 5000, 8192, step_down=1)[0] == [30]
    assert tasks.correlation_windows(fixed, 80, 8192, step_down=2)[0] == [180, 30]


def test_memory_budget_setting_is_validated() -> None:
    assert IngestSettings(analysis_memory_budget="3GiB").analysis_memory_budget == "3GiB"
    with pytest.raises(ValueError, match="memory size"):
        IngestSettings(analysis_memory_budget="lots")


def test_auto_never_goes_beyond_the_configured_window() -> None:
    from xomtra_ingest import tasks

    short = IngestSettings(edition="lite", correlation_windows_days=[90, 30])
    windows, choice = tasks.correlation_windows(short, 80, 8192)
    assert windows == [90, 30]
    assert choice.window_days == 90
    # a fixed window replaces the longest and caps the shorter ones
    fixed = IngestSettings(correlation_windows_days=[365, 90, 30], analysis_window="60")
    windows, _ = tasks.correlation_windows(fixed, 80, 8192)
    assert windows == [60, 30]


def test_find_correlations_wiring(monkeypatch: pytest.MonkeyPatch) -> None:
    """Counted series drive the choice; every window runs with the series cap and
    keeps the choice; findings of other windows go only after the new ones."""
    from contextlib import contextmanager

    from xomtra_ingest import tasks

    calls: list[tuple[str, object]] = []

    @contextmanager
    def lake():  # type: ignore[no-untyped-def]
        yield "con"

    class Result:
        def __init__(self, days: int) -> None:
            self.days = days

        def as_dict(self) -> dict[str, int]:
            return {"window_days": self.days}

    limits: list[object] = []

    def run(con: object, params: object, *, limit: object = None) -> Result:
        calls.append(("run", (params.window_days, params.max_series)))  # type: ignore[attr-defined]
        limits.append(limit)
        return Result(params.window_days)  # type: ignore[attr-defined]

    monkeypatch.setattr(tasks, "open_lake", lake)
    monkeypatch.setattr(tasks.analysis_store, "with_overrides", lambda s: s)
    monkeypatch.setattr(tasks, "_acknowledge", lambda con, s: calls.append(("confirmed", None)))
    monkeypatch.setattr(tasks, "_dismiss", lambda con, s: calls.append(("dismiss", None)))
    monkeypatch.setattr(tasks.analysis_window, "mem_total_mib", lambda: 8192)
    monkeypatch.setattr(tasks.correlations, "count_series", lambda con, params: 5000)
    monkeypatch.setattr(tasks.correlations, "run", run)
    monkeypatch.setattr(
        tasks.correlations, "drop_other_windows", lambda con, w: calls.append(("drop", w))
    )
    out = tasks.find_correlations(IngestSettings(edition="lite"))
    assert calls == [("confirmed", None), ("run", (30, 1000)), ("drop", [30]), ("dismiss", None)]
    assert out[0]["window"]["series"] == 5000
    assert out[0]["window"]["series_dropped"] == 4000
    # The run record keeps how the window was chosen (ADR 078 point 8).
    assert limits == [
        tasks.correlations.WindowLimit(
            mode="auto",
            reason="too many series for the budget: only the longest ones are analysed",
            series_dropped=4000,
            # the budget behind it, for the admin GUI (ADR 078 points 3a and 7)
            series_candidates=5000,
            budget_mib=1024,
            estimate_mib=670,
            safe_mib=2048,
            over_safe_limit=False,
        )
    ]
    # The stored result (jsonb, as the worker writes it) reads back as history.
    import json

    from hacore.analysis_window import PastRun
    from xomtra_ingest import worker

    stored = json.loads(json.dumps({"correlations": out, "peak_rss_mib": 500}, default=str))
    assert worker.past_runs([stored]) == (PastRun(30, "auto", 1024, 500),)


def test_find_correlations_records_why_each_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """The chosen window keeps the reason of the choice, a shorter configured window
    says it is configured (ADR 078 point 8)."""
    from contextlib import contextmanager

    from xomtra_ingest import tasks

    limits: dict[int, object] = {}

    @contextmanager
    def lake():  # type: ignore[no-untyped-def]
        yield "con"

    class Result:
        def as_dict(self) -> dict[str, int]:
            return {}

    def run(con: object, params: object, *, limit: object = None) -> Result:
        limits[params.window_days] = limit  # type: ignore[attr-defined]
        return Result()

    monkeypatch.setattr(tasks, "open_lake", lake)
    monkeypatch.setattr(tasks.analysis_store, "with_overrides", lambda s: s)
    monkeypatch.setattr(tasks, "_acknowledge", lambda con, s: None)
    monkeypatch.setattr(tasks, "_dismiss", lambda con, s: None)
    monkeypatch.setattr(tasks.analysis_window, "mem_total_mib", lambda: 8192)
    zones: list[str] = []

    def count(con: object, params: object) -> int:
        zones.append(params.timezone)  # type: ignore[attr-defined]
        return 80

    monkeypatch.setattr(tasks.correlations, "count_series", count)
    monkeypatch.setattr(tasks.correlations, "run", run)
    monkeypatch.setattr(tasks.correlations, "drop_other_windows", lambda con, w: 0)
    tasks.find_correlations(IngestSettings(edition="lite", analysis_window="120", timezone=""))
    # the count uses the effective zone, not the empty XOMTRA_TIMEZONE (ADR 108)
    assert zones
    assert zones[0]

    def why(d: dict[int, object]) -> dict[int, tuple[object, ...]]:
        return {k: (v.mode, v.reason, v.series_dropped) for k, v in d.items()}  # type: ignore[attr-defined]

    assert why(limits) == {
        120: ("fixed", "fixed window", 0),
        30: ("fixed", tasks.correlations.CONFIGURED_WINDOW, 0),
    }
    # each window has its own series in the history of the runs (ADR 165)
    assert {k: v.slot for k, v in limits.items()} == {120: "main", 30: "configured-1"}  # type: ignore[attr-defined]
    # both windows of the run carry the same budget, estimate and verdict
    budgets = {
        (v.series_candidates, v.budget_mib, v.estimate_mib, v.safe_mib, v.over_safe_limit)  # type: ignore[attr-defined]
        for v in limits.values()
    }
    assert budgets == {(80, 1024, 240, 2048, False)}
    # A configured window that the budget shortens is the chosen one, with its reason:
    # 365 and 180 configured, the budget allows 120 days for 700 series.
    limits.clear()
    monkeypatch.setattr(tasks.correlations, "count_series", lambda con, params: 700)
    tasks.find_correlations(IngestSettings(edition="lite", correlation_windows_days=[365, 180]))
    assert why(limits) == {120: ("auto", "longer windows exceed the budget", 0)}


def test_confirmed_drops_are_read_and_a_missing_store_confirms_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    none = IngestSettings(ops_pg_password=SecretStr(""))
    assert analysis_store.load_drop_acknowledgements(none) == []
    row = ("correlation", "main", 0, datetime(2026, 6, 1, tzinfo=UTC))
    monkeypatch.setattr(analysis_store, "_query", lambda *_a: [row])
    (ack,) = analysis_store.load_drop_acknowledgements(none)
    assert (ack.finding_type, ack.slot, ack.layer, ack.run_at) == row


def test_a_confirmation_that_cannot_be_applied_does_not_stop_the_analysis(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from xomtra_ingest import tasks

    def broken(*_a: object, **_k: object) -> int:
        raise duckdb.IOException("disk full")

    monkeypatch.setattr(tasks.run_history, "apply_acknowledgements", broken)
    with duckdb.connect() as con:
        tasks._acknowledge(con, IngestSettings(ops_pg_password=SecretStr("")))
    assert "not applied" in caplog.text
