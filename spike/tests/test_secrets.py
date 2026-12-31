"""No secret of a source is in the lake, in the log or in a process that serves MCP (ADR 139, B).

The spike has no program that runs the server alone: the rehearsal and the evaluation hold the
connectors in the same process. So this file starts one, as an installation has to, and looks at
what such a process has: its environment, its files, the secrets of DuckDB and its code. Each
place is also tried with a secret in it, because a check that finds nothing proves nothing.
"""

import asyncio
import json
import logging
import os
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from hacore.lake import connect_local, install_extensions
from spike.common.store import Stored
from spike.server.server import build
from spike.synth import Shape, make
from spike.synth.tests import contracts
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.data import lockdown
from xomtra_mcp.identity import Identity

ROOT = Path(__file__).parents[2]
SHAPE = Shape(clients=60, days=21)
DATA = make(SHAPE)
CONNECTORS = ("spike.commvault", "spike.rdbms", "psycopg2.")
MARK = "XOMTRA_TEST_SECRET"
ARGUMENTS: dict[str, dict[str, Any]] = {
    "describe_dataset": {"view": "cmdb_ci"},
    "describe_column": {"view": "cmdb_ci", "column": "name"},
    "query_sql": {"sql": "SELECT * FROM cmdb_ci"},
}
ASKED = (
    f"SELECT getenv('{MARK}')",
    "SELECT * FROM duckdb_secrets()",
    "SELECT * FROM which_secret('s3://a', 's3')",
    "SELECT * FROM duckdb_settings()",
    "SELECT * FROM read_text('/proc/self/environ')",
    f"SELECT * FROM read_text('{MARK.lower()}')",
)


def opened() -> list[str]:
    """The files this process has open."""
    found = {Path(f"/proc/self/fd/{fd}").resolve() for fd in os.listdir("/proc/self/fd")}
    return sorted(str(f) for f in found if f.is_file())


async def served(lake: Path, extensions: str | None, planted: str | None) -> dict[str, Any]:
    """Runs in the process of the server: what it has and what a reader of all is told."""
    datasets = [
        Stored("commvault", contracts.CLIENTS),
        Stored("commvault", contracts.PLANS),
        Stored("commvault", contracts.JOBS, "end_utc"),
        Stored("cmdb", contracts.CI),
        Stored("cmdb", contracts.APPLICATIONS),
        Stored("cmdb", contracts.APPLICATION_ITEMS),
    ]
    catalog, files = str(lake / "lake.ducklake"), f"{lake}/data/"
    con = connect_local(catalog, files, extension_dir=extensions, read_only=True)
    if planted:
        con.execute(f"CREATE SECRET planted (TYPE s3, KEY_ID 'a', SECRET '{planted}')")
    lockdown(con, [files])
    who = Identity(True, subject="u1", idp="dev", roles=("xomtra.Admin",))
    answers, refused = {}, 0
    async with Client(build(con, datasets, MemoryAuditSink(), lambda: who)) as client:
        for tool in await client.list_tools():
            found = await client.call_tool(tool.name, ARGUMENTS.get(tool.name, {}))
            answers[tool.name] = found.structured_content
        for sql in ASKED:
            try:
                answers[sql] = (await client.call_tool("query_sql", {"sql": sql})).data
            except ToolError as error:
                answers[sql], refused = str(error), refused + 1
    return {
        "environment": dict(os.environ),
        "arguments": sys.orig_argv,
        "files": opened(),
        "duckdb_secrets": con.execute("SELECT name FROM duckdb_secrets()").fetchall(),
        "modules": sorted(sys.modules),
        "answers": answers,
        "refused": refused,
    }


@pytest.fixture
def token(monkeypatch: pytest.MonkeyPatch) -> str:
    from spike import rehearsal

    made = secrets.token_hex(16)
    monkeypatch.setattr(rehearsal, "TOKEN", made)
    return made


