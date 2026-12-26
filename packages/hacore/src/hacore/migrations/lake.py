"""Versioned schema of the lake (DuckLake, ADR 101), component ``lake``.

The tables xomtra itself writes to the lake (bronze, catalog, findings, weather, meta)
have numbered migrations here, recorded in ``meta.xomtra_schema`` of the lake. Silver is
SQLMesh's and is not versioned here.

Migration 1 is the schema of 0.11.0: the ``ensure_*`` functions of the modules, which
until then ran before every write and stay idempotent (an old lake passes it without a
change; tests and the writers still call them). They are the baseline and are not
changed any more: a later change of the lake schema is a new step in :data:`STEPS`,
which runs in one transaction with its row in ``meta.xomtra_schema``.

It runs in the init step of the lake (``python -m hacore.migrations.lake``: compose
service ``ducklake-init``, the add-on's ``init-databases``; it also creates the catalog
like ``python -m hacore.lake init`` and checks it) and again after the lake was wiped
(ADR 096). A lake migrated by a newer version is refused.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass

import duckdb

from hacore import bronze, catalog, correlations, findings, lake, run_history, weather
from hacore.migrations import MigrationError, SchemaTooNewError, app_version

logger = logging.getLogger(__name__)

COMPONENT = "lake"


@dataclass(frozen=True, slots=True)
class Step:
    version: int
    name: str
    up: Callable[[duckdb.DuckDBPyConnection, str], None]
    # The baseline calls functions that commit on their own; it is idempotent instead.
    transactional: bool = True

    @property
    def label(self) -> str:
        return f"{self.version:04d}_{self.name}"


def _baseline(con: duckdb.DuckDBPyConnection, alias: str) -> None:
    bronze.ensure_schema(con, alias)
    catalog.ensure_schema(con, alias)
    correlations.ensure_schema(con, alias)
    findings.ensure_schema(con, alias)
    weather.ensure_table(con, alias)


def _result_time_zone(con: duckdb.DuckDBPyConnection, alias: str) -> None:
    """The time zone an analysis used, on the stored results (ADR 108 point 6). Empty
    in the results of earlier runs; the next nightly run fills it."""
    for table in ("finding", "finding_weekly", "analysis_run"):
        con.execute(
            f"ALTER TABLE {alias}.catalog.{table} ADD COLUMN IF NOT EXISTS time_zone VARCHAR"
        )


def _stale_findings(con: duckdb.DuckDBPyConnection, alias: str) -> None:
    """Marks of a finding kept after a zero without a reason (ADR 165 point 12). Empty in
    the results of earlier runs."""
    for table in ("finding", "finding_weekly"):
        t = f"{alias}.catalog.{table}"
        con.execute(f"ALTER TABLE {t} ADD COLUMN IF NOT EXISTS stale BOOLEAN")
        con.execute(f"ALTER TABLE {t} ADD COLUMN IF NOT EXISTS last_confirmed_at TIMESTAMPTZ")


STEPS: tuple[Step, ...] = (
    Step(1, "baseline", _baseline, transactional=False),
    Step(2, "result_time_zone", _result_time_zone),
    # The history of the analysis runs and the reference of their counts (ADR 165).
    Step(3, "analysis_history", run_history.ensure_schema),
    Step(4, "stale_findings", _stale_findings),
)
LATEST = STEPS[-1].version


def _table(alias: str) -> str:
    return f"{alias}.meta.xomtra_schema"


def current_version(con: duckdb.DuckDBPyConnection, alias: str) -> int:
    """The schema version of the lake (0 = none recorded)."""
    row = con.execute(
        "SELECT count(*) FROM duckdb_tables() WHERE database_name = ? "
        "AND schema_name = 'meta' AND table_name = 'xomtra_schema'",
        [alias],
    ).fetchone()
    if not row or not row[0]:
        return 0
    (have,) = con.execute(
        f"SELECT coalesce(max(version), 0) FROM {_table(alias)} WHERE component = ?",  # noqa: S608 - alias is ours
        [COMPONENT],
    ).fetchone() or (0,)
    return int(have)


def migrate(
    con: duckdb.DuckDBPyConnection,
    alias: str,
    steps: tuple[Step, ...] = STEPS,
    version: str | None = None,
) -> list[str]:
    """Brings the lake to the latest version; returns the steps that ran.

    One init step runs it at a time (compose and the add-on start nothing else before
    it); DuckLake itself refuses a conflicting commit.
    """
    for expected, step in enumerate(steps, start=1):
        if step.version != expected:
            raise MigrationError(f"lake: step {expected:04d} expected, found {step.label}")
    version = version or app_version()
    latest = steps[-1].version if steps else 0
    con.execute(f"CREATE SCHEMA IF NOT EXISTS {alias}.meta")
    con.execute(
        f"CREATE TABLE IF NOT EXISTS {_table(alias)} (component VARCHAR NOT NULL, "
        "version INTEGER NOT NULL, name VARCHAR NOT NULL, applied_at TIMESTAMPTZ NOT NULL, "
        "app_version VARCHAR NOT NULL)"
    )
    have = current_version(con, alias)
    if have > latest:
        raise SchemaTooNewError(
            f"The lake has schema version {have}, but this version of xomtra ({version}) "
            f"knows only up to {latest}. It was upgraded by a newer xomtra; going back to "
            "an older version is not supported. Start the newer version again, or restore "
            "the backup taken before the upgrade (docs/setup/backup.md)."
        )
    applied: list[str] = []
    insert = (
        f"INSERT INTO {_table(alias)} (component, version, name, applied_at, app_version) "  # noqa: S608
        "VALUES (?, ?, ?, now(), ?)"
    )
    for step in steps:
        if step.version <= have:
            continue
        logger.info("lake: applying %s", step.label)
        try:
            if step.transactional:
                con.execute("BEGIN")
            step.up(con, alias)
            con.execute(insert, [COMPONENT, step.version, step.name, version])
            if step.transactional:
                con.execute("COMMIT")
        except Exception as err:
            if step.transactional:
                con.execute("ROLLBACK")
            raise MigrationError(
                f"lake: migration {step.label} failed, the lake stays at schema version "
                f"{have}: {err}"
            ) from err
        have = step.version
        applied.append(step.label)
    logger.info("lake: schema version %d%s", have, "" if applied else " is current")
    return applied


def main() -> int:
    """Init step: catalog and meta schema, lake migrations, round-trip check."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    settings = lake.LakeSettings.from_env()
    lake.init(settings)
    try:
        with lake.connect(settings) as con:
            migrate(con, lake.LAKE_ALIAS)
    except MigrationError as err:
        logger.error("%s", err)  # noqa: TRY400 - the message says what to do
        return 1
    lake.check(settings)
    return 0


if __name__ == "__main__":
    sys.exit(main())
