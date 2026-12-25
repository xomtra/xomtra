"""``xomtra-worker``: live stream and scheduled jobs in one process (ADR 050).

The lite edition (HA add-on, small machines) runs this instead of the Dagster daemon
and webserver. The jobs are the same functions of :mod:`xomtra_ingest.tasks` that the
Dagster jobs call, with the same schedules (``SCHEDULES``):

``ingest_hourly``    registries -> statistics -> SQLMesh run          hourly at :07
``retention_daily``  retention -> DuckLake maintenance                daily 03:30
``catalog_daily``    profile -> outside temperature -> correlations
                     -> anomalies                                     daily 04:15
``findings_weekly``  weekly snapshot of the findings                  Monday 07:00

Every five minutes the worker also restates silver for ranges the stream caught up
after a long outage (the Dagster sensor ``restate_after_catchup``).

Jobs run one at a time in a worker thread, so heavy jobs never compete for DuckLake
commits; the stream keeps running in the event loop. The nightly analysis
(``catalog_daily``) runs in a child process (:mod:`xomtra_ingest.isolated`): running out
of memory fails that run, not the stream, and the run records its peak memory
(``peak_rss_mib``, ADR 078 point 4). The next night's window follows these peaks, and a
run that runs out of memory is retried once with a window one step shorter. Runs and
the restate cursor are kept in the provisioning database (``worker.job_run``,
``worker.cursor``) of the ops role. A schedule missed while the worker was down runs
once after the start. When the lake's disk has less than ``min_free_ratio`` free, the
worker logs a warning and brings the retention forward (at most once a day); below
``stop_free_ratio`` the stream and the writing jobs pause until there is space again.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from hacore import analysis_window
from xomtra_ingest import isolated, tasks
from xomtra_ingest.settings import IngestSettings

logger = logging.getLogger(__name__)

RESTATE_JOB = "silver_restate"
RESTATE_CURSOR = "restate_after_catchup"
RESTATE_INTERVAL = timedelta(minutes=5)
HA_RETRIES = 3
HA_RETRY_DELAY = 30.0


# ---- schedules ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Schedule:
    """``minute`` past every hour, or at ``hour``:``minute``, optionally on ``weekday``
    (0 = Monday) only, in the worker's time zone."""

    job: str
    minute: int
    hour: int | None = None
    weekday: int | None = None

    def _matches(self, t: datetime) -> bool:
        return (
            t.minute == self.minute
            and (self.hour is None or t.hour == self.hour)
            and (self.weekday is None or t.weekday() == self.weekday)
        )

    def _candidates(self, start: datetime, step: int) -> Iterable[datetime]:
        # Whole hours around ``start``: at most 8 days of hours covers every schedule.
        base = start.replace(minute=self.minute, second=0, microsecond=0)
        for i in range(0, 8 * 24 + 1):
            yield base + timedelta(hours=step * i)

    def next_after(self, t: datetime) -> datetime:
        """First scheduled time strictly after ``t`` (aware datetime, any zone)."""
        for c in self._candidates(t, 1):
            if c > t and self._matches(c):
                return c
        raise AssertionError("unreachable: every schedule fires within a week")

    def previous_at_or_before(self, t: datetime) -> datetime:
        for c in self._candidates(t, -1):
            if c <= t and self._matches(c):
                return c
        raise AssertionError("unreachable: every schedule fires within a week")


SCHEDULES: tuple[Schedule, ...] = (
    Schedule("ingest_hourly", minute=7),
    Schedule("retention_daily", minute=30, hour=3),
    # After retention and maintenance, before the morning.
    Schedule("catalog_daily", minute=15, hour=4),
    # Monday morning, after the daily findings of Monday.
    Schedule("findings_weekly", minute=0, hour=7, weekday=0),
)


# ---- jobs ---------------------------------------------------------------------------


def _retry_ha[T](fn: Callable[[], T], *, sleep: Callable[[float], None] = time.sleep) -> T:
    """Steps that call Home Assistant: 3 retries with exponential backoff (as Dagster)."""
    for attempt in range(HA_RETRIES + 1):
        try:
            return fn()
        except (OSError, TimeoutError) as err:
            if attempt == HA_RETRIES:
                raise
            delay = HA_RETRY_DELAY * 2**attempt
            logger.warning("Home Assistant step failed (%s), retry in %.0f s", err, delay)
            sleep(delay)
    raise AssertionError("unreachable")


