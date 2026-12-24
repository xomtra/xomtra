"""Dagster code location of xomtra ingest.

Jobs
    ``ingest_hourly``     registries -> statistics -> SQLMesh run (scheduled hourly)
    ``retention_daily``   retention -> DuckLake maintenance (scheduled daily)
    ``catalog_daily``     entity profile and drift into ``catalog.*``, the Open-Meteo
                          outside temperature archive (if enabled), correlations
                          between entities, then anomalies and change points of single
                          entities into ``catalog.finding`` (scheduled daily); in a
                          child process with the worker's run history (ADR 125)
    ``findings_weekly``   snapshot of the findings of the week just ended into
                          ``catalog.finding_weekly`` (scheduled on Monday morning)
    ``history_backfill``  state history of a range from the HA recorder (manual)
    ``silver_restate``    recompute silver for a range (manual, or the sensor
                          ``restate_after_catchup`` after a long stream outage)

The live ``state_changed`` stream is a separate long-running service (``xomtra-ingest
stream``), not a Dagster job. Runs are serialised by the queued run coordinator
(``dagster.yaml``) so that heavy jobs never compete for DuckLake commits.
"""

from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta

from dagster import (
    Backoff,
    Config,
    DefaultScheduleStatus,
    DefaultSensorStatus,
    Definitions,
    Failure,
    In,
    JobDefinition,
    Nothing,
    OpExecutionContext,
    RetryPolicy,
    RunRequest,
    ScheduleDefinition,
    ScheduleEvaluationContext,
    SensorEvaluationContext,
    SensorResult,
    SkipReason,
    job,
    op,
    sensor,
)

from xomtra_ingest import tasks, worker
from xomtra_ingest.settings import IngestSettings

HA_RETRY = RetryPolicy(max_retries=3, delay=30, backoff=Backoff.EXPONENTIAL)


class RangeConfig(Config):
    start: str = "10d"
    """ISO date/time (UTC if no offset) or '<n>d' for n days ago."""
    end: str = ""
    """ISO date/time; empty = now."""

    def bounds(self) -> tuple[datetime, datetime]:
        start = tasks.parse_time(self.start)
        end = tasks.parse_time(self.end) if self.end else datetime.now(UTC)
        return start, end


@op(retry_policy=HA_RETRY)
def sync_registries(context: OpExecutionContext) -> None:
    context.log.info(f"Registry changes written: {tasks.sync_registries()}")


@op(ins={"after": In(Nothing)}, retry_policy=HA_RETRY)
def sync_statistics(context: OpExecutionContext) -> None:
    context.log.info(f"Statistics written: {tasks.sync_statistics()}")


@op(ins={"after": In(Nothing)})
def transform(context: OpExecutionContext) -> None:
    result = tasks.run_transform()
    context.log.info(f"SQLMesh: applied={result.applied} status={result.status}")


@op(retry_policy=HA_RETRY)
def backfill_history(context: OpExecutionContext, config: RangeConfig) -> None:
    start, end = config.bounds()
    context.log.info(f"States written: {tasks.backfill_history(start, end)}")
    tasks.restate(start, end)


@op
def restate_silver(context: OpExecutionContext, config: RangeConfig) -> None:
    start, end = config.bounds()
    tasks.restate(start, end)
    context.log.info(f"Restated silver {start.isoformat()} .. {end.isoformat()}")


@op
def retention(context: OpExecutionContext) -> None:
    context.log.info(f"Retention: {tasks.retention()}")


@op(ins={"after": In(Nothing)})
def lake_maintenance(context: OpExecutionContext) -> None:
    tasks.lake_maintenance()
    context.log.info("DuckLake maintenance done")


@job(tags={"dagster/max_retries": 1})
def ingest_hourly() -> None:
    transform(after=sync_statistics(after=sync_registries()))


@job
def retention_daily() -> None:
    lake_maintenance(after=retention())


def run_store() -> worker.RunStore:
    """The run history of the worker (``worker.job_run`` in the ops database, the
    existing ops role): the analysis's past nights, peaks and retries (ADR 125)."""
    s = IngestSettings()
    return worker.PostgresRunStore(s.ops_pg_uri(s.worker_pg_db), keep_days=s.worker_runs_keep_days)


