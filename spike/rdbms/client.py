"""Reads tables or views of a PostgreSQL database, and nothing else (ADR 137, 139).

- TLS with a verified certificate and host name, a password only by SCRAM. No switch turns
  that off.
- The session is read only, and an account with a right to write is refused before the first
  row is read: it owns nothing, may create nothing and change no row. Not seen: what a function
  does with the rights of its owner or over a connection of its own (``dblink``), ``nextval``
  of a sequence it may use, a right to change a setting of the server or a large object.
- It names the columns of the contract one by one: a column beside a secret, or one that the
  contract does not know, never leaves the database.
- A ``numeric`` comes as a float of about 15 digits. An integer is exact or refused.
- One snapshot, limited in rows, size and time. A pull is all or nothing.
- No error holds the password, an address or text of the server.
"""

import contextlib
import os
import re
import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg2
from psycopg2 import errors, extensions
from psycopg2.sql import SQL, Composable, Identifier, Literal

from spike.common.contract import NAME, TEXT_LIMIT, Dataset, Type, is_unicode
from spike.common.source import Pull, SourceError

HOST = re.compile(r"[A-Za-z0-9.:-]{1,253}")

INTEGERS = {"smallint", "integer", "bigint"}
TIMES = {"timestamp with time zone"}
NUMBERS = INTEGERS | {"numeric", "real", "double precision"}
# Without json, arrays and bytes: nobody could say what is inside. Without a time that has
# no zone: nobody could say when it was.
TEXTS = {"text", "character varying", "character", "uuid", "inet", "cidr", "macaddr", "date"}
ALLOWED = {
    Type.INTEGER: INTEGERS | TIMES,
    Type.NUMBER: NUMBERS,
    Type.TEXT: TEXTS | {"enum"},
    Type.BOOLEAN: {"boolean"},
}

# The rights of the account and of every role it could switch to.
MAY_WRITE = r"""
SELECT EXISTS (
  SELECT FROM pg_catalog.pg_roles r
  WHERE pg_catalog.pg_has_role(current_user, r.oid, 'MEMBER') AND (
    r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication
    -- Of the roles of the server only those that read tables, settings or statistics. A new
    -- version can bring others.
    OR (r.rolname LIKE 'pg\_%' AND r.rolname NOT IN ('pg_read_all_data',
      'pg_read_all_settings', 'pg_read_all_stats', 'pg_stat_scan_tables', 'pg_monitor'))
    -- An owner can give itself every right back, in any database.
    OR EXISTS (
      SELECT FROM pg_catalog.pg_shdepend o
      WHERE o.refclassid = 'pg_catalog.pg_authid'::pg_catalog.regclass
        AND o.refobjid = r.oid AND o.deptype = 'o')
    OR EXISTS (
      SELECT FROM pg_catalog.pg_database d
      WHERE pg_catalog.has_database_privilege(r.oid, d.oid, 'CREATE'))
    OR EXISTS (
      SELECT FROM pg_catalog.pg_namespace n
      WHERE pg_catalog.has_schema_privilege(r.oid, n.oid, 'CREATE'))
    OR EXISTS (
      SELECT FROM pg_catalog.pg_class s
      WHERE CASE s.relkind WHEN 'S'
        THEN pg_catalog.has_sequence_privilege(r.oid, s.oid, 'UPDATE') END)
    OR EXISTS (
      SELECT FROM pg_catalog.pg_class c
      WHERE c.relkind IN ('r', 'p', 'v', 'f')
        AND c.relnamespace NOT IN (
          'pg_catalog'::pg_catalog.regnamespace, 'information_schema'::pg_catalog.regnamespace)
        AND (pg_catalog.has_table_privilege(r.oid, c.oid, 'DELETE, TRUNCATE, TRIGGER')
          OR pg_catalog.has_any_column_privilege(r.oid, c.oid, 'INSERT, UPDATE')))))
"""
COLUMNS = """
SELECT c.column_name, CASE
    WHEN EXISTS (
      SELECT FROM pg_catalog.pg_type t JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace
      WHERE n.nspname = c.udt_schema AND t.typname = c.udt_name AND t.typtype = 'e')
    THEN 'enum' ELSE c.data_type END
FROM information_schema.columns c
WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position LIMIT %s
"""


