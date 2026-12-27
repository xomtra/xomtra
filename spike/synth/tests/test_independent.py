"""The faults of the independent part: enough of them, and the truth fits the tables."""

import copy
import ipaddress
import os
import re
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from spike.synth import Shape, Tables, make_applications, make_cmdb, make_commcell
from spike.synth.commcell import Row
from spike.synth.development_faults import plant as plant_former
from spike.synth.independent import CASES, KINDS, plant

# "INDEPENDENT_SEEDS=201-400" runs others than the default.
FIRST, LAST = map(int, os.environ.get("INDEPENDENT_SEEDS", "1-200").split("-"))
SEEDS = range(FIRST, LAST + 1)
LINKED = {"address_decides": "ambiguous", "other_notation": "fqdn"}
ATTRIBUTES = ("os", "owner", "ip")


def tables_of(seed: int) -> dict[str, Tables]:
    shape = Shape(seed=seed)
    commcell, _ = make_commcell(shape)
    cmdb, truth = make_cmdb(shape, commcell["clients"])
    return {"commcell": commcell, "cmdb": cmdb, "truth": truth}


def meaning(attribute: str, value: str) -> Any:
    """What the value says, however it is written."""
    match attribute:
        case "ip":
            return ipaddress.ip_interface(value).ip
        case "owner":
            return re.findall(r"[^\s<>\"]+@[^\s<>\"]+", value.casefold())
        case _:
            return re.findall(r"\w+", value.casefold().replace("_", " "))


def differences(client: Row, item: Row) -> set[str]:
    return {a for a in ATTRIBUTES if meaning(a, client[a]) != meaning(a, item[a])}


@pytest.fixture(scope="module", params=SEEDS)
def planted(request: pytest.FixtureRequest) -> tuple[dict[str, Tables], dict[str, Tables], Any]:
    before = tables_of(request.param)
    after = copy.deepcopy(before)
    return before, after, plant(after, request.param)


def by_id(tables: dict[str, Tables]) -> tuple[dict[Any, Row], dict[Any, Row]]:
    clients = {c["client_id"]: c for c in tables["commcell"]["clients"]}
    return clients, {i["ci_id"]: i for i in tables["cmdb"]["items"]}


def test_every_kind_has_its_cases_and_nobody_is_in_two(planted: Any) -> None:
    _, after, cases = planted
    assert Counter(c["kind"] for c in cases) == dict.fromkeys(KINDS, CASES)
    for key, table in zip(("client_id", "ci_id"), by_id(after), strict=True):
        used = [c[key] for c in cases if key in c]
        assert len(set(used)) == len(used)
        assert set(table) >= set(used)


def test_only_what_is_allowed_changes(planted: Any) -> None:
    before, after, cases = planted
    for name in set(before["commcell"]) - {"clients"}:
        assert after["commcell"][name] == before["commcell"][name]
    items = [i["ci_id"] for i in after["cmdb"]["items"]]
    assert len(set(items)) == len(items)
    clones = {c["client_id"] for c in cases if "ci_id" not in c}
    pairs = zip(before["commcell"]["clients"], after["commcell"]["clients"], strict=True)
    for old, new in pairs:
        changed = {k for k in old | new if old.get(k) != new.get(k)}
        assert changed <= ({"host_name", "os"} if new["client_id"] in clones else set())


def test_the_faults_of_the_generator_stay(planted: Any) -> None:
    before, after, cases = planted
    clients = {c["client_id"] for c in cases}
    earlier = before["truth"]["findings"]
    assert after["truth"]["findings"][: len(earlier)] == earlier
    others = [k for k in before["truth"]["links"] if k["client_id"] not in clients]
    assert others == [k for k in after["truth"]["links"] if k["client_id"] not in clients]
    old, new = by_id(before)[1], by_id(after)[1]
    changed = {k for k in old if new.get(k) != old[k]}
    assert changed <= {k["ci_id"] for k in before["truth"]["links"] if k["client_id"] in clients}


def test_truth_of_every_case_follows_from_the_tables(planted: Any) -> None:
    """Links and findings computed again from the rows, not from what the planter noted."""
    before, after, cases = planted
    clients, items = by_id(after)
    touched = {c["client_id"] for c in cases}
    mine = set(items) - set(by_id(before)[1]) | {c["ci_id"] for c in cases if "ci_id" in c}
    links = {
        (k["client_id"], k["ci_id"], k["key"])
        for k in after["truth"]["links"]
        if k["client_id"] in touched or k["ci_id"] in mine
    }
    found = Counter(
        (f["kind"], f.get("client_id"), f.get("ci_id"), f.get("attribute"))
        for f in after["truth"]["findings"]
        if f.get("client_id") in touched or f.get("ci_id") in mine
    )
    right: set[tuple[Any, ...]] = set()
    expected: Counter[tuple[Any, ...]] = Counter()
    for case in cases:
        client = clients[case["client_id"]]
        same_name = [i for i in items.values() if i.get("fqdn") == client["host_name"]]
        assert all(i["status"] == "active" for i in same_name)
        rivals = [c for c in clients.values() if c["host_name"] == client["host_name"]]
        if not same_name:
            item = items[case["ci_id"]]
            assert (item["status"], item["backup_required"]) == ("active", True)
            expected["client_without_ci", client["client_id"], None, None] += 1
            expected["ci_without_backup", None, item["ci_id"], None] += 1
            continue
        if len(same_name) > 1:
            ip = meaning("ip", client["ip"])
            same_name = [i for i in same_name if meaning("ip", i["ip"]) == ip]
        if len(rivals) > 1:
            continue  # a person decides: in neither ``right`` nor ``expected``, compared below
        (item,) = same_name
        assert item["ci_id"] == case["ci_id"]
        right.add((client["client_id"], item["ci_id"], LINKED[case["kind"]]))
        for a in differences(client, item):
            expected["attribute_differs", client["client_id"], item["ci_id"], a] += 1
    assert links == right
    assert found == expected


