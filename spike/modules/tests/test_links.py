"""M17 and D10 against the planted links and differences, and against hard cases."""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import pytest

from spike.modules.links import link, reconcile
from spike.synth import Shape, make
from spike.synth.applications import groups
from spike.synth.development_faults import plant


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


def load(db: duckdb.DuckDBPyConnection, folder: Path, data: dict[str, Any]) -> None:
    for name, rows in (
        ("clients", data["commcell"]["clients"]),
        ("items", data["cmdb"]["items"]),
    ):
        file = folder / f"{name}.json"
        file.write_text("\n".join(map(json.dumps, rows)))
        db.execute(f"CREATE TABLE {name} AS SELECT * FROM read_json('{file}', sample_size=-1)")


@pytest.mark.parametrize("seed", range(1, 9))
def test_planted_links_and_differences(
    db: duckdb.DuckDBPyConnection, tmp_path: Path, seed: int
) -> None:
    data = make(Shape(seed=seed))
    load(db, tmp_path, data)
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
        ("::2", "::2/128", True),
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


ITEM = {"status": "active", "backup_required": True}


def tell(db: duckdb.DuckDBPyConnection, clients: list[Any], items: list[Any]) -> list[Any]:
    """Rows with only the fields that a case is about: what is linked, proposed and found."""
    small(db, [], [])
    for table, rows in (("clients", clients), ("items", [ITEM | i for i in items])):
        for row in rows:
            db.execute(
                f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                list(row.values()),
            )
    found = link(db)
    differs = [(f["kind"], f["client_id"], f["ci_id"], f["attribute"]) for f in reconcile(db)]
    return [pairs(found, "linked"), pairs(found, "proposed"), differs]


def client(number: int, name: str, ip: str | None = None, **more: Any) -> dict[str, Any]:
    return {"client_id": number, "host_name": name, "ip": ip} | more


def item(ci: str, fqdn: str | None, ip: str | None = None, **more: Any) -> dict[str, Any]:
    return {"ci_id": ci, "fqdn": fqdn, "ip": ip} | more


HOST, IP, OTHER = "web.example.org", "192.0.2.1", "192.0.2.2"


@pytest.mark.parametrize(
    ("attribute", "one", "two", "same"),
    [
        ("os", "Windows Server A", " windows  server\ta", True),
        ("os", "Linux A 9", "linux\u00a0A-9", True),
        ("os", "Linux A 9", "Linux A (9).", True),
        ("os", "Linux A 9", "LinuxA 9", True),
        ("os", "Linux A 9 B", "Linux A 9. B", True),
        ("os", "Linux A 9", "Linux A .9", True),
        ("os", "Linux A 9.1", "Linux A 91", False),
        ("os", "Linux A 9 1", "Linux A 91", False),
        ("os", "Linux A 9", "Linux A 8", False),
        ("os", "Windows Server A", "Windows Server B", False),
        ("owner", "team-01@example.org", "TEAM-01@example.org ", True),
        ("owner", "team-01@example.org", "Team One <team-01@example.org>", True),
        ("owner", "team-01@example.org", "mailto:team-01@example.org", True),
        ("owner", "team-01@example.org", "team-21@example.org", False),
        ("owner", "a@example.org, b@example.org", "a@example.org", False),
        ("owner", "team  one", "Team One", True),
        ("owner", "caf\u00e9", "cafe\u0301", True),
        ("ip", "192.0.2.5", "192.000.002.005", True),
        ("ip", "192.0.2.50", "192.0.2.5", False),
        ("ip", "2001:db8::5", "2001:0DB8:0:0:0:0:0:5", True),
        ("ip", "2001:db8::5", "2001:db8::5:0", False),
        ("ip", "192.0.2.5", "::ffff:192.0.2.5", True),
        ("ip", "192.0.2.5", "0:0:0:0:0:ffff:192.0.2.5", True),
        ("ip", "127.0.0.1", "192.0.2.5", False),
    ],
)
def test_another_way_to_write_a_value_is_no_difference(
    db: duckdb.DuckDBPyConnection, attribute: str, one: str, two: str, same: bool
) -> None:
    a = {"client_id": 1, "host_name": HOST, attribute: one}
    b = {"ci_id": "A", "fqdn": HOST, attribute: two}
    linked, _, found = tell(db, [a], [b])
    assert linked == {(1, "A")}
    assert found == ([] if same else [("attribute_differs", 1, "A", attribute)])


OLD = {"status": "retired"}


@pytest.mark.parametrize(
    ("items", "linked", "proposed"),
    [
        # The address tells two of the same full name apart.
        ([item("A", HOST, IP), item("B", HOST, OTHER, **OLD)], "A", ""),
        ([item("A", HOST, IP), item("B", HOST, OTHER)], "A", "B"),
        # Or that one of them is retired.
        ([item("A", HOST, IP), item("B", HOST, IP, **OLD)], "A", ""),
        ([item("A", HOST), item("B", HOST, **OLD)], "A", ""),
        ([item("A", "web", IP), item("B", "web", IP, status="Retired ")], "A", ""),
        # Nothing does, or it speaks for the retired one.
        ([item("A", HOST), item("B", HOST)], "", "AB"),
        ([item("A", HOST, IP), item("B", HOST, IP)], "", "AB"),
        ([item("A", HOST, OTHER), item("B", HOST, IP, **OLD)], "", "AB"),
        # A retired one alone can be the predecessor of a server that the CMDB does not have.
        ([item("B", HOST, IP, **OLD)], "", "B"),
    ],
)
def test_two_of_the_same_name_and_retired_ones(
    db: duckdb.DuckDBPyConnection, items: list[Any], linked: str, proposed: str
) -> None:
    found = tell(db, [client(1, HOST, IP)], items)
    # Whatever waits for a person is no finding.
    assert found == [{(1, c) for c in linked}, {(1, c) for c in proposed}, []]