def _ingest_hourly(s: IngestSettings) -> dict[str, Any]:
    registries = _retry_ha(tasks.sync_registries)
    statistics = _retry_ha(lambda: tasks.sync_statistics(s))
    result = tasks.run_transform()
    return {
        "registries": registries,
        "statistics": statistics,
        "transform": {"applied": result.applied, "status": result.status},
    }


def _retention_daily(s: IngestSettings) -> dict[str, Any]:
    out = tasks.retention(s)
    tasks.lake_maintenance(s)
    return out


ANALYSIS_STEPS = ("catalog", "outside_temperature", "correlations", "anomalies")


@dataclass(frozen=True, slots=True)
class NightPlan:
    """What one child process of the nightly analysis runs (ADR 164 points 5 and 6)."""

    history: tuple[analysis_window.PastRun, ...] = ()
    step_down: int = 0
    first: str = ANALYSIS_STEPS[0]  # the steps before it are done
    duckdb_limits: tuple[tuple[str, str], ...] = ()  # of the steps that are retried
    stored_catalog: bool = False  # the profile failed: use the last one, if recent
    temp_directory: str | None = None


def _catalog_daily(s: IngestSettings, plan: NightPlan | None = None) -> dict[str, Any]:
    # Correlations and anomalies pick binary/enum states from the fresh profile. Each step
    # names itself and hands over its result, so a retry starts at the one that failed.
    plan = plan or NightPlan()
    run: dict[str, Callable[[], Any]] = {
        "catalog": lambda: tasks.profile_catalog(s),
        "outside_temperature": lambda: tasks.sync_outside_temperature(s),
        "correlations": lambda: tasks.find_correlations(
            s, history=plan.history, step_down=plan.step_down
        ),
        "anomalies": lambda: tasks.find_anomalies(s),
    }
    limits = dict(plan.duckdb_limits)
    out: dict[str, Any] = {}
    for step in ANALYSIS_STEPS[ANALYSIS_STEPS.index(plan.first) :]:
        isolated.set_phase(step)
        with tasks.analysis_step(limits.get(step), plan.temp_directory):
            if plan.stored_catalog and step in ("correlations", "anomalies"):
                tasks.require_recent_catalog()
            out[step] = run[step]()
        isolated.report_step(step, out[step])
    return out


def _findings_weekly(s: IngestSettings) -> dict[str, Any]:
    return tasks.snapshot_findings(s)


JOBS: dict[str, Callable[[IngestSettings], Any]] = {
    "ingest_hourly": _ingest_hourly,
    "retention_daily": _retention_daily,
    "catalog_daily": _catalog_daily,
    "findings_weekly": _findings_weekly,
}

# Jobs that run in a child process (the memory of the analysis grows with the number of
# series and the window, ADR 078).
ISOLATED_JOBS = frozenset({"catalog_daily"})
# The nightly analysis: its window follows the past runs, and a step that runs out of
# memory is repeated once with another DuckDB limit (ADR 078 point 4, ADR 164 point 5).
ANALYSIS_JOB = "catalog_daily"
RETRY_TRIGGER = "retry-out-of-memory"
STORED_CATALOG_TRIGGER = "stored-catalog"
# Runs that continue the night of the run before them.
SAME_NIGHT_TRIGGERS = frozenset({RETRY_TRIGGER, STORED_CATALOG_TRIGGER})
STORED_CATALOG_ERROR = (
    "the entity profile ran out of memory; correlations and anomalies used the stored one"
)
CORRELATIONS_PHASE = "correlations"
# Steps whose memory a shorter window lowers (None: the job named none).
WINDOW_PHASES = frozenset({CORRELATIONS_PHASE, None})
HISTORY_RUNS = 30  # about 14 nights, with the retries


def _mib(value: float | None) -> int | None:
    return None if value is None else round(value)


def _with_env_settings(fn: Callable[..., Any], *args: Any) -> Any:
    """Run ``fn`` in the child with settings read from its own environment (inherited
    from the worker), so no settings, tokens or passwords cross the pipe."""
    return fn(IngestSettings(), *args)