@dataclass(frozen=True)
class Limits:
    connect_seconds: int = 10
    pull_seconds: float = 600.0  # everything after the connection
    rows: int = 2_000_000
    pull_bytes: int = 1_000_000_000
    page_rows: int = 1000
    columns: int = 500  # of the table


class Database:
    """``report`` of a dataset is the ``schema.table`` to read."""

    def __init__(
        self,
        host: str,
        name: str,
        user: str,
        password: str,
        *,
        ca_file: Path,
        port: int = 5432,
        limits: Limits | None = None,
    ) -> None:
        # Several hosts or a socket are legal for libpq, but they are not one checked server.
        if not HOST.fullmatch(host):
            raise ValueError("the host of the database is not one name or address")
        if not (name and user and password):
            raise ValueError("the database needs a name, a user and a password")
        texts = (name, user, password, str(ca_file))
        if any("\0" in text or not is_unicode(text) for text in texts):
            # The error of the driver would quote all the settings.
            raise ValueError("a setting of the database holds a character that is not allowed")
        if "=" in name or "://" in name:
            raise ValueError("the name of the database must not hold other settings")
        self._limits = limits or Limits()
        if min(vars(self._limits).values()) <= 0:
            # With pages of no rows a full table would look like an empty one.
            raise ValueError("a pull needs a limit of time, rows and size, each above zero")
        # All that libpq would else take from the environment and that matters is given here.
        self._settings: dict[str, Any] = {
            "host": host,
            "hostaddr": "",
            "port": port,
            "dbname": name,
            "user": user,
            "password": password,
            "sslmode": "verify-full",
            # Never the bare word "system": any public authority would do then.
            "sslrootcert": str(ca_file.absolute()),
            "sslcertmode": "disable",
            "ssl_min_protocol_version": "TLSv1.2",
            "gssencmode": "disable",
            "require_auth": "scram-sha-256",
            "application_name": "xomtra",
            "client_encoding": "UTF8",
            "connect_timeout": self._limits.connect_seconds,
            # row_security=off: an error in place of rows that are left out in silence.
            "options": "-c search_path=pg_catalog -c row_security=off"
            f" -c statement_timeout={int(self._limits.pull_seconds * 1000)}",
        }

    def __repr__(self) -> str:
        return "Database(...)"

    def pull(self, dataset: Dataset) -> Pull:
        """Every row of the table, checked, or an error and no row."""
        schema, _, table = dataset.report.partition(".")
        if not NAME.fullmatch(schema) or not NAME.fullmatch(table):
            raise SourceError(f"{dataset.name}: its table must be given as schema.table")
        problem = ""
        late = threading.Event()
        con: extensions.connection | None = None
        try:
            con = psycopg2.connect(**self._settings)
            con.set_session(isolation_level="REPEATABLE READ", readonly=True)
            with deadline(con, self._limits.pull_seconds, late):
                return self._read(con, dataset, schema, table)
        except psycopg2.Error as error:
            problem = reason(error, con is None, late.is_set())
        finally:
            if con is not None:
                con.close()
        # Outside of the except: the error of the driver, which quotes the server, is not kept.
        raise SourceError(f"{dataset.name}: {problem}")

    def _read(self, con: extensions.connection, dataset: Dataset, schema: str, table: str) -> Pull:
        with con.cursor() as cursor:
            cursor.execute(MAY_WRITE)
            if cursor.fetchone() != (False,):
                raise SourceError(f"{dataset.name}: the account of the database may write")
            cursor.execute(COLUMNS, (schema, table, self._limits.columns + 1))
            offered = dict(cursor.fetchall())
        if len(offered) > self._limits.columns:
            raise SourceError(f"{dataset.name}: too many columns")
        dataset.check_columns(offered)
        query = select(dataset, offered, Identifier(schema, table), self._limits.rows + 1)
        return Pull(self._rows(con, dataset, query), dataset.unknown(offered))

    def _rows(
        self, con: extensions.connection, dataset: Dataset, query: Composable
    ) -> list[dict[str, Any]]:
        names = [c.name for c in dataset.columns if c.loaded]
        numbers = {c.name for c in dataset.columns if c.loaded and c.type is Type.NUMBER}
        rows: list[dict[str, Any]] = []
        seen: set[Any] = set()
        size = 0
        # A cursor on the server, or libpq would take the whole result at once.
        with con.cursor("xomtra") as cursor:
            cursor.execute(query)
            while page := cursor.fetchmany(self._limits.page_rows):
                for values in page:
                    size += sum(len(v) if isinstance(v, str) else 8 for v in values)
                    row = dataset.clean(dict(zip(names, values, strict=True)))
                    for name in row.keys() & numbers:
                        exact = float(row[name])
                        if exact != row[name]:
                            raise SourceError(f"{dataset.name}.{name}: too large to be exact")
                        row[name] = exact
                    seen.add(dataset.key_of(row))
                    rows.append(row)
                if len(rows) > self._limits.rows or size > self._limits.pull_bytes:
                    raise SourceError(f"{dataset.name}: more data than allowed")
                if len(seen) != len(rows):
                    raise SourceError(f"{dataset.name}: a key is there twice")
        return rows


