"""Ingest tasks shared by the CLI and the Dagster jobs (synchronous entry points)."""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import logging
import os
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb

from hacore import (
    analysis_window,
    anomalies,
    bronze,
    catalog,
    correlations,
    findings,
    ha_instance,
    ingest,
    lake,
    maintenance,
    memory,
    run_history,
    weather,
)
from hacore.client import HAClient
from hacore.data_account import DataAccountError, data_connection
from hacore.edition import Edition, edition_from_env
from xomtra_ingest import analysis_store, transform
from xomtra_ingest.settings import IngestSettings

logger = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True, slots=True)
class AnalysisStep:
    duckdb_limit: str | None = None  # None: the limit of the first run
    temp_directory: str | None = None


_gate: ha_instance.InstanceGate | None = None
# Set while a step of the nightly analysis runs (ADR 164).
_analysis: ContextVar[AnalysisStep | None] = ContextVar("analysis", default=None)
TEMP_PREFIX = "xomtra-analysis-"  # the cleanup removes nothing else
TEMP_LEFT_SECONDS = 24 * 3600
MAX_CATALOG_AGE = timedelta(hours=48)


def lake_fingerprint() -> frozenset[str]:
    """Fingerprint of the instance whose registries are in the lake (ADR 096)."""
    con = lake.connect(lake.LakeSettings.from_env(), read_only=True)
    try:
        return ha_instance.lake_fingerprint(con)
    finally:
        con.close()


def instance_gate(settings: IngestSettings | None = None) -> ha_instance.InstanceGate:
    """The data's Home Assistant instance (ADR 096), one gate per process."""
    global _gate  # noqa: PLW0603 - one per process, like the settings
    if _gate is None:
        store = (settings or IngestSettings()).instance_store()
        _gate = ha_instance.InstanceGate(store, by="ingest", lake_fp=lake_fingerprint)
    return _gate


def job_lake_settings() -> lake.LakeSettings:
    """Lake settings of the job processes: the DuckDB limit is at most the limit of the
    container less the reserve (ADR 125 point 3). Only here, not in the MCP server or the
    stream, whose limits keep their own ratio; SQLMesh (transform) does the same."""
    return memory.cap_lake_settings(lake.LakeSettings.from_env(), edition_from_env().value)


def job_memory_limit_mib() -> int | None:
    """The limit of the nightly analysis's child process in the Dagster job: the
    container's limit less ``XOMTRA_JOB_MEMORY_RESERVE`` (ADR 125 point 4), not the
    budget, which only chooses the window."""
    return memory.job_rss_limit_mib(memory.cgroup_limit_mib(), memory.job_reserve_mib())


def _analysis_duckdb_limits(s: lake.LakeSettings) -> tuple[str, str]:
    """The DuckDB limit of the nightly analysis and the most a retry may use (ADR 164). The
    add-on keeps its general limit: its process is bounded by the budget, not by a
    container's limit."""
    if edition_from_env() is not Edition.FULL:
        return s.memory_limit, s.memory_limit
    default = memory.DEFAULT_ANALYSIS_DUCKDB
    own = os.environ.get(memory.ANALYSIS_DUCKDB_ENV, "").strip() or default
    limit = memory.analysis_duckdb_limit(s.memory_limit, own, job_memory_limit_mib())
    # compose always sets the variable, so its default is not taken for a cap of the user.
    return limit, s.memory_limit if own == default else own


