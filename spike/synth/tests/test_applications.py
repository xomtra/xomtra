"""The state of each application follows from the tables alone: a second way to the truth."""

from collections import Counter, defaultdict

import pytest

from spike.synth import Row, Shape, Tables, make, make_cmdb, make_commcell
from spike.synth.applications import groups

GRACE_HOURS = 12


@pytest.fixture(scope="module", params=[1, 2, 7])
def shape(request: pytest.FixtureRequest) -> Shape:
    return Shape(seed=request.param)


@pytest.fixture(scope="module")
def made(shape: Shape) -> dict[str, Tables]:
    return make(shape)


def server_state(ci: Row, made: dict[str, Tables], shape: Shape) -> str:
    """Full name, or short name with the address, is sure; the address alone is not."""
    source = made["commcell"]
    named = [
        c
        for c in source["clients"]
        if ci.get("fqdn") == c["host_name"]
        or ("fqdn" not in ci and ci["name"].lower() == c["display_name"] and ci["ip"] == c["ip"])
    ]
    if not named:
        return "unknown" if any(c["ip"] == ci["ip"] for c in source["clients"]) else "invalid"
    client = named[0]
    rpo = next(p["rpo_hours"] for p in source["plans"] if p["plan_id"] == client["plan_id"])
    good = [
        j["start_utc"]
        for j in source["jobs"]
        if j["client_id"] == client["client_id"] and j["status"] == "completed"
    ]
    age_hours = (shape.end.timestamp() - max(good, default=0)) / 3600
    return "valid" if age_hours <= rpo + GRACE_HOURS else "invalid"


def test_the_planted_state_follows_from_the_data(made: dict[str, Tables], shape: Shape) -> None:
    items = {i["ci_id"]: i for i in made["cmdb"]["items"]}
    members = defaultdict(list)
    for row in made["cmdb"]["application_items"]:
        members[row["app_id"]].append(items[row["ci_id"]])
    found = {}
    for app in made["cmdb"]["applications"]:
        states = {
            server_state(ci, made, shape)
            for ci in members[app["app_id"]]
            if app["status"] == ci["status"] == "active" and ci["backup_required"]
        }
        order = ("invalid", "unknown", "valid")
        found[app["app_id"]] = next((s for s in order if s in states), "not_concerned")
    assert found == {r["app_id"]: r["state"] for r in made["truth"]["applications"]}
    assert min(Counter(found.values()).values()) >= 3
    assert set(found.values()) == {"valid", "invalid", "unknown", "not_concerned"}


def test_the_hard_cases_are_there(made: dict[str, Tables]) -> None:
    items = {i["ci_id"]: i for i in made["cmdb"]["items"]}
    state = {r["app_id"]: r["state"] for r in made["truth"]["applications"]}
    used = [(r["app_id"], items[r["ci_id"]]) for r in made["cmdb"]["application_items"]]
    # A server nobody has to back up does not spoil a good application.
    assert [a for a, ci in used if state[a] == "valid" and not ci["backup_required"]]
    # A retired server neither, and a retired application is no finding.
    assert [a for a, ci in used if ci["status"] == "retired"]
    retired = [a for a in made["cmdb"]["applications"] if a["status"] == "retired"]
    assert retired
    assert {state[a["app_id"]] for a in retired} == {"not_concerned"}


def test_ids_are_unique_and_every_member_exists(made: dict[str, Tables]) -> None:
    cmdb = made["cmdb"]
    apps = [a["app_id"] for a in cmdb["applications"]]
    pairs = [(r["app_id"], r["ci_id"]) for r in cmdb["application_items"]]
    assert len(set(apps)) == len(apps)
    assert len(set(pairs)) == len(pairs)
    assert {a for a, _ in pairs} == set(apps)
    assert {c for _, c in pairs} <= {i["ci_id"] for i in cmdb["items"]}


def test_applications_change_nothing_else(made: dict[str, Tables], shape: Shape) -> None:
    commcell, faults = make_commcell(shape)
    cmdb, links = make_cmdb(shape, commcell["clients"])
    assert made["commcell"] == commcell
    assert made["cmdb"]["items"] == cmdb["items"]
    assert {k: v for k, v in made["truth"].items() if k != "applications"} == faults | links


def test_the_smallest_shape_works() -> None:
    made = make(Shape(clients=40, days=21))
    assert made["cmdb"]["applications"]
    assert len(made["cmdb"]["applications"]) == len(made["truth"]["applications"])


def test_a_server_that_waits_for_a_person_is_not_known(
    made: dict[str, Tables], shape: Shape
) -> None:
    """A second active CI of a linked server: no link and no finding, so nobody knows (ADR 152)."""
    linked = {link["ci_id"] for link in made["truth"]["links"]}
    one = next(i for i in made["cmdb"]["items"] if i["ci_id"] in linked and "fqdn" in i)
    cmdb = made["cmdb"] | {"items": [*made["cmdb"]["items"], one | {"ci_id": "CI999999"}]}
    found = groups(shape, made["commcell"], cmdb, made["truth"])
    assert "CI999999" in found["unsure"]
    assert "CI999999" not in found["bad"]
