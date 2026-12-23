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
PEEK_GRACE = 4 * 60  # seconds an expired entry still serves peek (pages of the admin GUI)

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
    # The oldest of the last runs of the required parts (correlations, anomalies and
    # change points): a part that failed keeps the analysis stale (run_times).
    "analysis": ("catalog_finding", "", "run_at", "", 60),
    "catalog": ("catalog_entity", "catalog_entity", "profiled_at", "", 60),
    "weekly": ("catalog_finding_weekly", "catalog_finding_weekly", "snapshot_at", "", 60),
}


def run_record() -> str:
    """The run record of the analysis, the one table read outside the role's views: an
    aggregate time (pinned in test_negative_brief.py)."""
    return f"{LAKE_ALIAS}.catalog.analysis_run"


REQUIRED_RUNS = ("correlation", "anomaly")


def run_times() -> str:
    """The last run per required part, ignoring times in the future (ADR 135 points 1
    and 2): an aggregate of the run record, no entity. Parameter ``$until``."""
    return (
        "SELECT finding_type, max(run_at) FROM "  # noqa: S608 - fixed table name
        + run_record()
        + " WHERE finding_type IN ('correlation', 'anomaly') AND run_at <= $until"
        " GROUP BY finding_type"
    )


def oldest_known(rows: Iterable[tuple[Any, Any]]) -> datetime | None:
    """The oldest of the last runs that are known (for get_brief)."""
    times = [as_utc(t) for _, t in rows if t is not None]
    return min(times) if times else None


def analysis_part(rows: Iterable[tuple[Any, Any]], now: datetime) -> Part | None:
    """The age of the analysis from :func:`run_times`: the oldest required part. A part
    without a run does not hide a known part that is already too old (stale); with all
    known parts current it reads ``unknown``. None when no part has a run."""
    rows = list(rows)
    oldest = oldest_known(rows)
    if oldest is None:
        return None
    if {t for t, v in rows if v is not None} >= set(REQUIRED_RUNS):
        return Part("ok", oldest)
    return Part("ok", oldest) if now - oldest > ANALYSIS_AFTER else Part("unknown")


def as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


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
        # ADR 135 point 2: 2 h only while the statistics are known to lag; statistics
        # that cannot be read show as unknown themselves (get_brief says so).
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
        if unknown:
            out["note"] += " For other parts it could not be checked."
    elif unknown:
        out["note"] = "How current the data are could not be checked."
    return out