@contextlib.contextmanager
def deadline(con: extensions.connection, seconds: float, late: threading.Event) -> Iterator[None]:
    """Cut the connection after ``seconds``. The limit of the server for one statement does
    not help with a server that is slow or gone. The copy of the descriptor stays ours, so
    that the timer never cuts another connection that got the same number."""
    line = socket.socket(fileno=os.dup(con.fileno()))

    def cut() -> None:
        late.set()
        with contextlib.suppress(OSError):
            line.shutdown(socket.SHUT_RDWR)

    timer = threading.Timer(seconds, cut)
    timer.daemon = True
    timer.start()
    end = time.monotonic() + seconds
    try:
        yield
        if late.is_set() or time.monotonic() > end:
            late.set()
            raise psycopg2.OperationalError
    finally:
        timer.cancel()
        timer.join()
        line.close()


def reason(error: psycopg2.Error, connecting: bool, late: bool) -> str:
    """In our words: the text of the driver quotes the server, the host and values."""
    if connecting:
        return "no connection (address, certificate, account or time)"
    if late or isinstance(error, errors.QueryCanceled):
        return "the pull took too long"
    if isinstance(error, errors.InsufficientPrivilege):
        return "the account may not read it, or not all of its rows"
    return f"the database refused the query or went away ({error.pgcode or 'no code'})"


def select(dataset: Dataset, offered: dict[str, str], table: Composable, limit: int) -> Composable:
    columns = []
    for column in dataset.columns:
        if not column.loaded:
            continue
        kind, name = offered[column.name], Identifier(column.name)
        if kind not in ALLOWED[column.type]:
            raise SourceError(f"{dataset.name}.{column.name}: not a type that gives {column.type}")
        if column.type is Type.TEXT:
            # A cast writes the address of a host as 192.0.2.1/32, which fits no other source.
            text = SQL("abbrev({})" if kind == "inet" else "{}::text").format(name)
            # One more than the contract takes: it refuses the value, but it stays small.
            columns.append(SQL("left({}, {})").format(text, Literal(TEXT_LIMIT + 1)))
        elif kind in TIMES:
            columns.append(SQL("floor(extract(epoch FROM {}))::bigint").format(name))
        elif column.type is Type.NUMBER and kind not in INTEGERS:
            columns.append(SQL("{}::float8").format(name))
        else:
            columns.append(name)
    return SQL("SELECT {} FROM {} LIMIT {}").format(SQL(", ").join(columns), table, Literal(limit))
