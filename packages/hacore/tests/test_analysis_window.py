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


@pytest.mark.parametrize("text", ["", "lots", "-1GiB", "64MiB", "1PiB", "2048"])
def test_parse_size_refuses(text: str) -> None:
    with pytest.raises(ValueError, match="memory"):
        aw.parse_size_mib(text)


def test_budget_auto_is_the_edition_capped_by_a_quarter_of_the_ram() -> None:
    assert aw.budget("lite", "auto", 8192) == aw.Budget(1024, "auto", 2048)
    assert aw.budget("lite", "auto", 2048).mib == 512
    assert aw.budget("full", "auto", 16384).mib == 2048
    assert aw.budget("full", "auto", None).mib == 2048


def test_container_limit_less_reserve_caps_the_budget_adr_125() -> None:
    # The table of ADR 125 point 3: the default windows do not change.
    assert aw.budget("lite", "auto", 4096).mib == 1024  # add-on, no limit
    assert aw.budget("full", "auto", 4096, cgroup_mib=3072, reserve_mib=1024).mib == 1024
    assert aw.budget("full", "auto", 8192, cgroup_mib=3072, reserve_mib=1024).mib == 2048
    assert aw.budget("full", "auto", 16384, cgroup_mib=3072, reserve_mib=1024).mib == 2048
    assert aw.budget("full", "auto", 16384, cgroup_mib=2048, reserve_mib=1024).mib == 1024
    assert aw.budget("lite", "auto", 8192, cgroup_mib=2048, reserve_mib=512).mib == 1024
    # The cgroup is only an upper bound: 25 % of the host stays.
    b = aw.budget("full", "auto", 4096, cgroup_mib=3072, reserve_mib=1024)
    assert (b.mib, b.safe_mib) == (1024, 1024)
    # Without the RAM of the host the cgroup alone bounds it.
    assert aw.budget("full", "auto", None, cgroup_mib=1536, reserve_mib=1024).mib == 512
    # A limit at or below the reserve gives the smallest budget, never 0.
    assert aw.budget("lite", "auto", 8192, cgroup_mib=512, reserve_mib=512).mib == 128
    tight = aw.budget("lite", "auto", 8192, cgroup_mib=512, reserve_mib=512)
    c = aw.choose(80, tight, max_series=2000)
    assert c.window_days == aw.SHORT_WINDOW


def test_manual_budget_over_the_container_is_flagged_not_lowered() -> None:
    b = aw.budget("full", "3GiB", 16384, cgroup_mib=3072, reserve_mib=1024)
    assert (b.mib, b.source, b.safe_mib) == (3072, "manual", 2048)
    assert aw.choose(80, b, max_series=2000).over_safe_limit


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


# ---- safeguard from the nightly runs (ADR 078 points 4 and 6) ----------------------


def night(window: int, peak: int | None, mode: str = "auto", budget: int = 1000) -> aw.PastRun:
    return aw.PastRun(window, mode, budget, peak)


def test_step_moves_along_the_measured_windows() -> None:
    assert aw.step(120, -1) == 90
    assert aw.step(120, 1) == 180
    assert aw.step(30, -1) == 30  # nothing shorter
    assert aw.step(365, 1) == 365
    assert aw.step(100, 0) == 120  # rounded up to a measured window
    assert aw.step(90, -1, (30, 90)) == 30


def test_guard_without_history_leaves_the_table() -> None:
    assert aw.guard([], 1000) == (None, "")


def test_guard_peak_over_90_percent_steps_down_the_next_night() -> None:
    cap, why = aw.guard([night(180, 901), *[night(180, 100)] * 9], 1000)
    assert cap == 120
    assert "90 %" in why


def test_guard_keeps_the_window_until_seven_low_nights() -> None:
    six = [night(120, 500)] * 6
    assert aw.guard(six, 1000)[0] == 120
    assert aw.guard([*six, night(90, 500)], 1000)[0] == 120  # window changed 6 nights ago
    seven = [night(120, 599)] * 7
    assert aw.guard(seven, 1000) == (180, "7 nights under 60 % of the budget")
    # one night of the seven at 60 % or more: no raise
    assert aw.guard([*[night(120, 500)] * 6, night(120, 600)], 1000)[0] == 120
    # an unknown peak does not count as low
    assert aw.guard([*[night(120, 500)] * 6, night(120, None)], 1000)[0] == 120


def test_guard_never_raises_back_to_a_window_that_ran_out_of_memory() -> None:
    # 180 days ran out of memory, the retry succeeded at 120, then 7 calm nights
    retried = aw.PastRun(120, "auto", 1000, 500, after_oom=True)
    calm = [night(120, 300)] * 7
    cap, why = aw.guard([*calm, retried], 1000)
    assert cap == 120
    assert "ran out of memory" in why
    # the failure lies above the next step: the raise goes ahead
    low = [night(90, 300)] * 7
    assert aw.guard([*low, retried], 1000)[0] == 120
    # once the failed run is out of the history, the raise is allowed again
    assert aw.guard(calm, 1000)[0] == 180


def test_guard_ignores_nights_of_another_budget_or_a_fixed_window() -> None:
    assert aw.guard([night(30, 100, budget=1024)], 1000) == (None, "")
    assert aw.guard([night(365, 950, mode="fixed")], 1000) == (None, "")
    # history up to the change only
    runs = [night(90, 400), night(90, 400, mode="fixed"), *[night(90, 100)] * 7]
    assert aw.guard(runs, 1000)[0] == 90


def test_shorten_recomputes_the_estimate() -> None:
    long = choose(100, 1000)
    assert long.window_days == 365
    short = aw.shorten(long, 90, "test", TABLE)
    assert (short.window_days, short.estimate_mib, short.reason) == (90, 200, "test")
    assert aw.shorten(long, 365, "same", TABLE) is long
    # shortening below the table never lengthens a window
    assert aw.shorten(short, 365, "longer", TABLE) is short
