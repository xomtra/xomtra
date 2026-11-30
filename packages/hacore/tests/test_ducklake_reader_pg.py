"""The catalog role of the MCP server may only read (ADR 107 point 2).

Runs ``deploy/compose/postgres/ensure-databases.sh`` (the same script as the add-on)
against ``XOMTRA_TEST_PG_DSN`` (a Postgres superuser) with names of its own, twice: it
must be idempotent. DuckLake's attach with the role is tested in the upgrade tests of
compose and the add-on (they have the extension).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import pytest

DSN = os.environ.get("XOMTRA_TEST_PG_DSN")
SCRIPT = Path(__file__).resolve().parents[3] / "deploy/compose/postgres/ensure-databases.sh"

pytestmark = pytest.mark.skipif(
    not DSN or shutil.which("psql") is None,
    reason="needs XOMTRA_TEST_PG_DSN (a Postgres superuser) and psql",
)


@pytest.fixture
def names():
    psycopg2 = pytest.importorskip("psycopg2")
    s = f"t{uuid.uuid4().hex[:8]}"
    n = {
        "lake": f"{s}_lake",
        "owner": f"{s}_owner",
        "reader": f"{s}_reader",
        "ops": f"{s}_ops",
        "audit": f"{s}_audit",
        "audit_user": f"{s}_au",
        "audit_admin": f"{s}_aa",
    }
    yield n
    admin = psycopg2.connect(DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        for db in (n["lake"], f"{s}_dagster", f"{s}_sqlmesh", f"{s}_opsdb", n["audit"]):
            cur.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
        for role in (n["reader"], n["owner"], n["ops"], n["audit_user"], n["audit_admin"]):
            cur.execute(f'DROP ROLE IF EXISTS "{role}"')
    admin.close()


def _ensure(names: dict[str, str]) -> None:
    url = urlsplit(DSN)
    s = names["lake"].split("_")[0]
    env = {
        **os.environ,
        "PGHOST": url.hostname or "127.0.0.1",
        "PGPORT": str(url.port or 5432),
        "PGPASSWORD": url.password or "",
        "DUCKLAKE_DB": names["lake"],
        "DUCKLAKE_USER": names["owner"],
        "DUCKLAKE_PASSWORD": "owner-pw",
        "DUCKLAKE_READER_USER": names["reader"],
        "DUCKLAKE_READER_PASSWORD": "reader-pw",
        "OPS_USER": names["ops"],
        "OPS_PASSWORD": "ops-pw",
        "DAGSTER_DB": f"{s}_dagster",
        "SQLMESH_DB": f"{s}_sqlmesh",
        "OPS_DB": f"{s}_opsdb",
        "AUDIT_DB": names["audit"],
        "AUDIT_USER": names["audit_user"],
        "AUDIT_PASSWORD": "audit-pw",
        "AUDIT_ADMIN_USER": names["audit_admin"],
        "AUDIT_ADMIN_PASSWORD": "audit-admin-pw",
    }
    subprocess.run(  # noqa: S603 - fixed test command
        ["sh", str(SCRIPT)],  # noqa: S607
        env=env,
        check=True,
        capture_output=True,
    )


def test_reader_selects_the_catalog_but_cannot_change_it(names: dict[str, str]) -> None:
    psycopg2 = pytest.importorskip("psycopg2")
    _ensure(names)
    url = urlsplit(DSN)

    def connect(role: str, password: str, db: str):
        return psycopg2.connect(
            host=url.hostname, port=url.port or 5432, user=role, password=password, dbname=db
        )

    # The catalog's tables are created by its owner after the roles (ducklake-init).
    owner = connect(names["owner"], "owner-pw", names["lake"])
    owner.autocommit = True
    with owner.cursor() as cur:
        cur.execute("CREATE TABLE ducklake_snapshot (id int)")
        cur.execute("INSERT INTO ducklake_snapshot VALUES (1)")
    _ensure(names)  # idempotent, also with the tables in place
    with owner.cursor() as cur:  # a table a newer DuckLake adds later
        cur.execute("CREATE TABLE ducklake_new (id int)")
    owner.close()

    reader = connect(names["reader"], "reader-pw", names["lake"])
    reader.autocommit = True
    with reader.cursor() as cur:
        cur.execute("SELECT id FROM ducklake_snapshot")
        assert cur.fetchall() == [(1,)]
        cur.execute("SELECT count(*) FROM ducklake_new")
        for sql in (
            "INSERT INTO ducklake_snapshot VALUES (2)",
            "UPDATE ducklake_snapshot SET id = 3",
            "DELETE FROM ducklake_snapshot",
            "TRUNCATE ducklake_snapshot",
            "DROP TABLE ducklake_snapshot",
            "CREATE TABLE ducklake_evil (id int)",
        ):
            with pytest.raises(psycopg2.Error, match=r"permission denied|must be owner"):
                cur.execute(sql)
    reader.close()
    # No other database of xomtra: the audit, the runs and the state stay closed to it.
    s = names["lake"].split("_")[0]
    for db in (
        names["audit"],
        f"{s}_dagster",
        f"{s}_sqlmesh",
        f"{s}_opsdb",
        "postgres",
        "template1",
    ):
        with pytest.raises(psycopg2.OperationalError, match="permission denied"):
            connect(names["reader"], "reader-pw", db)