def analysis_lake_settings() -> lake.LakeSettings:
    """Lake settings of a step of the nightly analysis (ADR 164): its DuckDB limit, or the
    one of the retry, the temporary directory of the run and at most half of the free
    disk for it."""
    s = job_lake_settings()
    step = _analysis.get() or AnalysisStep()
    limit = step.duckdb_limit or _analysis_duckdb_limits(s)[0]
    temp = step.temp_directory or s.temp_directory
    size = s.max_temp_directory_size
    if temp:
        Path(temp).mkdir(parents=True, exist_ok=True)
        size = memory.temp_size_limit(size, shutil.disk_usage(temp).free // 2**20)
    return dataclasses.replace(
        s, memory_limit=limit, temp_directory=temp, max_temp_directory_size=size
    )


def analysis_retry_limit(*, duckdb_ran_out: bool, process_mib: int | None) -> str | None:
    """The DuckDB limit for the retry of a step, None when it would not help."""
    limit, most = _analysis_duckdb_limits(job_lake_settings())
    return memory.retry_duckdb_limit(
        limit, duckdb_ran_out=duckdb_ran_out, most=most, process_mib=process_mib
    )


@contextmanager
def analysis_temp_directory() -> Iterator[str | None]:
    """A directory for the temporary files of one run, removed also when its process was
    killed; None without a configured one. Removes what a stopped container left."""
    base = os.environ.get("XOMTRA_DUCKDB_TEMP_DIR", "").strip()
    if not base:
        yield None
        return
    try:
        Path(base).mkdir(parents=True, exist_ok=True)
        for old in Path(base).glob(f"{TEMP_PREFIX}*"):
            if time.time() - old.stat().st_mtime > TEMP_LEFT_SECONDS:
                shutil.rmtree(old, ignore_errors=True)
        path = tempfile.mkdtemp(prefix=TEMP_PREFIX, dir=base)
    except OSError:  # the step reports it in the record of the run
        logger.exception("No directory of its own for the temporary files of the analysis")
        yield None
        return
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@contextmanager
def analysis_step(duckdb_limit: str | None, temp_directory: str | None) -> Iterator[None]:
    """What :func:`open_lake` connects with in one step of the nightly analysis."""
    token = _analysis.set(AnalysisStep(duckdb_limit, temp_directory))
    try:
        yield
    finally:
        _analysis.reset(token)


class StoredCatalogError(RuntimeError):
    """No entity profile recent enough for the correlations and anomalies."""


def require_recent_catalog(now: datetime | None = None) -> None:
    """Refuses a stored profile that is missing or older than 48 hours (ADR 164 point 6)."""
    with open_lake() as con:
        catalog.ensure_schema(con)
        row = con.execute(
            f"SELECT max(profiled_at) FROM {lake.LAKE_ALIAS}.{catalog.SCHEMA}.{catalog.ENTITY}"  # noqa: S608
        ).fetchone()
    profiled = row[0] if row else None
    if profiled is None:
        raise StoredCatalogError("there is no stored entity profile to use")
    if (now or datetime.now(UTC)) - profiled > MAX_CATALOG_AGE:
        raise StoredCatalogError(f"the stored entity profile is too old ({profiled:%Y-%m-%d})")


def _analysis_step[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """A step of the nightly analysis: :func:`open_lake` connects with its limit."""

    @functools.wraps(fn)
    def step(*args: P.args, **kwargs: P.kwargs) -> R:
        now = _analysis.get() or AnalysisStep()
        with analysis_step(now.duckdb_limit, now.temp_directory):
            return fn(*args, **kwargs)

    return step


def log_memory_warnings(edition: str | None = None) -> list[str]:
    """Warnings at the start of a job process (ADR 125 point 5): host RAM under the
    minimum of the edition, swap of the container not limited. Own cgroup only."""
    try:
        warnings = memory.startup_warnings(
            edition or edition_from_env().value,
            analysis_window.mem_total_mib(),
            memory.cgroup_limit_mib(),
            memory.swap_limited(),
        )
    except Exception:  # a check, never a reason not to start
        logger.exception("Memory check failed (ADR 125)")
        return []
    for text in warnings:
        logger.warning("Memory: %s (ADR 125)", text)
    return warnings


@contextmanager
def open_lake() -> Iterator[duckdb.DuckDBPyConnection]:
    if instance_gate().resetting():
        raise ha_instance.DataResetError(
            "The data are being reset in the admin GUI (ADR 096); try again afterwards"
        )
    con = lake.connect(analysis_lake_settings() if _analysis.get() else job_lake_settings())
    try:
        bronze.ensure_schema(con)
        # Finding tables with the columns of this release, before any analysis runs:
        # the MCP server reads them right after an upgrade (ADR 062: p_value,
        # explained_by).
        correlations.ensure_schema(con)
        findings.ensure_schema(con)
        yield con
    finally:
        con.close()


def prepare_lake() -> None:
    """Create the schemas and tables of :func:`open_lake` once, before anything writes."""
    with open_lake():
        pass


def _with_ha[T](
    fn: Callable[[HAClient, duckdb.DuckDBPyConnection], Awaitable[T]],
    settings: IngestSettings | None = None,
) -> T:
    url, token = (settings or IngestSettings()).require_ha()

    gate = instance_gate(settings)

    async def run() -> T:
        with open_lake() as con:
            async with data_connection(url, token) as ha:
                # Nothing of another Home Assistant instance reaches the lake (ADR 096).
                await ha_instance.verify_connection(gate, ha, url)
                return await fn(ha, con)

    return asyncio.run(run())


def sync_registries() -> dict[str, int]:
    return _with_ha(ingest.sync_registries).written


def sync_statistics(
    settings: IngestSettings | None = None, start: datetime | None = None
) -> dict[str, int]:
    """Statistics newer than what is stored, or everything Home Assistant still has since
    ``start`` (rows already stored are skipped)."""
    s = settings or IngestSettings()
    # First run: fetch what HA still has, but nothing the retention would delete again.
    lookback = {
        period: min(ingest.DEFAULT_LOOKBACK[period], s.retention.statistics[period])
        for period in ingest.DEFAULT_LOOKBACK
    }

    async def fetch(ha: HAClient, con: duckdb.DuckDBPyConnection) -> ingest.SyncResult:
        # Before the first transform silver has nothing to restate: it is built from all
        # of bronze.
        late = _silver_entities_in(con)
        return await ingest.sync_statistics(
            ha, con, start=start, lookback=lookback, labels=s.labels, note_late=late
        )

    return _with_ha(fetch, s).written


def backfill_history(
    start: datetime, end: datetime | None = None, settings: IngestSettings | None = None
) -> dict[str, int]:
    s = settings or IngestSettings()
    stop = end or datetime.now(UTC)
    return _with_ha(
        lambda ha, con: ingest.backfill_history(ha, con, start, stop, labels=s.labels), s
    ).written


def pending_gaps(after_us: int | None) -> list[tuple[datetime, datetime, int]]:
    """Late ranges noted by the stream or the statistics sync after ``after_us``."""
    with open_lake() as con:
        return bronze.gaps_since(con, after_us)


def run_transform() -> transform.TransformResult:
    return transform.apply_and_run()


def restate(start: datetime, end: datetime) -> None:
    transform.restate(start, end)


def retention(settings: IngestSettings | None = None) -> dict[str, Any]:
    """Delete rows older than the retention periods; a period stored in the admin GUI
    wins over the environment (ADR 094) and is read again on every run."""
    s = analysis_store.with_overrides(settings or IngestSettings())
    with open_lake() as con:
        result = maintenance.apply_retention(con, s.retention)
    return {
        "cutoffs": {k: v.isoformat() for k, v in result.cutoffs.items()},
        "deleted": result.deleted,
    }


def lake_maintenance(settings: IngestSettings | None = None) -> None:
    s = settings or IngestSettings()
    with open_lake() as con:
        maintenance.compact_and_expire(con, timedelta(days=s.snapshot_retention_days))


def _silver_entities_in(con: duckdb.DuckDBPyConnection) -> bool:
    try:
        con.execute(f"SELECT 1 FROM {lake.LAKE_ALIAS}.silver.entities LIMIT 0")  # noqa: S608
    except duckdb.CatalogException:
        return False
    return True


def _has_silver_entities() -> bool:
    """Whether silver.entities exists (SQLMesh publishes it as a view)."""
    with open_lake() as con:
        return _silver_entities_in(con)


@_analysis_step
def profile_catalog(settings: IngestSettings | None = None) -> dict[str, Any]:
    s = settings or IngestSettings()
    # A new installation has no silver before its first hourly ingest (:07); the catalog
    # profiles silver, so build it first instead of failing on a missing table.
    if not _has_silver_entities():
        logger.info("No silver yet (new installation): running the ingest sync first")
        sync_registries()
        sync_statistics(s)
        run_transform()
        if not _has_silver_entities():
            raise RuntimeError(
                "silver.entities does not exist even after the ingest sync: check that "
                "Home Assistant is connected (admin GUI, Overview) and see "
                "`xomtra-ingest sync`"
            )
    with open_lake() as con:
        result = catalog.profile(con, window=timedelta(days=s.catalog_window_days))
    return {"entities": result.entities, "drift": result.drift}


@_analysis_step
def sync_outside_temperature(settings: IngestSettings | None = None) -> dict[str, Any]:
    """Open-Meteo archive of the outside temperature at the HA home (ADR 043).

    A failure is reported, not raised: the correlations run without the older hours.
    """
    s = settings or IngestSettings()
    if not s.open_meteo_enabled:
        return {"skipped": "XOMTRA_OPEN_METEO_ENABLED is off"}

    async def home(ha: HAClient, _con: duckdb.DuckDBPyConnection) -> tuple[float, float]:
        config = await ha.get_config()
        return float(config["latitude"]), float(config["longitude"])

    try:
        lat, lon = _with_ha(home, s)
        fetch = functools.partial(weather.fetch_archive, url=s.open_meteo_url)
        with open_lake() as con:
            days = max(s.correlation_windows_days) + 1
            result = weather.sync(con, lat, lon, days=days, fetch=fetch)
    except (OSError, ValueError, KeyError, DataAccountError) as err:  # network, JSON, config
        logger.warning("Open-Meteo archive not updated: %s", err)
        return {"error": str(err)}
    return result.as_dict()


def analysis_memory_limit_mib(
    settings: IngestSettings | None = None, *, stored: bool = True
) -> int | None:
    """The limit of the nightly analysis process in MiB: its memory budget (ADR 078
    points 1b, 2) in ``auto``; None with a fixed window, which runs as it is, even above
    the budget. Without the stored settings (``stored`` False: they could not be read)
    the window they may set is unknown, so the budget applies in both modes."""
    s = settings or IngestSettings()
    if stored:
        s = analysis_store.with_overrides(s)
        if s.analysis_window != "auto":
            return None
    ram = analysis_window.mem_total_mib()
    cgroup_mib = memory.cgroup_limit_mib()
    return analysis_window.budget(
        s.edition.value,
        s.analysis_memory_budget,
        ram,
        cgroup_mib=cgroup_mib,
        reserve_mib=memory.reserve_mib(s.edition.value),
    ).mib


def correlation_windows(
    s: IngestSettings,
    series: int,
    ram_mib: int | None,
    *,
    history: Sequence[analysis_window.PastRun] = (),
    step_down: int = 0,
    cgroup_mib: int | None = None,
) -> tuple[list[int], analysis_window.WindowChoice]:
    """Windows of this run and the choice of the long one (ADR 078).

    The chosen window replaces the longest of ``correlation_windows_days``; ``auto``
    never goes beyond that configured window, a fixed window is used as it is. The
    shorter configured windows stay, capped at the chosen one. In ``auto`` the past
    nights (``history``, newest first) cap the window (point 4); ``step_down`` shortens
    it in both modes, for the nights after running out of memory. ``cgroup_mib``: the limit of the
    container, an upper bound of the safe limit (ADR 125 point 3).
    """
    b = analysis_window.budget(
        s.edition.value,
        s.analysis_memory_budget,
        ram_mib,
        cgroup_mib=cgroup_mib,
        reserve_mib=memory.reserve_mib(s.edition.value),
    )
    longest = max(s.correlation_windows_days)
    allowed = tuple(sorted({w for w in analysis_window.WINDOWS if w < longest} | {longest}))
    choice = analysis_window.choose(
        series,
        b,
        fixed=None if s.analysis_window == "auto" else int(s.analysis_window),
        max_series=correlations.MAX_SERIES,
        windows=allowed,
    )
    if choice.mode == "auto":
        cap, why = analysis_window.guard(history, b.mib)
        if cap is not None:
            choice = analysis_window.shorten(choice, cap, why)
    if step_down:
        shorter = analysis_window.step(choice.window_days, -step_down, allowed)
        choice = analysis_window.shorten(choice, shorter, analysis_window.STARTED_SHORTER_REASON)
    windows = [
        choice.window_days if d == longest else min(d, choice.window_days)
        for d in s.correlation_windows_days
    ]
    return sorted(set(windows), reverse=True), choice


@_analysis_step
def find_correlations(
    settings: IngestSettings | None = None,
    *,
    history: Sequence[analysis_window.PastRun] = (),
    step_down: int = 0,
) -> list[dict[str, Any]]:
    """Correlations for the windows the memory budget allows (ADR 042, 078), findings in
    catalog.finding; findings of windows no longer computed are removed. ``history``
    and ``step_down``: see :func:`correlation_windows`."""
    s = analysis_store.with_overrides(settings or IngestSettings())
    out = []
    with open_lake() as con:
        base = correlations.CorrelationParams(
            outside_temp=s.correlation_outside_temp or None,
            # the effective zone (ADR 108): XOMTRA_TIMEZONE is empty unless set
            timezone=s.time_zone().name,
            labels=s.labels,
        )
        # Counted over 30 days, which is enough for every window: clean() keeps only
        # series with data in the last 3 days, so a longer window never analyses more.
        series = correlations.count_series(con, base)
        windows, choice = correlation_windows(
            s,
            series,
            analysis_window.mem_total_mib(),
            history=history,
            step_down=step_down,
            cgroup_mib=memory.cgroup_limit_mib(),
        )
        logger.info("Correlation windows %s: %s", windows, choice.as_dict())
        if choice.over_safe_limit:
            logger.warning(
                "The analysis may use more memory than the host safely allows "
                "(estimate %s MiB, budget %s MiB, safe limit %s MiB)",
                choice.estimate_mib,
                choice.budget_mib,
                choice.safe_mib,
            )
        _acknowledge(con, s)
        for days in windows:
            params = correlations.CorrelationParams(
                window_days=days,
                max_series=choice.max_series,
                max_lag=s.correlation_max_lag_hours,
                min_coverage=s.correlation_min_coverage,
                min_r=s.correlation_min_r,
                max_q=s.correlation_max_q,
                top=s.correlation_top,
                outside_temp=s.correlation_outside_temp or None,
                timezone=s.time_zone().name,
                labels=s.labels,
                method=s.correlation_method,
                structure_display=s.correlation_structure_display,
            )
            limit = correlations.WindowLimit(
                mode=choice.mode,
                reason=(
                    choice.reason if days == choice.window_days else correlations.CONFIGURED_WINDOW
                ),
                series_dropped=choice.series_dropped,
                series_candidates=choice.series,
                budget_mib=choice.budget_mib,
                estimate_mib=choice.estimate_mib,
                safe_mib=choice.safe_mib,
                over_safe_limit=choice.over_safe_limit,
                slot=run_history.slot_of(days, windows),
            )
            result = correlations.run(con, params, limit=limit)
            out.append({**result.as_dict(), "window": choice.as_dict()})
        # Only once the new windows are written: a failed run keeps the old findings.
        correlations.drop_other_windows(con, windows)
        _dismiss(con, s)
    return out


def _acknowledge(con: duckdb.DuckDBPyConnection, s: IngestSettings) -> None:
    """Before a run: the drops an administrator confirmed (ADR 165 part C). When it fails,
    the analysis still runs and the warning stays."""
    try:
        applied = run_history.apply_acknowledgements(
            con, analysis_store.load_drop_acknowledgements(s), now=datetime.now(UTC)
        )
    except duckdb.Error:
        logger.exception("Confirmed drops of the findings not applied")
        return
    if applied:
        logger.info("Confirmed drops of the findings applied: %d", applied)


def _dismiss(con: duckdb.DuckDBPyConnection, s: IngestSettings) -> None:
    """Flag the findings the user dismissed in the admin GUI (ADR 060 point 6)."""
    flagged = findings.apply_dismissals(con, analysis_store.load_dismissals(s))
    if flagged:
        logger.info("Findings flagged dismissed: %d", flagged)


@_analysis_step
def find_anomalies(settings: IngestSettings | None = None) -> dict[str, Any]:
    """Anomalies and change points of single entities (ADR 046) into catalog.finding."""
    s = analysis_store.with_overrides(settings or IngestSettings())
    if not s.anomalies_enabled:
        # Recorded as done, so a switched-off part never reads as a stale analysis; a
        # lake that cannot be opened does not fail a part that is switched off.
        try:
            with open_lake() as con:
                _anomalies_done(con, s)
        except Exception as err:
            logger.warning("Run of the switched-off anomalies not recorded: %s", type(err).__name__)
        return {"skipped": "XOMTRA_ANOMALIES_ENABLED is off"}
    params = anomalies.AnomalyParams(
        baseline_days=s.anomaly_baseline_days,
        recent_days=s.anomaly_recent_days,
        z_threshold=s.anomaly_z,
        changepoint_days=s.changepoint_window_days,
        changepoint_recent_days=min(s.changepoint_recent_days, s.changepoint_window_days),
        changepoint_min_shift=s.changepoint_min_shift,
        min_coverage=s.correlation_min_coverage,
        top=s.anomaly_top,
        outside_temp=s.correlation_outside_temp or None,
        timezone=s.time_zone().name,
        labels=s.labels,
        method=s.anomaly_method,
        max_q=s.anomaly_max_q,
        z_cap=s.anomaly_z_cap,
    )
    with open_lake() as con:
        _acknowledge(con, s)
        # anomalies.run records its own run (ADR 135 point 1), at the time of the run.
        result = anomalies.run(con, params).as_dict()
        _dismiss(con, s)
        return result


def _anomalies_done(con: duckdb.DuckDBPyConnection, s: IngestSettings) -> None:
    """The run record of anomalies and change points (ADR 135 point 1)."""
    correlations.record_done(
        con,
        finding_type="anomaly",
        window_days=s.anomaly_baseline_days,
        now=datetime.now(UTC),
    )


def snapshot_findings(settings: IngestSettings | None = None) -> dict[str, Any]:
    """Weekly snapshot of the current findings (ADR 048)."""
    s = settings or IngestSettings()
    with open_lake() as con:
        return findings.snapshot_week(
            con, timezone=s.time_zone().name, keep_weeks=s.findings_weekly_keep_weeks
        ).as_dict()


def parse_time(value: str) -> datetime:
    """ISO date/datetime (UTC if no offset) or a relative ``<n>d`` (days ago)."""
    if value.endswith("d") and value[:-1].isdigit():
        return datetime.now(UTC) - timedelta(days=int(value[:-1]))
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
