"""The faults of the independent part: enough of them, and the truth fits the tables."""

import copy
import os
from collections import Counter
from typing import Any

import pytest

from spike.synth import Shape, Tables, make_applications, make_cmdb, make_commcell
from spike.synth.commcell import Row
from spike.synth.independent import CASES, KINDS, plant

# "INDEPENDENT_SEEDS=201-400" runs others than the default.
FIRST, LAST = map(int, os.environ.get("INDEPENDENT_SEEDS", "1-200").split("-"))
SEEDS = range(FIRST, LAST + 1)
LINKED = ("spelling_and_stale", "swapped_addresses", "replaced_server")


def tables_of(seed: int) -> dict[str, Tables]:
    shape = Shape(seed=seed)
    commcell, _ = make_commcell(shape)
    cmdb, truth = make_cmdb(shape, commcell["clients"])
    return {"commcell": commcell, "cmdb": cmdb, "truth": truth}


def spelled(attribute: str, value: Any) -> Any:
    """The value without what is only spelling: case, spaces, the dot after a full name."""
    if not isinstance(value, str):
        return value
    text = " ".join(value.casefold().split())
    return text.rstrip(".") if attribute == "fqdn" else text


def differences(client: Row, item: Row) -> set[str]:
    return {a for a in ("os", "owner", "ip") if spelled(a, client[a]) != spelled(a, item.get(a))}


@pytest.fixture(scope="module", params=SEEDS)
def planted(request: pytest.FixtureRequest) -> tuple[dict[str, Tables], dict[str, Tables], Any]:
    before = tables_of(request.param)
    after = copy.deepcopy(before)
    return before, after, plant(after, request.param)


def test_every_kind_has_its_cases_and_nobody_is_in_two(planted: Any) -> None:
    _, after, cases = planted
    assert Counter(c["kind"] for c in cases) == dict.fromkeys(KINDS, CASES)
    for key, rows in (("client_id", "commcell"), ("ci_id", "cmdb")):
        used = [c[key] for c in cases]
        table = after[rows]["clients" if rows == "commcell" else "items"]
        assert len(set(used)) == len(used)
        assert {r[key] for r in table} >= set(used)


def test_only_what_is_allowed_changes(planted: Any) -> None:
    before, after, cases = planted
    assert after["commcell"]["jobs"] == before["commcell"]["jobs"]
    ids = [[c["client_id"] for c in t["commcell"]["clients"]] for t in (before, after)]
    assert ids[0] == ids[1]
    items = [i["ci_id"] for i in after["cmdb"]["items"]]
    assert len(set(items)) == len(items)
    touched = {c["client_id"] for c in cases}
    for old, new in zip(before["commcell"]["clients"], after["commcell"]["clients"], strict=True):
        assert old == new or new["client_id"] in touched
        assert old["display_name"] == new["display_name"]


def test_the_faults_of_the_generator_stay(planted: Any) -> None:
    before, after, cases = planted
    clients, items = {c["client_id"] for c in cases}, {c["ci_id"] for c in cases}
    now = after["truth"]["findings"]
    assert now[: len(before["truth"]["findings"])] == before["truth"]["findings"]
    others = [k for k in before["truth"]["links"] if k["client_id"] not in clients]
    assert others == [k for k in after["truth"]["links"] if k["client_id"] not in clients]
    old = {i["ci_id"]: i for i in before["cmdb"]["items"]}
    new = {i["ci_id"]: i for i in after["cmdb"]["items"]}
    changed = {k for k in old if new.get(k) != old[k]}
    pairs = {k["ci_id"] for k in before["truth"]["links"] if k["client_id"] in clients}
    assert changed <= pairs
    assert not items & {f.get("ci_id") for f in before["truth"]["findings"]}


