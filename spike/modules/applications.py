"""Which applications have no valid backup: the CMDB says what an application needs, the
backup server says what is backed up.

Works on ``applications``, ``application_items`` and ``items`` of the CMDB and on the results
of ``links.link`` and ``jobs``. The state of a server at one moment:

- ``met``: linked to a client whose recovery point is as fresh as its plan asks;
- ``no_link``, ``no_backup``, ``broken``: it has no valid backup;
- ``link_to_confirm``, ``no_rpo``, ``no_ci``, ``unclear``: not known. A person has to confirm
  which client it is, its plan does not say how old a backup may be, the CMDB does not have the
  server, or does not say in the words we know whether it is active and needs a backup.

An application is ``invalid`` when one of its servers has no valid backup, else ``unknown``
when one is not known or the CMDB names no server at all, else ``valid``. It is
``not_concerned`` when it is retired or none of its servers has to be backed up. A server
counts unless it is retired or needs no backup: a good answer must not hide that something is
not known, and a server nobody has to back up is no finding. A status other than ``active``
and ``retired`` is not known, also that of the application, and
neither is an application that only its items name.
"""

import duckdb

from spike.modules.episodes import Row, rows
from spike.modules.jobs import SUMMARY

SERVERS = """
CREATE OR REPLACE TEMP TABLE application_servers AS
WITH proof AS (
    -- One CI can have several proposed clients, but only one that is linked.
    SELECT ci_id, any_value(client_id) FILTER (WHERE state = 'linked') AS client_id
    FROM links GROUP BY ci_id
)
SELECT a.app_id, m.ci_id, s.client_id,
    CASE
        WHEN i.ci_id IS NULL THEN 'no_ci'
        WHEN i.status IS DISTINCT FROM 'active' OR i.backup_required IS NULL THEN 'unclear'
        WHEN p.ci_id IS NULL THEN 'no_link'
        WHEN p.client_id IS NULL THEN 'link_to_confirm'
        ELSE coalesce(s.rpo, 'unclear')
    END AS state
FROM applications a
JOIN application_items m USING (app_id)
LEFT JOIN items i ON i.ci_id = m.ci_id
LEFT JOIN proof p ON p.ci_id = m.ci_id
LEFT JOIN client_state s ON s.client_id = p.client_id
WHERE a.status = 'active'
    AND i.status IS DISTINCT FROM 'retired' AND i.backup_required IS DISTINCT FROM false
"""

STATES = """
SELECT a.app_id,
    CASE
        WHEN a.status = 'retired' THEN 'not_concerned'
        WHEN a.status IS DISTINCT FROM 'active' THEN 'unknown'
        WHEN bool_or(s.state IN ('no_link', 'no_backup', 'broken')) THEN 'invalid'
        WHEN bool_or(s.state <> 'met') THEN 'unknown'
        WHEN bool_or(s.state = 'met') THEN 'valid'
        WHEN a.app_id NOT IN (SELECT app_id FROM application_items) THEN 'unknown'
        ELSE 'not_concerned'
    END AS state,
    count(s.ci_id) AS servers,
    count(s.ci_id) FILTER (WHERE s.state = 'met') AS servers_met
FROM (
    FROM applications SELECT app_id, status
    UNION ALL  -- An item can name an application that the CMDB does not have: unknown.
    SELECT DISTINCT app_id, NULL FROM application_items
    WHERE app_id NOT IN (SELECT app_id FROM applications)
) a LEFT JOIN application_servers s USING (app_id)
GROUP BY a.app_id, a.status ORDER BY a.app_id
"""

REASONS = """
SELECT app_id, ci_id, client_id, state FROM application_servers
WHERE state <> 'met' ORDER BY app_id, state IN ('broken', 'no_backup', 'no_link') DESC, ci_id
"""


def application_states(
    db: duckdb.DuckDBPyConnection, until: int, since: int = 0, grace_hours: float = 12
) -> list[Row]:
    """The state of every application at ``until``, after ``links.link``. The times are those
    of ``jobs.client_summary``: a backup before ``since`` does not count."""
    values = {"since": since, "until": until, "grace_hours": grace_hours}
    db.execute(f"CREATE OR REPLACE TEMP TABLE client_state AS {SUMMARY}", values)
    db.execute(SERVERS)
    return rows(db.execute(STATES))


def application_reasons(db: duckdb.DuckDBPyConnection) -> list[Row]:
    """The servers behind it that are not ``met``, those without a valid backup first; after
    ``application_states``."""
    return rows(db.execute(REASONS))
