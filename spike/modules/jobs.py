"""D08: backup jobs per client: how many succeed, and is the last backup fresh enough.

Works on three tables of the source, named as in ``spike/synth/commcell.py``: ``jobs``,
``clients`` and ``plans``. All times are unix seconds in UTC.

- **Success rate:** completed / (completed + failed) of the jobs that ended in the window.
  Any other status counts to ``other`` and not to the rate.
- **Recovery point:** the start of a completed job, usable from the end of that job. What
  changed on the client after the start is not in the backup.
- **RPO:** broken while the newest usable recovery point is older than ``rpo_hours`` of the
  plan plus ``grace_hours``. Nightly jobs do not start on the second, so a plan of 24 hours
  without a grace would be broken every night.
- What was before the first completed job of the window is unknown, not broken.
"""

import duckdb

from spike.modules.episodes import Row, episodes, rows

FAILURES = """
SELECT client_id AS entity, start_utc AS at_utc, job_id AS seq,
    CASE status WHEN 'failed' THEN true WHEN 'completed' THEN false END AS bad
FROM jobs WHERE end_utc BETWEEN $since AND $until
"""

SUMMARY = """
WITH counted AS (
    SELECT client_id,
        count(*) FILTER (WHERE status = 'completed') AS completed,
        count(*) FILTER (WHERE status = 'failed') AS failed,
        count(*) FILTER (WHERE status NOT IN ('completed', 'failed') OR status IS NULL) AS other,
        max(start_utc) FILTER (WHERE status = 'completed') AS recovery_point_utc
    FROM jobs WHERE end_utc BETWEEN $since AND $until
    GROUP BY client_id
), joined AS (
    SELECT c.client_id, p.rpo_hours, j.recovery_point_utc,
        coalesce(j.completed, 0) AS completed,
        coalesce(j.failed, 0) AS failed,
        coalesce(j.other, 0) AS other,
        ($until - j.recovery_point_utc) / 3600 AS age_hours
    FROM clients c
    LEFT JOIN plans p USING (plan_id)
    LEFT JOIN counted j USING (client_id)
)
SELECT client_id, completed, failed, other,
    completed / nullif(completed + failed, 0) AS success_rate,
    recovery_point_utc, age_hours, rpo_hours,
    CASE
        WHEN recovery_point_utc IS NULL THEN 'no_backup'
        WHEN rpo_hours IS NULL THEN 'no_rpo'
        WHEN age_hours > rpo_hours + $grace_hours THEN 'broken'
        ELSE 'met'
    END AS rpo
FROM joined ORDER BY client_id
"""

RPO_BREAKS = """
WITH points AS (
    SELECT client_id, start_utc, end_utc FROM jobs
    WHERE status = 'completed' AND end_utc BETWEEN $since AND $until
), newest AS (
    -- A long job can end after a later one: only a newer recovery point counts.
    SELECT client_id, start_utc, end_utc FROM points
    QUALIFY start_utc > coalesce(max(start_utc) OVER (
        PARTITION BY client_id ORDER BY end_utc, start_utc DESC
        ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), -1)
), spans AS (
    SELECT client_id,
        start_utc + (p.rpo_hours + $grace_hours) * 3600 AS broken_from_utc,
        lead(end_utc) OVER (PARTITION BY client_id ORDER BY end_utc) AS next_utc
    FROM newest JOIN clients USING (client_id) JOIN plans p USING (plan_id)
)
SELECT client_id, broken_from_utc, coalesce(next_utc, $until) AS broken_to_utc,
    next_utc IS NULL AS open,
    (broken_to_utc - broken_from_utc) / 3600 AS hours
FROM spans WHERE broken_from_utc < broken_to_utc
ORDER BY client_id, broken_from_utc
"""


def failure_streaks(
    db: duckdb.DuckDBPyConnection, since: int, until: int, min_length: int = 3
) -> list[Row]:
    """Clients whose jobs failed at least ``min_length`` times in a row (M06)."""
    return episodes(db, FAILURES, min_length, since=since, until=until)


def client_summary(
    db: duckdb.DuckDBPyConnection, since: int, until: int, grace_hours: float = 12
) -> list[Row]:
    """One row for every client, also for one without a job, with its state at ``until``."""
    values = {"since": since, "until": until, "grace_hours": grace_hours}
    return rows(db.execute(SUMMARY, values))


def rpo_breaks(
    db: duckdb.DuckDBPyConnection, since: int, until: int, grace_hours: float = 12
) -> list[Row]:
    """The times in the window when a client had no recovery point as fresh as its plan asks.

    A client without any completed job has none: ``client_summary`` says ``no_backup``.
    """
    values = {"since": since, "until": until, "grace_hours": grace_hours}
    return rows(db.execute(RPO_BREAKS, values))
