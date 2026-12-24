"""What the independent tests of #424 found, one test for each way."""

import json
import os
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import duckdb
import pytest
from fastmcp import Client, FastMCP

from spike.evaluation import backups, home
from spike.evaluation.budget import Ledger
from spike.evaluation.criteria import load
from spike.evaluation.development import ROLE
from spike.evaluation.harness import Branch, FakeModel, RunInvalid, ask
from spike.evaluation.home import Place
from spike.evaluation.runner import SOURCES, Setup, run
from spike.evaluation.tests.test_harness import ledger, say, use  # noqa: F401
from spike.evaluation.tests.test_runner import Oracle
from spike.server.server import build
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.identity import Identity

ADMIN = "xomtra.Admin"
MANY = "SELECT job_id FROM commvault_jobs"
# More than the memory holds in a test: every pair of jobs, sorted by a hash.
LARGE = (
    "SELECT md5(a.job_id::VARCHAR || b.job_id::VARCHAR) AS h FROM lake.silver.commvault__jobs a, "
    "lake.silver.commvault__jobs b ORDER BY h LIMIT 1 OFFSET 20000000"
)


@pytest.fixture(scope="module")
def con() -> Iterator[duckdb.DuckDBPyConnection]:
    with backups.lake(backups.SHAPE) as opened:
        yield opened


@pytest.fixture(scope="module")
def place() -> Iterator[Place]:
    with SOURCES["E-CV"].place(["A3"]) as made:
        yield made


def server(con: duckdb.DuckDBPyConnection, *roles: str) -> FastMCP:
    who = Identity(True, subject="evaluation", idp="dev", roles=roles)
    return build(con, backups.DATASETS, MemoryAuditSink(), lambda: who)


@pytest.mark.parametrize("roles", [(ADMIN,), (ROLE, ADMIN), (ADMIN, ROLE), (ROLE, ROLE)])
async def test_another_role_with_the_same_tools_and_views(
    con: duckdb.DuckDBPyConnection, place: Place, roles: tuple[str, ...]
) -> None:
    """N424-1: two roles at once also get tools that no branch has."""
    async with Client(server(con, *roles)) as client:
        with pytest.raises(RunInvalid, match=r"the (role at|tools of) the server"):
            await Branch.open(client, place.grants["A3"], place.views, ROLE)