def past_runs(results: Iterable[Any]) -> tuple[analysis_window.PastRun, ...]:
    """The successful nightly analyses (newest first) from their results; stops at the
    first record without a window (before ADR 078) or one it cannot read."""
    out = []
    for r in results:
        try:
            w = r["correlations"][0]["window"]
            peak = r.get("peak_rss_mib")
            out.append(
                analysis_window.PastRun(
                    window_days=int(w["window_days"]),
                    mode=str(w["mode"]),
                    budget_mib=int(w["budget_mib"]),
                    peak_rss_mib=None if peak is None else int(peak),
                    after_oom=w.get("reason") in analysis_window.AFTER_OOM_REASONS,
                )
            )
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            break
    return tuple(out)


def failed_nights(outcomes: Iterable[tuple[str, str, Any]]) -> int:
    """Nights since the last success that ended out of memory in the correlations (newest
    first, ``(trigger, status, result)``): the next night starts one step shorter for each."""
    n = 0
    last_of_night = True
    for trigger, status, result in outcomes:
        if status == "success":
            break
        if (
            last_of_night
            and isinstance(result, dict)
            and result.get("out_of_memory")
            and result.get("phase") in WINDOW_PHASES
        ):
            n += 1
        last_of_night = trigger not in SAME_NIGHT_TRIGGERS
    return n


# ---- run store ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Run:
    run_id: int
    job: str
    trigger: str
    started_at: datetime
    finished_at: datetime | None
    status: str  # running | success | failure
    error: str | None = None


class RunStore(Protocol):
    def start(self, job: str, trigger: str) -> int: ...
    def finish(self, run_id: int, status: str, error: str | None, result: Any) -> None: ...
    def last_success(self, job: str) -> datetime | None: ...
    def recent(self, limit: int = 50) -> list[Run]: ...
    def outcomes(self, job: str, limit: int) -> list[tuple[str, str, Any]]: ...
    def get_cursor(self, name: str) -> str | None: ...
    def set_cursor(self, name: str, value: str) -> None: ...


@dataclass
class MemoryRunStore:
    """Run store in memory (tests, ``--no-store`` development runs)."""

    runs: list[Run] = field(default_factory=list)
    cursors: dict[str, str] = field(default_factory=dict)
    results: dict[int, Any] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def start(self, job: str, trigger: str) -> int:
        with self._lock:
            run = Run(len(self.runs) + 1, job, trigger, datetime.now(UTC), None, "running")
            self.runs.append(run)
            return run.run_id

    def finish(self, run_id: int, status: str, error: str | None, result: Any) -> None:
        with self._lock:
            old = self.runs[run_id - 1]
            self.runs[run_id - 1] = Run(
                old.run_id, old.job, old.trigger, old.started_at, datetime.now(UTC), status, error
            )
            self.results[run_id] = result

    def last_success(self, job: str) -> datetime | None:
        done = [r.started_at for r in self.runs if r.job == job and r.status == "success"]
        return max(done) if done else None

    def recent(self, limit: int = 50) -> list[Run]:
        return list(reversed(self.runs))[:limit]

    def outcomes(self, job: str, limit: int) -> list[tuple[str, str, Any]]:
        """``(trigger, status, result)`` of the finished runs of ``job``, newest first."""
        done = [r for r in reversed(self.runs) if r.job == job and r.status != "running"]
        return [(r.trigger, r.status, self.results.get(r.run_id)) for r in done[:limit]]

    def get_cursor(self, name: str) -> str | None:
        return self.cursors.get(name)

    def set_cursor(self, name: str, value: str) -> None:
        self.cursors[name] = value


