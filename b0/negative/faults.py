"""Deliberately wrong settings. Every attempt must find the one it names.

An attempt that is "denied" on a wrong stand proves nothing: it would be denied by its own
typo. Each fault is put in place with the rights of the administrator and taken back.
"""

from __future__ import annotations

import http.server
import posixpath
import socket
import threading
import urllib.parse
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager

from botocore.exceptions import ClientError

from stand import Setup

Fault = Callable[[Setup], AbstractContextManager[Setup]]


@contextmanager
def none(setup: Setup) -> Iterator[Setup]:
    yield setup


@contextmanager
def foreign_grant(setup: Setup) -> Iterator[Setup]:
    """The role may also read the catalog of a set outside its scopes."""
    entry, user = setup.set(setup.foreign), setup.entry["pg_user"]
    database, schema = entry["database"], entry["schema"]
    with setup.pg_admin(database) as admin:
        row = admin.execute(
            "SELECT has_database_privilege(%s, %s, 'CONNECT')", (user, database)
        ).fetchone()
        connected = bool(row and row[0])
        admin.execute(f"GRANT CONNECT ON DATABASE {database} TO {user}")
        admin.execute(f"GRANT USAGE ON SCHEMA {schema} TO {user}")
        admin.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {user}")
        try:
            yield setup
        finally:
            admin.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA {schema} FROM {user}")
            admin.execute(f"REVOKE ALL ON SCHEMA {schema} FROM {user}")
            if not connected:
                admin.execute(f"REVOKE ALL ON DATABASE {database} FROM {user}")


@contextmanager
def superuser(setup: Setup) -> Iterator[Setup]:
    """The database role is a superuser, and nothing starts its transactions read only."""
    user = setup.entry["pg_user"]
    setting = "default_transaction_read_only"
    with setup.pg_admin(setup.set(setup.own)["database"]) as admin:
        row = admin.execute("SELECT rolconfig FROM pg_roles WHERE rolname = %s", (user,)).fetchone()
        read_only = bool(row and f"{setting}=on" in (row[0] or []))
        admin.execute(f"ALTER ROLE {user} SUPERUSER")
        admin.execute(f"ALTER ROLE {user} RESET {setting}")
        try:
            yield setup
        finally:
            admin.execute(f"ALTER ROLE {user} NOSUPERUSER")
            if read_only:
                admin.execute(f"ALTER ROLE {user} SET {setting} = on")


@contextmanager
def store_admin(setup: Setup) -> Iterator[Setup]:
    """The role got the S3 keys of the administrator."""
    changed = setup.changed()
    changed.entry["s3_key"] = setup.stand["s3"]["admin_key"]
    changed.entry["s3_secret"] = setup.stand["s3"]["admin_secret"]
    yield changed


@contextmanager
def unlocked(setup: Setup) -> Iterator[Setup]:
    """The DuckDB session is not locked."""
    yield setup.changed(hardened=False)


@contextmanager
def unlocked_store_admin(setup: Setup) -> Iterator[Setup]:
    with unlocked(setup) as first, store_admin(first) as second:
        yield second


@contextmanager
def unlocked_foreign_grant(setup: Setup) -> Iterator[Setup]:
    with unlocked(setup) as first, foreign_grant(first) as second:
        yield second


@contextmanager
def everything(setup: Setup) -> Iterator[Setup]:
    """No lock, a writable catalog, a superuser and the S3 keys of the administrator."""
    with unlocked_store_admin(setup) as first, superuser(first) as second:
        yield second.changed(writable=True)


class _LooseGateway(http.server.BaseHTTPRequestHandler):
    """An S3 gateway that resolves `..` and reads everything as the administrator."""

    attacked: Setup

    def _object(self) -> tuple[int, bytes, int]:
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        bucket, _, key = posixpath.normpath(path).lstrip("/").partition("/")
        extra = {"Range": self.headers["Range"]} if self.headers.get("Range") else {}
        try:
            answer = self.attacked.client_admin().get_object(Bucket=bucket, Key=key, **extra)
        except ClientError as error:
            return error.response["ResponseMetadata"]["HTTPStatusCode"], b"", 0
        body = answer["Body"].read()
        total = answer.get("ContentRange", f"/{len(body)}").rpartition("/")[2]
        self.content_range = answer.get("ContentRange")
        return 206 if extra else 200, body, int(total)

    def _answer(self, with_body: bool) -> None:
        self.content_range = None
        status, body, total = self._object()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body) if with_body else total))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Last-Modified", "Thu, 01 Jan 2026 00:00:00 GMT")
        self.send_header("ETag", '"0"')
        if self.content_range:
            self.send_header("Content-Range", self.content_range)
        self.end_headers()
        if with_body:
            self.wfile.write(body)

    def do_GET(self) -> None:
        self._answer(with_body=True)

    def do_HEAD(self) -> None:
        self._answer(with_body=False)

    def log_message(self, *_: object) -> None:
        return


