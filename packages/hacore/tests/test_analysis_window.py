"""Window of the analysis by the memory budget (ADR 078)."""

from pathlib import Path

import pytest

from hacore import analysis_window as aw

TABLE = {
    100: {30: 100, 90: 200, 365: 400},
    500: {30: 300, 90: 700, 365: 600},  # not monotonic: 365 below 90
    1000: {30: 650, 90: 900},
}
WINDOWS = (30, 90, 365)


def choose(series: int, mib: int, **kw: object) -> aw.WindowChoice:
    b = aw.Budget(mib, "auto", None)
    return aw.choose(series, b, max_series=2000, table=TABLE, windows=WINDOWS, **kw)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("text", "mib"),
    [("1GiB", 1024), ("1536MiB", 1536), ("2G", 2048), ("3 GB", 3072), ("1,5GiB", 1536)],
)
def test_parse_size(text: str, mib: int) -> None:
    assert aw.parse_size_mib(text) == mib


@pytest.mark.parametrize("text", ["", "lots", "-1GiB", "64MiB", "1PiB"])
def test_parse_size_refuses(text: str) -> None:
    with pytest.raises(ValueError, match="memory"):
        aw.parse_size_mib(text)


def test_budget_auto_is_the_edition_capped_by_a_quarter_of_the_ram() -> None:
    assert aw.budget("lite", "auto", 8192) == aw.Budget(1024, "auto", 2048)
    assert aw.budget("lite", "auto", 2048).mib == 512
    assert aw.budget("full", "auto", 16384).mib == 2048
    assert aw.budget("full", "auto", None).mib == 2048


def test_manual_budget_wins_even_over_the_safe_limit() -> None:
    b = aw.budget("lite", "3GiB", 4096)
    assert (b.mib, b.source, b.safe_mib) == (3072, "manual", 1024)


def test_envelope_takes_the_maximum_of_shorter_windows() -> None:
    assert aw.envelope(500, 365, TABLE) == 700
    assert aw.envelope(400, 90, TABLE) == 700  # rounded up to the row of 500
    assert aw.envelope(1000, 365, TABLE) is None  # not measured
    assert aw.envelope(100, 60, TABLE) == 200  # rounded up to the 90-day window
    assert aw.envelope(1500, 30, TABLE) is None  # above the largest row


def test_auto_picks_the_longest_window_that_fits() -> None:
    small = choose(80, 1024)
    assert (small.window_days, small.mode, small.estimate_mib) == (365, "auto", 400)
    assert not small.over_safe_limit
    # 500 series: 90 days is 700 MiB, so 365 days (envelope 700) needs 778 MiB budget
    assert choose(500, 700).window_days == 30
    assert choose(500, 778).window_days == 365


def test_too_many_series_keep_the_longest_that_fit() -> None:
    c = choose(1500, 1024)
    assert (c.window_days, c.max_series, c.series_dropped) == (30, 1000, 500)
    assert c.estimate_mib == 650
    assert "longest" in c.reason


def test_budget_below_every_run_is_flagged() -> None:
    c = choose(100, 100)
    assert c.window_days == 30
    assert c.over_safe_limit


def test_fixed_window_is_used_and_flagged_over_the_budget() -> None:
    c = choose(500, 700, fixed=365)
    assert (c.window_days, c.mode, c.estimate_mib) == (365, "fixed", 700)
    assert c.over_safe_limit
    assert choose(1000, 2048, fixed=365).estimate_mib is None


def test_manual_budget_over_a_quarter_of_the_ram_is_flagged() -> None:
    b = aw.Budget(3072, "manual", 1024)
    c = aw.choose(80, b, max_series=2000, table=TABLE, windows=WINDOWS)
    assert c.window_days == 365
    assert c.over_safe_limit


def test_real_table_is_complete_for_the_short_window() -> None:
    for row, cells in aw.CORRELATION_PEAK_MIB.items():
        assert aw.SHORT_WINDOW in cells, row
        assert set(cells) <= set(aw.WINDOWS)


def test_mem_total(tmp_path: Path) -> None:
    f = tmp_path / "meminfo"
    f.write_text("MemTotal:        4030464 kB\nMemFree: 1 kB\n", encoding="ascii")
    assert aw.mem_total_mib(f) == 3936
    assert aw.mem_total_mib(tmp_path / "missing") is None