def test_each_kind_is_what_it_says(planted: Any) -> None:
    _, after, cases = planted
    clients, items = by_id(after)
    for case in cases:
        client = clients[case["client_id"]]
        item = items.get(case.get("ci_id"))
        same_name = [i for i in items.values() if i.get("fqdn") == client["host_name"]]
        match case["kind"]:
            case "address_decides":
                assert item is not None
                (twin,) = (i for i in same_name if i is not item)
                assert differences(client, item) in ({"os"}, {"owner"})
                assert differences(client, twin) == {"ip"}
            case "cloned_client":
                one, two = (c for c in clients.values() if c["host_name"] == client["host_name"])
                (only,) = same_name
                assert item in (only, None)
                assert one["ip"] != two["ip"]
                assert one["os"] == two["os"]
                assert "ip" in differences(one, only) & differences(two, only)
            case "same_number_other_role":
                assert item is not None
                ours, theirs = client["display_name"].split("-"), item["name"].split("-")
                assert ours[0] != theirs[0]
                assert ours[1] == theirs[1]
                assert differences(client, item) == {"ip"}
            case "other_notation":
                assert item is not None
                assert all(client[a] != item[a] for a in ATTRIBUTES)
                assert differences(client, item) == set()


def test_nothing_else_resembles_a_case(planted: Any) -> None:
    """No row outside a case shares its name or address, so its truth has no other reading."""
    _, after, cases = planted
    clients, items = by_id(after)
    ips = Counter(meaning("ip", i["ip"]) for i in items.values() if "ip" in i)
    client_ips = Counter(meaning("ip", c["ip"]) for c in clients.values())
    names = Counter(i["name"].casefold() for i in items.values() if "name" in i)
    full = Counter(i["fqdn"].casefold() for i in items.values() if "fqdn" in i)
    for case in cases:
        client, kind = clients[case["client_id"]], case["kind"]
        copies = {"address_decides": 2, "same_number_other_role": 0}.get(kind, 1)
        assert full[client["host_name"].casefold()] == copies
        own = 0 if kind == "cloned_client" and "ci_id" not in case else copies
        assert names[client["display_name"].casefold()] == own
        assert client_ips[meaning("ip", client["ip"])] == 1
        assert ips[meaning("ip", client["ip"])] == (1 if kind in LINKED else 0)
        if "ci_id" in case and kind not in LINKED:
            item = items[case["ci_id"]]
            assert ips[meaning("ip", item["ip"])] == 1
            assert client_ips[meaning("ip", item["ip"])] == 0
            if kind == "same_number_other_role":
                assert full[item["fqdn"].casefold()] == names[item["name"].casefold()] == 1
                assert item["name"] not in {c["display_name"] for c in clients.values()}


def situation(tables: dict[str, Tables], case: Row) -> tuple[Any, ...]:
    """What one can see of a case, without the name of its kind."""
    clients, items = by_id(tables)
    client, item = clients[case["client_id"]], items.get(case.get("ci_id"))
    name = client["host_name"].casefold()
    same = [i for i in items.values() if i.get("fqdn", "").casefold().rstrip(".") == name]
    return (
        sorted(i["status"] for i in same),
        sum(c["host_name"].casefold() == name for c in clients.values()),
        sorted(differences(client, item)) if item else None,
        item is not None and all(client[a] != item[a] for a in ATTRIBUTES),
    )


def test_no_kind_of_the_former_trial_is_repeated() -> None:
    """No case looks like one of the former kinds, whatever the kinds are called."""
    for seed in range(1, 11):
        new, former = tables_of(seed), tables_of(seed)
        now = [situation(new, c) for c in plant(new, seed)]
        then = [situation(former, c) for c in plant_former(former, seed)]
        assert not [s for s in now if s in then]


def test_only_tests_of_the_data_and_the_option_of_the_rehearsal_reach_these_kinds() -> None:
    """The rule must not run over them before the freeze (ADR 166, 7.2)."""
    spike = Path(__file__).parents[2]
    module = re.compile(
        r"spike\.synth\.independent\b|from spike\.synth import[^\n]*\bindependent\b"
    )
    users = {str(f.relative_to(spike)) for f in spike.rglob("*.py") if module.search(f.read_text())}
    assert users == {
        "evaluation/tests/test_independent.py",
        "rehearsal.py",  # only with --independent
        "synth/tests/test_independent.py",
    }
    ci = (spike.parent / ".github" / "workflows" / "spike.yml").read_text()
    assert "spike.rehearsal" in ci
    assert "--independent" not in ci


def test_the_same_seed_gives_the_same_and_another_one_does_not() -> None:
    one, two, three = tables_of(1), tables_of(1), tables_of(1)
    cases = plant(one, 1)
    assert cases == plant(two, 1)
    assert one == two
    assert plant(three, 2) != cases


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
