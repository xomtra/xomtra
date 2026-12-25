"""Analysis settings of the admin GUI (ADR 060): store and impact preview.

Changes are appended to ``analysis.setting_change`` in the audit database (the admin
role may read and append, never update or delete, so the history stays). The latest
row of a key is its value; ``NULL`` hands the key back to the ingest's environment or
default. The ingest reads them at the start of every analysis run.
"""

from __future__ import annotations

import threading
import time
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Protocol

import duckdb

from hacore import analysis_window, correlations
from hacore.analysis_settings import STORED_BY_KEY, Value
from hacore.analysis_window import SAFE_RAM_SHARE
from hacore.anomalies import MIN_CHANGE_DAYS, AnomalyParams
from hacore.kept import in_time
from xomtra_mcp.admin.drops import Acknowledged, Drop, DropStore
from xomtra_mcp.admin.drops import Acknowledged, Drop, DropStore
from xomtra_mcp.data import DataAccess


class SettingsStoreError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Change:
    key: str
    value: Value | None
    changed_at: datetime
    changed_by: str | None
    reason: str | None


@dataclass(frozen=True, slots=True)
class DismissalRow:
    id: int
    finding_type: str
    entity_id: str
    related_entity_id: str | None
    reason: str | None
    until: datetime | None
    dismissed_at: datetime
    dismissed_by: str | None
    revoked_at: datetime | None = None
    revoked_by: str | None = None

    def active(self, now: datetime | None = None) -> bool:
        now = now or datetime.now(UTC)
        return self.revoked_at is None and (self.until is None or self.until > now)


FINDING_TYPES = ("correlation", "anomaly", "change_point")


class SettingsStore(DropStore, Protocol):
    def current(self) -> dict[str, Change]: ...
    def history(self, limit: int = 50) -> list[Change]: ...
    def set(self, key: str, value: Value | None, *, by: str | None, reason: str | None) -> None: ...
    def dismissals(self, limit: int = 200) -> list[DismissalRow]: ...
    def dismiss(
        self,
        finding_type: str,
        entity_id: str,
        related_entity_id: str | None,
        *,
        by: str | None,
        reason: str | None,
        until: datetime | None,
    ) -> int: ...
    def undo(self, dismissal_id: int, by: str | None) -> bool: ...


class MemorySettingsStore:
    """For tests and the development mode without a database."""

    def __init__(self) -> None:
        self.changes: list[Change] = []
        self.dismissed: list[DismissalRow] = []
        self.acknowledged: list[Acknowledged] = []

    def acknowledged_drops(self) -> list[Acknowledged]:
        return list(reversed(self.acknowledged))

    def acknowledge_drop(self, drop: Drop, *, by: str | None, reason: str | None) -> bool:
        if any((a.drop.key, a.drop.run_at) == (drop.key, drop.run_at) for a in self.acknowledged):
            return False
        self.acknowledged.append(Acknowledged(drop, reason, datetime.now(UTC), by))
        return True

    def dismissals(self, limit: int = 200) -> list[DismissalRow]:
        return list(reversed(self.dismissed))[:limit]

    def dismiss(
        self,
        finding_type: str,
        entity_id: str,
        related_entity_id: str | None,
        *,
        by: str | None,
        reason: str | None,
        until: datetime | None,
    ) -> int:
        row = DismissalRow(
            len(self.dismissed) + 1,
            finding_type,
            entity_id,
            related_entity_id,
            reason,
            until,
            datetime.now(UTC),
            by,
        )
        self.dismissed.append(row)
        return row.id

    def undo(self, dismissal_id: int, by: str | None) -> bool:
        for i, d in enumerate(self.dismissed):
            if d.id == dismissal_id and d.revoked_at is None:
                self.dismissed[i] = replace(d, revoked_at=datetime.now(UTC), revoked_by=by)
                return True
        return False

    def current(self) -> dict[str, Change]:
        out: dict[str, Change] = {}
        for c in self.changes:
            out[c.key] = c
        return {k: c for k, c in out.items() if c.value is not None}

    def history(self, limit: int = 50) -> list[Change]:
        return list(reversed(self.changes))[:limit]

    def set(self, key: str, value: Value | None, *, by: str | None, reason: str | None) -> None:
        self.changes.append(Change(key, value, datetime.now(UTC), by, reason))