def test_a_person_can_link_a_retired_one(db: duckdb.DuckDBPyConnection) -> None:
    tell(db, [client(1, HOST, IP)], [item("B", HOST, IP, **OLD)])
    assert pairs(link(db, [(1, "B", True)]), "linked") == {(1, "B")}


def test_two_clients_of_the_same_name(db: duckdb.DuckDBPyConnection) -> None:
    clients = [client(1, HOST, IP), client(2, HOST, OTHER)]
    assert tell(db, clients, [item("A", HOST, IP)]) == [{(1, "A")}, {(2, "A")}, []]


def test_two_clients_that_nothing_tells_apart(db: duckdb.DuckDBPyConnection) -> None:
    clients = [client(1, HOST, IP), client(2, HOST, IP)]
    assert tell(db, clients, [item("A", HOST, IP)]) == [set(), {(1, "A"), (2, "A")}, []]


@pytest.mark.parametrize(
    ("one", "two", "state"),
    [
        # The full name can be in the field of the name.
        (client(1, "", display_name=HOST), item("A", HOST), "linked"),
        (client(1, HOST), item("A", None, name=HOST.upper()), "linked"),
        # The names of one side do not agree: a renamed server, or another one.
        (client(1, HOST, IP), item("A", "db.example.org", OTHER, name="web"), "proposed"),
        (client(1, HOST, IP), item("A", "db.example.org", IP, name="web"), "proposed"),
        (client(1, "web", IP, display_name="db"), item("A", None, IP, name="db"), "proposed"),
        # Another domain, and no address that says it is another server.
        (client(1, HOST), item("A", "web.example.com", IP), "proposed"),
        (client(1, HOST, IP), item("A", "web.example.com", IP), "proposed"),
        (client(1, HOST, IP), item("A", "web.example.com", OTHER), "none"),
        # What every machine can have proves nothing.
        (client(1, "localhost.example.org"), item("A", "localhost.example.org"), "none"),
        (client(1, "localhost"), item("A", "LOCALHOST"), "none"),
        (client(1, "192.0.2.5/24"), item("A", "192.0.2.5/24"), "none"),  # an address is no name
        (client(1, "a", "127.0.0.1"), item("A", "b", "127.0.0.1"), "none"),
        (client(1, "a", "::1"), item("A", "b", "0:0:0:0:0:0:0:1"), "none"),
        (client(1, "a", "fe80::1"), item("A", "b", "fe80::1"), "none"),
        (client(1, "a", "169.254.169.254"), item("A", "b", "169.254.169.254"), "none"),
        (client(1, "a", "0.0.0.0"), item("A", "b", "0.0.0.0"), "none"),
        (client(1, "localhost", display_name="web"), item("A", "web"), "proposed"),
        (client(1, "a", "2001:db8::5"), item("A", "b", "2001:db8:0::5/64"), "proposed"),
    ],
)
def test_what_names_and_addresses_prove(
    db: duckdb.DuckDBPyConnection, one: Any, two: Any, state: str
) -> None:
    linked, proposed, found = tell(db, [one], [two])
    assert (linked, proposed) == (
        {(1, "A")} if state == "linked" else set(),
        {(1, "A")} if state == "proposed" else set(),
    )
    assert {f[0] for f in found} == (
        {"client_without_ci", "ci_without_backup"} if state == "none" else set()
    )


def test_the_address_of_a_linked_server_does_not_hide_that_one_is_missing(
    db: duckdb.DuckDBPyConnection,
) -> None:
    clients = [client(1, HOST), client(2, "db.example.org", IP)]
    linked, proposed, found = tell(db, clients, [item("A", HOST, IP)])
    assert (linked, proposed) == ({(1, "A")}, set())
    assert found == [("client_without_ci", 2, None, None)]


@pytest.mark.parametrize("seed", range(1, 4))
def test_a_second_ci_waits_for_a_person_in_the_rule_and_in_the_truth(
    db: duckdb.DuckDBPyConnection, tmp_path: Path, seed: int
) -> None:
    """The generator and the rule say the same of it, each on its own (ADR 152)."""
    shape = Shape(seed=seed)
    data = make(shape, plant)
    truth, items = data["truth"], data["cmdb"]["items"]
    linked = {t["ci_id"] for t in truth["links"]}
    planted = {(f["kind"], f.get("client_id"), f.get("ci_id")) for f in truth["findings"]}
    # In the planted data nobody waits: each server without a link is a finding.
    for ci in items:
        if ci["status"] == "active" and ci["backup_required"] and ci["ci_id"] not in linked:
            assert ("ci_without_backup", None, ci["ci_id"]) in planted
    sure = linked - {ci for _, _, ci in planted}  # its address is the one of the client
    one = next(i for i in items if i["ci_id"] in sure and "fqdn" in i)
    items.append(one | {"ci_id": "CI999999", "ip": None})
    assert "CI999999" in groups(shape, data["commcell"], data["cmdb"], truth)["unsure"]
    load(db, tmp_path, data)
    assert "CI999999" in {ci for _, ci in pairs(link(db), "proposed")}
    assert {(f["kind"], f["client_id"], f["ci_id"]) for f in reconcile(db)} == planted
