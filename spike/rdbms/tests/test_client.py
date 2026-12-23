"""The connector against a real PostgreSQL with TLS, started for the tests."""

import dataclasses
import os
import pwd
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import psycopg2
import pytest

from spike.common.contract import Column, ContractError, Dataset, Sensitivity, Type
from spike.common.source import SourceError
from spike.rdbms.client import Database, Limits
from spike.synth.cmdb import make_cmdb
from spike.synth.commcell import Shape, make_commcell
from spike.synth.testbed import READER, make_testbed, to_sql
from spike.synth.tests.contracts import NONE, PII, TEXT, column

PASSWORD = "synthetic-password"
CI = Dataset(
    "ci",
    "cmdb.ci",
    "ci_id",
    (
        column("ci_id", TEXT),
        column("name", TEXT, untrusted=True),
        column("fqdn", TEXT, optional=True, untrusted=True),
        column("ip", TEXT, optional=True),
        column("owner", TEXT, PII, optional=True, untrusted=True),
        column("backup_required", Type.BOOLEAN, optional=True),
    ),
)
SETUP = f"""
CREATE ROLE reader LOGIN PASSWORD '{PASSWORD}';
CREATE ROLE writer LOGIN PASSWORD '{PASSWORD}';
CREATE ROLE editors;
CREATE ROLE switcher LOGIN NOINHERIT PASSWORD '{PASSWORD}' IN ROLE editors;
CREATE ROLE one_column LOGIN PASSWORD '{PASSWORD}';
CREATE ROLE boss LOGIN SUPERUSER PASSWORD '{PASSWORD}';
CREATE SCHEMA cmdb;
CREATE TABLE cmdb.ci (ci_id text PRIMARY KEY, name text, fqdn text, ip inet, os text,
  owner text, status text, backup_required boolean, description text);
CREATE TYPE cmdb.colour AS ENUM ('red', 'green');
CREATE TABLE cmdb.kinds (id bigint, small smallint, at timestamptz, plain timestamp,
  cost numeric(12, 2), share real, colour cmdb.colour, day date, doc jsonb, raw bytea,
  note text, "Odd ""name" text, password text);
INSERT INTO cmdb.kinds VALUES (9007199254740993, -3, '2026-01-10 03:00:00.9+01', now(), 12.5,
  0.25, 'green', '2026-01-10', '{{}}', 'x', E'\\u0159 \\n', 'x', 'never-read');
CREATE TABLE cmdb.twice (id bigint, note text);
INSERT INTO cmdb.twice VALUES (1, 'a'), (1, 'b');
CREATE TABLE cmdb.long (id bigint, note text);
INSERT INTO cmdb.long VALUES (1, repeat('x', 5000000));
CREATE TABLE cmdb.guarded (id bigint, note text);
INSERT INTO cmdb.guarded VALUES (1, 'mine'), (2, 'hidden');
ALTER TABLE cmdb.guarded ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON cmdb.guarded USING (id = 1);
CREATE FUNCTION cmdb.nap() RETURNS text LANGUAGE sql VOLATILE AS 'SELECT pg_sleep(30)::text';
CREATE VIEW cmdb.slow AS SELECT 1::bigint AS id, cmdb.nap() AS note;
CREATE SEQUENCE cmdb.counter;
GRANT USAGE ON SEQUENCE cmdb.counter TO reader;
CREATE VIEW cmdb.writes AS SELECT 1::bigint AS id, nextval('cmdb.counter')::text AS note;
CREATE VIEW cmdb.quotes AS SELECT 1::bigint AS id, ('secret-value'::text::int)::text AS note
  FROM cmdb.ci;
GRANT USAGE ON SCHEMA cmdb TO PUBLIC;
GRANT SELECT ON ALL TABLES IN SCHEMA cmdb TO reader, writer, switcher;
GRANT UPDATE (name) ON cmdb.ci TO writer;
GRANT DELETE ON cmdb.twice TO editors;
GRANT SELECT (ci_id, name) ON cmdb.ci TO one_column;
"""


@dataclass(frozen=True)
class Server:
    port: int
    ca: Path

    def open(self, user: str = "reader", limits: Limits | None = None, **more: object) -> Database:
        settings = {"host": "127.0.0.1", "password": PASSWORD, "ca_file": self.ca} | more
        host, password = str(settings["host"]), str(settings["password"])
        ca = Path(str(settings["ca_file"]))
        return Database(host, "cmdb", user, password, ca_file=ca, port=self.port, limits=limits)

    def admin(self) -> psycopg2.extensions.connection:
        con = psycopg2.connect(host="127.0.0.1", port=self.port, user="admin", dbname="cmdb",
                               password=PASSWORD)  # fmt: skip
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
    return cert, key


