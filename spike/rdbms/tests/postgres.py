"""A real PostgreSQL with TLS on the loopback address, started for a test and gone after it."""

import os
import pwd
import secrets
import shutil
import socket
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import psycopg2

from spike.rdbms.client import Database, Limits

PASSWORD = secrets.token_hex(16)  # another one in each process, only for this server


@dataclass(frozen=True)
class Server:
    port: int
    ca: Path

    def open(self, user: str = "reader", limits: Limits | None = None, **more: object) -> Database:
        settings = {"host": "127.0.0.1", "password": PASSWORD, "ca_file": self.ca} | more
        host, password = str(settings["host"]), str(settings["password"])
        ca = Path(str(settings["ca_file"]))
        return Database(host, "cmdb", user, password, ca_file=ca, port=self.port, limits=limits)

    def admin(self, database: str = "cmdb") -> psycopg2.extensions.connection:
        con = psycopg2.connect(host="127.0.0.1", hostaddr="", port=self.port, user="admin",
                               dbname=database, password=PASSWORD, options="",
                               sslmode="verify-full",
                               sslrootcert=str(self.ca))  # fmt: skip
        con.autocommit = True
        return con


def certificate(folder: Path, name: str) -> tuple[Path, Path]:
    cert, key = folder / f"{name}.crt", folder / f"{name}.key"
    command = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2"]
    subject = ["-subj", "/CN=test", "-addext", "subjectAltName=IP:127.0.0.1"]
    subprocess.run(  # noqa: S603
        [*command, *subject, "-keyout", str(key), "-out", str(cert)],
        check=True,
        capture_output=True,
    )
    key.chmod(0o600)
    return cert, key


def programs() -> Path:
    """No skip: without the server nothing here would be tested, and nobody would notice."""
    if found := shutil.which("initdb"):
        return Path(found).parent
    installed = sorted(Path("/usr/lib/postgresql").glob("*/bin/initdb"))
    assert installed, "the tests need the programs of a PostgreSQL server"
    return installed[-1].parent


def below_temporary(folder: Path) -> list[Path]:
    """The parents that may be opened for the server: never the temporary folder or one above."""
    top = Path(tempfile.gettempdir()).resolve()
    return [p for p in folder.resolve().parents if p.is_relative_to(top) and p != top]


@contextmanager
def running(folder: Path, setup: str) -> Iterator[Server]:
    """A server with the database ``cmdb``, filled by ``setup``; ``folder`` is there and empty."""
    cert, key = certificate(folder, "server")
    password = folder / "password"
    password.touch(mode=0o600)
    password.write_text(PASSWORD)
    data = folder / "data"
    user = None
    if os.geteuid() == 0:  # PostgreSQL does not run as root
        user = pwd.getpwnam("postgres").pw_uid
        for path in (folder, *folder.iterdir()):
            os.chown(path, user, -1)
        for parent in below_temporary(folder):
            parent.chmod(0o711)  # to pass through, not to look around
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    def run(program: str, *arguments: str) -> None:
        subprocess.run(  # noqa: S603
            [str(programs() / program), *arguments], check=True, user=user, cwd=folder,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
        )  # fmt: skip

    try:
        run("initdb", "-D", str(data), "-U", "admin", "-A", "scram-sha-256", "-E", "UTF8",
            "--locale=C", "--pwfile", str(password), "--no-sync")  # fmt: skip
    finally:
        password.unlink()
    options = (
        f"-p {port} -c listen_addresses=127.0.0.1 -c unix_socket_directories='' -c fsync=off "
        f"-c ssl=on -c ssl_cert_file={cert} -c ssl_key_file={key}"
    )
    run("pg_ctl", "-D", str(data), "-w", "-o", options, "-l", str(folder / "log"), "start")
    try:
        started = Server(port, cert)
        con = started.admin("postgres")
        con.cursor().execute("CREATE DATABASE cmdb")
        con.close()
        con = started.admin()
        con.cursor().execute(setup)
        con.close()
        yield started
    finally:
        run("pg_ctl", "-D", str(data), "-m", "immediate", "stop")
