"""Findings of the independent negative tests of #370, each fixed.

N370-1 to 3: a caller brought the data, the server or the fingerprint. Now the runner makes
all of them. N370-4 and 5: the server took settings of its surroundings. The rows and texts
called real are made up, and nothing here connects to a database.
"""

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

import duckdb
import pytest

import xomtra_mcp.server as product
from spike.evaluation import home
from spike.evaluation.budget import Ledger
from spike.evaluation.criteria import load
from spike.evaluation.harness import Request, Response, RunInvalid
from spike.evaluation.home import Place, fingerprint, household, lake, served
from spike.evaluation.home_questions import generated
from spike.evaluation.runner import SOURCES, Setup, run
from spike.evaluation.tests.test_harness import ledger  # noqa: F401
from spike.evaluation.tests.test_runner import Oracle
from xomtra_mcp.guidelines import AnswerSet

SET = generated().questions
REAL = "sensor.real_house"
STATISTIC = f"INSERT INTO lake.silver.statistics (statistic_id, mean) VALUES ('{REAL}', 21)"


def beside(table: str) -> str:
    """A row of the analyses once more, for an entity the generator did not make."""
    return (
        f"INSERT INTO lake.catalog.{table} BY NAME SELECT * REPLACE ('{REAL}' AS entity_id) "
        f"FROM lake.catalog.{table} LIMIT 1"
    )


class Curious(Oracle):
    """Asks one query before its first answer and keeps all it was sent."""

    def __init__(self, sql: str, before: Callable[[], Any] = lambda: None) -> None:
        super().__init__(SET)
        self.sql, self.before, self.sent = sql, before, ""

    async def respond(self, request: Request) -> Response:
        self.sent += str(request.messages)
        if len(request.messages) == 1 and not self.asked:
            self.before()
            block = {"type": "tool_use", "id": "t", "name": "query_sql", "input": {"sql": self.sql}}
            self.text(request)
            self._script = [[block]]
            return await super(Oracle, self).respond(request)
        return await super().respond(request)


@pytest.fixture(scope="module")
def made() -> Iterator[duckdb.DuckDBPyConnection]:
    with lake(household()) as con:
        yield con


@pytest.fixture
def con(made: duckdb.DuckDBPyConnection) -> Iterator[duckdb.DuckDBPyConnection]:
    """The home; what a test changes in it is taken back."""
    made.execute("BEGIN")
    yield made
    made.execute("ROLLBACK")


@pytest.mark.parametrize("name", ["A2", "A3"])
@pytest.mark.parametrize("table", ["finding", "finding_weekly", "entity"])
async def test_real_findings_beside_synthetic_rows(
    con: duckdb.DuckDBPyConnection,
    ledger: Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    table: str,
    name: str,
) -> None:
    """N370-1: the fingerprint has the tables of the analyses too."""

    @contextmanager
    def place(names: Sequence[str]) -> Iterator[Place]:
        yield served(con, names)

    con.execute(beside(table))
    monkeypatch.setitem(SOURCES, "E-HA", replace(SOURCES["E-HA"], place=place))
    model = Curious(f"SELECT entity_id FROM catalog_{table}")
    with pytest.raises(RunInvalid, match="not those of the generator"):
        await run(Setup("E-HA", (name,), "c", seed=1), model, load(), ledger, 0.001)
    assert (model.sent, ledger.spent()) == ("", 0)


@pytest.mark.parametrize("schema", ["silver", "catalog", "other"])
@pytest.mark.parametrize("kind", ["TABLE", "VIEW"])
def test_the_fingerprint_has_every_schema(
    con: duckdb.DuckDBPyConnection, schema: str, kind: str
) -> None:
    con.execute(f"CREATE SCHEMA IF NOT EXISTS lake.{schema}")
    con.execute(f"CREATE {kind} lake.{schema}.real AS SELECT 1 AS n")
    assert fingerprint(con) != generated().data


def test_the_place_of_the_runner_is_the_home_of_the_generator() -> None:
    """N370-2: it is made from the generator alone, and nothing of it can be named."""
    with SOURCES["E-HA"].place(["A0"]) as place:
        assert place.instance()["data"] == generated().data


