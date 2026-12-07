"""Window of the nightly analysis by the memory budget (ADR 078).

The retention does not change the memory of an analysis: the data stay on disk and
only the analysed window is loaded. Memory grows with the window and with the number
of series (above about 1000 series the part that grows with the square of the series
wins). Before a run, the number of candidate series is counted cheaply and the longest
window whose measured peak fits into 90 % of the budget is chosen.

``CORRELATION_PEAK_MIB`` is the measured peak resident memory of one correlation run
(``correlations.run`` end to end, DuckDB ``memory_limit=512MB``, 2 threads, synthetic
household ``power_user``) by series and window. The curve is not monotonic, so a
window is judged by the *upper envelope*: the maximum over that window and every
shorter one. The number of series is rounded up to the next measured row and a window
to the next measured window; above the largest row or window it does not fit.

Budget: the manual value (``XOMTRA_ANALYSIS_MEMORY_BUDGET``, e.g. ``3GiB``) always
wins; ``auto`` is min(default of the edition, 25 % of the host's RAM, limit of the
container less the reserve of the edition (ADR 125)). A budget or a
fixed window over the safe limit (25 % of the RAM, estimate within 90 % of the budget)
is allowed but reported with ``over_safe_limit``.

The table is a start: the peaks of the real nightly runs move the window by one step
(``guard``), and a run that runs out of memory is retried one step shorter.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from itertools import takewhile
from pathlib import Path
from typing import Any

# Highest peak of the measurement on 0.12.0-rc.1 (34ca2ca, one run per point) and of
# hacore.synthetic.memory on 0.12.1 (e598bf6, three runs per point), x86_64, 4 vCPU,
# Python 3.13, DuckDB 2 (ADR 078 point c); 300 x 365 keeps 898 MiB of 0.6.1 and
# 700 x 120 the 717 MiB of the first CI run of the check (GitHub ubuntu-26.04).
# One run varies by about 10 %, so a point
# keeps the highest peak measured. The nightly job memory of validation.yml re-measures
# a point per row and fails when a peak is more than 10 % above this table (point 10).
CORRELATION_PEAK_MIB: Mapping[int, Mapping[int, int]] = {
    100: {30: 165, 60: 186, 90: 211, 120: 240, 180: 268, 270: 346, 365: 430},
    300: {30: 227, 60: 282, 90: 342, 120: 376, 180: 549, 270: 635, 365: 898},
    500: {30: 318, 60: 392, 90: 539, 120: 578, 180: 786, 270: 927, 365: 1188},
    700: {30: 443, 60: 530, 90: 709, 120: 717, 180: 1075, 270: 956, 365: 1535},
    1000: {30: 670, 60: 768, 90: 928, 120: 957, 180: 1146, 270: 1324, 365: 1674},
    1500: {30: 1213, 60: 1259, 90: 1380, 120: 1286, 180: 1678, 270: 1407, 365: 2450},
    2000: {30: 1867, 60: 1926, 90: 1858, 120: 2004, 180: 1808, 270: 2063, 365: 3258},
}
WINDOWS: tuple[int, ...] = (30, 60, 90, 120, 180, 270, 365)
SHORT_WINDOW = 30  # always computed next to the long window

DEFAULT_BUDGET_MIB = {"lite": 1024, "full": 2048}
SAFE_RAM_SHARE = 0.25
TARGET_SHARE = 0.90  # reserve for the difference between the synthetic lake and DuckLake

# A unit is required: a bare number (bytes? MiB?) is refused with a clear message.
_SIZE = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*([KMGT])(i?B)?\s*$", re.IGNORECASE)
MIN_BUDGET_MIB = 128
_UNIT_MIB = {"K": 1 / 1024, "M": 1, "G": 1024, "T": 1024 * 1024}


def parse_size_mib(text: str, *, minimum: int = MIN_BUDGET_MIB) -> int:
    """``3GiB``, ``1536MiB``, ``2G``, ``2048M`` -> MiB; ValueError otherwise."""
    m = _SIZE.match(text)
    if not m:
        raise ValueError(f"not a memory size: {text!r} (e.g. 1GiB, 1536MiB)")
    number = float(m.group(1).replace(",", "."))
    mib = round(number * _UNIT_MIB[m.group(2).upper()])
    if mib < minimum:
        raise ValueError(f"memory budget {text!r} is below 128 MiB")
    return mib


def mem_total_mib(meminfo: Path = Path("/proc/meminfo")) -> int | None:
    """``MemTotal`` of the host in MiB, None where it cannot be read."""
    try:
        for line in meminfo.read_text(encoding="ascii").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


@dataclass(frozen=True, slots=True)
class Budget:
    mib: int
    source: str  # auto | manual
    safe_mib: int | None  # 25 % of the RAM, at most the container less its reserve

    @property
    def target_mib(self) -> float:
        return self.mib * TARGET_SHARE


def budget(
    edition: str,
    setting: str = "auto",
    ram_mib: int | None = None,
    *,
    cgroup_mib: int | None = None,
    reserve_mib: int = 0,
) -> Budget:
    """The memory budget of the analysis (ADR 078 point 2). The limit of the container
    (``cgroup_mib``) less the reserve of the edition is an upper bound of the safe limit
    (ADR 125 point 3); the share of the host's RAM stays as it is."""
    safe = int(ram_mib * SAFE_RAM_SHARE) if ram_mib else None
    if cgroup_mib is not None:
        # Never below the smallest budget a user can set: a container whose limit does
        # not exceed its reserve gets the shortest window, not a budget of 0.
        room = max(cgroup_mib - reserve_mib, MIN_BUDGET_MIB)
        safe = room if safe is None else min(safe, room)
    if setting.strip().lower() != "auto":
        return Budget(parse_size_mib(setting), "manual", safe)
    default = DEFAULT_BUDGET_MIB.get(str(edition).lower(), DEFAULT_BUDGET_MIB["lite"])
    return Budget(min(default, safe) if safe is not None else default, "auto", safe)


