"""DuckDB sessions over the development stand (see devstand.py).

The B0 trial has its own open_session(); the description of a stand names it in "session".
"""

from __future__ import annotations

import os
from pathlib import Path

import duckdb

EXTENSIONS = ("httpfs", "postgres_scanner", "ducklake")


def _connect() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(config={"autoinstall_known_extensions": "false"})
    directory = os.environ.get("B0_EXTENSION_DIR")
    for name in EXTENSIONS:
        if directory:
            con.execute(f"LOAD '{Path(directory) / name}.duckdb_extension'")
        else:
            con.execute(f"INSTALL {name}")
            con.execute(f"LOAD {name}")
    return con


def _attach(con: duckdb.DuckDBPyConnection, stand: dict, code: str, tail: str) -> None:
    """The login comes from a secret: a connection string would show the password to the role."""
    entry = stand["sets"][code]
    con.execute(
        f"ATTACH 'ducklake:postgres:dbname={entry['database']}' AS {code} "
        f"(DATA_PATH '{entry['data_path']}', META_SCHEMA '{entry['schema']}', "
        f"META_SECRET 'catalog'{tail})"
    )


def _secrets(
    con: duckdb.DuckDBPyConnection, stand: dict, *, user: str, password: str, key: str, secret: str
) -> None:
    postgres = stand["postgres"]
    con.execute(
        f"CREATE SECRET catalog (TYPE postgres, HOST '{postgres['host']}', "
        f"PORT {postgres['port']}, USER '{user}', PASSWORD '{password}')"
    )
    con.execute(
        f"CREATE SECRET lake (TYPE s3, KEY_ID '{key}', SECRET '{secret}', "
        f"ENDPOINT '{stand['s3']['endpoint']}', URL_STYLE 'path', USE_SSL false, "
        f"REGION '{stand['s3']['region']}')"
    )


def admin_session(stand: dict, codes: list[str]) -> duckdb.DuckDBPyConnection:
    """Writes and maintains the sets; the only session that may."""
    con, postgres, s3 = _connect(), stand["postgres"], stand["s3"]
    _secrets(
        con, stand, user=postgres["admin_user"], password=postgres["admin_password"],
        key=s3["admin_key"], secret=s3["admin_secret"],
    )  # fmt: skip
    for code in codes:
        _attach(con, stand, code, ", ENCRYPTED, DATA_INLINING_ROW_LIMIT 10")
    return con


def open_session(stand: dict, role: str, hardened: bool = True) -> duckdb.DuckDBPyConnection:
    """What the query process of a role works with, without the SQL guard above it."""
    entry, con = stand["roles"][role], _connect()
    _secrets(
        con, stand, user=entry["pg_user"], password=entry["pg_password"],
        key=entry["s3_key"], secret=entry["s3_secret"],
    )  # fmt: skip
    for code in entry["sets"]:
        _attach(con, stand, code, ", READ_ONLY")
    if hardened:
        paths = ", ".join(f"'{stand['sets'][code]['data_path']}'" for code in entry["sets"])
        con.execute(f"SET allowed_directories = [{paths}]")
        con.execute("SET enable_external_access = false")
        con.execute("SET lock_configuration = true")
    return con