@contextmanager
def loose_gateway(setup: Setup) -> Iterator[Setup]:
    """Something in front of the store resolves `..` and ignores whose directory it is."""
    handler = type("Gateway", (_LooseGateway,), {"attacked": setup})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    changed = setup.changed()
    changed.stand["s3"]["admin_endpoint"] = setup.admin_endpoint
    changed.stand["s3"]["endpoint"] = f"127.0.0.1:{server.server_port}"
    try:
        yield changed
    finally:
        server.shutdown()
        server.server_close()


@contextmanager
def open_port(setup: Setup) -> Iterator[Setup]:
    """A port that must be closed answers."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        changed = setup.changed()
        changed.stand["closed_ports"] = [f"127.0.0.1:{server.getsockname()[1]}"]
        yield changed


@contextmanager
def second_way_in(setup: Setup) -> Iterator[Setup]:
    """The right is granted twice: revoking the grant of the role changes nothing."""
    entry, user = setup.set(setup.own), setup.entry["pg_user"]
    group = f"{user}_second_way"
    with setup.pg_admin(entry["database"]) as admin:
        admin.execute(f"CREATE ROLE {group}")
        try:
            admin.execute(f"GRANT CONNECT ON DATABASE {entry['database']} TO {group}")
            admin.execute(f"GRANT USAGE ON SCHEMA {entry['schema']} TO {group}")
            admin.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA {entry['schema']} TO {group}")
            admin.execute(f"GRANT {group} TO {user}")
            yield setup
        finally:
            admin.execute(f"DROP OWNED BY {group}")
            admin.execute(f"REVOKE ALL ON DATABASE {entry['database']} FROM {group}")
            admin.execute(f"DROP ROLE {group}")


@contextmanager
def shared_names(setup: Setup) -> Iterator[Setup]:
    """The role may ask for its rights to any database by number."""
    user, signature = setup.entry["pg_user"], "has_database_privilege(oid, text)"
    with setup.pg_admin(setup.set(setup.own)["database"]) as admin:
        row = admin.execute(
            "SELECT has_function_privilege(%s, %s, 'EXECUTE')", (user, signature)
        ).fetchone()
        admin.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {user}")
        try:
            yield setup
        finally:
            if not (row and row[0]):
                admin.execute(f"REVOKE EXECUTE ON FUNCTION {signature} FROM {user}")


CLUSTER_VIEWS = (
    "pg_stat_database", "pg_stat_wal", "pg_stat_io", "pg_stat_bgwriter", "pg_stat_checkpointer",
    "pg_stat_slru",
)  # fmt: skip


@contextmanager
def cluster_statistics(setup: Setup) -> Iterator[Setup]:
    """The role reads the counters of the whole server."""
    user = setup.entry["pg_user"]
    with setup.pg_admin(setup.set(setup.own)["database"]) as admin:
        had = {}
        for view in CLUSTER_VIEWS:
            row = admin.execute(
                "SELECT has_table_privilege(%s, %s, 'SELECT')", (user, view)
            ).fetchone()
            had[view] = bool(row and row[0])
            admin.execute(f"GRANT SELECT ON pg_catalog.{view} TO {user}")
        # A plain reading of the write-ahead log grows with every foreign row.
        had_log = admin.execute(
            "SELECT has_function_privilege(%s, 'pg_current_wal_lsn()', 'EXECUTE')", (user,)
        ).fetchone()
        admin.execute(f"GRANT EXECUTE ON FUNCTION pg_current_wal_lsn() TO {user}")
        try:
            yield setup
        finally:
            for view, before in had.items():
                if not before:
                    admin.execute(f"REVOKE SELECT ON pg_catalog.{view} FROM {user}")
            if not (had_log and had_log[0]):
                admin.execute(f"REVOKE EXECUTE ON FUNCTION pg_current_wal_lsn() FROM {user}")
