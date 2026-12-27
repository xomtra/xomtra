"""What the generator gives is what the source holds and what comes out of the chain.

The rehearsal compares the lake with the generator. A source that writes a value in its own way
would look like an error of the ingest, so the database is asked here without the connector and
without the rule that links the two sides.
"""

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hacore.lake import install_extensions
from spike.rdbms.tests.postgres import PASSWORD, Server, running
from spike.rehearsal import add, rehearse
from spike.synth import Plant, Row, Shape, Tables, development_faults, independent, make
from spike.synth.testbed import READER, TABLES, to_sql

# Ways to write a value that a database, a driver or a file could change.
NOTATIONS = [
    "192.0.2.5/32",
    "192.000.002.005",
    "192.0.2.5/24",
    "2001:0DB8:0000:0000:0000:0000:0000:0005",
    "2001:DB8::5/128",
    "::FFFF:192.0.2.5",
    " two  spaces at\u00a0each end \t",
    "",
    "NULL",
    "null",
    "true",
    "007",
    "1e3",
    "2026-01-05T00:00:00Z",
    "{a,b}",
    '{"a": 1}',
    "C:\\new\\table",
    "\\x41",
    'o\'brien "x" $1 %s %(a)s ; --',
    "caf\u00e9",
    "cafe\u0301",
    "\u0130stanbul \U0001f5a5",
    "A" * 1000,
]
IDS = {"ci_id", "app_id"}
ROLE = f"CREATE ROLE {READER} LOGIN PASSWORD '{PASSWORD}';\n"


def texts() -> Tables:
    """Every text column of the CMDB with every notation, the ids too."""
    items: list[Row] = [
        dict.fromkeys(("ci_id", "name", "fqdn", "ip", "os", "owner", "status", "description"), n)
        | {"backup_required": bool(index % 2)}
        for index, n in enumerate(NOTATIONS)
    ]
    items.append({"ci_id": "bare", "name": "n", "status": "active", "backup_required": True})
    applications: list[Row] = [
        dict.fromkeys(("app_id", "name", "owner", "status"), n) for n in NOTATIONS
    ]
    members: list[Row] = [{"app_id": n, "ci_id": n} for n in NOTATIONS]
    return {"items": items, "applications": applications, "application_items": members}


def held(server: Server, table: str) -> list[Row]:
    con = server.admin()
    with con.cursor() as cursor:
        cursor.execute(f"SELECT * FROM cmdb.{table}")
        names = [d[0] for d in cursor.description or []]
        found = cursor.fetchall()
    con.close()
    return [{n: v for n, v in zip(names, r, strict=True) if v is not None} for r in found]


def same(one: list[Row], two: list[Row]) -> bool:
    def order(row: Row) -> tuple[str, ...]:
        return tuple(str(row[k]) for k in sorted(IDS & row.keys()))

    return sorted(one, key=order) == sorted(two, key=order)


@pytest.fixture
def server(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[Server]:
    with running(tmp_path, ROLE + to_sql(request.param)) as started:
        yield started


@pytest.mark.parametrize("server", [texts()], indirect=True, ids=["file"])
def test_the_database_holds_each_value_as_it_was_given(server: Server) -> None:
    given = texts()
    assert set(given) == set(TABLES)
    for table in TABLES:
        assert same(held(server, table), given[table]), table
    con = server.admin()
    with con.cursor() as cursor:
        cursor.execute(
            "SELECT table_name, column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'cmdb'"
        )
        columns = cursor.fetchall()
    con.close()
    # A new column has to be in the test, and one of another type needs a look at its values.
    assert {(t, c) for t, c, _ in columns} == {(t, c) for t in given for r in given[t] for c in r}
    assert {(c, kind) for _, c, kind in columns if kind != "text"} == {
        ("backup_required", "boolean")
    }


@pytest.mark.parametrize(
    "server",
    [{"items": [], "applications": [], "application_items": []}],
    indirect=True,
    ids=["later"],
)
def test_what_comes_later_is_held_as_it_was_given_too(server: Server) -> None:
    add(server, texts()["items"])
    assert same(held(server, "items"), texts()["items"])


@pytest.mark.parametrize("seed", [5, 2701])
@pytest.mark.parametrize("plant", [development_faults.plant, independent.plant], ids=["1", "2"])
def test_the_planted_tables_are_held_as_they_were_given(
    tmp_path: Path, plant: Plant, seed: int
) -> None:
    given = make(Shape(seed=seed), plant)["cmdb"]
    with running(tmp_path, ROLE + to_sql(given)) as server:
        for table in TABLES:
            assert given[table], table
            assert same(held(server, table), given[table]), table


def written(attributes: tuple[str, ...]) -> Plant:
    """Both sides of a sure pair get every notation in these columns, one for each pair."""

    def plant(tables: dict[str, Tables], _: int) -> list[Row]:
        clients = {c["client_id"]: c for c in tables["commcell"]["clients"]}
        items = {i["ci_id"]: i for i in tables["cmdb"]["items"]}
        links = [k for k in tables["truth"]["links"] if k["key"] == "fqdn"][: len(NOTATIONS)]
        assert len(links) == len(NOTATIONS)
        for link, notation in zip(links, NOTATIONS, strict=True):
            for row in (clients[link["client_id"]], items[link["ci_id"]]):
                row.update(dict.fromkeys(attributes, notation))
        cases: list[Row] = [
            {"kind": "notation", "client_id": k["client_id"], "ci_id": k["ci_id"]} for k in links
        ]
        return cases

    return plant


def test_the_whole_chain_keeps_each_value(tmp_path: Path) -> None:
    folder = os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR") or None
    if not folder:
        install_extensions()
    report: dict[str, Any] = rehearse(
        Shape(clients=60, days=21), 2, tmp_path, folder, plant=written(("ip", "os", "owner"))
    )
    # Nothing to compare is no success.
    assert len(report["differing_rows"]) == len(report["rows"]) == 7
    assert all(report["rows"].values())
    assert len(report["nights"]) == 2
    assert set(report["ingest_by_source"]) == {"commvault", "cmdb"}
    assert not any(report["differing_rows"].values())
    assert not any(night["not_whole"] for night in report["nights"])
    assert all(share["passed"] for share in report["ingest_by_source"].values())
    assert report["checks"]["every tool answered"]