async def test_a_run_with_another_role_does_not_start(
    con: duckdb.DuckDBPyConnection,
    place: Place,
    ledger: Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N424-1: also through the runner, which has to say which role it wants."""

    @contextmanager
    def other(_: Sequence[str]) -> Iterator[Place]:
        yield replace(place, servers={"A3": server(con, ADMIN)})

    monkeypatch.setitem(SOURCES, "E-CV", replace(SOURCES["E-CV"], place=other))
    model = Oracle(SOURCES["E-CV"].generated().questions)
    with pytest.raises(RunInvalid, match="the role at the server"):
        await run(Setup("E-CV", ("A3",), "c", seed=1), model, load(), ledger, 0.001)
    assert (model.asked, ledger.spent()) == ([], 0)


@pytest.mark.parametrize(
    ("source", "branch", "role"), [("E-CV", "A3", ROLE), ("E-HA", "A0", "evaluation.A0")]
)
async def test_the_record_names_the_role(
    ledger: Ledger,  # noqa: F811
    source: str,
    branch: str,
    role: str,
) -> None:
    """N424-1"""
    model = Oracle(SOURCES[source].generated().questions)
    record = await run(Setup(source, (branch,), "c", seed=1), model, load(), ledger, 0.001)
    assert record["valid"] is True
    assert record["fingerprints"][branch]["role"] == role


async def test_more_rows_than_the_role_may_have(
    con: duckdb.DuckDBPyConnection,
    place: Place,
    ledger: Ledger,  # noqa: F811
) -> None:
    """N424-1: should a server give them all the same."""
    script = [[use("query_sql", sql=MANY)], [say('{"yes": true}')]]
    for roles, refused in (((ROLE,), False), ((ADMIN,), True)):
        async with Client(server(con, *roles)) as client:
            branch = await Branch.open(client, place.grants["A3"], place.views, roles[0])
            asked = ask("?", branch, FakeModel(script), limits=load().limits, ledger=ledger)
            if refused:
                with pytest.raises(RunInvalid, match="more rows"):
                    await asked
            else:
                given = (await asked).messages[2]["content"][0]["content"]
                assert json.loads(given)["row_count"] == 1000


def little_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    real = duckdb.connect

    def connect(*given: Any, **more: Any) -> duckdb.DuckDBPyConnection:
        con = real(*given, **more)
        con.execute("SET memory_limit = '200MB'")
        return con

    monkeypatch.setattr(duckdb, "connect", connect)


def test_a_large_query_writes_nothing_into_the_current_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N424-2"""
    monkeypatch.chdir(tmp_path)
    little_memory(monkeypatch)
    seen: set[Path] = set()
    stop = threading.Event()

    def watch() -> None:
        while not stop.wait(0.01):
            seen.update(tmp_path.rglob("*"))

    watcher = threading.Thread(target=watch)
    with backups.lake(backups.SHAPE) as con:
        watcher.start()
        try:
            assert len(con.cursor().execute(LARGE).fetchall()) == 1
        finally:
            stop.set()
            watcher.join()
    assert seen == set()


@pytest.mark.parametrize("make", [backups.place, home.place])
def test_the_folder_for_what_does_not_fit_is_ours_and_goes(
    make: Callable[..., Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N424-2: also of the home. A place does not show its connection, so it is caught."""
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    real, made = duckdb.connect, list[duckdb.DuckDBPyConnection]()

    def connect(*given: Any, **more: Any) -> duckdb.DuckDBPyConnection:
        made.append(real(*given, **more))
        return made[-1]

    monkeypatch.setattr(duckdb, "connect", connect)
    with make(["A3"]):
        row = made[0].execute("SELECT current_setting('temp_directory')").fetchone()
        assert row is not None
        assert Path(row[0]).parent == tmp_path
        assert Path(row[0]).stat().st_mode & 0o777 == 0o700
    assert list(tmp_path.iterdir()) == []


def test_a_lake_without_a_folder_writes_no_file() -> None:
    """N424-2"""
    with home.lake(home.household()) as con:
        row = con.execute("SELECT current_setting('temp_directory')").fetchone()
    assert row == ("",)


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP, signal.SIGKILL])
def test_a_process_that_is_killed_leaves_no_lake(tmp_path: Path, number: signal.Signals) -> None:
    """N424-3"""
    code = (
        "import signal, time\nfrom spike.evaluation import backups\n"
        "signal.signal(signal.SIGHUP, signal.SIG_DFL)\n"
        "with backups.lake(backups.SHAPE):\n    print('up', flush=True)\n    time.sleep(60)"
    )
    process = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", code],
        env=os.environ | {"TMPDIR": str(tmp_path), "PYTHONPATH": str(Path.cwd())},
        stdout=subprocess.PIPE,
    )
    assert process.stdout is not None
    with process.stdout as said:
        assert said.readline() == b"up\n"
        process.send_signal(number)
        process.wait()
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []


@pytest.mark.parametrize(
    "answer", [{}, {"datasets": None}, {"datasets": [{}]}, {"datasets": ["x"]}, {"datasets": [[1]]}]
)
async def test_a_list_of_views_in_another_shape(place: Place, answer: dict[str, Any]) -> None:
    """N424-4"""
    grant = place.grants["A3"]
    other: FastMCP = FastMCP("other")
    for name in grant.tools:
        other.tool(name=name)(lambda: answer)
    other.tool(name="whoami")(lambda: {"roles": [ROLE]})
    async with Client(other) as client:
        with pytest.raises(RunInvalid, match="another shape"):
            await Branch.open(client, grant, place.views, ROLE)
