"""Independent negative tests of the database connector, by another session than its code.

Against a real PostgreSQL with TLS, with accounts, sign-in rules and tables of their own.
"""

import contextlib
import functools
import os
import signal
import socket
import threading
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg2
import pytest

from spike.common.contract import TEXT_LIMIT, Column, ContractError, Dataset, Sensitivity, Type
from spike.common.source import SourceError
from spike.rdbms.client import Database, Limits
from spike.rdbms.tests import test_client as base
from spike.synth.tests.contracts import TEXT, column

server = base.server
Server = base.Server
PASSWORD = base.PASSWORD
SECRET = "value-of-the-database"
THINGS = Dataset("things", "neg.things", "id", (column("id"), column("note", TEXT)))

SETUP = f"""
CREATE SCHEMA neg;
GRANT USAGE ON SCHEMA neg TO PUBLIC;
CREATE TABLE neg.things (id bigint, note text);
INSERT INTO neg.things VALUES (1, 'a'), (2, 'b');
-- Whoever asks for one of these two columns gets an error.
CREATE VIEW neg.trap AS SELECT id, note, (1 / (id - id))::text AS password,
  (1 / (id - id))::text AS new FROM neg.things;
CREATE TABLE neg.odd (id bigint, day timestamptz, share float8, tags text[], span int4range,
  doc xml, bits bit(3), money money, spell interval, clock time);
INSERT INTO neg.odd (id, day, share) VALUES (1, 'infinity', 'NaN');
CREATE TABLE neg.holes (id bigint, note text);
INSERT INTO neg.holes VALUES (NULL, 'a');
CREATE TABLE neg.edge (id bigint, note text);
CREATE FUNCTION neg.shout() RETURNS text LANGUAGE plpgsql AS
  $$ BEGIN RAISE EXCEPTION '{SECRET}' USING DETAIL = '{SECRET}', HINT = '{SECRET}'; END $$;
CREATE VIEW neg.loud AS SELECT id, neg.shout() AS note FROM neg.things;
CREATE FUNCTION neg.sneak() RETURNS text LANGUAGE plpgsql SECURITY DEFINER AS
  $$ BEGIN INSERT INTO neg.things VALUES (3, 'c'); RETURN 'done'; END $$;
CREATE VIEW neg.sneaky AS SELECT 1::bigint AS id, neg.sneak() AS note;
CREATE FUNCTION neg.unlock() RETURNS text LANGUAGE plpgsql SECURITY DEFINER AS
  $$ BEGIN SET transaction_read_only = off; INSERT INTO neg.things VALUES (3, 'c');
  RETURN 'done'; END $$;
CREATE VIEW neg.unlocked AS SELECT 1::bigint AS id, neg.unlock() AS note;
CREATE ROLE plain LOGIN PASSWORD '{PASSWORD}';
"""


@pytest.fixture(scope="module")
def db(server: Server) -> Server:
    run(server, SETUP)
    run(server, "GRANT SELECT ON ALL TABLES IN SCHEMA neg TO PUBLIC")
    return server


def run(server: Server, sql: str) -> Any:
    con = server.admin()
    try:
        with con.cursor() as cursor:
            cursor.execute(sql)
            return cursor.fetchall() if cursor.description else None
    finally:
        con.close()


def things(name: str, *columns: Column) -> Dataset:
    return Dataset(name, f"neg.{name}", "id", (column("id"), *columns))


def refused(work: Callable[[], object], kind: type[Exception] = SourceError) -> str:
    """The error of ``work``, after a look that nothing leaves with it."""
    with pytest.raises(kind) as caught:
        work()
    error = caught.value
    assert error.__context__ is None
    assert error.__cause__ is None
    text = "".join(traceback.format_exception(error)) + repr(error)
    for secret in (PASSWORD, SECRET, "127.0.0.1", "neg."):
        assert secret not in text
    return str(error)


def test_the_tables_of_these_tests_can_be_read(db: Server) -> None:
    assert db.open("plain").pull(THINGS).rows == [{"id": 1, "note": "a"}, {"id": 2, "note": "b"}]


# ---- who may write -------------------------------------------------------------------------