def programs() -> Path:
    """No skip: without the server nothing here would be tested, and nobody would notice."""
    if found := shutil.which("initdb"):
        return Path(found).parent
    installed = sorted(Path("/usr/lib/postgresql").glob("*/bin/initdb"))
    assert installed, "the tests need the programs of a PostgreSQL server"
    return installed[-1].parent


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Server]:
    folder = tmp_path_factory.mktemp("pg")
    cert, key = certificate(folder, "server")
    (folder / "password").write_text(PASSWORD)
    data = folder / "data"
    user = None
    if os.geteuid() == 0:  # PostgreSQL does not run as root
        user = pwd.getpwnam("postgres").pw_uid
        for path in (folder, *folder.iterdir()):
            os.chown(path, user, -1)
        for parent in list(folder.parents)[:3]:
            if parent.stat().st_uid == 0 and parent != Path("/tmp"):  # noqa: S108
                parent.chmod(0o755)
    key.chmod(0o600)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    def run(program: str, *arguments: str) -> None:
        subprocess.run(  # noqa: S603
            [str(programs() / program), *arguments], check=True, user=user, cwd=folder,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
        )  # fmt: skip

    run("initdb", "-D", str(data), "-U", "admin", "-A", "scram-sha-256", "-E", "UTF8",
        "--locale=C", "--pwfile", str(folder / "password"), "--no-sync")  # fmt: skip
    options = (
        f"-p {port} -c listen_addresses=127.0.0.1 -c unix_socket_directories='' -c fsync=off "
        f"-c ssl=on -c ssl_cert_file={cert} -c ssl_key_file={key}"
    )
    run("pg_ctl", "-D", str(data), "-w", "-o", options, "-l", str(folder / "log"), "start")
    try:
        started = Server(port, cert)
        con = psycopg2.connect(
            host="127.0.0.1", port=port, user="admin", dbname="postgres", password=PASSWORD
        )
        con.autocommit = True
        con.cursor().execute("CREATE DATABASE cmdb")
        con.close()
        con = started.admin()
        con.cursor().execute(SETUP)
        con.close()
        yield started
    finally:
        run("pg_ctl", "-D", str(data), "-m", "immediate", "stop")


def table(name: str, *columns: Column, key: str = "id") -> Dataset:
    return Dataset(name, f"cmdb.{name}", key, (column("id"), *columns))


NOTE = column("note", TEXT, optional=True)


def test_the_cmdb_of_a_testbed_can_be_loaded_and_read(server: Server) -> None:
    clients = make_commcell(Shape(clients=40, days=21))[0]["clients"][:10]
    clients[0]["display_name"] = "o'brien\\"
    tables = make_testbed(clients)[0]
    con = server.admin()
    with con.cursor() as cursor:
        cursor.execute("CREATE DATABASE testbed")
    con.close()
    con = psycopg2.connect(
        host="127.0.0.1", port=server.port, user="admin", dbname="testbed", password=PASSWORD
    )
    con.autocommit = True
    with con.cursor() as cursor:
        cursor.execute(f"CREATE ROLE {READER} LOGIN PASSWORD '{PASSWORD}'")
        cursor.execute(to_sql(tables))
        cursor.execute("SELECT count(*) FROM cmdb.application_items")
        assert cursor.fetchone() == (len(tables["application_items"]),)
    con.close()
    database = Database(
        "127.0.0.1", "testbed", READER, PASSWORD, ca_file=server.ca, port=server.port
    )
    for name, key in (("items", "ci_id"), ("applications", "app_id")):
        columns = (column(key, TEXT), column("name", TEXT, untrusted=True))
        rows = database.pull(Dataset(name, f"cmdb.{name}", key, columns)).rows
        there = [{key: row[key], "name": row["name"]} for row in tables[name]]
        assert sorted(rows, key=lambda r: str(r[key])) == there


def test_the_cmdb_comes_back_as_it_is(server: Server) -> None:
    shape = Shape(clients=60, days=21)
    items = make_cmdb(shape, make_commcell(shape)[0]["clients"])[0]["items"]
    names = sorted({name for item in items for name in item})
    con = server.admin()
    with con.cursor() as cursor:
        cursor.executemany(
            f"INSERT INTO cmdb.ci ({', '.join(names)}) VALUES ({', '.join(['%s'] * len(names))})",
            [[item.get(n) for n in names] for item in items],
        )
    con.close()
    pull = server.open(limits=Limits(page_rows=7)).pull(CI)
    wanted = {c.name for c in CI.columns}
    expected = [{k: v for k, v in i.items() if k in wanted and v is not None} for i in items]
    for row in pull.rows:
        row["ip"] = row["ip"].removesuffix("/32").removesuffix("/128")
    assert len(items) > 20
    assert sorted(pull.rows, key=lambda r: str(r["ci_id"])) == sorted(
        expected, key=lambda r: str(r["ci_id"])
    )
    assert pull.unknown_columns == ["description", "os", "status"]