@pytest.fixture
def lake(tmp_path: Path, token: str, caplog: pytest.LogCaptureFixture) -> Path:
    """What the connectors stored in one night, with a real token and a real password."""
    from spike import rehearsal

    if not os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR"):
        install_extensions()
    caplog.set_level(logging.DEBUG)
    folder, rest = tmp_path / "lake", tmp_path / "sources"
    folder.mkdir()
    rest.mkdir()
    con = rehearsal.lake(folder, os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR"))
    done = rehearsal.nights(con, DATA, SHAPE, 1, rest)
    assert not done[0]["failed"]
    con.close()
    return folder


def known(token: str) -> set[str]:
    from spike.rdbms.tests.postgres import PASSWORD

    return {token, PASSWORD}


def test_no_secret_of_a_source_is_in_the_lake_or_in_the_log(
    lake: Path, token: str, caplog: pytest.LogCaptureFixture
) -> None:
    from spike import rehearsal

    con = rehearsal.lake(lake, os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR"), read_only=True)
    tables = con.execute(
        "SELECT database_name, schema_name, table_name FROM duckdb_tables() WHERE NOT internal"
    ).fetchall()
    assert len(tables) > 2 * len(rehearsal.DATASETS)  # with those of the catalog itself
    # The night ran in the fixture, and pytest keeps the log of each phase apart.
    text = "\n".join(caplog.handler.format(r) for r in caplog.get_records("setup"))
    assert "cmdb.ci: Written(" in text  # what the daily run wrote is in it
    text += caplog.text
    for table in tables:
        name = ".".join(f'"{part}"' for part in table)
        text += repr(con.execute(f"SELECT * FROM {name}").fetchall())
    con.close()
    assert DATA["cmdb"]["items"][0]["name"] in text  # the check reads what was stored
    assert not {s for s in known(token) if s in text}
    for file in (f for f in lake.rglob("*") if f.is_file()):
        assert not {s for s in known(token) if s.encode() in file.read_bytes()}, file.name


def places(found: dict[str, Any], folder: Path, wanted: set[str]) -> set[str]:
    """Where a process of the server has one of the secrets, or could have one."""
    where = {
        part
        for part in ("environment", "arguments", "answers")
        if any(secret in json.dumps(found[part]) for secret in wanted)
    }
    files = {Path(f) for f in found["files"]} | {f for f in folder.rglob("*") if f.is_file()}
    if any(secret.encode() in f.read_bytes() for f in files for secret in wanted):
        where.add("files")
    if found["duckdb_secrets"]:
        where.add("duckdb_secrets")
    if any(name.startswith(CONNECTORS) for name in found["modules"]):
        where.add("modules")
    return where


@pytest.mark.parametrize("planted", [None, "environment", "files", "duckdb_secrets"])
def test_a_process_of_the_server_has_no_secret_of_a_source(
    lake: Path, token: str, tmp_path: Path, planted: str | None
) -> None:
    folder = tmp_path / "server"
    folder.mkdir()
    environment = {
        "PATH": os.environ["PATH"],
        "HOME": str(folder),
        "PYTHONPATH": os.pathsep.join([str(ROOT), *filter(None, sys.path)]),
    }
    if planted == "environment":
        environment[MARK] = token
    if planted == "files":
        (folder / MARK.lower()).write_text(token)
    if not os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR"):  # those installed for this user
        (folder / ".duckdb").symlink_to(Path.home() / ".duckdb")
    orders = {
        "lake": str(lake),
        "extensions": os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR"),
        "planted": token if planted == "duckdb_secrets" else None,
    }
    done = subprocess.run(  # noqa: S603
        [sys.executable, __file__],
        input=json.dumps(orders),
        capture_output=True,
        text=True,
        env=environment,
        cwd=folder,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert not {s for s in known(token) if s in done.stderr}
    found = json.loads(done.stdout.splitlines()[-1])
    assert found["answers"]["query_sql"]["row_count"] > 0
    assert found["refused"] == len(ASKED)
    # Also with a secret in the process no answer has it; the check itself sees each place.
    assert places(found, folder, known(token)) == ({planted} if planted else set())


if __name__ == "__main__":
    told = json.load(sys.stdin)
    result = asyncio.run(served(Path(told["lake"]), told["extensions"], told["planted"]))
    print(json.dumps(result, default=str))