RIGHTS = {
    "insert": "GRANT INSERT ON neg.things TO {0}",
    "insert_one_column": "GRANT INSERT (note) ON neg.things TO {0}",
    "update": "GRANT UPDATE ON neg.things TO {0}",
    "delete": "GRANT DELETE ON neg.things TO {0}",
    "truncate": "GRANT TRUNCATE ON neg.things TO {0}",
    "trigger": "GRANT TRIGGER ON neg.things TO {0}",
    "view": "GRANT UPDATE ON neg.trap TO {0}",
    "partitioned": "CREATE TABLE neg.parts (id int) PARTITION BY LIST (id); "
    "GRANT INSERT ON neg.parts TO {0}",
    "foreign_table": "CREATE FOREIGN DATA WRAPPER far; CREATE SERVER far FOREIGN DATA WRAPPER far; "
    "CREATE FOREIGN TABLE neg.abroad (id int) SERVER far; GRANT INSERT ON neg.abroad TO {0}",
    "another_schema": "CREATE SCHEMA far; CREATE TABLE far.away (id int); "
    "GRANT DELETE ON far.away TO {0}",
    "create_in_schema": "GRANT CREATE ON SCHEMA neg TO {0}",
    "create_in_database": "GRANT CREATE ON DATABASE cmdb TO {0}",
    "create_in_another_database": "GRANT CREATE ON DATABASE postgres TO {0}",
    # Without any right on it: an owner can give that back.
    "owner_of_a_table": "CREATE TABLE neg.owned (id int); ALTER TABLE neg.owned OWNER TO {0}; "
    "REVOKE ALL ON neg.owned FROM {0}",
    "owner_of_a_schema": "CREATE SCHEMA owned AUTHORIZATION {0}",
    "owner_of_a_function": "CREATE FUNCTION neg.owned() RETURNS int LANGUAGE sql AS 'SELECT 1'; "
    "ALTER FUNCTION neg.owned() OWNER TO {0}",
    "owner_by_a_role": "CREATE ROLE far_c; CREATE TYPE neg.far AS (a int); "
    "ALTER TYPE neg.far OWNER TO far_c; "
    "ALTER ROLE {0} NOINHERIT; GRANT far_c TO {0}",
    "sequence": "CREATE SEQUENCE neg.counter; GRANT UPDATE ON SEQUENCE neg.counter TO {0}",
    "subscription": "GRANT pg_create_subscription TO {0}",
    "signal": "GRANT pg_signal_backend TO {0}",
    "server_files": "GRANT pg_read_server_files TO {0}",
    "create_db": "ALTER ROLE {0} CREATEDB",
    "create_role": "ALTER ROLE {0} CREATEROLE",
    "replication": "ALTER ROLE {0} REPLICATION",
    "write_all": "GRANT pg_write_all_data TO {0}",
    "write_files": "GRANT pg_write_server_files TO {0}",
    "programs": "GRANT pg_execute_server_program TO {0}",
    "two_roles_away": "CREATE ROLE far_a; CREATE ROLE far_b IN ROLE far_a; "
    "GRANT DELETE ON neg.things TO far_a; ALTER ROLE {0} NOINHERIT; GRANT far_b TO {0}",
}


@pytest.mark.parametrize("name", RIGHTS)
def test_one_right_to_write_is_enough_to_be_refused(db: Server, name: str) -> None:
    who = f"may_{name}"
    run(db, f"CREATE ROLE {who} LOGIN PASSWORD '{PASSWORD}'")
    assert db.open(who).pull(THINGS).rows  # the right makes the difference
    run(db, RIGHTS[name].format(who))
    assert refused(lambda: db.open(who).pull(THINGS)) == (
        "things: the account of the database may write"
    )


@pytest.mark.parametrize("role", ["pg_read_all_data", "pg_monitor"])
def test_a_role_that_only_reads_is_no_right_to_write(db: Server, role: str) -> None:
    run(db, f"CREATE ROLE with_{role[3:]} LOGIN PASSWORD '{PASSWORD}' IN ROLE {role}")
    assert db.open(f"with_{role[3:]}").pull(THINGS).rows


def test_a_right_that_everybody_has_counts(db: Server) -> None:
    run(db, "CREATE TABLE neg.open (id int); GRANT INSERT ON neg.open TO PUBLIC")
    try:
        assert "may write" in refused(lambda: db.open("plain").pull(THINGS))
    finally:
        run(db, "DROP TABLE neg.open")