def test_each_type_of_the_database(server: Server) -> None:
    kinds = table(
        "kinds",
        column("small"),
        column("at"),
        column("cost", Type.NUMBER),
        column("share", Type.NUMBER),
        column("colour", TEXT),
        column("day", TEXT),
        column("note", TEXT),
        Column("password", TEXT, Sensitivity.SECRET_ADJACENT),
    )
    pull = server.open().pull(kinds)
    assert pull.rows == [
        {
            "id": 9007199254740993,
            "small": -3,
            "at": 1768010400,
            "cost": 12.5,
            "share": 0.25,
            "colour": "green",
            "day": "2026-01-10",
            "note": "ř \n",
        }
    ]
    assert pull.unknown_columns == ["(invalid)", "doc", "plain", "raw"]


@pytest.mark.parametrize(
    "wrong",
    [column("plain"), column("doc", TEXT), column("raw", TEXT), column("note"), column("cost")],
)
def test_a_type_that_does_not_fit_is_refused(server: Server, wrong: Column) -> None:
    with pytest.raises(SourceError, match="not a type that gives"):
        server.open().pull(table("kinds", wrong))


@pytest.mark.parametrize("user", ["writer", "switcher", "boss"])
def test_an_account_that_may_write_is_refused(server: Server, user: str) -> None:
    with pytest.raises(SourceError, match="may write"):
        server.open(user).pull(CI)


def test_a_view_that_writes_does_not(server: Server) -> None:
    with pytest.raises(SourceError, match="25006"):  # a read only transaction
        server.open().pull(table("writes", NOTE))


def test_what_the_account_cannot_see_is_an_error(server: Server) -> None:
    with pytest.raises(ContractError, match="missing columns: fqdn"):
        server.open("one_column").pull(CI)
    # The database would leave rows out and say nothing.
    with pytest.raises(SourceError, match="not all of its rows"):
        server.open().pull(table("guarded", NOTE))
    with pytest.raises(ContractError, match="missing columns"):
        server.open().pull(table("absent", NOTE))


@pytest.mark.parametrize("name", [f.name for f in dataclasses.fields(Limits)])
@pytest.mark.parametrize("value", [0, -1])
def test_a_limit_of_nothing_is_refused(server: Server, name: str, value: int) -> None:
    with pytest.raises(ValueError, match="above zero"):
        server.open(limits=dataclasses.replace(Limits(), **{name: value}))


def test_a_long_number_is_rounded_and_never_an_error(server: Server) -> None:
    """A known limit: only an integer is exact or refused."""
    con = server.admin()
    with con.cursor() as cursor:
        cursor.execute(
            "CREATE TABLE cmdb.precise AS SELECT 1::bigint AS id, 12345678901234567.89 AS cost;"
            "GRANT SELECT ON cmdb.precise TO reader"
        )
    con.close()
    pull = server.open().pull(table("precise", column("cost", Type.NUMBER)))
    assert pull.rows == [{"id": 1, "cost": 12345678901234568.0}]


def test_limits(server: Server) -> None:
    with pytest.raises(SourceError, match="there twice"):
        server.open().pull(table("twice", NOTE))
    with pytest.raises(SourceError, match="more data"):
        server.open(limits=Limits(rows=1)).pull(table("twice", NOTE))
    with pytest.raises(ContractError, match=r"long\.note"):
        server.open().pull(table("long", NOTE))
    with pytest.raises(SourceError, match="more data"):
        server.open(limits=Limits(pull_bytes=10)).pull(table("kinds", NOTE))
    with pytest.raises(SourceError, match="too many columns"):
        server.open(limits=Limits(columns=2)).pull(table("kinds", NOTE))


def test_a_slow_view_is_given_up(server: Server) -> None:
    start = time.monotonic()
    with pytest.raises(SourceError, match="took too long"):
        server.open(limits=Limits(pull_seconds=0.5)).pull(table("slow", NOTE))
    assert time.monotonic() - start < 5


