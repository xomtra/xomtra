"""The limits of the analysis in the admin GUI (ADR 078 points 3a and 7)."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import duckdb
import pytest

from hacore import analysis_window, confidence, correlations
from hacore.context import Context
from xomtra_mcp.admin import analysis, i18n
from xomtra_mcp.admin.analysis import Limits, fixed_window_over_safe, run_limits
from xomtra_mcp.admin.limits import (
    BUDGET_REASONS,
    CONFIGURED,
    SEASON_ANOMALIES,
    UNREPORTED_ANOMALIES,
    limits_html,
    over_safe_html,
)

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)


def _limits(**kw: object) -> Limits:
    base: dict[str, object] = {
        "window_days": 180,
        "mode": "auto",
        "reason": "longer windows exceed the budget",
        "series": 700,
        "series_candidates": 700,
        "series_dropped": 0,
        "budget_mib": 1024,
        "estimate_mib": 860,
        "safe_mib": 1024,
        "over_safe_limit": False,
        "history_days": 400,
        "anomaly_days": 90,
    }
    base.update(kw)
    return Limits(**base)  # type: ignore[arg-type]


def test_the_box_says_the_window_the_history_and_why() -> None:
    html = limits_html(_limits())
    assert "<h2>Analysis limits</h2><p class=warn>" in html
    assert "from the last <b>180</b> days (history in the lake: <b>400</b> days)" in html
    assert "Anomalies and change points are computed from the last <b>90</b> days." in html
    assert "for <b>700</b> series" in html
    assert "(budget <b>1.0 GiB</b>)" in html
    assert "longest series" not in html
    assert "available for queries over MCP" in html
    assert "<code>xomtra_no_analysis</code>" in html


def test_the_box_shows_only_when_the_analysis_is_limited() -> None:
    assert limits_html(None) == ""
    assert limits_html(_limits(window_days=365, reason="fits the budget")) == ""
    dropped = limits_html(
        _limits(window_days=30, series_candidates=2500, series_dropped=500, series=2000)
    )
    assert "Only the <b>2000</b> longest series of <b>2500</b> are analysed." in dropped
    assert "Only the" in limits_html(_limits(window_days=365, series_dropped=1, series=10))


def test_the_box_says_when_the_history_is_too_short_for_change_points() -> None:
    """ADR 165: with less than 42 days an empty list of change points means no data."""
    text = "Change points need <b>42</b> days of history"
    full = _limits(window_days=365, reason="fits the budget", history_days=41)
    assert text in limits_html(full)
    assert CONFIGURED not in limits_html(full)  # nothing limits the window here
    assert limits_html(_limits(window_days=365, history_days=42)) == ""
    assert text not in limits_html(_limits(history_days=None))  # unknown is not short
    assert "Body zlomu potřebují <b>42</b>" in i18n.translate(limits_html(full), "cs")


def test_the_box_names_a_fixed_window_and_nights_out_of_memory() -> None:
    fixed = limits_html(_limits(mode="fixed", reason="fixed window"))
    assert CONFIGURED in fixed
    assert "would need more memory" not in fixed
    # auto, but the configured windows end below a year: not the budget's doing
    configured = limits_html(_limits(reason="fits the budget"))
    assert CONFIGURED in configured
    assert "would need more memory" not in configured
    oom = limits_html(_limits(reason=analysis_window.RETRY_REASON))
    assert "ran out of memory" in oom
    old = limits_html(_limits(mode=None, reason=None, budget_mib=None, history_days=None))
    assert "from the last <b>180</b> days. Anomalies" in old  # a run from before ADR 078
    assert "would need more memory" not in old


def test_an_older_run_record_counts_the_dropped_series_in_the_total() -> None:
    # before series_candidates was recorded: series = the analysed ones
    html = limits_html(_limits(series_candidates=None, series=500, series_dropped=100))
    assert "Only the <b>500</b> longest series of <b>600</b> are analysed." in html


def test_the_first_statistic_is_read_once_an_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class Cur:
        def execute(self, sql: str) -> None:
            calls.append(sql)

        def fetchone(self) -> tuple[object]:
            return (datetime(2025, 1, 1, tzinfo=UTC),)

    class Data:
        pass

    data = Data()
    clock = [1000.0]
    monkeypatch.setattr(analysis.time, "monotonic", lambda: clock[0])
    first = analysis._first_statistic(data, Cur())  # type: ignore[arg-type]
    assert first == datetime(2025, 1, 1, tzinfo=UTC)
    assert analysis._first_statistic(data, Cur()) == first  # type: ignore[arg-type]
    assert len(calls) == 1
    clock[0] += analysis.FIRST_STATISTIC_TTL
    analysis._first_statistic(data, Cur())  # type: ignore[arg-type]
    assert len(calls) == 2


def test_a_lake_without_statistics_is_asked_again() -> None:
    calls: list[str] = []

    class Empty:
        def execute(self, sql: str) -> None:
            calls.append(sql)

        def fetchone(self) -> tuple[object]:
            return (None,)

    class Data:
        pass

    data = Data()
    assert analysis._first_statistic(data, Empty()) is None  # type: ignore[arg-type]
    assert analysis._first_statistic(data, Empty()) is None  # type: ignore[arg-type]
    assert len(calls) == 2


def test_the_warning_of_point_3a() -> None:
    html = over_safe_html(1700, 4096)
    assert html.startswith("<p class=bad>The analysis may use more memory")
    assert "(estimate <b>1.7 GiB</b> of <b>4.0 GiB</b> RAM)" in html
    assert "set the budget or the window back to auto" in html
    assert "beyond the measured table" in over_safe_html(None, 4096)


def test_a_fixed_window_over_the_safe_limit() -> None:
    small = _limits(series_candidates=100, budget_mib=1024, safe_mib=1024)
    assert fixed_window_over_safe(small, "90") == (False, 211)  # 100 series x 90 days
    big = _limits(series_candidates=2000, budget_mib=1024, safe_mib=1024)
    assert fixed_window_over_safe(big, "365") == (True, 3258)  # 2000 x 365 days
    manual = _limits(series_candidates=100, budget_mib=4096, safe_mib=1024)
    # a manual budget over 25 % of the RAM, though the estimate itself is small
    assert fixed_window_over_safe(manual, "30") == (True, 165)
    beyond = _limits(series_candidates=100_000, budget_mib=1024, safe_mib=1024)
    assert fixed_window_over_safe(beyond, "30") == (True, 1867)  # capped at MAX_SERIES
    assert fixed_window_over_safe(big, "auto") == (False, None)
    assert fixed_window_over_safe(None, 365) == (False, None)
    assert fixed_window_over_safe(_limits(safe_mib=None), 365) == (False, None)
    assert fixed_window_over_safe(_limits(), "\u00b2") == (False, None)  # a digit, not a number


class _Data:
    def __init__(self, con: duckdb.DuckDBPyConnection) -> None:
        self.con = con

    @contextmanager
    def trusted_cursor(self) -> Iterator[duckdb.DuckDBPyConnection]:
        cur = self.con.cursor()
        try:
            yield cur
        finally:
            cur.close()


@pytest.fixture
def con() -> Iterator[duckdb.DuckDBPyConnection]:
    c = duckdb.connect()
    c.execute("SET TimeZone = 'UTC'")
    c.execute("ATTACH ':memory:' AS lake")
    try:
        yield c
    finally:
        c.close()


def test_run_limits_reads_the_longest_window_of_the_last_run(
    con: duckdb.DuckDBPyConnection,
) -> None:
    data = _Data(con)
    assert run_limits(data, NOW) is None  # type: ignore[arg-type]  # no run yet
    correlations.ensure_schema(con)
    assert run_limits(data, NOW) is None  # type: ignore[arg-type]
    conf = confidence.assess(["sensor.a"], Context())
    for days in (30, 180):
        correlations.write_run(
            con,
            finding_type="correlation",
            window_days=days,
            now=NOW,
            result=correlations.CorrelationResult(window_days=days, series_used=600),
            conf=conf,
            limit=correlations.WindowLimit(
                "auto",
                "too many series for the budget: only the longest ones are analysed",
                series_dropped=100,
                series_candidates=700,
                budget_mib=1024,
                estimate_mib=900,
                safe_mib=1024,
                over_safe_limit=False,
            ),
        )
    con.execute("CREATE SCHEMA lake.bronze")
    con.execute("CREATE TABLE lake.bronze.ha_statistics (period VARCHAR, period_start TIMESTAMPTZ)")
    con.execute(
        "INSERT INTO lake.bronze.ha_statistics VALUES ('hour', ?), ('5minute', ?)",
        [NOW - timedelta(days=400), NOW - timedelta(days=900)],
    )
    limits = run_limits(data, NOW)  # type: ignore[arg-type]
    assert limits is not None
    assert (limits.window_days, limits.series, limits.series_candidates) == (180, 600, 700)
    assert (limits.series_dropped, limits.budget_mib, limits.safe_mib) == (100, 1024, 1024)
    assert limits.history_days == 400  # hourly statistics only
    assert limits.ram_mib == 4096
    assert limits.anomaly_days == 90
    assert limits.limited
    # a run writes its windows longest first, each with its own time: the longest wins
    for days, minutes in ((180, 0), (30, 5)):
        correlations.write_run(
            con,
            finding_type="correlation",
            window_days=days,
            now=NOW + timedelta(days=1, minutes=minutes),
            result=correlations.CorrelationResult(window_days=days, series_used=650),
            conf=conf,
            limit=correlations.WindowLimit("auto", "longer windows exceed the budget"),
        )
    nightly = run_limits(data, NOW)  # type: ignore[arg-type]
    assert nightly is not None
    assert (nightly.window_days, nightly.series) == (180, 650)
    # a later run with a shorter window replaces the longer one once it drops it
    correlations.write_run(
        con,
        finding_type="correlation",
        window_days=90,
        now=NOW + timedelta(days=2),
        result=correlations.CorrelationResult(window_days=90, series_used=600),
        conf=conf,
        limit=correlations.WindowLimit("fixed", "fixed window"),
    )
    correlations.drop_other_windows(con, [90])
    later = run_limits(data, NOW)  # type: ignore[arg-type]
    assert later is not None
    assert (later.window_days, later.mode) == (90, "fixed")
    # a record from before the column estimated nothing, so it warns of nothing
    con.execute("UPDATE lake.catalog.analysis_run SET over_safe_limit = NULL")
    old = run_limits(data, NOW)  # type: ignore[arg-type]
    assert old is not None
    assert old.over_safe_limit is False


def test_the_texts_are_translated() -> None:
    page = (
        limits_html(_limits(series_dropped=100, series=600))
        + over_safe_html(900, 4096)
        + UNREPORTED_ANOMALIES
        + SEASON_ANOMALIES
    )
    cs = i18n.translate(page, "cs")
    assert "<h2>Omezení analýzy</h2>" in cs
    assert "Korelace se počítají z posledních <b>180</b> dní (historie v lake: <b>400</b>" in cs
    assert "Celá historie zůstává k dispozici pro dotazy přes MCP." in cs
    assert "Analýza může použít víc paměti, než hostitel bezpečně unese" in cs
    assert "Ne každá neobvyklá událost se nahlásí." in cs
    assert "V zimě a při začátku nebo konci topné sezóny" in cs
    de = i18n.translate(page, "de")
    assert "Gib dem Host mehr RAM" in de  # du, not Sie
    unknown = i18n.translate(limits_html(_limits(history_days=None)), "cs")
    assert "<b>180</b> dní. Anomálie a body změny se počítají z posledních" in unknown
    for lang in ("cs", "de", "pl", "nl"):
        out = i18n.translate(page, lang)
        for english in (
            "Correlations are computed",
            "The whole history stays",
            "How to make the window longer",
            "Not every unusual event",
            "may use more memory",
        ):
            assert english not in out, (lang, english)


def test_the_budget_reasons_are_those_of_the_window_choice() -> None:
    """Every reason ``choose`` gives for a window the budget shortened is one the box
    blames on the budget, and the reason of a window that fits is not."""
    tight = analysis_window.Budget(256, "manual", None)
    roomy = analysis_window.Budget(8192, "manual", None)
    reasons = {
        analysis_window.choose(n, b, max_series=correlations.MAX_SERIES).reason
        for n in (100, 700, 2000)
        for b in (tight, analysis_window.Budget(1024, "auto", None))
    }
    assert reasons - {"fits the budget"} <= BUDGET_REASONS
    assert "longer windows exceed the budget" in reasons
    fits = analysis_window.choose(100, roomy, max_series=correlations.MAX_SERIES)
    assert fits.reason not in BUDGET_REASONS


async def test_the_pages_show_the_limits(
    monkeypatch: pytest.MonkeyPatch, con: duckdb.DuckDBPyConnection
) -> None:
    """The wiring: the overview shows the box and the warning from the last run, the
    analysis parameters warn about a stored fixed window over the safe limit."""
    import httpx2

    from xomtra_mcp.admin import app as app_module
    from xomtra_mcp.admin.analysis import MemorySettingsStore
    from xomtra_mcp.admin.config import AdminSettings
    from xomtra_mcp.audit import MemoryAuditSink

    base = "https://xomtra.example.org"
    store = MemorySettingsStore()
    over = _limits(over_safe_limit=True, estimate_mib=1700, safe_mib=1024)
    monkeypatch.setattr(app_module, "run_limits", lambda *_a: over)
    monkeypatch.setattr(app_module.status, "lake_overview", lambda *_a: {})
    monkeypatch.setattr(app_module, "current_findings", lambda *_a: [])
    monkeypatch.setattr(app_module, "run_confidence", lambda *_a: [])
    admin = app_module.AdminApp(
        AdminSettings(auth_mode="none", base_url=base),
        data=_Data(con),  # type: ignore[arg-type]
        audit=MemoryAuditSink(),
        analysis=store,
    ).build()
    transport = httpx2.ASGITransport(app=admin)
    async with httpx2.AsyncClient(transport=transport, base_url=base) as client:
        overview = (await client.get("/admin/")).text
        assert "<h2>Analysis limits</h2>" in overview
        assert "(estimate <b>1.7 GiB</b> of <b>4.0 GiB</b> RAM)" in overview
        assert "Not every unusual event is reported" in overview
        page = (await client.get("/admin/analysis")).text
        assert "may use more memory" not in page  # no fixed window stored
        store.set("analysis_window", "365", by="admin", reason=None)
        big = _limits(series_candidates=2000, budget_mib=1024, safe_mib=1024)
        monkeypatch.setattr(app_module, "run_limits", lambda *_a: big)
        page = (await client.get("/admin/analysis")).text
        assert "<p class=bad>The analysis may use more memory" in page
        monkeypatch.setattr(app_module, "run_limits", lambda *_a: None)  # no run yet
        page = (await client.get("/admin/analysis")).text
        assert "may use more memory" not in page
        within = _limits(window_days=120)  # limited, but within the safe limit
        monkeypatch.setattr(app_module, "run_limits", lambda *_a: within)
        overview = (await client.get("/admin/")).text
        assert "<h2>Analysis limits</h2>" in overview
        assert "may use more memory" not in overview

        def broken(*_a: object) -> Limits:
            raise ValueError("odd run record")

        monkeypatch.setattr(app_module, "run_limits", broken)
        response = await client.get("/admin/")
        assert response.status_code == 200  # the page stays, without the box
        assert "<h2>Analysis limits</h2>" not in response.text
        assert "Not every unusual event is reported" in response.text
