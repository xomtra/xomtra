"""Independent negative tests of the check that the home is synthetic (#370).

The maintainer gave no consent to send real data to a model: whatever is in the silver
tables besides the rows of the generator has to stop a run before anything is asked.
"""

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

import duckdb
import pytest

from spike.evaluation.budget import Ledger
from spike.evaluation.criteria import load
from spike.evaluation.harness import RunInvalid
from spike.evaluation.home import Place, fingerprint, household, lake, served, write
from spike.evaluation.home_questions import generated
from spike.evaluation.runner import SOURCES, Setup, run
from spike.evaluation.tests.test_harness import ledger  # noqa: F401
from spike.evaluation.tests.test_runner import Oracle

SET = generated().questions
S = "lake.silver"
type Opened = Callable[..., Setup]


@pytest.fixture(scope="module")
def made() -> Iterator[duckdb.DuckDBPyConnection]:
    con = lake(household())
    yield con
    con.close()


@pytest.fixture
def con(made: duckdb.DuckDBPyConnection) -> Iterator[duckdb.DuckDBPyConnection]:
    """The home; what a test changes in it is taken back."""
    made.execute("BEGIN")
    yield made
    made.execute("ROLLBACK")


@pytest.fixture
def opened(made: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch) -> Opened:
    """The home of the test in the place of the one the runner makes for itself."""

    def setup(*names: str, data: str | None = None) -> Setup:
        @contextmanager
        def place(wanted: Sequence[str]) -> Iterator[Place]:
            there = served(made, wanted)
            told = {} if data is None else {"data": data}
            yield replace(there, instance=lambda: there.instance() | told)

        monkeypatch.setitem(SOURCES, "E-HA", replace(SOURCES["E-HA"], place=place))
        return Setup("E-HA", names, "c", seed=1)

    return setup


def test_the_home_is_the_one_of_the_generator(con: duckdb.DuckDBPyConnection) -> None:
    assert fingerprint(con) == fingerprint(con) == generated().data


FIRST = f"rowid = (SELECT min(rowid) FROM {S}."
CHANGES = {
    "a real entity": f"INSERT INTO {S}.entities (entity_id, name) VALUES ('sensor.real', 'Real')",
    "a real state": f"INSERT INTO {S}.states (entity_id, state) VALUES ('sensor.real', 'on')",
    "a real value": f"INSERT INTO {S}.statistics (statistic_id, mean) VALUES ('sensor.real', 1)",
    "real metadata": f"INSERT INTO {S}.statistics_meta (statistic_id) VALUES ('sensor.real')",
    "a real area": f"INSERT INTO {S}.registry_current VALUES ('areas', 'x', '{{}}', NULL)",
    "a name": f"UPDATE {S}.entities SET name = 'Real' WHERE {FIRST}entities)",
    "a capital letter": f"UPDATE {S}.entities SET name = upper(name) WHERE {FIRST}entities)",
    "an attribute": f"UPDATE {S}.states SET attributes = '{{\"a\": 1}}' WHERE {FIRST}states)",
    "an empty text for none": f"UPDATE {S}.entities SET platform = '' WHERE {FIRST}entities)",
    "the text NULL for none": f"UPDATE {S}.entities SET platform = 'NULL' WHERE {FIRST}entities)",
    "a label": f"UPDATE {S}.entities SET label_ids = ['real'] WHERE {FIRST}entities)",
    "the last digit": f"UPDATE {S}.statistics SET mean = nextafter(mean, 1e9) "
    f"WHERE rowid = (SELECT min(rowid) FROM {S}.statistics WHERE mean IS NOT NULL)",
    "a microsecond": f"UPDATE {S}.states SET last_changed = last_changed + INTERVAL 1 MICROSECOND "
    f"WHERE {FIRST}states)",
    "a value of another column": f"UPDATE {S}.entities SET platform = domain, domain = platform "
    f"WHERE {FIRST}entities)",
    "names that change places": f"UPDATE {S}.entities AS e SET name = o.name FROM {S}.entities "
    f"AS o WHERE e.entity_id IN ('light.living', 'person.resident') "
    "AND o.entity_id IN ('light.living', 'person.resident') AND o.entity_id <> e.entity_id",
    "a row twice": f"INSERT INTO {S}.entities SELECT * FROM {S}.entities LIMIT 1",
    "a row twice for another": f"UPDATE {S}.registry_current SET item_id = o.item_id, "
    f"payload = o.payload FROM (SELECT * FROM {S}.registry_current LIMIT 1) AS o "
    f"WHERE registry_current.rowid = (SELECT max(rowid) FROM {S}.registry_current)",
    "a row less": f"DELETE FROM {S}.states WHERE {FIRST}states)",
    "nothing": f"DELETE FROM {S}.states",
    "a row of nothing": f"INSERT INTO {S}.entities (entity_id) VALUES (NULL)",
    "a column": f"ALTER TABLE {S}.entities ADD COLUMN owner VARCHAR",
    "a table": f"CREATE TABLE {S}.real AS SELECT 1 AS n",
    "an empty table": f"CREATE TABLE {S}.real (n INTEGER)",
}


