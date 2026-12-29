"""DuckLake access: Postgres catalog + data files in S3 compatible object storage
(SeaweedFS, full edition) or on the local file system (lite edition, ADR 050).

Configuration comes from environment variables (see ``LakeSettings.from_env``) so that
no installation specific values ever live in the repository. ``XOMTRA_LAKE_DATA_PATH``
set to an absolute local path selects local data files; the ``XOMTRA_S3_*`` variables
are then not needed.

CLI::

    python -m hacore.lake init    # create the catalog and meta schema, then run check

The init step of the installations runs ``python -m hacore.migrations.lake`` instead,
which also brings the lake to its schema version (ADR 101).
    python -m hacore.lake check   # round-trip a row through catalog + object storage
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

import duckdb

from hacore.edition import profile

logger = logging.getLogger(__name__)

REQUIRED_EXTENSIONS = ("ducklake", "postgres", "httpfs")
# httpfs is only loaded when the data files are in object storage.
OBJECT_STORAGE_EXTENSIONS = ("httpfs",)
LAKE_ALIAS = "lake"
# Names of the temporary DuckDB secrets that hold the catalog credentials and the DuckLake
# data path, so they stay out of the ATTACH command and its error text (N467-5).
CATALOG_SECRET_NAME = "xomtra_catalog"  # noqa: S105 - a DuckDB secret's name, not a credential
LAKE_SECRET_NAME = "xomtra_lake"  # noqa: S105 - a DuckDB secret's name, not a credential


def sql_literal(value: str) -> str:
    """Quote a value as a SQL string literal."""
    return "'" + value.replace("'", "''") + "'"


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True, slots=True, repr=False)
class LakeSettings:
    pg_host: str
    pg_db: str
    pg_user: str
    pg_password: str
    s3_endpoint: str = ""
    s3_access_key: str = ""
    s3_secret_key: str = ""
    s3_bucket: str = ""
    pg_port: int = 5432
    s3_region: str = "us-east-1"
    s3_use_ssl: bool = False
    data_prefix: str = "lake/"
    # Absolute local directory of the data files (lite edition); None = object storage.
    local_data_path: str | None = None
    extension_dir: str | None = None
    # DuckDB resources (ADR 031): a bounded memory budget that spills to disk instead of
    # taking the whole VM. ``temp_directory`` should be on a disk volume, not on tmpfs.
    memory_limit: str = "2GB"
    threads: int = 2
    temp_directory: str | None = None
    max_temp_directory_size: str = "8GB"

    def __post_init__(self) -> None:
        if self.local_data_path is not None:
            if not PurePosixPath(self.local_data_path).is_absolute():
                raise ValueError("XOMTRA_LAKE_DATA_PATH must be an absolute path")
        elif not all((self.s3_endpoint, self.s3_access_key, self.s3_secret_key, self.s3_bucket)):
            raise ValueError("object storage needs XOMTRA_S3_* or XOMTRA_LAKE_DATA_PATH")

    def __repr__(self) -> str:  # never leak secrets into logs
        return (
            f"LakeSettings(pg={self.pg_user}@{self.pg_host}:{self.pg_port}/{self.pg_db}, "
            f"data={self.data_path if self.is_local else self.s3_endpoint + '/' + self.data_path})"
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> LakeSettings:
        e = os.environ if env is None else env
        local = (e.get("XOMTRA_LAKE_DATA_PATH") or "").strip() or None
        required = [
            "XOMTRA_LAKE_PG_HOST",
            "XOMTRA_LAKE_PG_DB",
            "XOMTRA_LAKE_PG_USER",
            "XOMTRA_LAKE_PG_PASSWORD",
        ]
        if local is None:
            required += [
                "XOMTRA_S3_ENDPOINT",
                "XOMTRA_S3_ACCESS_KEY",
                "XOMTRA_S3_SECRET_KEY",
                "XOMTRA_S3_BUCKET",
            ]
        missing = [k for k in required if not e.get(k)]
        if missing:
            raise ValueError(f"Missing environment variables: {', '.join(missing)}")
        defaults = profile(env=e)
        return cls(
            pg_host=e["XOMTRA_LAKE_PG_HOST"],
            pg_port=int(e.get("XOMTRA_LAKE_PG_PORT", "5432")),
            pg_db=e["XOMTRA_LAKE_PG_DB"],
            pg_user=e["XOMTRA_LAKE_PG_USER"],
            pg_password=e["XOMTRA_LAKE_PG_PASSWORD"],
            s3_endpoint="" if local else e["XOMTRA_S3_ENDPOINT"],
            s3_access_key="" if local else e["XOMTRA_S3_ACCESS_KEY"],
            s3_secret_key="" if local else e["XOMTRA_S3_SECRET_KEY"],
            s3_bucket="" if local else e["XOMTRA_S3_BUCKET"],
            s3_region=e.get("XOMTRA_S3_REGION") or "us-east-1",
            s3_use_ssl=_bool(e.get("XOMTRA_S3_USE_SSL"), default=False),
            data_prefix=(e.get("XOMTRA_LAKE_DATA_PREFIX") or "lake/").strip("/") + "/",
            local_data_path=local,
            extension_dir=e.get("XOMTRA_DUCKDB_EXTENSION_DIR") or None,
            memory_limit=e.get("XOMTRA_DUCKDB_MEMORY_LIMIT") or defaults.duckdb_memory_limit,
            threads=int(e.get("XOMTRA_DUCKDB_THREADS") or defaults.duckdb_threads),
            temp_directory=e.get("XOMTRA_DUCKDB_TEMP_DIR") or None,
            max_temp_directory_size=e.get("XOMTRA_DUCKDB_MAX_TEMP_SIZE") or "8GB",
        )

    @property
    def is_local(self) -> bool:
        return self.local_data_path is not None

    @property
    def extensions(self) -> tuple[str, ...]:
        """Extensions to load: httpfs only for object storage."""
        if self.is_local:
            return tuple(x for x in REQUIRED_EXTENSIONS if x not in OBJECT_STORAGE_EXTENSIONS)
        return REQUIRED_EXTENSIONS

    def duckdb_config(self) -> dict[str, Any]:
        """DuckDB connection options shared by the ingest and SQLMesh."""
        config: dict[str, Any] = {
            "autoinstall_known_extensions": False,
            "memory_limit": self.memory_limit,
            "threads": self.threads,
            "max_temp_directory_size": self.max_temp_directory_size,
            # Large INSERT ... SELECT need not keep the input order; saves memory.
            "preserve_insertion_order": False,
        }
        if self.extension_dir:
            config["extension_directory"] = self.extension_dir
        if self.temp_directory:
            config["temp_directory"] = self.temp_directory
        return config

    @property
    def data_path(self) -> str:
        if self.local_data_path is not None:
            return self.local_data_path.rstrip("/") + "/"
        return f"s3://{self.s3_bucket}/{self.data_prefix}"


def secret_sql(settings: LakeSettings) -> str:
    return (
        "CREATE OR REPLACE TEMPORARY SECRET xomtra_s3 ("
        "TYPE s3, "
        f"KEY_ID {sql_literal(settings.s3_access_key)}, "
        f"SECRET {sql_literal(settings.s3_secret_key)}, "
        f"ENDPOINT {sql_literal(settings.s3_endpoint)}, "
        f"REGION {sql_literal(settings.s3_region)}, "
        "URL_STYLE 'path', "
        f"USE_SSL {'true' if settings.s3_use_ssl else 'false'}, "
        f"SCOPE {sql_literal(f's3://{settings.s3_bucket}')})"
    )


def catalog_secret_sql(settings: LakeSettings) -> tuple[str, str]:
    """The Postgres catalog credentials and the DuckLake data path, kept in DuckDB secrets
    instead of in the ``ATTACH`` command. DuckDB repeats the text of a failed connection
    (a catalog outage, or a wrong host at start-up) in its error, so a password placed in
    the attach string would reach the server log; from a secret it does not — the error
    then reads ``Unable to connect to Postgres at ""`` (N467-5). The password lives only in
    the secret store and in the statement below, which is never logged."""
    postgres = (
        f"CREATE OR REPLACE TEMPORARY SECRET {CATALOG_SECRET_NAME} ("
        "TYPE postgres, "
        f"HOST {sql_literal(settings.pg_host)}, "
        f"PORT {settings.pg_port}, "
        f"DATABASE {sql_literal(settings.pg_db)}, "
        f"USER {sql_literal(settings.pg_user)}, "
        f"PASSWORD {sql_literal(settings.pg_password)})"
    )
    lake = (
        f"CREATE OR REPLACE TEMPORARY SECRET {LAKE_SECRET_NAME} ("
        "TYPE ducklake, METADATA_PATH '', "
        f"DATA_PATH {sql_literal(settings.data_path)}, "
        "METADATA_PARAMETERS MAP "
        f"{{'TYPE': 'postgres', 'SECRET': '{CATALOG_SECRET_NAME}'}})"
    )
    return postgres, lake


def attach_sql(settings: LakeSettings, alias: str = LAKE_ALIAS, *, read_only: bool = False) -> str:
    # The connection details are in the ``xomtra_lake`` secret (see catalog_secret_sql), so
    # they stay out of this command and out of any error that repeats it (N467-5). Data
    # inlining is disabled: all rows go to object storage, so that access control on storage
    # prefixes (phase 2) covers all data, not only larger inserts.
    mode = ", READ_ONLY" if read_only else ""
    return (
        f"ATTACH {sql_literal('ducklake:' + LAKE_SECRET_NAME)} AS {alias} "
        f"(DATA_INLINING_ROW_LIMIT 0{mode})"
    )


def connect(
    settings: LakeSettings, *, alias: str = LAKE_ALIAS, read_only: bool = False
) -> duckdb.DuckDBPyConnection:
    """Open an in-memory DuckDB connection with the lake attached as ``alias``."""
    con = duckdb.connect(config=settings.duckdb_config())
    try:
        # Timestamps are stored and compared in UTC regardless of the host time zone.
        con.execute("SET TimeZone = 'UTC'")
        for ext in settings.extensions:
            con.load_extension(ext)
        if not settings.is_local:
            con.execute(secret_sql(settings))
        for statement in catalog_secret_sql(settings):
            con.execute(statement)
        con.execute(attach_sql(settings, alias, read_only=read_only))
    except Exception:
        con.close()
        raise
    return con


def connect_local(
    catalog_path: str,
    data_path: str,
    *,
    alias: str = LAKE_ALIAS,
    extension_dir: str | None = None,
    read_only: bool = False,
) -> duckdb.DuckDBPyConnection:
    """DuckLake with a local DuckDB catalog and local data files (tests, development)."""
    config: dict[str, Any] = {"autoinstall_known_extensions": False}
    if extension_dir:
        config["extension_directory"] = extension_dir
    con = duckdb.connect(config=config)
    try:
        con.execute("SET TimeZone = 'UTC'")
        con.load_extension("ducklake")
        con.execute(
            f"ATTACH {sql_literal('ducklake:' + catalog_path)} AS {alias} "
            f"(DATA_PATH {sql_literal(data_path)}, DATA_INLINING_ROW_LIMIT 0"
            f"{', READ_ONLY' if read_only else ''})"
        )
    except Exception:
        con.close()
        raise
    return con


def install_extensions(extension_dir: str | None = None) -> None:
    """Download required extensions (image build time, not at runtime)."""
    config: dict[str, Any] = {}
    if extension_dir:
        config["extension_directory"] = extension_dir
    with duckdb.connect(config=config) as con:
        for ext in REQUIRED_EXTENSIONS:
            con.install_extension(ext)


def ensure_meta(con: duckdb.DuckDBPyConnection, alias: str = LAKE_ALIAS) -> None:
    con.execute(f"CREATE SCHEMA IF NOT EXISTS {alias}.meta")
    con.execute(
        f"CREATE TABLE IF NOT EXISTS {alias}.meta.healthcheck "
        "(check_id VARCHAR, checked_at TIMESTAMPTZ)"
    )


def init(settings: LakeSettings) -> None:
    if settings.local_data_path is not None:
        # Data files only for the lake's owner (the lite edition runs all services as
        # one user); DuckLake creates the subdirectories itself.
        os.makedirs(settings.local_data_path, mode=0o700, exist_ok=True)
    with connect(settings) as con:
        ensure_meta(con)
    logger.info("DuckLake initialised: %r", settings)


_SYSTEM_SCHEMAS = ("main", "information_schema", "pg_catalog")


def wipe(con: duckdb.DuckDBPyConnection, alias: str = LAKE_ALIAS) -> dict[str, int]:
    """Drop every view, table and schema of the lake and delete its data files (ADR 096).

    The catalog stays attached and usable: the services create their schemas again on
    the next write, :func:`init` the ``meta`` schema. Works the same on object storage
    and on a local data path, because DuckLake deletes the files itself.
    """
    lit = sql_literal(alias)
    views = con.execute(
        "SELECT schema_name, view_name FROM duckdb_views() "
        "WHERE database_name = ? AND NOT internal",
        [alias],
    ).fetchall()
    for schema, name in views:
        con.execute(f'DROP VIEW IF EXISTS {alias}."{schema}"."{name}"')
    tables = con.execute(
        "SELECT schema_name, table_name FROM duckdb_tables() WHERE database_name = ?", [alias]
    ).fetchall()
    for schema, name in tables:
        con.execute(f'DROP TABLE IF EXISTS {alias}."{schema}"."{name}"')
    schemas = [
        s
        for (s,) in con.execute(
            "SELECT schema_name FROM duckdb_schemas() WHERE database_name = ?", [alias]
        ).fetchall()
        if s not in _SYSTEM_SCHEMAS
    ]
    for schema in schemas:
        con.execute(f'DROP SCHEMA IF EXISTS {alias}."{schema}" CASCADE')
    # Every snapshot is history of the old instance: expire them all, then delete the
    # files no snapshot needs any more and those of aborted writes.
    con.execute(f"CALL ducklake_expire_snapshots({lit}, older_than => now())")
    # A second ahead: files scheduled by the expiry above in this same second go too.
    soon = "now() + INTERVAL '1 second'"
    con.execute(f"CALL ducklake_cleanup_old_files({lit}, older_than => {soon})")
    con.execute(f"CALL ducklake_delete_orphaned_files({lit}, older_than => {soon})")
    logger.warning(
        "Lake wiped: %d views, %d tables, %d schemas dropped and their files deleted",
        len(views),
        len(tables),
        len(schemas),
    )
    return {"views": len(views), "tables": len(tables), "schemas": len(schemas)}


def check(settings: LakeSettings) -> None:
    """Write and read back a row; the data file lands in object storage or ``DATA_PATH``."""
    check_id = str(uuid.uuid4())
    with connect(settings) as con:
        con.execute("INSERT INTO lake.meta.healthcheck VALUES (?, now())", [check_id])
        row = con.execute(
            "SELECT count(*) FROM lake.meta.healthcheck WHERE check_id = ?",
            [check_id],
        ).fetchone()
        files = con.execute(
            "SELECT count(*) FROM ducklake_list_files(?, 'healthcheck', schema => 'meta')",
            [LAKE_ALIAS],
        ).fetchone()
    if row is None or row[0] != 1:
        raise RuntimeError("DuckLake round-trip failed")
    logger.info(
        "DuckLake round-trip OK (%s data files in %s)",
        files[0] if files else 0,
        "local data path" if settings.is_local else "object storage",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m hacore.lake")
    parser.add_argument("command", choices=["init", "check", "install-extensions"])
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if args.command == "install-extensions":
        install_extensions(os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR"))
        return 0
    settings = LakeSettings.from_env()
    if args.command == "init":
        init(settings)
    check(settings)
    return 0


if __name__ == "__main__":
    sys.exit(main())