@pytest.mark.parametrize("source", ["E-CV", "E-CMDB", ""])
async def test_a_source_without_an_instance_does_not_start(
    ledger: Ledger,  # noqa: F811
    source: str,
) -> None:
    """N370-2: for the backup server and the CMDB nothing makes the instance yet."""
    model = Curious("SELECT 1")
    with pytest.raises(RunInvalid, match="no synthetic instance"):
        await run(Setup(source, ("A3",), "c", seed=1), model, load(), ledger, 0.001)
    assert (model.sent, ledger.spent()) == ("", 0)


async def test_real_rows_that_come_during_the_run(
    con: duckdb.DuckDBPyConnection,
    ledger: Ledger,  # noqa: F811
) -> None:
    """N370-3: what is written to another lake during the run is not in that of the run."""
    sql = "SELECT count(*) AS strange FROM statistics WHERE statistic_id LIKE '%real%'"
    model = Curious(sql, lambda: con.execute(STATISTIC))
    record = await run(Setup("E-HA", ("A0",), "c", seed=1), model, load(), ledger, 0.001)
    assert record["valid"] is True
    assert fingerprint(con) != generated().data
    assert '"strange": 0' in model.sent
    assert REAL not in model.sent


def installation(monkeypatch: pytest.MonkeyPatch) -> None:
    """The environment of an instance names its database: a server reads its texts."""
    monkeypatch.setenv("XOMTRA_AUDIT_PG_HOST", "postgres.example")
    monkeypatch.setenv("XOMTRA_AUDIT_PG_PASSWORD", "synthetic")
    text = f"The alarm is {REAL}."

    def source(_: Any) -> Any:
        return lambda: AnswerSet(id="1", name="House", text=text)

    monkeypatch.setattr(product, "PostgresActiveSource", source)
    monkeypatch.setattr(product, "build_reader_filter", lambda _: pytest.fail("a filter"))


@pytest.mark.parametrize("name", ["XOMTRA_AUDIT_PG_HOST", "xomtra_auth_mode", "XOMTRA_X"])
async def test_the_environment_of_an_installation(
    monkeypatch: pytest.MonkeyPatch,
    ledger: Ledger,  # noqa: F811
    name: str,
) -> None:
    """N370-4: the run does not start, whatever the setting is."""
    monkeypatch.setenv(name, "")
    model = Curious("SELECT 1 AS n FROM entities LIMIT 1")
    with pytest.raises(RunInvalid, match=name):
        await run(Setup("E-HA", ("A0",), "c", seed=1), model, load(), ledger, 0.001)
    assert (model.sent, ledger.spent()) == ("", 0)


async def test_the_guidelines_and_the_filter_of_an_installation(
    con: duckdb.DuckDBPyConnection,
    monkeypatch: pytest.MonkeyPatch,
    ledger: Ledger,  # noqa: F811
) -> None:
    """N370-4: the server gets none of them, even if the check above were not there."""

    @contextmanager
    def place(names: Sequence[str]) -> Iterator[Place]:
        yield served(con, names)

    installation(monkeypatch)
    monkeypatch.setitem(SOURCES, "E-HA", replace(SOURCES["E-HA"], place=place))
    model = Curious("SELECT 1 AS n FROM entities LIMIT 1")
    record = await run(Setup("E-HA", ("A0",), "c", seed=1), model, load(), ledger, 0.001)
    assert record["valid"] is True
    assert '"n": 1' in model.sent
    assert REAL not in model.sent


@pytest.mark.parametrize("setting", ["enable_external_access", "python_enable_replacements"])
def test_the_connection_is_locked(monkeypatch: pytest.MonkeyPatch, setting: str) -> None:
    """N370-5: as in the product, the way to files is closed below the check of the SQL."""
    kept: list[duckdb.DuckDBPyConnection] = []
    real = home.served

    def served(con: duckdb.DuckDBPyConnection, names: Any) -> Any:
        kept.append(con)
        return real(con, names)

    monkeypatch.setattr(home, "served", served)
    with SOURCES["E-HA"].place(["A0"]):
        row = kept[0].execute("SELECT current_setting(?)", [setting]).fetchone()
    assert row == (False,)
