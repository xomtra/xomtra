"""What the analysis leaves out, said in the admin GUI (ADR 078 points 3a and 7, Gate β
point 7: truthful communication of the limits).

The texts are English; ``i18n.json`` translates them. A value sits in its own tag, so
the sentence around it is a text node the catalog can match.
"""

from __future__ import annotations

from hacore import analysis_window
from hacore.anomalies import MIN_CHANGE_DAYS, AnomalyParams
from xomtra_mcp.admin.analysis import Limits
from xomtra_mcp.admin.html import e

# Under the current findings, always: a missing anomaly is not proof that nothing
# happened (Gate β point 7, recall on synthetic households, docs/analysis-evaluation.md).
UNREPORTED_ANOMALIES = (
    "<p class=muted>Not every unusual event is reported. Anomalies are reported for the "
    f"last {AnomalyParams().recent_days} days only, and only deviations that stand out "
    "from the usual week of the series at a controlled rate of false findings: on "
    "synthetic households about half of the short spikes and dropouts are found. "
    "A missing anomaly does not mean that nothing happened.</p>"
)
# Beside it, always (ADR 079, owner's decision 2026-11-30): the usual week of a series is
# not yet adjusted for the outside temperature, so the season shows in the false rate.
SEASON_ANOMALIES = (
    "<p class=muted>In winter and when the heating season starts or ends, more of the "
    "reported anomalies are false: the usual week of a series is not yet adjusted for "
    "the outside temperature. This comes with version 1.0.</p>"
)

_SHORTER = (
    analysis_window.STARTED_SHORTER_REASON,
    analysis_window.RETRY_REASON,
)
# Reasons of ``analysis_window.choose`` for a window the memory budget shortened (a test
# checks them against it); any other reason means the window was configured.
BUDGET_REASONS = frozenset(
    {
        "longer windows exceed the budget",
        "too many series for the budget: only the longest ones are analysed",
        "the budget is below every measured run",
    }
)
CONFIGURED = "The window is set in the configuration (Analysis parameters or the environment)."


def _mib(mib: int | None) -> str:
    if mib is None:
        return "?"
    return f"{mib / 1024:.1f} GiB" if mib >= 1024 else f"{mib} MiB"


def over_safe_html(estimate_mib: int | None, ram_mib: int | None) -> str:
    """The warning of ADR 078 point 3a: one text for every edition."""
    return (
        "<p class=bad>The analysis may use more memory than the host safely allows "
        f"(estimate <b>{e(_mib(estimate_mib) if estimate_mib else 'beyond the measured table')}"
        f"</b> of <b>{e(_mib(ram_mib))}</b> RAM). "
        "This can slow down or stop other services on the same host. If it happens, "
        "set the budget or the window back to auto.</p>"
    )


def limits_html(limits: Limits | None) -> str:
    """The box "Analysis limits" (ADR 078 point 7), only when the long window is shorter
    than a year, the budget left series out or the history is too short for change
    points (ADR 165)."""
    if limits is None or not (limits.limited or limits.short_for_change_points):
        return ""
    lines = [
        f"Correlations are computed from the last <b>{limits.window_days}</b> days"
        + (
            f" (history in the lake: <b>{limits.history_days}</b> days)."
            if limits.history_days is not None
            else "."
        )
        + " Anomalies and change points are computed from the last "
        f"<b>{limits.anomaly_days}</b> days."
    ]
    # the series the window had to fit: the candidates, or (older run records) the
    # analysed ones plus those the budget left out
    series = limits.series_candidates
    if series is None and limits.series is not None:
        series = limits.series + limits.series_dropped
    if not limits.limited:
        pass  # shown for the change points only, the window needs no explanation
    elif limits.reason in _SHORTER:
        lines.append("The last nights ran out of memory, so the window was made shorter.")
    elif limits.mode == "fixed" or (limits.reason and limits.reason not in BUDGET_REASONS):
        lines.append(CONFIGURED)
    elif series is not None and limits.budget_mib is not None:
        lines.append(
            f"A longer window would need more memory for <b>{series}</b> series "
            f"than the analysis may use (budget <b>{e(_mib(limits.budget_mib))}</b>)."
        )
    if limits.short_for_change_points:
        lines.append(
            f"Change points need <b>{MIN_CHANGE_DAYS}</b> days of history, "
            "so there is not enough data for them yet."
        )
    if limits.series_dropped and series is not None:
        lines.append(
            f"Only the <b>{series - limits.series_dropped}</b> longest series of "
            f"<b>{series}</b> are analysed."
        )
    lines.append("The whole history stays available for queries over MCP.")
    body = "<h2>Analysis limits</h2><p class=warn>" + "".join(
        f"<span class=more>{line}</span>" if i else line for i, line in enumerate(lines)
    )
    return body + (
        "</p><details><summary>How to make the window longer</summary><ul>"
        "<li>Give the host more RAM: the budget is at most a quarter of it.</li>"
        "<li>Label the entities you do not need for the analysis with "
        "<code>xomtra_no_analysis</code> in Home Assistant.</li>"
        "<li>Run xomtra in a virtual machine of its own with a budget of 2 GiB.</li>"
        "</ul></details>"
    )