def test_truth_of_every_case_follows_from_the_tables(planted: Any) -> None:
    """Links and findings computed again from the rows, not from what the planter noted."""
    _, after, cases = planted
    clients = {c["client_id"]: c for c in after["commcell"]["clients"]}
    items = after["cmdb"]["items"]
    links = {k["client_id"]: k for k in after["truth"]["links"]}
    mine = {c["client_id"] for c in cases} | {c["ci_id"] for c in cases}
    found = {
        (f["kind"], f.get("client_id"), f.get("ci_id"), f.get("attribute"))
        for f in after["truth"]["findings"]
        if {f.get("client_id"), f.get("ci_id")} & mine
    }
    expected: set[tuple[Any, ...]] = set()
    for case in cases:
        client = clients[case["client_id"]]
        name = spelled("fqdn", client["host_name"])
        same_name = [i for i in items if spelled("fqdn", i.get("fqdn")) == name]
        active = [i for i in same_name if i["status"] == "active"]
        if case["kind"] in LINKED:
            assert [i["ci_id"] for i in active] == [case["ci_id"]]
            assert len(same_name) == (2 if case["kind"] == "replaced_server" else 1)
            key = "ambiguous" if case["kind"] == "replaced_server" else "fqdn"
            assert links[case["client_id"]] == {
                "client_id": case["client_id"],
                "ci_id": case["ci_id"],
                "key": key,
            }
            expected |= {
                ("attribute_differs", case["client_id"], case["ci_id"], a)
                for a in differences(client, active[0])
            }
        else:
            assert not same_name
            assert case["client_id"] not in links
            assert case["ci_id"] not in {k["ci_id"] for k in links.values()}
            expected |= {
                ("client_without_ci", case["client_id"], None, None),
                ("ci_without_backup", None, case["ci_id"], None),
            }
    assert found == expected


def test_each_kind_is_what_it_says(planted: Any) -> None:
    _, after, cases = planted
    clients = {c["client_id"]: c for c in after["commcell"]["clients"]}
    items = {i["ci_id"]: i for i in after["cmdb"]["items"]}
    by_ip = {c["ip"]: c["client_id"] for c in clients.values()}
    for case in cases:
        client, item = clients[case["client_id"]], items[case["ci_id"]]
        match case["kind"]:
            case "spelling_and_stale":
                assert client["host_name"] != item["fqdn"]
                assert len(differences(client, item)) == 1
                assert client["os"] != item["os"]
                assert client["owner"] != item["owner"]
            case "swapped_addresses":
                assert differences(client, item) == {"ip"}
                other = clients[by_ip[item["ip"]]]
                back = [i for i in items.values() if i.get("fqdn") == other["host_name"]]
                assert [i["ip"] for i in back] == [client["ip"]]
            case "one_digit_off":
                pair = zip(client["display_name"], item["name"], strict=True)
                assert sum(a != b for a, b in pair) == 1
                assert item["name"] not in {c["display_name"] for c in clients.values()}
                assert differences(client, item) == {"os", "owner", "ip"}
                assert item["ip"] not in by_ip
                assert (item["status"], item["backup_required"]) == ("active", True)
            case "replaced_server":
                twins = [i for i in items.values() if i.get("fqdn") == item["fqdn"]]
                old = next(i for i in twins if i is not item)
                assert old["status"] == "retired"
                assert differences(client, item) == set()
                assert differences(client, old) >= {"os", "ip"}
                assert old["ip"] not in by_ip


def test_new_addresses_are_used_once(planted: Any) -> None:
    before, after, _ = planted
    known = {i["ip"] for i in before["cmdb"]["items"]}
    known |= {c["ip"] for c in before["commcell"]["clients"]}
    new = {i["ci_id"] for i in after["cmdb"]["items"]} - {
        i["ci_id"] for i in before["cmdb"]["items"]
    }
    ips = [i["ip"] for i in after["cmdb"]["items"] if i["ci_id"] in new]
    assert len(set(ips)) == len(ips) == 2 * CASES
    assert not known & set(ips)


def test_the_same_seed_gives_the_same_and_another_one_does_not() -> None:
    one, two, three = tables_of(1), tables_of(1), tables_of(1)
    assert plant(one, 1) == plant(two, 1)
    assert one == two
    assert plant(three, 2) != plant(tables_of(1), 1)


def test_applications_can_be_made_afterwards() -> None:
    shape, tables = Shape(seed=3), tables_of(3)
    plant(tables, 3)
    made, _ = make_applications(shape, tables["commcell"], tables["cmdb"], tables["truth"])
    known = {i["ci_id"] for i in tables["cmdb"]["items"]}
    assert {r["ci_id"] for r in made["application_items"]} <= known


def test_too_few_pairs_are_refused() -> None:
    shape = Shape(seed=1, clients=60)
    commcell, _ = make_commcell(shape)
    cmdb, truth = make_cmdb(shape, commcell["clients"])
    with pytest.raises(ValueError, match="pairs without a fault"):
        plant({"commcell": commcell, "cmdb": cmdb, "truth": truth}, 1)
