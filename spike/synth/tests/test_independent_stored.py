"""The CIs of the independent part come back from PostgreSQL as they went in.

Only the database takes part, with the types of the columns from the description of the data:
a type that changes a value (as ``inet`` does with an address) would change the planted case.
"""

import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg2
import pytest
from psycopg2 import sql

from spike.synth import Shape, Tables, make_cmdb, make_commcell
from spike.synth.independent import plant

TYPES = {
    "ci_id": "text",
    "name": "text",
    "fqdn": "text",
    "ip": "text",
    "os": "text",
    "owner": "text",
    "status": "text",
    "backup_required": "boolean",
    "description": "text",
}


def programs() -> Path:
    """The newest PostgreSQL of the machine, as Debian and Ubuntu install it."""
    found = sorted(Path("/usr/lib/postgresql").glob("*/bin"), key=lambda p: int(p.parent.name))
    if found:
        return found[-1]
    program = shutil.which("initdb")
    assert program, "PostgreSQL is not installed"
    return Path(program).resolve().parent


@pytest.fixture(scope="module")
def database() -> Iterator[Any]:
    """An empty server for this module, reached over a socket in its own folder."""
    # Not tmp_path: pytest closes that one to the user of the server, and a path of a socket
    # must be short.
    with tempfile.TemporaryDirectory(prefix="pg-") as name:
        yield from server(Path(name))


def server(folder: Path) -> Iterator[Any]:
    user: dict[str, Any] = {}
    if os.geteuid() == 0:  # PostgreSQL refuses to run as root
        shutil.chown(folder, "postgres", "postgres")
        user = {"user": "postgres", "group": "postgres", "extra_groups": []}

    def run(program: str, *arguments: str) -> None:
        command = [str(programs() / program), "-D", str(folder / "data"), *arguments]
        subprocess.run(  # noqa: S603 (fixed programs of the test)
            command, check=True, cwd=folder, stdout=subprocess.DEVNULL, timeout=60, **user
        )

    run("initdb", "-U", "test", "-A", "trust", "-E", "UTF8", "--no-sync")
    log = str(folder / "log")
    run("pg_ctl", "-w", "-l", log, "-o", f"-k {folder} -c listen_addresses='' -F", "start")
    try:
        connection = psycopg2.connect(host=str(folder), user="test", dbname="postgres")
        yield connection
        connection.close()
    finally:
        run("pg_ctl", "-w", "-m", "immediate", "stop")


def tables_of(seed: int) -> dict[str, Tables]:
    shape = Shape(seed=seed)
    commcell, _ = make_commcell(shape)
    cmdb, truth = make_cmdb(shape, commcell["clients"])
    return {"commcell": commcell, "cmdb": cmdb, "truth": truth}


def stored(connection: Any, rows: list[dict[str, Any]], types: dict[str, str]) -> list[Any]:
    """The rows after a way into a table and back; a field without a value is missing again."""
    names = list(types)
    columns = sql.SQL(", ").join(map(sql.Identifier, names))
    kinds = sql.SQL(", ").join(sql.Identifier(n) + sql.SQL(f" {t}") for n, t in types.items())
    with connection.cursor() as cursor:
        cursor.execute(sql.SQL("create temp table ci (line int, {})").format(kinds))
        marks = sql.SQL(", ").join(sql.Placeholder() * (len(names) + 1))
        insert = sql.SQL("insert into ci (line, {}) values ({})").format(columns, marks)
        cursor.executemany(insert, [(n, *map(r.get, names)) for n, r in enumerate(rows)])
        cursor.execute(sql.SQL("select {} from ci order by line").format(columns))
        found = cursor.fetchall()
    connection.rollback()
    return [{k: v for k, v in zip(names, values, strict=True) if v is not None} for values in found]


@pytest.mark.parametrize("seed", range(1, 21))
def test_items_come_back_unchanged(database: Any, seed: int) -> None:
    tables = tables_of(seed)
    plant(tables, seed)
    rows = tables["cmdb"]["items"]
    assert set().union(*rows) == set(TYPES)
    assert stored(database, rows, TYPES) == rows


def test_a_type_that_changes_a_value_is_noticed(database: Any) -> None:
    rows = [{"ci_id": "CI000001", "ip": "2001:DB8:0::1"}]
    types = {"ci_id": "text", "ip": "text"}
    assert stored(database, rows, types) == rows
    assert stored(database, rows, types | {"ip": "inet"}) != rows