def row_for(series: int, table: Mapping[int, Mapping[int, int]]) -> int | None:
    """The measured row for ``series``, rounded up; None above the largest row."""
    rows = sorted(r for r in table if r >= series)
    return rows[0] if rows else None


def envelope(
    series: int, window: int, table: Mapping[int, Mapping[int, int]] = CORRELATION_PEAK_MIB
) -> int | None:
    """Upper envelope of the peak for ``series`` and ``window`` (both rounded up to the
    next measured value); None above the largest measured row or window."""
    row = row_for(series, table)
    if row is None:
        return None
    cells = table[row]
    measured = sorted(w for w in cells if w >= window)
    if not measured:
        return None
    return max(v for w, v in cells.items() if w <= measured[0])


@dataclass(frozen=True, slots=True)
class WindowChoice:
    window_days: int
    mode: str  # auto | fixed
    series: int  # candidate series counted before the run
    max_series: int  # series the run keeps (the longest ones)
    estimate_mib: int | None
    budget_mib: int
    budget_source: str
    safe_mib: int | None
    over_safe_limit: bool
    reason: str

    @property
    def series_dropped(self) -> int:
        return max(0, self.series - self.max_series)

    def as_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["series_dropped"] = self.series_dropped
        return out


def _over_safe(b: Budget, estimate: int | None) -> bool:
    if b.safe_mib is not None and b.mib > b.safe_mib:
        return True
    return estimate is None or estimate > b.target_mib


def choose(
    series: int,
    b: Budget,
    *,
    fixed: int | None = None,
    max_series: int,
    table: Mapping[int, Mapping[int, int]] = CORRELATION_PEAK_MIB,
    windows: tuple[int, ...] = WINDOWS,
) -> WindowChoice:
    """The long window for ``series`` candidate series (ADR 078 points 3 and 5).

    ``fixed`` is used as it is (point 3); ``auto`` takes the longest window whose
    envelope fits into 90 % of the budget. When not even the shortest window fits, the
    run keeps only the largest measured number of series that fits at that window.
    """

    def pick(**kw: Any) -> WindowChoice:
        est = kw.pop("estimate_mib")
        return WindowChoice(
            series=series,
            estimate_mib=est,
            budget_mib=b.mib,
            budget_source=b.source,
            safe_mib=b.safe_mib,
            over_safe_limit=_over_safe(b, est),
            **kw,
        )

    keep = min(series, max_series)
    if fixed is not None:
        return pick(
            window_days=fixed,
            mode="fixed",
            max_series=keep,
            estimate_mib=envelope(keep, fixed, table),
            reason="fixed window",
        )
    for w in sorted(windows, reverse=True):
        est = envelope(keep, w, table)
        if est is not None and est <= b.target_mib:
            reason = "fits the budget" if w == max(windows) else "longer windows exceed the budget"
            return pick(
                window_days=w, mode="auto", max_series=keep, estimate_mib=est, reason=reason
            )
    shortest = min(windows)
    fitting = [
        r
        for r in sorted(table)
        if r <= keep and (e := envelope(r, shortest, table)) is not None and e <= b.target_mib
    ]
    if fitting:
        cap = fitting[-1]
        return pick(
            window_days=shortest,
            mode="auto",
            max_series=cap,
            estimate_mib=envelope(cap, shortest, table),
            reason="too many series for the budget: only the longest ones are analysed",
        )
    return pick(
        window_days=shortest,
        mode="auto",
        max_series=keep,
        estimate_mib=envelope(keep, shortest, table),
        reason="the budget is below every measured run",
    )