class PostgresRunStore:
    """``worker.job_run`` and ``worker.cursor`` in the ops database (psycopg2).

    One connection, serialised. The schema comes from the migrations of the component
    ``ops`` (``xomtra-migrate``, ADR 101), which run before the worker. Runs left
    ``running`` by a killed worker are marked failed at start.
    """

    def __init__(self, dsn: str, *, keep_days: int = 90) -> None:
        import psycopg2  # noqa: PLC0415 - only needed with the database store

        self._conn = psycopg2.connect(dsn, connect_timeout=10)
        self._conn.autocommit = True
        self._lock = threading.Lock()
        with self._conn.cursor() as cur:
            cur.execute("SELECT to_regclass('worker.job_run') IS NOT NULL")
            if not cur.fetchone()[0]:
                self._conn.close()
                raise RuntimeError(
                    "The ops database has no table worker.job_run: run xomtra-migrate "
                    "first (ADR 101)"
                )
            cur.execute(
                "UPDATE worker.job_run SET status = 'failure', finished_at = now(), "
                "error = 'worker stopped during the run' WHERE status = 'running'"
            )
            cur.execute(
                "DELETE FROM worker.job_run WHERE started_at < now() - make_interval(days => %s)",
                (keep_days,),
            )

    def _one(self, sql: str, args: tuple[Any, ...]) -> tuple[Any, ...] | None:
        with self._lock, self._conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchone() if cur.description else None

    def start(self, job: str, trigger: str) -> int:
        row = self._one(
            "INSERT INTO worker.job_run (job, trigger, status) VALUES (%s, %s, 'running') "
            "RETURNING run_id",
            (job, trigger),
        )
        if row is None:
            raise RuntimeError("worker.job_run insert returned no id")
        return int(row[0])

    def finish(self, run_id: int, status: str, error: str | None, result: Any) -> None:
        self._one(
            "UPDATE worker.job_run SET finished_at = now(), status = %s, error = %s, "
            "result = %s::jsonb WHERE run_id = %s",
            (status, error, json.dumps(result, default=str), run_id),
        )

    def last_success(self, job: str) -> datetime | None:
        row = self._one(
            "SELECT max(started_at) FROM worker.job_run WHERE job = %s AND status = 'success'",
            (job,),
        )
        return row[0] if row else None

    def recent(self, limit: int = 50) -> list[Run]:
        with self._lock, self._conn.cursor() as cur:
            cur.execute(
                "SELECT run_id, job, trigger, started_at, finished_at, status, error "
                "FROM worker.job_run ORDER BY run_id DESC LIMIT %s",
                (limit,),
            )
            return [Run(*row) for row in cur.fetchall()]

    def outcomes(self, job: str, limit: int) -> list[tuple[str, str, Any]]:
        with self._lock, self._conn.cursor() as cur:
            cur.execute(
                "SELECT trigger, status, result FROM worker.job_run WHERE job = %s "
                "AND status <> 'running' ORDER BY run_id DESC LIMIT %s",
                (job, limit),
            )
            return [(str(t), str(st), res) for t, st, res in cur.fetchall()]

    def get_cursor(self, name: str) -> str | None:
        row = self._one("SELECT value FROM worker.cursor WHERE name = %s", (name,))
        return str(row[0]) if row else None

    def set_cursor(self, name: str, value: str) -> None:
        self._one(
            "INSERT INTO worker.cursor (name, value) VALUES (%s, %s) ON CONFLICT (name) "
            "DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
            (name, value),
        )

    def close(self) -> None:
        self._conn.close()


# ---- disk guard ---------------------------------------------------------------------


def free_ratio(path: str) -> float:
    usage = shutil.disk_usage(path)
    return usage.free / usage.total if usage.total else 1.0


def disk_gate(
    path: str | None, settings: IngestSettings, free: Callable[[str], float] = free_ratio
) -> Callable[[], bool] | None:
    """``can_write`` of the stream: False below ``worker_stop_free_ratio`` free on the
    lake's local disk; None (no gate) with object storage or a ratio of 0."""
    stop = settings.worker_stop_free_ratio
    if not path or stop <= 0:
        return None
    return lambda: free(path) >= stop


# ---- scheduler ----------------------------------------------------------------------


