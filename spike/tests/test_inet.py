"""The whole chain over a CMDB that keeps its addresses as ``inet``.

The imitation of the CMDB has them as text, so that every value stays as it was given (#456).
A real one often has ``inet``, and PostgreSQL then casts the address of a host to text with a
mask that no backup server knows. The first rehearsal found that; without this test only the
tests of the connector alone would.
"""

import pytest
from psycopg2.sql import SQL

from spike import rehearsal
from spike.rdbms import client
from spike.synth import Tables
from spike.synth.testbed import to_sql
from spike.tests.test_rehearsal import Run, failed, run

__all__ = ["run"]
type Patch = pytest.MonkeyPatch


@pytest.fixture(autouse=True)
def inet(monkeypatch: Patch) -> None:
    original = to_sql

    def with_inet(tables: Tables) -> str:
        change = "ALTER TABLE cmdb.items ALTER COLUMN ip TYPE inet USING ip::inet"
        return f"{original(tables)}\n{change};\n"

    monkeypatch.setattr(rehearsal, "to_sql", with_inet)


def test_the_links_and_the_differences_are_the_planted_ones(run: Run) -> None:
    report = run()
    assert report["ok"], failed(report)


def test_a_plain_cast_of_the_address_is_noticed(run: Run, monkeypatch: Patch) -> None:
    """The connector as it was before the first rehearsal."""
    original = SQL

    def before(text: str) -> object:
        return original("{}::text" if text == "abbrev({})" else text)

    monkeypatch.setattr(client, "SQL", before)
    report = run()
    assert not report["ok"]
    assert "every row of the lake is the one of its source" in failed(report)