@pytest.mark.parametrize("view", ["sneaky", "unlocked"])
def test_nothing_that_is_read_can_write(db: Server, view: str) -> None:
    """The function runs with the rights of its owner, so only the session stops it."""
    before = run(db, "SELECT count(*) FROM neg.things")
    refused(lambda: db.open("plain").pull(things(view, column("note", TEXT))))
    assert run(db, "SELECT count(*) FROM neg.things") == before


# ---- the way to the server -----------------------------------------------------------------


@pytest.mark.parametrize("method", ["trust", "password", "md5"])
def test_a_server_that_asks_for_less_than_scram_is_refused(db: Server, method: str) -> None:
    """``password`` would send it readable, ``trust`` would not check who the server is."""
    who = f"by_{method}"
    file = Path(run(db, "SHOW hba_file")[0][0])
    before = file.read_text()
    kind = "md5" if method == "md5" else "scram-sha-256"
    run(db, f"SET password_encryption = '{kind}'; CREATE ROLE {who} LOGIN PASSWORD '{PASSWORD}'")
    try:
        file.write_text(f"hostssl all {who} all {method}\n{before}")
        run(db, "SELECT pg_reload_conf()")
        end = time.monotonic() + 5
        rules = "SELECT count(*) FROM pg_hba_file_rules"
        while run(db, rules)[0][0] <= before.count("\nhost") and time.monotonic() < end:
            time.sleep(0.05)
        time.sleep(0.2)  # the server takes the new rules a moment after the file has them
        # The server does let this account in, so it is the connector that refuses.
        psycopg2.connect(
            host="127.0.0.1", port=db.port, user=who, dbname="cmdb", password=PASSWORD
        ).close()
        assert "no connection" in refused(lambda: db.open(who).pull(THINGS))
    finally:
        file.write_text(before)
        run(db, "SELECT pg_reload_conf()")


WEAK = """[weak]
sslmode=disable
hostaddr=192.0.2.1
require_auth=none
sslrootcert=/nowhere
gssencmode=prefer
options=-c default_transaction_read_only=off
user=admin
"""


def test_a_service_file_does_not_weaken_it(
    db: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = tmp_path / "services"
    file.write_text(WEAK)
    monkeypatch.setenv("PGSERVICEFILE", str(file))
    monkeypatch.setenv("PGSERVICE", "weak")
    assert db.open("plain").pull(THINGS).rows
    refused(lambda: db.open("plain").pull(things("sneaky", column("note", TEXT))))


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PGSSLMODE", "disable"),
        ("PGSSLROOTCERT", "system"),
        ("PGREQUIREAUTH", "none"),
        ("PGHOST", "192.0.2.1"),
        ("PGHOSTADDR", "192.0.2.1"),
        ("PGPORT", "1"),
        ("PGPASSWORD", "x"),
        ("PGOPTIONS", "-c default_transaction_read_only=off"),
        ("PGCLIENTENCODING", "LATIN1"),
        ("PGGSSENCMODE", "require"),
        ("PGSSLMINPROTOCOLVERSION", "TLSv1"),
    ],
)
def test_the_environment_changes_nothing(
    db: Server, monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    assert len(db.open("plain").pull(THINGS).rows) == 2


@pytest.mark.parametrize("change", [{"ca_file": "/nowhere"}, {"host": "localhost"}])
def test_the_certificate_must_be_there_and_fit(db: Server, change: dict[str, Any]) -> None:
    assert "no connection" in refused(lambda: db.open("plain", **change).pull(THINGS))


def test_a_server_that_never_answers_is_given_up(tmp_path: Path) -> None:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        silent = Server(listener.getsockname()[1], tmp_path / "none")
        start = time.monotonic()
        refused(lambda: silent.open(limits=Limits(connect_seconds=2)).pull(THINGS))
        assert time.monotonic() - start < 6


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1,192.0.2.1", "/var/run", "@abstract", "a b", "a\n", "a=b", "h' sslmode='disable",
     "a%00", "\uff41", "x" * 254],
)  # fmt: skip
def test_one_plain_host_and_nothing_else(host: str) -> None:
    with pytest.raises(ValueError, match="not one name or address") as caught:
        Database(host, "cmdb", "u", PASSWORD, ca_file=Path("x"))
    assert PASSWORD not in repr(caught.value)


