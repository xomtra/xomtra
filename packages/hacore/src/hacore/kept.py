"""How long a finding kept after a zero without a reason is shown (ADR 165 point 9).

Apart from the history of the runs, because the MCP server applies the limit and must not
have a way to the history.
"""

from __future__ import annotations

from datetime import timedelta

KEEP = timedelta(days=7)


def in_time(at: str = "now()", table: str = "") -> str:
    """SQL condition of the findings a reader may show at the time ``at``: all but those
    kept for longer than :data:`KEEP`."""
    t = f"{table}." if table else ""
    return (
        f"(NOT coalesce({t}stale, FALSE) OR "
        f"coalesce({t}last_confirmed_at > {at} - INTERVAL {KEEP.days * 24} HOUR, FALSE))"
    )