def for_brief(parts: dict[str, Part], now: datetime) -> tuple[timedelta | None, bool, bool]:
    """(age of stale states, beyond the window, not checked) for get_brief (ADR 135
    point 6). Unreadable statistics decide whether the 2 h limit of the states applies
    (point 2), so without them the age of the states is not checked either."""
    states, stats = parts.get("states"), parts.get("statistics")
    if states is None:
        return None, False, False
    if states.status == "stale" and states.last is not None:
        return now - states.last, states.beyond, False
    unknown = states.status == "unknown" or (stats is not None and stats.status == "unknown")
    return None, False, unknown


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
        self._flights: dict[tuple[Any, ...], threading.Event] = {}
        self._cache: dict[tuple[Any, ...], tuple[float, dict[str, Part]]] = {}

    @staticmethod
    def _key(access: Access) -> tuple[Any, ...]:
        # Everything that changes what the role's cursor shows (views, rows, columns).
        return (
            tuple(sorted(access.allowed_views)),
            tuple(sorted(access.deny_entities)),
            tuple(sorted(access.allow_entities)),
            tuple(sorted(access.hidden_columns)),
        )

    def now(self) -> datetime:
        return self._clock()

    def _fresh(self, key: tuple[Any, ...]) -> dict[str, Part] | None:
        hit = self._cache.get(key)
        return hit[1] if hit is not None and hit[0] > time.monotonic() else None

    def _start(self, key: tuple[Any, ...], access: Access) -> threading.Event:
        """The read in progress for ``key``, or a new one in its own thread (call with
        the lock held): one read at a time per access."""
        flight = self._flights.get(key)
        if flight is None:
            now = time.monotonic()
            if len(self._cache) > MAX_KEYS:  # drop expired entries of other accesses
                for k in [k for k, (until, _) in self._cache.items() if until <= now]:
                    del self._cache[k]
            flight = threading.Event()
            try:
                threading.Thread(target=self._run, args=(key, access, flight), daemon=True).start()
            except RuntimeError as err:  # no thread left: unknown now, try again next call
                logger.info("Data freshness not read: %s", type(err).__name__)
                flight.set()
                return flight
            self._flights[key] = flight
        return flight

    def _run(self, key: tuple[Any, ...], access: Access, flight: threading.Event) -> None:
        try:
            try:
                raw = self._read(access)
            except Exception as err:
                logger.info("Data freshness not read: %s", type(err).__name__)
                raw = {n: Part("unknown") for n in self._names(access)}
            with self._lock:
                self._cache[key] = (time.monotonic() + self._ttl, raw)
        finally:
            # Also after a BaseException: no later call waits on a flight that never
            # ends; without a cache entry the next call reads again.
            with self._lock:
                self._flights.pop(key, None)
            flight.set()

    def parts(self, access: Access) -> dict[str, Part]:
        """The judged parts the role may see; read at most once per TTL per access. No
        caller waits longer than the limit: a read that takes longer (also one stuck
        before the query, where the interrupt does not reach) reads ``unknown`` and
        fills the cache when it ends."""
        key = self._key(access)
        with self._lock:
            raw = self._fresh(key)
            flight = None if raw is not None else self._start(key, access)
        if flight is not None:
            flight.wait(self._timeout)
            with self._lock:
                raw = self._fresh(key)
        if raw is None:
            raw = {n: Part("unknown") for n in self._names(access)}
        return judge(raw, self._clock())

    def peek(self, access: Access) -> dict[str, Part] | None:
        """The cached parts without waiting (pages of the admin GUI, ADR 135 point 4):
        None until a first read finished; an expired entry is refreshed in the
        background, one read at a time per access."""
        key = self._key(access)
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(key)
            if hit is None or hit[0] <= now:
                self._start(key, access)
        # An entry expired long ago no longer says how old the data are now: a page
        # opened after hours would warn about data that came in meanwhile.
        if hit is None or hit[0] + PEEK_GRACE <= now:
            return None
        return judge(hit[1], self._clock())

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
        """Parts whose view the role may read and whose time column it may see."""
        return [
            n
            for n in PARTS
            if access.can_view(_SQL[n][0])
            and _SQL[n][2] not in access.columns_hidden_in(_SQL[n][0])
        ]

    def _read(self, access: Access) -> dict[str, Part]:
        names = self._names(access)
        if not names:
            return {}
        now = self._clock()
        out: dict[str, Part] = {}
        with self._data.role_cursor(access) as cur:
            done = threading.Event()
            limit = threading.Thread(target=self._limit, args=(cur, done), daemon=True)
            limit.start()
            try:
                for n in names:
                    # One part failing (or cancelled by the limit) keeps the others; after
                    # the limit every later statement is interrupted as well.
                    try:
                        out[n] = self._one(cur, n, now)
                    except Exception as err:
                        logger.info("Data freshness of %s not read: %s", n, type(err).__name__)
                        out[n] = Part("unknown")
            finally:
                done.set()
        return out

    def _limit(self, cur: Any, done: threading.Event) -> None:
        """From the limit on, interrupt the cursor again every 50 ms until the read ends:
        one interrupt would reach only the statement running at that moment."""
        if done.wait(self._timeout):
            return
        while True:
            cur.interrupt()
            if done.wait(0.05):
                return

    @staticmethod
    def _analysis(cur: duckdb.DuckDBPyConnection, now: datetime) -> Part:
        """The analysis from the run record, the one table read outside the views."""
        until = {"until": now + FUTURE_TOLERANCE}
        try:
            part = analysis_part(cur.execute(run_times(), until).fetchall(), now)
            if part is not None:
                return part
            # No run yet, or only runs in the future (a wrong clock).
            anything = f"SELECT 1 FROM {run_record()} LIMIT 1"  # noqa: S608
            return Part("unknown" if cur.execute(anything).fetchone() else "not_yet")
        except duckdb.BinderException as err:
            # Only an older lake may lack finding_type; any other missing column (a
            # renamed run_at) is an error. The message decides only the status and is
            # never logged; its first line names the missing column.
            missing = str(err).partition("\n")[0]
            older = 'column "finding_type" not found' in missing
            return Part("not_yet" if older else "unknown")
        except duckdb.CatalogException:
            return Part("not_yet")  # a lake from before the run record

    @staticmethod
    def _one(cur: duckdb.DuckDBPyConnection, name: str, now: datetime) -> Part:
        view, source, column, extra, days = _SQL[name]
        exists = cur.execute(
            "SELECT 1 FROM duckdb_views() WHERE temporary AND view_name = ?", [view]
        ).fetchone()
        if exists is None:
            return Part("not_yet")
        if name == "analysis":
            return Freshness._analysis(cur, now)
        # Fixed names from _SQL only; values go as parameters.
        cond = f" AND {extra}" if extra else ""
        newest = f"SELECT max({column}) FROM {source} WHERE {column} >= $since AND {column} <= $until{cond}"  # noqa: E501, S608
        past = f"SELECT 1 FROM {source} WHERE {column} <= $until{cond} LIMIT 1"  # noqa: S608
        anything = f"SELECT 1 FROM {source}{' WHERE ' + extra if extra else ''} LIMIT 1"  # noqa: S608
        until = {"until": now + FUTURE_TOLERANCE}
        try:
            # Values from the future (a wrong clock) never silence the warning.
            row = cur.execute(newest, {"since": now - timedelta(days=days), **until}).fetchone()
            last = row[0] if row else None
            if last is None:
                if cur.execute(past, until).fetchone() is not None:
                    return Part("stale", now - timedelta(days=days), beyond=True)
                # Only times in the future: a wrong clock, the age is not known.
                return Part("unknown" if cur.execute(anything).fetchone() else "not_yet")
        except (duckdb.BinderException, duckdb.CatalogException):
            # A missing column or table of a view is an error: the age must not silently
            # stop being watched (a view whose table is missing is never created).
            return Part("unknown")
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        return Part("ok", last)