class Scheduler:
    """Runs the scheduled jobs one at a time; see the module docstring."""

    def __init__(
        self,
        settings: IngestSettings,
        store: RunStore,
        *,
        jobs: dict[str, Callable[[IngestSettings], Any]] | None = None,
        schedules: Iterable[Schedule] = SCHEDULES,
        disk_path: str | None = None,
        min_free_ratio: float = 0.10,
        stop_free_ratio: float = 0.0,
        restate: Callable[[datetime, datetime], None] = tasks.restate,
        pending_gaps: Callable[[int | None], list[tuple[datetime, datetime, int]]] = (
            tasks.pending_gaps
        ),
        free: Callable[[str], float] = free_ratio,
        isolated_jobs: Iterable[str] | None = None,
        time_zone: Callable[[], ZoneInfo] | None = None,
        memory_limit: Callable[[], int | None] | None = None,
    ) -> None:
        self.settings = settings
        # The limit of the analysis process; None: the budget of ADR 078 (the worker).
        # The Dagster job passes the container's limit less a reserve (ADR 125 point 4).
        self._memory_limit = memory_limit
        self.store = store
        self.jobs = JOBS if jobs is None else jobs
        # Own jobs (tests) run in the thread unless named: a child process needs jobs it
        # can pickle.
        self.isolated_jobs = frozenset(
            (ISOLATED_JOBS if jobs is None else ()) if isolated_jobs is None else isolated_jobs
        )
        self.schedules = tuple(schedules)
        # The effective time zone (ADR 108), asked on every pass of the loop; the resolver
        # reads the database at most every 10 minutes, so a change needs no restart.
        self._time_zone = time_zone or (lambda: settings.time_zone().zone)
        self.disk_path = disk_path
        self.min_free_ratio = min_free_ratio
        self.stop_free_ratio = stop_free_ratio
        self._restate = restate
        self._pending_gaps = pending_gaps
        self._free = free
        self._low_disk_retention: datetime | None = None
        self._stopping = asyncio.Event()

    @property
    def tz(self) -> ZoneInfo:
        return self._time_zone()

    def stop(self) -> None:
        self._stopping.set()

    # -- single runs (synchronous, called in the worker thread) --

    def disk_full(self) -> bool:
        """Less than ``stop_free_ratio`` free: writing jobs pause (ADR 072)."""
        if not self.disk_path or self.stop_free_ratio <= 0:
            return False
        return self._free(self.disk_path) < self.stop_free_ratio

    def run_job(self, job: str, trigger: str = "manual") -> bool:
        fn = self.jobs[job]
        if job != "retention_daily" and self.disk_full():
            logger.warning(
                "Job %s skipped: less than %.0f %% free on the lake's disk (%s)",
                job,
                self.stop_free_ratio * 100,
                self.disk_path,
            )
            return False
        run_id = self.store.start(job, trigger)
        started = time.monotonic()
        logger.info("Job %s started (%s)", job, trigger)
        if job in self.isolated_jobs:
            return self._run_analysis(job, fn, run_id, started)
        try:
            result = fn(self.settings)
        except Exception as err:
            logger.exception("Job %s failed", job)
            self.store.finish(run_id, "failure", f"{type(err).__name__}: {err}", None)
            return False
        self.store.finish(run_id, "success", None, result)
        logger.info("Job %s done in %.0f s", job, time.monotonic() - started)
        return True

    def _run_analysis(self, job: str, fn: Callable[..., Any], run_id: int, started: float) -> bool:
        """An isolated job; the nightly analysis gets its past runs, and a step that runs
        out of memory is repeated once (ADR 078 point 4, ADR 164 point 5)."""
        if job != ANALYSIS_JOB:
            return self._run_isolated(job, fn, run_id, started, ()) is True
        try:
            outcomes = self.store.outcomes(job, HISTORY_RUNS)
        except Exception:  # the run goes ahead with the table alone
            logger.exception(
                "Job %s: past runs not readable: the window follows the table alone, without "
                "the peaks of the past nights and the steps after running out of memory",
                job,
            )
            outcomes = []
        history = past_runs(r for _t, status, r in outcomes if status == "success")
        nights = failed_nights(outcomes)
        if nights:
            logger.warning(
                "Job %s: %d nights out of memory, starting as many steps shorter", job, nights
            )
        plan = NightPlan(history=history, step_down=nights)
        done = isolated.IsolatedResult({}, None)  # the steps finished by earlier runs
        while True:
            with tasks.analysis_temp_directory() as temp:
                plan = replace(plan, temp_directory=temp)
                end = self._run_isolated(job, fn, run_id, started, (plan,), done=done)
            if isinstance(end, bool):
                return end
            done = isolated.IsolatedResult(
                {**done.result, **end.steps},
                None,
                {
                    **done.phase_peaks_mib,
                    **{k: v for k, v in end.phase_peaks_mib.items() if k in end.steps},
                },
            )
            step = end.phase or plan.first
            limit = self._retry_limit(plan, step, end)
            if limit is not None:
                logger.warning(
                    "Job %s ran out of memory in %s: retry with DuckDB at %s", job, step, limit
                )
                limits = (*plan.duckdb_limits, (step, limit))
                plan = replace(plan, first=step, duckdb_limits=limits)
                trigger = RETRY_TRIGGER
            elif step == ANALYSIS_STEPS[0] and not plan.stored_catalog:  # at most once
                logger.warning("Job %s goes on with the entity profile of an earlier night", job)
                plan = replace(plan, first=ANALYSIS_STEPS[1], stored_catalog=True)
                trigger = STORED_CATALOG_TRIGGER
            else:
                return False
            run_id, started = self.store.start(job, trigger), time.monotonic()

    def _retry_limit(
        self, plan: NightPlan, step: str, err: isolated.IsolatedJobError
    ) -> str | None:
        """The DuckDB limit for the one retry of ``step``, None when there is none."""
        if step in dict(plan.duckdb_limits):
            return None
        try:
            return tasks.analysis_retry_limit(
                duckdb_ran_out=err.duckdb_memory, process_mib=self._process_limit()
            )
        except Exception:
            logger.exception("No DuckDB limit for a retry of the nightly analysis")
            return None

    def _process_limit(self) -> int | None:
        return self._memory_limit() if self._memory_limit else self._memory_limit_mib()

    def _run_isolated(
        self,
        job: str,
        fn: Callable[..., Any],
        run_id: int,
        started: float,
        args: tuple[Any, ...],
        *,
        done: isolated.IsolatedResult | None = None,
    ) -> bool | isolated.IsolatedJobError:
        """True on success, False on failure, the error when the child ran out of memory.
        ``done``: the steps of earlier runs of the night, part of the recorded result."""
        limit = self._process_limit()
        try:
            out = isolated.run_isolated(_with_env_settings, fn, *args, rss_limit_mib=limit)
        except isolated.IsolatedJobError as err:
            phase = f" in {err.phase}" if err.phase else ""
            logger.error("Job %s failed%s: %s", job, phase, err)  # noqa: TRY400 - the child logged it
            self.store.finish(
                run_id,
                "failure",
                f"{type(err).__name__}: {err}",
                {
                    "peak_rss_mib": _mib(err.peak_rss_mib),
                    "phase_peak_rss_mib": err.phase_peaks_mib,
                    "out_of_memory": err.out_of_memory,
                    "phase": err.phase,
                },
            )
            return err if err.out_of_memory else False
        except Exception as err:  # the child could not start (pickling, spawn)
            logger.exception("Job %s failed", job)
            self.store.finish(run_id, "failure", f"{type(err).__name__}: {err}", None)
            return False
        result, peak = out.result, out.peak_rss_mib
        if isinstance(result, dict):
            peaks = {**(done.phase_peaks_mib if done else {}), **out.phase_peaks_mib}
            peak = max([p for p in (peak, *peaks.values()) if p is not None], default=None)
            result = {
                **(done.result if done else {}),
                **result,
                "peak_rss_mib": _mib(peak),
                "phase_peak_rss_mib": peaks,
            }
        if any(isinstance(a, NightPlan) and a.stored_catalog for a in args):
            self.store.finish(run_id, "failure", STORED_CATALOG_ERROR, result)
            logger.error("Job %s: %s", job, STORED_CATALOG_ERROR)
            return False
        self.store.finish(run_id, "success", None, result)
        logger.info(
            "Job %s done in %.0f s, peak memory %s MiB",
            job,
            time.monotonic() - started,
            _mib(peak),
        )
        return True

    def _memory_limit_mib(self) -> int | None:
        """The memory limit of the analysis process (ADR 078 point 1b): the parent stops
        the child above it. Stored settings first, as the analysis reads them; when they
        cannot be read, the environment's budget applies, also to a fixed window."""
        try:
            return tasks.analysis_memory_limit_mib(self.settings)
        except Exception:
            logger.exception("Memory limit with the stored settings not readable")
        try:
            return tasks.analysis_memory_limit_mib(self.settings, stored=False)
        except Exception:  # the settings were validated at start: not expected
            fallback = analysis_window.DEFAULT_BUDGET_MIB.get(
                self.settings.edition.value, analysis_window.DEFAULT_BUDGET_MIB["lite"]
            )
            logger.exception("Memory limit not readable: the analysis gets %d MiB", fallback)
            return fallback

    def restate_caught_up(self) -> bool:
        """Restate silver for new catch-up gaps of the stream; False if none."""
        cursor = self.store.get_cursor(RESTATE_CURSOR)
        gaps = self._pending_gaps(int(cursor) if cursor else None)
        if not gaps:
            return False
        start = min(g[0] for g in gaps)
        end = max(g[1] for g in gaps)
        run_id = self.store.start(RESTATE_JOB, "catch-up")
        try:
            self._restate(start, end)
        except Exception as err:
            logger.exception("Restate after catch-up failed")
            self.store.finish(run_id, "failure", f"{type(err).__name__}: {err}", None)
            return True
        self.store.set_cursor(RESTATE_CURSOR, str(max(g[2] for g in gaps)))
        self.store.finish(
            run_id, "success", None, {"start": start.isoformat(), "end": end.isoformat()}
        )
        return True

    def check_disk(self, now: datetime) -> None:
        """Warn and bring the retention forward when the lake's disk runs full."""
        if not self.disk_path:
            return
        ratio = self._free(self.disk_path)
        if ratio >= self.min_free_ratio:
            return
        logger.warning(
            "Only %.0f %% free on the lake's disk (%s); shorten the retention (admin "
            "GUI, page Retention) or add space",
            ratio * 100,
            self.disk_path,
        )
        if self._low_disk_retention and now - self._low_disk_retention < timedelta(days=1):
            return
        self._low_disk_retention = now
        if "retention_daily" in self.jobs:
            self.run_job("retention_daily", "low-disk")

    def missed(self, now: datetime) -> list[str]:
        """Jobs whose last scheduled time passed without a successful run since."""
        local = now.astimezone(self.tz)
        out = []
        for s in self.schedules:
            due = s.previous_at_or_before(local)
            last = self.store.last_success(s.job)
            if last is None or last < due:
                out.append(s.job)
        return out

    def next_due(self, now: datetime) -> tuple[datetime, list[str]]:
        local = now.astimezone(self.tz)
        times = {s.job: s.next_after(local) for s in self.schedules}
        first = min(times.values())
        return first, [job for job, t in times.items() if t == first]

    # -- loop --

    async def _sleep_until(self, when: datetime) -> bool:
        """Sleep until ``when``; True if the worker is stopping."""
        delay = max(0.0, (when - datetime.now(UTC)).total_seconds())
        try:
            await asyncio.wait_for(self._stopping.wait(), timeout=delay)
        except TimeoutError:
            return False
        return True

    async def run(self) -> None:
        lock = asyncio.Lock()

        async def in_thread(fn: Callable[..., Any], *args: Any) -> Any:
            async with lock:
                return await asyncio.to_thread(fn, *args)

        for job in self.missed(datetime.now(UTC)):
            if self._stopping.is_set():
                return
            await in_thread(self.run_job, job, "missed")

        next_restate = datetime.now(UTC) + RESTATE_INTERVAL
        while not self._stopping.is_set():
            due, jobs = self.next_due(datetime.now(UTC))
            wake = min(due, next_restate)
            if await self._sleep_until(wake):
                return
            now = datetime.now(UTC)
            if now >= next_restate:
                next_restate = now + RESTATE_INTERVAL
                await in_thread(self.check_disk, now)
                await in_thread(self.restate_caught_up)
            if now >= due:
                for job in jobs:
                    await in_thread(self.run_job, job, "schedule")


