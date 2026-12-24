"""M17 and D10 against the planted links and differences, and against hard cases."""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import pytest

from spike.modules.links import link, reconcile
from spike.synth import Shape, make


@pytest.fixture
def db() -> Iterator[duckdb.DuckDBPyConnection]:
    with duckdb.connect() as connection:
        yield connection


def small(db: duckdb.DuckDBPyConnection, clients: list[Any], items: list[Any]) -> None:
    """Clients as (id, host name, address), items as (id, full name, name, address)."""
    db.execute(
        "CREATE TABLE clients (client_id BIGINT, host_name VARCHAR, ip VARCHAR, "
        "display_name VARCHAR, os VARCHAR, owner VARCHAR)"
    )
    db.execute(
        "CREATE TABLE items (ci_id VARCHAR, fqdn VARCHAR, name VARCHAR, ip VARCHAR, "
        "os VARCHAR, owner VARCHAR, status VARCHAR, backup_required BOOLEAN)"
    )
    for row in clients:
        db.execute("INSERT INTO clients VALUES (?, ?, ?, NULL, 'x', 'somebody')", row)
    for row in items:
        db.execute("INSERT INTO items VALUES (?, ?, ?, ?, ' X', 'other', 'active', true)", row)


def pairs(found: list[dict[str, Any]], state: str) -> set[tuple[int, str]]:
    return {(r["client_id"], r["ci_id"]) for r in found if r["state"] == state}


@pytest.mark.parametrize("seed", range(1, 9))
def test_planted_links_and_differences(
    db: duckdb.DuckDBPyConnection, tmp_path: Path, seed: int
) -> None:
    data = make(Shape(seed=seed))
    for name, rows in (
        ("clients", data["commcell"]["clients"]),
        ("items", data["cmdb"]["items"]),
    ):
        file = tmp_path / f"{name}.json"
        file.write_text("\n".join(map(json.dumps, rows)))
        db.execute(f"CREATE TABLE {name} AS SELECT * FROM read_json('{file}', sample_size=-1)")
    truth = data["truth"]
    by_address = {(t["client_id"], t["ci_id"]) for t in truth["links"] if t["key"] == "ip"}
    everything = {(t["client_id"], t["ci_id"]) for t in truth["links"]}

    found = link(db)
    assert pairs(found, "linked") == everything - by_address
    assert pairs(found, "proposed") == by_address

    planted = {
        (f["kind"], f.get("client_id"), f.get("ci_id"), f.get("attribute"))
        for f in truth["findings"]
    }
    assert {tuple(r.values()) for r in reconcile(db)} == planted

    confirmed = link(db, [(client, ci, True) for client, ci in by_address])
    assert pairs(confirmed, "linked") == everything
    assert {tuple(r.values()) for r in reconcile(db)} == planted


def test_the_same_short_name_in_another_domain_is_another_server(
    db: duckdb.DuckDBPyConnection,
) -> None:
    small(
        db,
        [(1, "web.a.example.org", "192.0.2.1")],
        [("CI1", "web.b.example.org", None, "192.0.2.2")],
    )
    assert link(db) == []
    assert {r["kind"] for r in reconcile(db)} == {"client_without_ci", "ci_without_backup"}


def test_two_that_fit_as_well_are_left_to_a_person(db: duckdb.DuckDBPyConnection) -> None:
    small(
        db,
        [(1, "Web.example.org.", "192.0.2.1"), (2, "db.example.org", "192.0.2.2")],
        [
            ("CI1", "web.example.org", None, None),
            ("CI2", "WEB.example.org ", None, None),
            ("CI3", "db.example.org", None, None),
        ],
    )
    found = link(db)
    assert pairs(found, "proposed") == {(1, "CI1"), (1, "CI2")}
    assert pairs(found, "linked") == {(2, "CI3")}
    assert {r["kind"] for r in reconcile(db)} == {"attribute_differs"}

    found = link(db, [(1, "CI1", False)])
    assert pairs(found, "linked") == {(1, "CI2"), (2, "CI3")}
    found = link(db, [(1, "CI1", True)])
    assert pairs(found, "linked") == {(1, "CI1"), (2, "CI3")}