@pytest.mark.parametrize("name", list(CHANGES))
def test_every_change_of_the_silver_tables(con: duckdb.DuckDBPyConnection, name: str) -> None:
    con.execute(CHANGES[name])
    assert fingerprint(con) != generated().data


def test_a_view_in_place_of_a_table(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(f"ALTER TABLE {S}.entities RENAME TO kept")
    con.execute(f"CREATE VIEW {S}.entities AS SELECT * FROM {S}.kept")
    assert fingerprint(con) != generated().data


def test_the_order_and_the_settings_do_not_matter(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(f"CREATE TEMP TABLE kept AS SELECT * FROM {S}.states")
    con.execute(f"DELETE FROM {S}.states")
    con.execute(f"INSERT INTO {S}.states SELECT * FROM kept ORDER BY hash(last_changed)")
    con.execute("SET TimeZone = 'Asia/Tokyo'")
    assert fingerprint(con) == generated().data


def test_another_home_and_no_home() -> None:
    with duckdb.connect() as other:
        other.execute("ATTACH ':memory:' AS lake")
        assert fingerprint(other) != generated().data
        write(other, household(seed=30))
        assert fingerprint(other) != generated().data


@pytest.mark.parametrize("name", ["a real entity", "a real value", "a name", "nothing"])
async def test_mixed_data_stop_the_run_before_a_question(
    con: duckdb.DuckDBPyConnection,
    opened: Opened,
    ledger: Ledger,  # noqa: F811
    name: str,
) -> None:
    setup, model = opened("A0", "A2", "A3"), Oracle(SET)
    con.execute(CHANGES[name])
    with pytest.raises(RunInvalid, match="not those of the generator"):
        await run(setup, model, load(), ledger, 0.001)
    assert (model.asked, ledger.spent()) == ([], 0)


@pytest.mark.parametrize(
    "data",
    ["", "x", f"{generated().data}".upper(), f"{generated().data}"[:-1], f" {generated().data}"],
)
async def test_another_text_for_the_data(
    opened: Opened,
    ledger: Ledger,  # noqa: F811
    data: str,
) -> None:
    with pytest.raises(RunInvalid, match="not those of the generator"):
        await run(opened("A0", data=data), Oracle(SET), load(), ledger, 0.001)


async def test_real_data_that_come_during_the_run_count_for_nothing(
    con: duckdb.DuckDBPyConnection,
    opened: Opened,
    ledger: Ledger,  # noqa: F811
) -> None:
    class Slow(Oracle):
        async def respond(self, request: Any) -> Any:
            if not self.asked:
                con.execute(CHANGES["a real entity"])
            return await super().respond(request)

    record = await run(opened("A0"), Slow(SET), load(), ledger, 0.001)
    assert (record["valid"], record["results"]) == (False, {})