class PostgresSettingsStore:
    """``analysis.setting_change`` in the audit database (psycopg2, one connection)."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._conn: Any = None
        self._lock = threading.Lock()

    def _run(self, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        import psycopg2  # noqa: PLC0415 - only needed with the database store

        with self._lock:
            for attempt in (1, 2):
                try:
                    if self._conn is None or self._conn.closed:
                        self._conn = psycopg2.connect(self._dsn, connect_timeout=5)
                        self._conn.autocommit = True
                    with self._conn.cursor() as cur:
                        cur.execute(sql, params)
                        return list(cur.fetchall()) if cur.description else []
                except psycopg2.OperationalError as err:
                    self._conn = None
                    if attempt == 2:
                        raise SettingsStoreError("Settings store unavailable") from err
                except psycopg2.Error as err:
                    raise SettingsStoreError("Settings store error") from err
        return []  # pragma: no cover - loop always returns or raises

    def current(self) -> dict[str, Change]:
        rows = self._run(
            "SELECT DISTINCT ON (key) key, value, changed_at, changed_by, reason "
            "FROM analysis.setting_change ORDER BY key, id DESC"
        )
        return {r[0]: Change(*r) for r in rows if r[1] is not None}

    def history(self, limit: int = 50) -> list[Change]:
        rows = self._run(
            "SELECT key, value, changed_at, changed_by, reason FROM analysis.setting_change "
            "ORDER BY id DESC LIMIT %s",
            (limit,),
        )
        return [Change(*r) for r in rows]

    def set(self, key: str, value: Value | None, *, by: str | None, reason: str | None) -> None:
        from psycopg2.extras import Json  # noqa: PLC0415

        if key not in STORED_BY_KEY:
            raise SettingsStoreError(f"unknown setting {key}")
        self._run(
            "INSERT INTO analysis.setting_change (key, value, changed_by, reason) "
            "VALUES (%s, %s, %s, %s)",
            (key, None if value is None else Json(value), by, reason),
        )

    def dismissals(self, limit: int = 200) -> list[DismissalRow]:
        rows = self._run(
            "SELECT id, finding_type, entity_id, related_entity_id, reason, until, "
            "dismissed_at, dismissed_by, revoked_at, revoked_by "
            "FROM analysis.finding_dismissal ORDER BY id DESC LIMIT %s",
            (limit,),
        )
        return [DismissalRow(*r) for r in rows]

    def dismiss(
        self,
        finding_type: str,
        entity_id: str,
        related_entity_id: str | None,
        *,
        by: str | None,
        reason: str | None,
        until: datetime | None,
    ) -> int:
        rows = self._run(
            "INSERT INTO analysis.finding_dismissal (finding_type, entity_id, "
            "related_entity_id, reason, until, dismissed_by) VALUES (%s, %s, %s, %s, %s, %s) "
            "RETURNING id",
            (finding_type, entity_id, related_entity_id, reason, until, by),
        )
        return int(rows[0][0])

    def undo(self, dismissal_id: int, by: str | None) -> bool:
        rows = self._run(
            "UPDATE analysis.finding_dismissal SET revoked_at = now(), revoked_by = %s "
            "WHERE id = %s AND revoked_at IS NULL RETURNING id",
            (by, dismissal_id),
        )
        return bool(rows)

    def acknowledged_drops(self) -> list[Acknowledged]:
        rows = self._run(
            "SELECT finding_type, slot, layer, run_at, window_days, accepted, reference, "
            "reason, acknowledged_at, acknowledged_by "
            "FROM analysis.drop_acknowledgement ORDER BY id DESC"
        )
        return [Acknowledged(Drop(*r[:7]), *r[7:]) for r in rows]

    def acknowledge_drop(self, drop: Drop, *, by: str | None, reason: str | None) -> bool:
        """False when somebody confirmed this run already."""
        rows = self._run(
            "INSERT INTO analysis.drop_acknowledgement (finding_type, slot, layer, run_at, "
            "window_days, accepted, reference, reason, acknowledged_by) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING id",
            (*drop.key, drop.run_at, drop.window_days, drop.accepted, drop.reference, reason, by),
        )
        return bool(rows)


# Hidden by default (ADR 068 point 7); rows of older releases have no ``hidden``.
HIDDEN = "coalesce(hidden, len(coalesce(flags, [])) > 0)"


def current_findings(
    data: DataAccess, finding_type: str = "", include_flagged: bool = False, limit: int = 300
) -> list[dict[str, Any]]:
    """Current findings for the dismiss page (trusted, fixed SQL)."""
    where = [in_time()]
    params: dict[str, Any] = {"limit": limit}
    if finding_type in FINDING_TYPES:
        where.append("finding_type = $type")
        params["type"] = finding_type
    if not include_flagged:
        where.append(f"NOT {HIDDEN}")
    sql = (
        "SELECT finding_type, entity_id, related_entity_id, window_days, "  # noqa: S608
        "round(score, 3) AS score, q_value, usefulness, action_category, flags, period_start, "
        "time_zone, CASE WHEN stale THEN last_confirmed_at END AS kept_since "
        "FROM lake.catalog.finding "
        f"WHERE {' AND '.join(where)} ORDER BY finding_type, window_days DESC, rank LIMIT $limit"
    )
    with data.trusted_cursor() as cur:
        try:
            cur.execute(sql, params)
        except duckdb.Error:  # no findings table yet
            return []
        cols = [d[0] for d in cur.description or []]
        return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def run_confidence(data: DataAccess) -> list[dict[str, Any]]:
    """Last correlation runs with their confidence and entities without an area
    (ADR 067)."""
    with data.trusted_cursor() as cur:
        try:
            cur.execute(
                "SELECT window_days, run_at, confidence, reasons, series, entities, "
                "group_coverage, drivers, ungrouped FROM lake.catalog.analysis_run "
                "WHERE finding_type = 'correlation' ORDER BY window_days DESC"
            )
        except duckdb.Error:  # no run yet
            return []
        cols = [d[0] for d in cur.description or []]
        return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


# ---- limits of the analysis (ADR 078 points 3a and 7) ------------------------------

FULL_WINDOW_DAYS = 365  # the box shows when the long window is shorter than this


@dataclass(frozen=True, slots=True)
class Limits:
    """How the last nightly run limited the analysis (from its run record)."""

    window_days: int
    mode: str | None  # auto | fixed (None: a run from before ADR 078)
    reason: str | None
    series: int | None  # analysed
    series_candidates: int | None
    series_dropped: int
    budget_mib: int | None
    estimate_mib: int | None
    safe_mib: int | None
    over_safe_limit: bool
    history_days: int | None  # days of hourly statistics in the lake
    anomaly_days: int

    @property
    def limited(self) -> bool:
        return self.window_days < FULL_WINDOW_DAYS or self.series_dropped > 0

    @property
    def short_for_change_points(self) -> bool:
        """No series can have a change point yet: an empty list is not a quiet home."""
        return self.history_days is not None and self.history_days < MIN_CHANGE_DAYS

    @property
    def ram_mib(self) -> int | None:
        return round(self.safe_mib / SAFE_RAM_SHARE) if self.safe_mib else None


# The first hourly statistic moves only with the retention (at night): one scan of the
# statistics an hour, not one per view of the Overview. Kept on the data object; a lake
# without statistics is asked again on the next view.
FIRST_STATISTIC_TTL = 3600.0
_CACHE_ATTR = "_xomtra_first_statistic"


def _first_statistic(data: DataAccess, cur: Any) -> datetime | None:
    hit = getattr(data, _CACHE_ATTR, None)
    if hit is not None and time.monotonic() - hit[0] < FIRST_STATISTIC_TTL:
        return hit[1]  # type: ignore[no-any-return]
    first = None
    with suppress(duckdb.Error):  # no statistics yet
        cur.execute("SELECT min(period_start) FROM lake.bronze.ha_statistics WHERE period = 'hour'")
        value = (cur.fetchone() or (None,))[0]
        first = value if isinstance(value, datetime) else None
    if first is not None:
        with suppress(AttributeError):  # a data object without attributes: no cache
            setattr(data, _CACHE_ATTR, (time.monotonic(), first))
    return first


def run_limits(data: DataAccess, now: datetime | None = None) -> Limits | None:
    """The limits of the longest correlation window of the last run, or ``None`` before
    the first run. The run record holds one row per window, written longest first with
    its own time, and a run removes the windows it no longer uses
    (``correlations.drop_other_windows``), so the longest row is the last run's; until a
    failed run is repeated it describes the findings still shown. Columns missing in an
    older run record read as unknown."""
    with data.trusted_cursor() as cur:
        try:
            cur.execute(
                "SELECT * FROM lake.catalog.analysis_run "
                "WHERE finding_type = 'correlation' ORDER BY window_days DESC LIMIT 1"
            )
        except duckdb.Error:  # no run yet
            return None
        cols = [d[0] for d in cur.description or []]
        rows = cur.fetchall()
        if not rows:
            return None
        run = dict(zip(cols, rows[0], strict=True))
        first = _first_statistic(data, cur)
    history = None
    if isinstance(first, datetime):
        history = max(0, ((now or datetime.now(UTC)) - first).days)

    def num(key: str) -> int | None:
        v = run.get(key)
        return None if v is None else int(v)

    return Limits(
        window_days=int(run["window_days"]),
        mode=run.get("window_mode"),
        reason=run.get("window_reason"),
        series=num("series"),
        series_candidates=num("series_candidates"),
        series_dropped=num("series_dropped") or 0,
        budget_mib=num("budget_mib"),
        estimate_mib=num("estimate_mib"),
        safe_mib=num("safe_mib"),
        # a run before the column (None) estimated nothing, so it warns of nothing
        over_safe_limit=run.get("over_safe_limit") is True,
        history_days=history,
        anomaly_days=AnomalyParams().window_days,
    )


def fixed_window_over_safe(limits: Limits | None, window: object) -> tuple[bool, int | None]:
    """Whether a fixed ``window`` exceeds the safe limit for the candidate series of the
    last run (ADR 078 point 3a), and its estimated peak in MiB (``None``: beyond the
    measured table). The setting stores the days as text (``"180"``, ``"auto"``).
    Without a run, a known RAM or a fixed window: ``(False, None)``."""
    if limits is None or limits.safe_mib is None or not str(window).isdecimal():
        return False, None
    days = int(str(window))
    series = limits.series_candidates or limits.series
    if not series:
        return False, None
    budget = analysis_window.Budget(
        limits.budget_mib or limits.safe_mib, "last run", limits.safe_mib
    )
    estimate = analysis_window.envelope(
        min(series, correlations.MAX_SERIES), days, analysis_window.CORRELATION_PEAK_MIB
    )
    over = budget.mib > limits.safe_mib or estimate is None or estimate > budget.target_mib
    return over, estimate