# ---- safeguard from the nightly runs (ADR 078 points 4 and 6) ------------------------


class NoShorterWindow(RuntimeError):  # noqa: N818 - a reason, not a failure of the code
    """The retry after running out of memory cannot get shorter: it would repeat the run."""


LOW_SHARE = 0.60  # peak under 60 % of the budget ...
RAISE_NIGHTS = 7  # ... this many nights in a row: one step up


@dataclass(frozen=True, slots=True)
class PastRun:
    """One successful nightly analysis, as its run record keeps it."""

    window_days: int
    mode: str  # auto | fixed
    budget_mib: int
    peak_rss_mib: int | None
    after_oom: bool = False  # the window above it ran out of memory


RETRY_REASON = "retry after running out of memory"
STARTED_SHORTER_REASON = "the last nights ran out of memory: started shorter"
# A successful run with one of these reasons ran below a window that ran out of memory.
AFTER_OOM_REASONS = frozenset({RETRY_REASON, STARTED_SHORTER_REASON})


def step(window: int, steps: int, windows: tuple[int, ...] = WINDOWS) -> int:
    """``window`` moved by ``steps`` measured windows (negative: shorter), clamped."""
    ordered = sorted(windows)
    i = next((n for n, w in enumerate(ordered) if w >= window), len(ordered) - 1)
    return ordered[max(0, min(len(ordered) - 1, i + steps))]


def guard(history: Sequence[PastRun], budget_mib: int) -> tuple[int | None, str]:
    """The longest window the past nights allow in ``auto``, and why (None: no limit).

    ``history`` is newest first. Only the nights in ``auto`` with the same budget count,
    so a new budget or a switch from a fixed window starts from the table again:

    - the last peak over 90 % of the budget: one step shorter, the next night already;
    - :data:`RAISE_NIGHTS` nights in a row on the same window under 60 %: one step up
      (the table still caps it, ``choose``), but never back to a window that ran out of
      memory within the history (a successful retry below it, or a night that started
      shorter after nights out of memory);
    - otherwise the last window stays, so the window rises at most once in 7 days.
    """
    runs = list(takewhile(lambda r: r.mode == "auto" and r.budget_mib == budget_mib, history))
    if not runs:
        return None, ""
    last = runs[0]
    if last.peak_rss_mib is not None and last.peak_rss_mib > budget_mib * TARGET_SHARE:
        return step(last.window_days, -1), "the last peak exceeded 90 % of the budget"
    same = list(takewhile(lambda r: r.window_days == last.window_days, runs))[:RAISE_NIGHTS]
    if len(same) == RAISE_NIGHTS and all(
        r.peak_rss_mib is not None and r.peak_rss_mib < budget_mib * LOW_SHARE for r in same
    ):
        up = step(last.window_days, 1)
        failed_above = [r.window_days for r in runs if r.after_oom]
        if not failed_above or up <= min(failed_above):
            return up, f"{RAISE_NIGHTS} nights under 60 % of the budget"
        return last.window_days, "the window above ran out of memory in the past nights"
    return last.window_days, "the window of the last night (it rises at most once in 7 days)"


def shorten(
    choice: WindowChoice,
    window: int,
    reason: str,
    table: Mapping[int, Mapping[int, int]] = CORRELATION_PEAK_MIB,
) -> WindowChoice:
    """``choice`` with a shorter window (no change when ``window`` is not shorter)."""
    if window >= choice.window_days:
        return choice
    est = envelope(choice.max_series, window, table)
    b = Budget(choice.budget_mib, choice.budget_source, choice.safe_mib)
    return replace(
        choice,
        window_days=window,
        estimate_mib=est,
        over_safe_limit=_over_safe(b, est),
        reason=reason,
    )