def test_a_value_that_many_have_proves_nothing(db: duckdb.DuckDBPyConnection) -> None:
    small(
        db,
        [(n, f"host-{n}.example.org", "127.0.0.1") for n in range(6)],
        [("CI1", "other.example.org", None, "127.0.0.1")],
    )
    assert link(db) == []


def test_a_value_that_many_of_the_cmdb_have_proves_nothing(db: duckdb.DuckDBPyConnection) -> None:
    small(
        db,
        [(1, "host.example.org", "127.0.0.1")],
        [(f"CI{n}", f"other-{n}.example.org", None, "127.0.0.1") for n in range(6)],
    )
    assert link(db) == []


def test_an_address_as_a_name_is_no_name(db: duckdb.DuckDBPyConnection) -> None:
    small(
        db,
        [(1, "192.0.2.1", None), (2, None, None), (3, "", " "), (4, "::ffff:192.0.2.1", None)],
        [
            ("CI1", None, "192.0.2.77", None),
            ("CI2", None, None, None),
            ("CI3", "", "", ""),
            ("CI4", None, "::ffff:192.0.2.77", None),
        ],
    )
    assert link(db) == []


def test_a_finding_names_the_attribute_and_no_value(db: duckdb.DuckDBPyConnection) -> None:
    small(
        db,
        [(1, "a.example.org", None)],
        [("CI1", "a.example.org", None, "192.0.2.1")],
    )
    link(db)
    assert reconcile(db) == [
        {"kind": "attribute_differs", "client_id": 1, "ci_id": "CI1", "attribute": "owner"}
    ]


@pytest.mark.parametrize(
    ("client", "ci", "same"),
    [
        ("192.0.2.5", "192.0.2.5/24", True),
        ("192.0.2.5/32", "192.0.2.5", True),
        ("192.0.2.4", "192.0.2.4/31", True),
        ("2001:db8::5", "2001:DB8::5/64", True),
        ("192.0.2.0", "192.0.2.0/24", False),
        ("192.0.2.128", "192.0.2.128/25", False),
        ("2001:db8::", "2001:db8::/64", False),
        ("2001:db8::1:0", "2001:db8::1:0/112", False),
        ("2001:db8::1:1", "2001:db8::1:1/112", True),
        ("2001:db8::1:0", "2001:db8::1:0/111", True),
        ("2001:db8::10", "2001:db8::10/124", False),
        ("2001:db8::18", "2001:db8::18/125", False),
        ("2001:db8::14", "2001:db8::14/125", True),
        ("1:2:3:4:5:6:7:0", "1:2:3:4:5:6:7:0/112", False),
        ("1:2:3:4:5:6:7:8", "1:2:3:4:5:6:7:8/64", True),
        ("::1", "::1/128", True),
        ("::", "::/0", False),
        ("192.0.2.5", "192.0.2.6/24", False),
        ("192.0.2.5", "192.0.2.5/x", False),
        ("192.0.2.5", "192.0.2.5/24/24", False),
        ("192.0.2.5", "somebody/24", False),
        ("2001:db8::5", "2001:db8::5/", False),
        ("2001:db8::5", ":::::/200", False),
    ],
)
def test_an_address_of_a_host_with_the_mask_of_its_network(
    db: duckdb.DuckDBPyConnection, client: str, ci: str, same: bool
) -> None:
    small(db, [(1, "one", client)], [("A", None, "one", ci)])
    assert pairs(link(db), "linked" if same else "proposed") == {(1, "A")}
    link(db, [(1, "A", True)])
    differs = [f["attribute"] for f in reconcile(db) if f["attribute"] == "ip"]
    assert differs == ([] if same else ["ip"])


@pytest.mark.parametrize(
    "junk", ["4000000000000.1.1.1/24", "932398517840843/0", "9223372036854775807.0.0.0/8"]
)
def test_one_senseless_address_does_not_stop_the_links(
    db: duckdb.DuckDBPyConnection, junk: str
) -> None:
    small(db, [(1, "one", "192.0.2.5")], [("A", None, "one", "192.0.2.5"), ("B", None, "b", junk)])
    assert [p["ci_id"] for p in link(db)] == ["A"]
    reconcile(db)
