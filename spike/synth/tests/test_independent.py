"""The faults of the independent part: enough of them, and the truth fits the tables."""

import copy
import os
import re
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from spike.synth import Shape, Tables, make_applications, make_cmdb, make_commcell
from spike.synth import development_faults as first_trial
from spike.synth import development_faults_2 as second_trial
from spike.synth.commcell import Row
from spike.synth.independent import CASES, KINDS, SURE, plant

# "INDEPENDENT_SEEDS=201-400" runs others than the default.
FIRST, LAST = map(int, os.environ.get("INDEPENDENT_SEEDS", "1-200").split("-"))
SEEDS = range(FIRST, LAST + 1)
ATTRIBUTES = ("os", "owner", "ip")


def tables_of(seed: int) -> dict[str, Tables]:
    shape = Shape(seed=seed)
    commcell, _ = make_commcell(shape)
    cmdb, truth = make_cmdb(shape, commcell["clients"])
    return {"commcell": commcell, "cmdb": cmdb, "truth": truth}


def by_id(tables: dict[str, Tables]) -> tuple[dict[Any, Row], dict[Any, Row]]:
    clients = {c["client_id"]: c for c in tables["commcell"]["clients"]}
    return clients, {i["ci_id"]: i for i in tables["cmdb"]["items"]}


def full_name(text: str) -> str:
    return text.casefold().rstrip(".")


def differences(client: Row, item: Row) -> set[str]:
    return {a for a in ATTRIBUTES if client[a] != item[a]}


@pytest.fixture(scope="module", params=SEEDS)
def planted(request: pytest.FixtureRequest) -> tuple[dict[str, Tables], dict[str, Tables], Any]:
    before = tables_of(request.param)
    after = copy.deepcopy(before)
    return before, after, plant(after, request.param)


def test_every_kind_has_its_cases_and_nobody_is_in_two(planted: Any) -> None:
    _, after, cases = planted
    assert Counter(c["kind"] for c in cases) == dict.fromkeys(KINDS, CASES)
    for key, table in zip(("client_id", "ci_id"), by_id(after), strict=True):
        used = [c[key] for c in cases]
        assert len(set(used)) == len(used)
        assert set(table) >= set(used)


def test_only_what_is_allowed_changes(planted: Any) -> None:
    before, after, cases = planted
    for name in set(before["commcell"]) - {"clients"}:
        assert after["commcell"][name] == before["commcell"][name]
    items = [i["ci_id"] for i in after["cmdb"]["items"]]
    assert len(set(items)) == len(items)
    moved = {c["client_id"] for c in cases if c["kind"] == "moved_and_handed_over"}
    pairs = zip(before["commcell"]["clients"], after["commcell"]["clients"], strict=True)
    for old, new in pairs:
        changed = {k for k in old | new if old.get(k) != new.get(k)}
        assert changed == ({"ip", "owner"} if new["client_id"] in moved else set())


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
    mine = set(items) - set(by_id(before)[1]) | {c["ci_id"] for c in cases}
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
        same = [
            i
            for i in items.values()
            if "fqdn" in i and full_name(i["fqdn"]) == full_name(client["host_name"])
        ]
        if not same:
            # With the address of the client on another CI a person decides, else they are two.
            if all(i.get("ip") != client["ip"] for i in items.values()):
                item = items[case["ci_id"]]
                assert (item["status"], item["backup_required"]) == ("active", True)
                expected["client_without_ci", client["client_id"], None, None] += 1
                expected["ci_without_backup", None, item["ci_id"], None] += 1
            continue
        (item,) = same
        right.add((client["client_id"], item["ci_id"], "fqdn"))
        for a in differences(client, item):
            expected["attribute_differs", client["client_id"], item["ci_id"], a] += 1
    assert links == right
    assert found == expected


def test_each_kind_is_what_it_says(planted: Any) -> None:
    _, after, cases = planted
    clients, items = by_id(after)
    for case in cases:
        client, item = clients[case["client_id"]], items[case["ci_id"]]
        same_name = [i for i in items.values() if i.get("fqdn") == client["host_name"]]
        assert item["status"] == "active"
        match case["kind"]:
            case "other_short_name":
                assert same_name == [item]
                assert item["name"] != client["display_name"]
                assert differences(client, item) == {"os"}
            case "same_name_in_another_domain":
                assert not same_name
                assert item["name"] == client["display_name"]
                assert item["fqdn"].partition(".")[0] == client["host_name"].partition(".")[0]
                assert differences(client, item) == {"ip"}
            case "address_taken_over":
                assert not same_name
                assert differences(client, item) == {"os", "owner"}
                assert item["backup_required"] is True
                assert not set(item["name"].split("-")) & set(client["display_name"].split("-"))
            case "moved_and_handed_over":
                assert same_name == [item]
                assert differences(client, item) == {"ip", "owner"}


def test_nothing_else_resembles_a_case(planted: Any) -> None:
    """No row outside a case shares its name or address, so its truth has no other reading."""
    _, after, cases = planted
    clients, items = by_id(after)
    client_ips = Counter(c["ip"] for c in clients.values())
    item_ips = Counter(i["ip"] for i in items.values() if "ip" in i)
    names = Counter(i["name"].casefold() for i in items.values() if "name" in i)
    hosts = Counter(full_name(c["host_name"]) for c in clients.values())
    for case in cases:
        client, item, kind = clients[case["client_id"]], items[case["ci_id"]], case["kind"]
        copies = kind in ("same_name_in_another_domain", "moved_and_handed_over")
        assert names[client["display_name"].casefold()] == copies
        assert hosts[full_name(client["host_name"])] == client_ips[client["ip"]] == 1
        shares = kind in ("other_short_name", "address_taken_over")
        assert item_ips[client["ip"]] == shares
        assert item_ips[item["ip"]] == 1
        assert client_ips[item["ip"]] == shares
        if shares:
            assert names[item["name"].casefold()] == 1
            assert item["name"].casefold() not in {n.partition(".")[0] for n in hosts}
        assert (full_name(item["fqdn"]) in hosts) == (kind in SURE)


def test_the_list_of_sure_kinds_fits_the_truth(planted: Any) -> None:
    _, after, cases = planted
    linked = {(k["client_id"], k["ci_id"]) for k in after["truth"]["links"]}
    for case in cases:
        sure = (case["client_id"], case["ci_id"]) in linked
        assert sure == (case["kind"] in SURE)


def situation(tables: dict[str, Tables], case: Row) -> tuple[Any, ...]:
    """What one can see of a case, without the name of its kind."""
    clients, items = by_id(tables)
    client, item = clients[case["client_id"]], items.get(case.get("ci_id"))
    name = full_name(client["host_name"])
    same = [i for i in items.values() if full_name(i.get("fqdn", "")) == name]
    return (
        sorted((i["status"], i["ip"] == client["ip"]) for i in same),
        sum(full_name(c["host_name"]) == name for c in clients.values()),
        sorted(differences(client, item)) if item else None,
        item is not None and item["name"].casefold() == client["display_name"].casefold(),
    )


@pytest.mark.parametrize("former", [first_trial.plant, second_trial.plant])
def test_no_kind_of_a_former_trial_is_repeated(former: Callable[..., list[Row]]) -> None:
    """No case looks like one of the former kinds, whatever the kinds are called."""
    for seed in range(1, 11):
        new, old = tables_of(seed), tables_of(seed)
        now = [situation(new, c) for c in plant(new, seed)]
        then = [situation(old, c) for c in former(old, seed)]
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
        "synth/tests/test_independent_stored.py",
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