@op
def analyse_isolated(context: OpExecutionContext) -> None:
    """Profile, outside temperature, correlations and anomalies in a child process, as in
    the worker (ADR 125 point 4): a run out of memory ends the child, not the daemon;
    the peak of each step goes into the run history, and a step out of memory is
    repeated once with another DuckDB limit (ADR 164). The child is stopped above the
    container's limit less ``XOMTRA_JOB_MEMORY_RESERVE``."""
    store = run_store()
    try:
        scheduler = worker.Scheduler(
            IngestSettings(), store, memory_limit=tasks.job_memory_limit_mib
        )
        ok = scheduler.run_job(worker.ANALYSIS_JOB, "dagster")
        last = [r for r in store.recent(5) if r.job == worker.ANALYSIS_JOB][:1]
    finally:
        close = getattr(store, "close", None)
        if close is not None:
            close()
    if not ok:
        error = last[0].error if last else "see the log"
        raise Failure(f"The nightly analysis failed: {error}")
    context.log.info("Nightly analysis done (run history: worker.job_run)")


@job
def catalog_daily() -> None:
    # Correlations and anomalies pick binary/enum states from the fresh profile.
    analyse_isolated()


@op
def snapshot_findings(context: OpExecutionContext) -> None:
    context.log.info(f"Weekly findings: {tasks.snapshot_findings()}")


@job
def findings_weekly() -> None:
    snapshot_findings()


@job
def history_backfill() -> None:
    backfill_history()


@job
def silver_restate() -> None:
    restate_silver()


@sensor(
    job=silver_restate,
    minimum_interval_seconds=300,
    default_status=DefaultSensorStatus.RUNNING,
)
def restate_after_catchup(context: SensorEvaluationContext) -> SensorResult | SkipReason:
    """Restate silver for ranges the stream caught up after a long outage (ADR 031)."""
    after = int(context.cursor) if context.cursor else None
    gaps = tasks.pending_gaps(after)
    if not gaps:
        return SkipReason("No new catch-up gaps")
    start = min(g[0] for g in gaps)
    end = max(g[1] for g in gaps)
    cursor = str(max(g[2] for g in gaps))
    config = {"start": start.isoformat(), "end": end.isoformat()}
    return SensorResult(
        run_requests=[
            RunRequest(
                run_key=f"catchup-{cursor}",
                run_config={"ops": {"restate_silver": {"config": config}}},
            )
        ],
        cursor=cursor,
    )


def ha_connected(_context: object = None) -> bool:
    return IngestSettings().ha_resolver().get() is not None


def local_time(
    hour: int, minute: int, weekday: int | None = None
) -> Callable[[ScheduleEvaluationContext], bool]:
    """``should_execute`` of a schedule ticking every 15 minutes in UTC: True only in the
    quarter hour of ``hour``:``minute`` (on ``weekday``, 0 = Monday) in the effective time
    zone (ADR 108). The time zone is read at every tick, so a change (or the first
    connection to Home Assistant) needs no restart; in the hour repeated at the end of
    daylight saving time only the first pass counts."""

    def should_execute(context: ScheduleEvaluationContext) -> bool:
        at = context.scheduled_execution_time or datetime.now(UTC)
        zone = IngestSettings().time_zone().zone
        # The quarter hour that starts at the local time of the day; fold 0 takes the first
        # pass of a repeated hour and maps a skipped time to just after the gap.
        due = datetime.combine(at.astimezone(zone).date(), time(hour, minute // 15 * 15), zone)
        start = due.astimezone(UTC)
        return start <= at < start + timedelta(minutes=15) and (
            weekday is None or due.weekday() == weekday
        )

    return should_execute


def _daily(
    job: JobDefinition, hour: int, minute: int, weekday: int | None = None
) -> ScheduleDefinition:
    return ScheduleDefinition(
        job=job,
        cron_schedule="*/15 * * * *",
        execution_timezone="UTC",
        default_status=DefaultScheduleStatus.RUNNING,
        should_execute=local_time(hour, minute, weekday),
        # Read by the test that keeps the worker's schedules the same.
        description=f"{minute} {hour} * * {'*' if weekday is None else (weekday + 1) % 7} local",
    )


def build_definitions() -> Definitions:
    return Definitions(
        jobs=[
            ingest_hourly,
            retention_daily,
            catalog_daily,
            findings_weekly,
            history_backfill,
            silver_restate,
        ],
        sensors=[restate_after_catchup],
        schedules=[
            ScheduleDefinition(
                job=ingest_hourly,
                cron_schedule="7 * * * *",
                execution_timezone="UTC",
                default_status=DefaultScheduleStatus.RUNNING,
                # No failed runs before Home Assistant is connected (ADR 077).
                should_execute=ha_connected,
            ),
            _daily(retention_daily, 3, 30),
            # After retention and maintenance, before the morning.
            _daily(catalog_daily, 4, 15),
            # Monday morning, after the daily findings of Monday.
            _daily(findings_weekly, 7, 0, weekday=0),
        ],
    )


# Loaded by the daemon and by each run process: the memory check of ADR 125 point 5.
tasks.log_memory_warnings()
defs = build_definitions()