def test_a_server_that_goes_silent_is_given_up(server: Server) -> None:
    """A relay that passes the login and then nothing: no limit of the server helps."""
    listener = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()

    def copy(source: socket.socket, target: socket.socket, stops: bool) -> None:
        while data := source.recv(65536):
            if stops and stop.is_set():
                return
            target.sendall(data)

    def relay() -> None:
        client, _ = listener.accept()
        upstream = socket.create_connection(("127.0.0.1", server.port))
        for pair in ((client, upstream, False), (upstream, client, True)):
            threading.Thread(target=copy, args=pair, daemon=True).start()
        time.sleep(0.7)
        stop.set()

    threading.Thread(target=relay, daemon=True).start()
    silent = dataclasses.replace(server, port=listener.getsockname()[1])
    start = time.monotonic()
    with pytest.raises(SourceError, match="took too long"):
        # The view sleeps for 30 seconds, so the relay is silent when it is asked.
        silent.open(limits=Limits(pull_seconds=2)).pull(table("slow", NOTE))
    assert time.monotonic() - start < 10
    listener.close()


def test_only_the_right_server_gets_the_password(
    server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other, _ = certificate(tmp_path, "other")
    for wrong in ({"ca_file": other}, {"host": "localhost"}, {"password": "wrong-password"}):
        with pytest.raises(SourceError, match="no connection") as caught:
            server.open(**wrong).pull(CI)
        assert caught.value.__context__ is None
        assert "password" not in str(caught.value)
    # The environment does not weaken it.
    for name, value in {"PGSSLMODE": "disable", "PGHOSTADDR": "192.0.2.1", "PGOPTIONS": "-c x=y",
                        "PGUSER": "admin"}.items():  # fmt: skip
        monkeypatch.setenv(name, value)
    assert server.open().pull(table("kinds")).rows


def test_a_server_without_tls_gets_nothing(tmp_path: Path) -> None:
    cert, _ = certificate(tmp_path, "server")
    got: list[bytes] = []
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(10)

        def refuse() -> None:
            client, _ = listener.accept()
            got.append(client.recv(1000))
            client.sendall(b"N")
            got.append(client.recv(1000))
            client.close()

        thread = threading.Thread(target=refuse)
        thread.start()
        with pytest.raises(SourceError, match="no connection"):
            Server(listener.getsockname()[1], cert).open().pull(CI)
        thread.join(5)
    assert got == [bytes.fromhex("0000000804d2162f"), b""]  # only the question for TLS


def test_an_error_says_nothing_of_the_data(server: Server) -> None:
    con = server.admin()
    con.cursor().execute("INSERT INTO cmdb.ci (ci_id, name) VALUES ('CI-X', 'x')")
    con.close()
    with pytest.raises(SourceError, match="22P02") as caught:
        server.open().pull(table("quotes", NOTE))
    assert "secret-value" not in repr(caught.value)
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert PASSWORD not in repr(server.open())


@pytest.mark.parametrize("host", ["", "a,b", "/tmp", "a b", "@x"])  # noqa: S108
def test_a_host_that_is_not_one_server(host: str) -> None:
    with pytest.raises(ValueError, match="host"):
        Database(host, "cmdb", "u", "p", ca_file=Path("x"))


@pytest.mark.parametrize("name", ["", "host=192.0.2.1", "postgresql://192.0.2.1/x"])
def test_a_database_name_that_brings_other_settings(name: str) -> None:
    with pytest.raises(ValueError, match="database"):
        Database("db.example.org", name, "u", "p", ca_file=Path("x"))


@pytest.mark.parametrize("report", ["ci", "cmdb.ci; DROP TABLE x", 'cmdb."ci', "a.b.c"])
def test_a_table_is_a_schema_and_a_name(server: Server, report: str) -> None:
    with pytest.raises(SourceError, match=r"schema\.table"):
        server.open().pull(Dataset("ci", report, "id", (column("id", who=NONE),)))


def test_a_key_of_two_columns(server: Server) -> None:
    both = Dataset("twice", "cmdb.twice", ("id", "note"), (column("id"), column("note", TEXT)))
    rows = server.open().pull(both).rows
    assert sorted(r["note"] for r in rows) == ["a", "b"]
    with pytest.raises(SourceError, match="a key is there twice"):
        server.open().pull(dataclasses.replace(both, key="id"))


def test_no_setting_shows_the_password_when_it_cannot_be_encoded(server: Server) -> None:
    for name in ("\udcff", "a\0b"):
        with pytest.raises(ValueError, match="not allowed") as caught:
            server.open(ca_file=Path(name))
        assert PASSWORD not in repr(caught.value)
