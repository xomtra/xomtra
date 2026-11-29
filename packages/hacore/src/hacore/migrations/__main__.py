"""``xomtra-migrate``: brings the xomtra databases to the schema of this version (ADR 101).

Runs as the Postgres superuser before the other services (compose: init service
``migrate``; add-on: ``init-databases``). The connection comes from the libpq variables
(``PGHOST``, ``PGPORT``, ``PGUSER`` default postgres, ``PGPASSWORD``); names of databases
and roles from the same variables as ``ensure-databases.sh``::

    python -m hacore.migrations            # migrate (the default)
    python -m hacore.migrations status     # versions in the database and in this code

``status`` exits 1 when a database is behind or ahead of this code.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from contextlib import closing
from dataclasses import dataclass
from typing import Any

from hacore.migrations import (
    Component,
    MigrationError,
    Params,
    app_version,
    current_version,
    load,
    migrate,
)

logger = logging.getLogger("hacore.migrations")


@dataclass(frozen=True, slots=True)
class Target:
    component: str
    database: str


def _env(name: str, default: str) -> str:
    return os.environ.get(name) or default


def targets() -> list[Target]:
    return [
        Target("audit", _env("AUDIT_DB", "audit")),
        Target("ops", _env("OPS_DB", "ops")),
    ]


def params() -> Params:
    days = _env("AUDIT_RETENTION_DAYS", "90")
    if not days.isdigit():
        raise MigrationError("AUDIT_RETENTION_DAYS must be a whole number of days")
    return Params(
        identifiers={
            "audit_db": _env("AUDIT_DB", "audit"),
            "audit_user": _env("AUDIT_USER", "xomtra_audit"),
            "audit_admin_user": _env("AUDIT_ADMIN_USER", "xomtra_audit_admin"),
            "ops_user": _env("OPS_USER", "xomtra_ops"),
        },
        integers={"audit_retention_days": int(days)},
    )


def _connect(database: str) -> Any:
    import psycopg2  # noqa: PLC0415 - only the init step needs a database driver

    return psycopg2.connect(dbname=database, user=_env("PGUSER", "postgres"), connect_timeout=10)


def _quote_ident(conn: Any) -> Any:
    from psycopg2.extensions import quote_ident  # noqa: PLC0415

    return lambda name: quote_ident(name, conn)


def run() -> None:
    p = params()
    for target in targets():
        component = load(target.component)
        with closing(_connect(target.database)) as conn:
            applied = migrate(conn, component, p, _quote_ident(conn))
        logger.info(
            "%s (database %s): %s",
            target.component,
            target.database,
            f"applied {', '.join(applied)}" if applied else "nothing to apply",
        )


def status() -> tuple[list[dict[str, Any]], bool]:
    rows: list[dict[str, Any]] = []
    current = True
    for target in targets():
        component: Component = load(target.component)
        with closing(_connect(target.database)) as conn, conn.cursor() as cur:
            have = current_version(cur, target.component)
        rows.append(
            {
                "component": target.component,
                "database": target.database,
                "version": have,
                "code": component.latest,
            }
        )
        current = current and have == component.latest
    return rows, current


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="xomtra-migrate", description=__doc__.split("\n")[0])
    parser.add_argument("command", nargs="?", default="migrate", choices=["migrate", "status"])
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        if args.command == "status":
            rows, current = status()
            print(json.dumps({"app_version": app_version(), "components": rows}))
            return 0 if current else 1
        run()
    except MigrationError as err:
        logger.error("%s", err)  # noqa: TRY400 - the message says what to do, no traceback
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