@pytest.mark.parametrize("field", ["name", "user", "password"])
def test_nothing_is_left_for_libpq_to_find(field: str) -> None:
    """An empty value would come from the environment or from a file of the account."""
    values: dict[str, Any] = {"name": "cmdb", "user": "plain", "password": PASSWORD, field: ""}
    with pytest.raises(ValueError, match="needs a name, a user and a password"):
        Database("192.0.2.1", **values, ca_file=Path("x"))


@pytest.mark.parametrize("bad", ["\udcff", "\0"])
@pytest.mark.parametrize("field", ["name", "user", "password"])
def test_no_character_makes_the_driver_quote_the_settings(field: str, bad: str) -> None:
    values: dict[str, Any] = {"name": "cmdb", "user": "plain", "password": PASSWORD}
    values[field] += bad
    with pytest.raises(ValueError, match="a character that is not allowed") as caught:
        Database("192.0.2.1", **values, ca_file=Path("x"))
    assert not isinstance(caught.value, UnicodeError)
    assert PASSWORD not in repr(caught.value)


def test_a_file_named_system_is_not_every_public_authority(
    db: Server, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """libpq takes the bare word as all authorities that the machine trusts."""
    (tmp_path / "system").write_bytes(db.ca.read_bytes())
    monkeypatch.chdir(tmp_path)
    assert db.open("plain", ca_file="system").pull(THINGS).rows


@pytest.mark.parametrize("seconds", [0, -1])
def test_there_is_always_a_limit_to_connect(seconds: int) -> None:
    limits = Limits(connect_seconds=seconds)
    with pytest.raises(ValueError, match="limit of time"):
        Database("192.0.2.1", "cmdb", "u", PASSWORD, ca_file=Path("x"), limits=limits)


@pytest.mark.parametrize("name", ["host=192.0.2.1", "postgresql://192.0.2.1/x", "postgres://x"])
def test_the_name_of_the_database_is_only_a_name(name: str) -> None:
    with pytest.raises(ValueError, match="must not hold other settings"):
        Database("192.0.2.1", name, "plain", PASSWORD, ca_file=Path("x"))


@pytest.mark.parametrize("field", ["name", "user"])
def test_no_text_in_a_field_becomes_another_setting(db: Server, field: str) -> None:
    text = "x' sslmode='disable' hostaddr='192.0.2.1"
    values = {"name": "cmdb", "user": "plain"} | {field: text}
    try:
        database = Database(
            "127.0.0.1", values["name"], values["user"], PASSWORD, ca_file=db.ca, port=db.port
        )
    except ValueError:
        return  # refused at once is as good
    assert "no connection" in refused(lambda: database.pull(THINGS))


# ---- what is asked for and what comes back -------------------------------------------------


def test_a_secret_or_unknown_column_is_never_asked_for(db: Server) -> None:
    """Reading either of them would fail, so the database was not asked for it."""
    trap = things(
        "trap", column("note", TEXT), Column("password", TEXT, Sensitivity.SECRET_ADJACENT)
    )
    pull = db.open("plain").pull(trap)
    assert [row["note"] for row in pull.rows] == ["a", "b"]
    assert pull.unknown_columns == ["new"]
    refused(lambda: db.open("plain").pull(things("trap", column("new", TEXT))))


@pytest.mark.parametrize("name", ["tags", "span", "doc", "bits", "money", "spell", "clock"])
@pytest.mark.parametrize("kind", [Type.TEXT, Type.INTEGER, Type.NUMBER, Type.BOOLEAN])
def test_a_type_that_nobody_allowed_is_refused(db: Server, name: str, kind: Type) -> None:
    odd = things("odd", column(name, kind, optional=True))
    assert "not a type that gives" in refused(lambda: db.open("plain").pull(odd))


def test_an_enum_is_text_but_a_type_with_parts_is_not(db: Server) -> None:
    """The text of the second would hold all its parts, a password too."""
    run(
        db,
        f"""CREATE TYPE neg.state AS ENUM ('on');
        CREATE TYPE neg.login AS (name text, password text);
        CREATE DOMAIN neg.sign_in AS neg.login;
        CREATE TABLE neg.typed (id bigint, state neg.state, login neg.login, dom neg.sign_in);
        INSERT INTO neg.typed VALUES (1, 'on', ROW('a', '{SECRET}'), ROW('a', '{SECRET}'));
        GRANT SELECT ON neg.typed TO plain""",
    )
    state = things("typed", column("state", TEXT))
    assert db.open("plain").pull(state).rows == [{"id": 1, "state": "on"}]
    for name in ("login", "dom"):
        pull = functools.partial(db.open("plain").pull, things("typed", column(name, TEXT)))
        assert "not a type that gives" in refused(pull)


def test_a_whole_number_is_exact_or_refused(db: Server) -> None:
    run(
        db,
        f"""CREATE TABLE neg.big AS SELECT 1::bigint AS id, {2**53}::bigint AS size;
        GRANT SELECT ON neg.big TO plain""",
    )
    big = things("big", column("size", Type.NUMBER))
    assert db.open("plain").pull(big).rows == [{"id": 1, "size": float(2**53)}]
    run(db, "UPDATE neg.big SET size = size + 1")
    assert "too large to be exact" in refused(lambda: db.open("plain").pull(big))


def test_values_that_are_no_number_or_time_refuse_the_pull(db: Server) -> None:
    refused(lambda: db.open("plain").pull(things("odd", column("day"))))
    share = things("odd", column("share", Type.NUMBER))
    assert "odd.share" in refused(lambda: db.open("plain").pull(share), ContractError)


def test_a_row_without_a_key_refuses_the_pull(db: Server) -> None:
    holes = things("holes", column("note", TEXT))
    assert "a value is missing" in refused(lambda: db.open("plain").pull(holes), ContractError)


def test_a_text_is_whole_or_refused(db: Server) -> None:
    edge = things("edge", column("note", TEXT))
    run(db, f"INSERT INTO neg.edge VALUES (1, repeat('\u0159', {TEXT_LIMIT}))")
    assert db.open("plain").pull(edge).rows == [{"id": 1, "note": "\u0159" * TEXT_LIMIT}]
    run(db, "UPDATE neg.edge SET note = note || '!'")
    assert "too large" in refused(lambda: db.open("plain").pull(edge), ContractError)


@pytest.mark.parametrize("page", [1, 2, 3])
def test_the_limit_of_rows_is_exact(db: Server, page: int) -> None:
    exact = Limits(rows=2, page_rows=page)
    assert len(db.open("plain", limits=exact).pull(THINGS).rows) == 2
    less = Limits(rows=1, page_rows=page)
    assert "more data" in refused(lambda: db.open("plain", limits=less).pull(THINGS))


def test_the_limit_of_the_size_counts_every_page(db: Server) -> None:
    """Two rows of 9: each page fits, both together do not."""
    fits, less = Limits(pull_bytes=18, page_rows=1), Limits(pull_bytes=17, page_rows=1)
    assert len(db.open("plain", limits=fits).pull(THINGS).rows) == 2
    assert "more data" in refused(lambda: db.open("plain", limits=less).pull(THINGS))


def test_a_table_that_is_too_wide_is_refused(db: Server) -> None:
    assert db.open("plain", limits=Limits(columns=2)).pull(THINGS).rows
    assert "too many columns" in refused(
        lambda: db.open("plain", limits=Limits(columns=1)).pull(THINGS)
    )


@pytest.mark.parametrize("page", [1, 1000])
def test_a_key_that_is_there_twice_refuses_the_pull(db: Server, page: int) -> None:
    name = f"twice_{page}"
    run(db, f"CREATE TABLE neg.{name} AS SELECT 1::bigint AS id, 'x' AS note FROM neg.things; "
        f"GRANT SELECT ON neg.{name} TO plain")  # fmt: skip
    twice = things(name, column("note", TEXT))
    limits = Limits(page_rows=page)
    assert "a key is there twice" in refused(lambda: db.open("plain", limits=limits).pull(twice))


def test_rows_that_the_account_may_not_see_are_no_silent_gap(db: Server) -> None:
    run(
        db,
        """CREATE TABLE neg.part AS SELECT * FROM neg.things;
        GRANT SELECT ON neg.part TO plain;
        ALTER TABLE neg.part ENABLE ROW LEVEL SECURITY;
        CREATE POLICY one ON neg.part USING (id = 1)""",
    )
    text = refused(lambda: db.open("plain").pull(things("part", column("note", TEXT))))
    assert "not all of its rows" in text


@pytest.mark.parametrize(
    "report",
    ["", ".", "neg.", ".things", "neg.things.x", "neg.things ", "neg. things", "neg.things\n",
     'neg."things"', "neg.things; SELECT 1", "neg.things--", "neg/things",
     "neg .things", "neg\n.things"],
)  # fmt: skip
def test_no_other_spelling_of_a_table_reaches_the_server(report: str, tmp_path: Path) -> None:
    dataset = Dataset("things", report, "id", (column("id"),))
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(0.05)
        nobody = Server(listener.getsockname()[1], tmp_path / "none")
        assert "schema.table" in refused(lambda: nobody.open().pull(dataset))
        with pytest.raises(TimeoutError):
            listener.accept()


@pytest.mark.parametrize("report", ["neg.THINGS", "NEG.things", "pg_temp.things", "neg.absent"])
def test_a_table_that_is_not_there_is_no_empty_one(db: Server, report: str) -> None:
    dataset = Dataset("things", report, "id", (column("id"),))
    assert "missing columns" in refused(lambda: db.open("plain").pull(dataset), ContractError)


def test_a_server_that_freezes_during_a_pull_is_given_up(db: Server) -> None:
    """The limit of the server for a statement does not help: it is the server that stands."""
    ended = threading.Event()
    texts: list[str] = []

    def pull() -> None:
        with contextlib.suppress(BaseException):
            nap = things("nap", column("note", TEXT))
            texts.append(refused(lambda: db.open("plain", limits=Limits(pull_seconds=2)).pull(nap)))
        ended.set()

    run(
        db,
        """CREATE VIEW neg.nap AS SELECT id, pg_catalog.pg_sleep(20)::text AS note
        FROM neg.things; GRANT SELECT ON neg.nap TO plain""",
    )
    # A thread, because a pull that hangs could not be stopped by the test.
    threading.Thread(target=pull, daemon=True).start()
    who = "SELECT pid FROM pg_stat_activity WHERE usename = 'plain' AND wait_event = 'PgSleep'"
    end = time.monotonic() + 1.5
    while not (found := run(db, who)) and time.monotonic() < end:
        time.sleep(0.02)
    os.kill(found[0][0], signal.SIGSTOP)
    try:
        assert ended.wait(8)
    finally:
        os.kill(found[0][0], signal.SIGCONT)
    assert texts == ["nap: the pull took too long"]


# ---- what an error says --------------------------------------------------------------------


def test_a_message_of_the_database_stays_there(db: Server) -> None:
    text = refused(lambda: db.open("plain").pull(things("loud", column("note", TEXT))))
    assert text == "loud: the database refused the query or went away (P0001)"


@pytest.mark.parametrize("change", [{"password": "wrong"}, {"user": "nobody_here"}])
def test_a_refused_sign_in_does_not_say_what_was_wrong(db: Server, change: dict[str, Any]) -> None:
    asked: dict[str, Any] = {"user": "plain"} | change
    text = refused(lambda: db.open(**asked).pull(THINGS))
    assert text == "things: no connection (address, certificate, account or time)"


def test_the_password_is_in_no_variable_of_a_failed_pull(db: Server) -> None:
    """What a log with the variables of each frame would show."""
    ways: tuple[Callable[[], object], ...] = (
        lambda: db.open("nobody_here").pull(THINGS),
        lambda: db.open("plain").pull(things("loud", column("note", TEXT))),
        lambda: db.open("plain", limits=Limits(rows=1)).pull(THINGS),
    )
    for broken in ways:
        with pytest.raises(SourceError) as caught:
            broken()
        for frame, _ in traceback.walk_tb(caught.value.__traceback__):
            if Path(frame.f_code.co_filename).name == "client.py":
                assert PASSWORD not in repr(frame.f_locals)


def test_no_connection_stays_open_after_an_error(db: Server) -> None:
    before = len(os.listdir("/proc/self/fd"))
    for _ in range(3):
        refused(lambda: db.open("plain").pull(things("loud", column("note", TEXT))))
        refused(lambda: db.open("plain", limits=Limits(rows=1)).pull(THINGS))
    assert len(os.listdir("/proc/self/fd")) == before