async def run_worker(
    settings: IngestSettings,
    store: RunStore,
    stream: Any,
    *,
    prepare: Callable[[], None] = tasks.prepare_lake,
) -> None:
    """Stream and scheduler until SIGTERM/SIGINT (``stream.stop()``, ``scheduler.stop()``).

    The lake's schemas and tables are created first, alone: on a new lake the stream and
    a missed job would otherwise both create ``bronze`` and one of them fail on the
    DuckLake transaction conflict.
    """
    import signal  # noqa: PLC0415

    await asyncio.to_thread(prepare)
    tasks.log_memory_warnings(settings.edition.value)

    from hacore import lake  # noqa: PLC0415

    lake_settings = lake.LakeSettings.from_env()
    scheduler = Scheduler(
        settings,
        store,
        disk_path=lake_settings.local_data_path,
        min_free_ratio=settings.worker_min_free_ratio,
        stop_free_ratio=settings.worker_stop_free_ratio,
    )
    loop = asyncio.get_running_loop()

    def stop() -> None:
        stream.stop()
        scheduler.stop()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop)
    stream_task = asyncio.create_task(stream.run(), name="stream")
    scheduler_task = asyncio.create_task(scheduler.run(), name="scheduler")
    done, pending = await asyncio.wait(
        {stream_task, scheduler_task}, return_when=asyncio.FIRST_COMPLETED
    )
    # One part ended (stop, or an error): stop the other and report the error.
    stream.stop()
    scheduler.stop()
    await asyncio.gather(*pending, return_exceptions=True)
    for task in done:
        task.result()
