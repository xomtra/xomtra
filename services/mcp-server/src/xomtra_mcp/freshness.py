"""How old the data are that a role reads (ADR 135).

Every time is read through the caller's own views (:meth:`DataAccess.role_cursor`), so
it says nothing about entities or views outside the role: the newest state a Reader
can see, not the newest state in the house. A time whose view the role may not read is
left out. Results are cached per access for :data:`TTL` seconds, one computation at a
time per access, and a computation that fails or takes longer than :data:`TIMEOUT`
seconds reads ``unknown`` without failing the tool.

Statuses: ``ok``; ``stale`` (older than its threshold); ``not_yet`` (nothing there yet,
e.g. a fresh installation, never a warning); ``unknown`` (could not be read).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import duckdb

from hacore.lake import LAKE_ALIAS
from xomtra_mcp.policy import Access

logger = logging.getLogger(__name__)

TTL = 60.0
TIMEOUT = 2.0
MAX_KEYS = 64  # accesses kept before expired entries are dropped
# Values from the future (a wrong clock in Home Assistant) are ignored.
FUTURE_TOLERANCE = timedelta(minutes=5)

#: Hourly statistics: period_start is the start of the hour and the job runs at :07,
#: so a healthy age just before a run is about 2 h 7 min.
STATISTICS_AFTER = timedelta(hours=3, minutes=30)
#: State changes: 2 h only when the statistics lag too, otherwise 12 h (a quiet home).
STATES_AFTER = timedelta(hours=2)
STATES_QUIET_AFTER = timedelta(hours=12)
ANALYSIS_AFTER = timedelta(hours=36)
CATALOG_AFTER = timedelta(hours=36)
WEEKLY_AFTER = timedelta(days=8)

PARTS = ("states", "statistics", "analysis", "catalog", "weekly")


@dataclass(frozen=True, slots=True)
class Part:
    status: str  # ok, stale, not_yet, unknown
    last: datetime | None = None
    beyond: bool = False  # nothing in the read window: older than ``last``

    def age(self, now: datetime) -> timedelta | None:
        return now - self.last if self.last is not None else None


# name -> (view the role must read, source, time column, extra condition, window days)
_SQL: dict[str, tuple[str, str, str, str, int]] = {
    "states": ("states", "states", "last_updated", "", 14),
    "statistics": ("statistics", "statistics", "period_start", "period = 'hour'", 14),
    # The time of a run is a schedule, not activity of entities; it accompanies only
    # findings the role may read (as in get_brief).
    "analysis": (
        "catalog_finding",
        f"{LAKE_ALIAS}.catalog.analysis_run",
        "run_at",
        "finding_type = 'correlation'",
        60,
    ),
    "catalog": ("catalog_entity", "catalog_entity", "profiled_at", "", 60),
    "weekly": ("catalog_finding_weekly", "catalog_finding_weekly", "snapshot_at", "", 60),
}


def judge(raw: dict[str, Part], now: datetime) -> dict[str, Part]:
    """Apply the thresholds of ADR 135 point 2 to the read times."""
    out: dict[str, Part] = {}

    def older(part: Part, limit: timedelta) -> Part:
        if part.status != "ok":
            return part
        age = part.age(now)
        return Part("stale", part.last, part.beyond) if age is not None and age > limit else part

    stats = raw.get("statistics")
    if stats is not None:
        out["statistics"] = older(stats, STATISTICS_AFTER)
    states = raw.get("states")
    if states is not None:
        lagging = out.get("statistics") is not None and out["statistics"].status == "stale"
        out["states"] = older(states, STATES_AFTER if lagging else STATES_QUIET_AFTER)
    for name, limit in (
        ("analysis", ANALYSIS_AFTER),
        ("catalog", CATALOG_AFTER),
        ("weekly", WEEKLY_AFTER),
    ):
        if (part := raw.get(name)) is not None:
            out[name] = older(part, limit)
    return out


def _age_text(age: timedelta) -> str:
    hours = max(1, round(age / timedelta(hours=1)))
    if hours <= 48:
        return f"{hours} hour" + ("s" if hours != 1 else "")
    days = round(age / timedelta(days=1))
    return f"{days} days"


_WHAT = {
    "states": "no new state change was stored",
    "statistics": "no new hourly statistics were stored",
    "analysis": "the daily analysis has not run",
    "catalog": "the entity catalog was not refreshed",
    "weekly": "no new weekly summary was made",
}


def describe(parts: dict[str, Part], now: datetime) -> dict[str, Any]:
    """The field for a tool result: status, ages rounded to hours (over 48 h to days)
    and a fixed sentence built only from the names above and numbers, never from data
    of the house (ADR 135 point 5)."""
    entries: dict[str, Any] = {}
    clauses: list[str] = []
    unknown = False
    for name in PARTS:
        part = parts.get(name)
        if part is None:
            continue
        entry: dict[str, Any] = {"status": part.status}
        more = "more than " if part.beyond else ""
        if (age := part.age(now)) is not None:
            entry["age"] = more + _age_text(age)
        entries[name] = entry
        if part.status == "stale" and age is not None:
            clauses.append(f"{_WHAT[name]} for {more}{_age_text(age)}")
        elif part.status == "unknown":
            unknown = True
    status = "stale" if clauses else ("unknown" if unknown else "ok")
    out: dict[str, Any] = {"status": status, "parts": entries}
    if clauses:
        out["note"] = "Data may be out of date: " + "; ".join(clauses) + "."
    elif unknown:
        out["note"] = "How current the data are could not be checked."
    return out


class Freshness:
    """Cached data freshness per access (ADR 135)."""

    def __init__(
        self,
        data: Any,
        *,
        ttl: float = TTL,
        timeout: float = TIMEOUT,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._data = data
        self._ttl = ttl
        self._timeout = timeout
        self._clock = clock
        self._lock = threading.Lock()
        self._locks: dict[tuple[Any, ...], threading.Lock] = {}
        self._cache: dict[tuple[Any, ...], tuple[float, dict[str, Part]]] = {}

    @staticmethod
    def _key(access: Access) -> tuple[Any, ...]:
        return (
            tuple(access.allowed_views),
            tuple(sorted(access.deny_entities)),
            tuple(sorted(access.allow_entities)),
        )

    def now(self) -> datetime:
        return self._clock()

    def parts(self, access: Access) -> dict[str, Part]:
        """The judged parts the role may see; read at most once per TTL per access. A
        caller waits for a read in progress at most the read's own limit; then its parts
        read ``unknown`` (a read stuck where the interrupt does not reach)."""
        key = self._key(access)
        with self._lock:
            now = time.monotonic()
            if len(self._cache) > MAX_KEYS:  # drop expired entries of other accesses
                for k in [k for k, (until, _) in self._cache.items() if until <= now]:
                    del self._cache[k]
                    self._locks.pop(k, None)
            lock = self._locks.setdefault(key, threading.Lock())
        if not lock.acquire(timeout=self._timeout):
            return {n: Part("unknown") for n in self._names(access)}
        try:
            hit = self._cache.get(key)
            if hit is not None and hit[0] > time.monotonic():
                raw = hit[1]
            else:
                raw = self._read(access)
                self._cache[key] = (time.monotonic() + self._ttl, raw)
        finally:
            lock.release()
        return judge(raw, self._clock())

    def field(self, access: Access, names: Iterable[str]) -> dict[str, Any] | None:
        """``data_freshness`` for a data tool: only when one of ``names`` is stale or
        unknown, and only with those parts."""
        parts = self.parts(access)
        chosen = {n: parts[n] for n in names if n in parts}
        if not any(p.status in {"stale", "unknown"} for p in chosen.values()):
            return None
        return describe(chosen, self._clock())

    def summary(self, access: Access) -> dict[str, Any]:
        """``data_freshness`` for server_info: every part the role may see, always."""
        return describe(self.parts(access), self._clock())

    @staticmethod
    def _names(access: Access) -> list[str]:
        return [n for n in PARTS if access.can_view(_SQL[n][0])]

    def _read(self, access: Access) -> dict[str, Part]:
        names = self._names(access)
        if not names:
            return {}
        now = self._clock()
        try:
            with self._data.role_cursor(access) as cur:
                timer = threading.Timer(self._timeout, cur.interrupt)
                timer.start()
                try:
                    return {n: self._one(cur, n, now) for n in names}
                finally:
                    timer.cancel()
        except Exception as err:
            logger.info("Data freshness not read: %s", type(err).__name__)
            return {n: Part("unknown") for n in names}

    @staticmethod
    def _one(cur: duckdb.DuckDBPyConnection, name: str, now: datetime) -> Part:
        view, source, column, extra, days = _SQL[name]
        exists = cur.execute(
            "SELECT 1 FROM duckdb_views() WHERE temporary AND view_name = ?", [view]
        ).fetchone()
        if exists is None:
            return Part("not_yet")
        # Fixed names from _SQL only; values go as parameters.
        cond = f" AND {extra}" if extra else ""
        newest = f"SELECT max({column}) FROM {source} WHERE {column} >= $since AND {column} <= $until{cond}"  # noqa: E501, S608
        anything_sql = f"SELECT 1 FROM {source}{' WHERE ' + extra if extra else ''} LIMIT 1"  # noqa: S608
        try:
            # Values from the future (a wrong clock) never silence the warning.
            row = cur.execute(
                newest,
                {"since": now - timedelta(days=days), "until": now + FUTURE_TOLERANCE},
            ).fetchone()
            last = row[0] if row else None
            if last is None:
                anything = cur.execute(anything_sql).fetchone()
                if anything is None:
                    return Part("not_yet")
                return Part("stale", now - timedelta(days=days), beyond=True)
        except (duckdb.CatalogException, duckdb.BinderException):
            # A run record or column that an older lake does not have yet.
            return Part("not_yet")
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        return Part("ok", last)
