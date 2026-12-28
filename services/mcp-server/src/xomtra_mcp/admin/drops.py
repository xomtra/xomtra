"""Warning about a night with far fewer findings than usual, and its confirmation by an
administrator (ADR 165 part C, points 10 and 11).

The nightly analysis marks such a run in ``catalog.analysis_history``
(``hacore.run_history``). The admin GUI only reads the lake: the confirmation goes to
``analysis.drop_acknowledgement`` in the audit database and the next analysis applies it.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

import duckdb

from xomtra_mcp.admin.html import e, table
from xomtra_mcp.admin.view import prefix
from xomtra_mcp.data import DataAccess

DROP_PATH = "/findings/drop"


@dataclass(frozen=True, slots=True)
class Drop:
    """The last run of its kind accepted at most a tenth of the usual number."""

    finding_type: str
    slot: str
    layer: int
    run_at: datetime
    window_days: int
    accepted: int
    reference: float
    since: datetime | None = None

    @property
    def key(self) -> tuple[str, str, int]:
        return self.finding_type, self.slot, self.layer


@dataclass(frozen=True, slots=True)
class Acknowledged:
    drop: Drop
    reason: str | None
    at: datetime
    by: str | None


class DropStore(Protocol):
    def acknowledged_drops(self) -> list[Acknowledged]: ...
    def acknowledge_drop(self, drop: Drop, *, by: str | None, reason: str | None) -> bool: ...


def current_drops(data: DataAccess) -> list[Drop]:
    """The last run of every kind, when it is suspect (trusted, fixed SQL). A kind that
    stopped a week before the last run of all is no longer analysed (a window removed from
    the settings) and does not warn."""
    with data.trusted_cursor() as cur:
        try:
            cur.execute(
                "SELECT h.finding_type, h.slot, h.layer, h.run_at, h.window_days, h.accepted, "
                "h.reference, g.suspect_since FROM ("
                "SELECT *, max(run_at) OVER () AS newest "
                "FROM lake.catalog.analysis_history QUALIFY row_number() OVER ("
                "PARTITION BY finding_type, slot, layer ORDER BY run_at DESC) = 1) h "
                "LEFT JOIN lake.catalog.analysis_guard g USING (finding_type, slot, layer) "
                "WHERE h.suspect AND h.run_at > h.newest - INTERVAL 7 DAY "
                "ORDER BY h.finding_type, h.slot DESC, h.layer"
            )
        except duckdb.CatalogException:
            # Neither table: the lake is not migrated yet. One alone is a broken history.
            tables = cur.execute(
                "SELECT count(*) FROM duckdb_tables() WHERE database_name = 'lake' AND "
                "table_name IN ('analysis_history', 'analysis_guard')"
            ).fetchone()
            if tables == (0,):
                return []
            raise
        return [Drop(*r) for r in cur.fetchall()]


def open_drops(drops: Iterable[Drop], done: Iterable[Acknowledged]) -> list[Drop]:
    """Those nobody confirmed; a confirmation covers its run and the runs before it."""
    last: dict[tuple[str, str, int], datetime] = {}
    for a in done:
        last[a.drop.key] = max(a.drop.run_at, last.get(a.drop.key, a.drop.run_at))
    return [d for d in drops if d.key not in last or last[d.key] < d.run_at]


def find(drops: Iterable[Drop], form: dict[str, str]) -> Drop | None:
    """The open drop the form names; the numbers never come from the form."""
    named = tuple(form.get(k, "") for k in ("type", "slot", "layer", "run"))
    return next((d for d in drops if (*map(str, d.key), d.run_at.isoformat()) == named), None)


def _form(d: Drop) -> str:
    return (
        f"<form class='filters row' method=post action='{prefix()}{DROP_PATH}'>"
        f"<input type=hidden name=type value='{e(d.finding_type)}'>"
        f"<input type=hidden name=slot value='{e(d.slot)}'>"
        f"<input type=hidden name=layer value='{d.layer}'>"
        f"<input type=hidden name=run value='{e(d.run_at.isoformat())}'>"
        "<input name=reason size=14 maxlength=200 placeholder='reason (optional)'>"
        "<label><input type=checkbox name=confirm value=1 required>"
        " the new number is right</label><button>Confirm</button></form>"
    )


def drops_html(drops: Sequence[Drop] | None, *, can_confirm: bool) -> str:
    if drops is None:
        return (
            "<p class=warn>The history of the analysis cannot be read, so a sudden drop of "
            "the findings would not show here.</p>"
        )
    if not drops:
        return ""
    return (
        "<h2>Far fewer findings than usual</h2>"
        "<p class=bad>The last analysis found at most a tenth of the usual number of "
        "findings. The analysis may have failed to see them, or your data changed.</p>"
        "<p class=muted>The warning ends when an analysis finds more again, or when you "
        "confirm that the new number is right, for example after you removed many entities. "
        "The next analysis then takes it as the usual number and removes findings "
        "kept from earlier ones.</p>"
    ) + table(
        ["type", "window", "run", "found", "usual", "since", ""],
        [
            [
                d.finding_type,
                d.window_days,
                d.run_at,
                d.accepted,
                round(d.reference),
                d.since,
                _form(d) if can_confirm else "",
            ]
            for d in drops
        ],
        {1, 3, 4},
        trusted_html={6},
    )


def acknowledged_html(done: Sequence[Acknowledged]) -> str:
    if not done:
        return ""
    return (
        "<details><summary>Confirmed drops</summary>"
        + table(
            ["type", "window", "run", "found", "usual", "reason", "by", "when"],
            [
                [
                    a.drop.finding_type,
                    a.drop.window_days,
                    a.drop.run_at,
                    a.drop.accepted,
                    round(a.drop.reference),
                    a.reason,
                    a.by,
                    a.at,
                ]
                for a in done
            ],
            {1, 3, 4},
        )
        + "</details>"
    )
