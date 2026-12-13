"""Versioned schema of the xomtra databases (ADR 101).

Each component has numbered, forward-only migrations in its own directory of this
package: ``NNNN_description.sql``, applied in order, each in its own transaction, and
recorded in the table ``xomtra_schema`` of its database. Files ``R_description.sql`` are
repeatable: settings rather than schema (for example the audit retention), applied on
every run after the migrations.

The SQL may name installation specific values as ``${name}``: roles and databases are
substituted as quoted identifiers, numbers as validated literals (see :class:`Params`).
Nothing else is templated, and an unknown name is an error.

Safety (ADR 101 point 3):

* one run at a time per database (a Postgres advisory lock);
* a database whose schema is newer than this code is refused with a clear message,
  there is no downgrade (going back = restoring a backup, docs/setup/backup.md);
* destructive changes (DROP, a changed type) only in two steps over two minor versions.

``python -m hacore.migrations`` (``xomtra-migrate``) runs them; compose starts it as
the init service ``migrate`` and the add-on in its ``init-databases`` step, before any
other service.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from importlib import metadata, resources
from typing import Any, Protocol

logger = logging.getLogger(__name__)

SCHEMA_TABLE = "public.xomtra_schema"
_VERSIONED = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")
_REPEATABLE = re.compile(r"^R_([a-z0-9_]+)\.sql$")
_PLACEHOLDER = re.compile(r"\$\{([a-z_]+)\}")
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_$-]{0,62}$")


class MigrationError(RuntimeError):
    """A migration cannot run; the message says why and what to do."""


class SchemaTooNewError(MigrationError):
    """The database was migrated by a newer version of xomtra."""


@dataclass(frozen=True, slots=True)
class Migration:
    version: int  # 0 for repeatable steps
    name: str
    sql: str

    @property
    def label(self) -> str:
        return f"{self.version:04d}_{self.name}" if self.version else f"R_{self.name}"


@dataclass(frozen=True, slots=True)
class Component:
    """A set of migrations and the database they belong to."""

    name: str
    migrations: tuple[Migration, ...]
    repeatable: tuple[Migration, ...]

    @property
    def latest(self) -> int:
        return self.migrations[-1].version if self.migrations else 0


def load(name: str, files: Iterable[tuple[str, str]] | None = None) -> Component:
    """The migrations of a component, from this package or from ``(file name, sql)``.

    Versions must run 1, 2, 3 … without gaps or duplicates: a gap usually means a file
    that was renamed or lost in a merge.
    """
    if files is None:
        directory = resources.files(__package__).joinpath(name)
        files = [
            (entry.name, entry.read_text(encoding="utf-8"))
            for entry in directory.iterdir()
            if entry.name.endswith(".sql")
        ]
    versioned: list[Migration] = []
    repeatable: list[Migration] = []
    for file_name, sql in sorted(files):
        if m := _VERSIONED.match(file_name):
            versioned.append(Migration(int(m.group(1)), m.group(2), sql))
        elif m := _REPEATABLE.match(file_name):
            repeatable.append(Migration(0, m.group(1), sql))
        else:
            raise MigrationError(f"{name}/{file_name}: not NNNN_name.sql or R_name.sql")
    for expected, migration in enumerate(versioned, start=1):
        if migration.version != expected:
            raise MigrationError(
                f"{name}: migration {expected:04d} expected, found {migration.label}"
            )
    return Component(name, tuple(versioned), tuple(repeatable))


@dataclass(frozen=True, slots=True)
class Params:
    """Installation specific values the SQL may name as ``${name}``."""

    identifiers: Mapping[str, str]
    integers: Mapping[str, int]

    def render(self, sql: str, quote_ident: Callable[[str], str]) -> str:
        def replace(m: re.Match[str]) -> str:
            key = m.group(1)
            if key in self.identifiers:
                value = self.identifiers[key]
                if not _IDENTIFIER.match(value):
                    raise MigrationError(f"{key}: {value!r} is not a valid role or database name")
                return quote_ident(value)
            if key in self.integers:
                return str(int(self.integers[key]))
            raise MigrationError(f"unknown placeholder ${{{key}}}")

        return _PLACEHOLDER.sub(replace, sql)


class _Cursor(Protocol):
    def execute(self, query: str, vars: Any = ..., /) -> Any: ...
    def fetchone(self) -> Any: ...
    def fetchall(self) -> list[Any]: ...
    def __enter__(self) -> _Cursor: ...
    def __exit__(self, *exc: object) -> Any: ...


class _Connection(Protocol):
    autocommit: bool

    def cursor(self) -> _Cursor: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...


def app_version() -> str:
    try:
        return metadata.version("hacore")
    except metadata.PackageNotFoundError:  # pragma: no cover - source checkout
        return "unknown"


_CREATE_TABLE = f"""
CREATE TABLE IF NOT EXISTS {SCHEMA_TABLE} (
  component   text NOT NULL,
  version     integer NOT NULL,
  name        text NOT NULL,
  applied_at  timestamptz NOT NULL DEFAULT now(),
  app_version text NOT NULL,
  PRIMARY KEY (component, version)
);
REVOKE ALL ON {SCHEMA_TABLE} FROM PUBLIC;
"""


def _log_notices(conn: _Connection, component: str, label: str) -> None:
    """Writes what a migration said with RAISE NOTICE to the log (psycopg2 keeps it in
    ``conn.notices``, which nothing else reads), so the operator sees it."""
    notices = getattr(conn, "notices", None)
    if not notices:
        return
    for notice in notices:
        logger.warning("%s: %s: %s", component, label, str(notice).strip())
    notices.clear()


def current_version(cur: _Cursor, component: str) -> int:
    """The schema version of a component in the database (0 = none recorded)."""
    cur.execute("SELECT to_regclass(%s) IS NOT NULL", (SCHEMA_TABLE,))
    if not cur.fetchone()[0]:
        return 0
    cur.execute(
        "SELECT coalesce(max(version), 0) FROM public.xomtra_schema WHERE component = %s",
        (component,),
    )
    return int(cur.fetchone()[0])


def _lock_key(component: str) -> int:
    # Stable across processes and versions (unlike hash()): a positive 63-bit number.
    digest = hashlib.sha256(f"xomtra_schema:{component}".encode()).digest()
    return int.from_bytes(digest[:8], "big") >> 1


def migrate(
    conn: _Connection,
    component: Component,
    params: Params,
    quote_ident: Callable[[str], str],
    version: str | None = None,
) -> list[str]:
    """Brings the database of ``component`` to its latest version; returns what ran.

    ``conn`` is a connection of the owner of the schema (postgres); it is left in
    autocommit mode, and every migration commits on its own together with its row in
    ``xomtra_schema``, so a failed migration leaves the database at the version before.
    """
    version = version or app_version()
    conn.autocommit = True
    applied: list[str] = []
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_lock(%s)", (_lock_key(component.name),))
        try:
            cur.execute(_CREATE_TABLE)
            have = current_version(cur, component.name)
            if have > component.latest:
                raise SchemaTooNewError(
                    f"The database of {component.name} has schema version {have}, but this "
                    f"version of xomtra ({version}) knows only up to {component.latest}. "
                    "It was upgraded by a newer xomtra; going back to an older version is "
                    "not supported. Start the newer version again, or restore the backup "
                    "taken before the upgrade (docs/setup/backup.md)."
                )
            pending = [m for m in component.migrations if m.version > have]
            if have and not pending:
                logger.info("%s: schema version %d is current", component.name, have)
            conn.autocommit = False
            for migration in pending:
                logger.info("%s: applying %s", component.name, migration.label)
                try:
                    cur.execute(params.render(migration.sql, quote_ident))
                    _log_notices(conn, component.name, migration.label)
                    # A migration may SET LOCAL ROLE to the owner of its objects (ops).
                    cur.execute("RESET ROLE")
                    cur.execute(
                        "INSERT INTO public.xomtra_schema (component, version, name, app_version) "
                        "VALUES (%s, %s, %s, %s)",
                        (component.name, migration.version, migration.name, version),
                    )
                    conn.commit()
                except Exception as err:
                    conn.rollback()
                    raise MigrationError(
                        f"{component.name}: migration {migration.label} failed, the database "
                        f"stays at schema version {have}: {err}"
                    ) from err
                have = migration.version
                applied.append(migration.label)
            for step in component.repeatable:
                try:
                    cur.execute(params.render(step.sql, quote_ident))
                    conn.commit()
                except Exception as err:
                    conn.rollback()
                    raise MigrationError(f"{component.name}: {step.label} failed: {err}") from err
            if pending:
                logger.info("%s: schema version %d", component.name, have)
        finally:
            conn.autocommit = True
            cur.execute("SELECT pg_advisory_unlock(%s)", (_lock_key(component.name),))
    return applied
