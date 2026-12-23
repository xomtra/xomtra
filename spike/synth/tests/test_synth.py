"""The synthetic sources: repeatable, only placeholders, and the planted faults are there
and are the only ones. The checks read the data alone and compare with the truth."""

import ipaddress
import json
import re
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import pytest

from spike.synth import Row, Shape, Tables, make, make_cmdb
from spike.synth.commcell import STREAK, address

ROOT = Path(__file__).resolve().parents[3]
DAY = 86400


@pytest.fixture(scope="module", params=[1, 2, 7])
def made(request: pytest.FixtureRequest) -> dict[str, Tables]:
    return make(Shape(seed=request.param))


def nights(made: dict[str, Tables]) -> dict[int, dict[int, Row]]:
    found: dict[int, dict[int, Row]] = defaultdict(dict)
    for job in made["commcell"]["jobs"]:
        found[job["client_id"]][job["start_utc"] // DAY] = job
    return found


def test_the_same_shape_gives_the_same_data_and_another_seed_does_not() -> None:
    assert make(Shape(seed=3)) == make(Shape(seed=3))
    assert make(Shape(seed=3)) != make(Shape(seed=4))


def test_a_shape_too_small_for_the_faults_is_refused() -> None:
    with pytest.raises(ValueError, match="at least"):
        Shape(clients=39)
    with pytest.raises(ValueError, match="at least"):
        Shape(days=20)


def test_only_placeholders(made: dict[str, Tables]) -> None:
    allowed = [
        ipaddress.ip_network(n)
        for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")
    ]
    servers = made["commcell"]["clients"] + made["cmdb"]["items"]
    for row in servers:
        assert any(ipaddress.ip_address(row["ip"]) in net for net in allowed)
        assert row["owner"].endswith("@example.org")
        names = [row[k] for k in ("host_name", "fqdn") if k in row]
        assert all(name.endswith(".example.org") for name in names)
        short = row.get("display_name") or row["name"]
        assert re.fullmatch(r"(app|db|file|web|new|renamed)-[0-9]{5}", short.lower())
    for app in made["cmdb"]["applications"]:
        assert app["owner"].endswith("@example.org")
        assert re.fullmatch(r"application-[0-9]{4}", app["name"])
    assert len({address(n) for n in range(60000)}) == 60000


def test_the_sources_do_not_name_the_planted_kinds(made: dict[str, Tables]) -> None:
    text = json.dumps({k: v for k, v in made.items() if k != "truth"})
    kinds = {r["kind"] for t in ("faults", "findings") for r in made["truth"][t]}
    assert len(kinds) == 6
    assert not [k for k in kinds if k in text]
    assert not {"kind", "key", "open", "attribute", "state"} & {
        field
        for t in (*made["commcell"].values(), *made["cmdb"].values())
        for r in t
        for field in r
    }


def test_rows_look_like_those_of_an_api(made: dict[str, Tables]) -> None:
    jobs = made["commcell"]["jobs"]
    assert [j["job_id"] for j in jobs] == list(range(1001, 1001 + len(jobs)))
    for table in (*made["commcell"].values(), *made["cmdb"].values()):
        assert not [r for r in table if None in r.values()]
    for job in jobs:
        assert job["start_utc"] < job["end_utc"]
        assert ("failure_code" in job) == (job["status"] == "failed") == ("read_bytes" not in job)
    free = [r["free_bytes"] for r in made["commcell"]["storage"]]
    assert free == sorted(free, reverse=True)
    assert free[-1] > 0


def runs(failed: dict[int, bool]) -> list[tuple[int, int]]:
    """(first, last) of each run of failures; a night without a job ends a run."""
    found: list[tuple[int, int]] = []
    for night in sorted(n for n, bad in failed.items() if bad):
        if found and found[-1][1] == night - 1:
            found[-1] = (found[-1][0], night)
        else:
            found.append((night, night))
    return found


def test_a_night_without_a_job_or_with_a_good_one_ends_a_run() -> None:
    assert runs({1: True, 2: True, 4: True, 5: False, 6: True}) == [(1, 2), (4, 4), (6, 6)]


def test_exactly_the_planted_streaks_are_in_the_jobs(made: dict[str, Tables]) -> None:
    found = set()
    for client, by_night in nights(made).items():
        for first, last in runs({n: j["status"] == "failed" for n, j in by_night.items()}):
            length = last - first + 1
            assert length == 1 or length >= STREAK  # nothing doubtful
            if length >= STREAK:
                found.add((client, first, last))
    planted = [f for f in made["truth"]["faults"] if f["kind"] == "failure_streak"]
    assert found == {
        (f["client_id"], f["first_night_utc"] // DAY, f["last_night_utc"] // DAY) for f in planted
    }
    assert {f["open"] for f in planted} == {True, False}


def test_exactly_the_planted_clients_have_no_backup_at_the_end(made: dict[str, Tables]) -> None:
    last = max(j["start_utc"] // DAY for j in made["commcell"]["jobs"])
    found = {c: max(n) + 1 for c, n in nights(made).items() if max(n) < last}
    planted = {
        f["client_id"]: f["first_night_utc"] // DAY
        for f in made["truth"]["faults"]
        if f["kind"] == "backup_stopped"
    }
    assert found == planted
    assert planted


def test_a_planted_drop_of_size_is_visible(made: dict[str, Tables]) -> None:
    by_client = nights(made)
    drops = [f for f in made["truth"]["faults"] if f["kind"] == "size_drop"]
    assert drops
    for fault in drops:
        first = fault["first_night_utc"] // DAY
        jobs = by_client[fault["client_id"]].items()
        full = [(n, j["read_bytes"]) for n, j in jobs if j["level"] == "full" and "read_bytes" in j]
        before, after = [b for n, b in full if n < first], [b for n, b in full if n >= first]
        assert max(after) * 10 < min(before)


def link(client: Row, items: list[Row]) -> tuple[str, list[Row]]:
    """A plain matcher: full name, then short name, then address."""
    short = client["display_name"].lower()
    for key, hits in (
        ("fqdn", [i for i in items if i.get("fqdn") == client["host_name"]]),
        ("short_name", [i for i in items if i["name"].lower() == short]),
        ("ip", [i for i in items if i["ip"] == client["ip"]]),
    ):
        if hits:
            return (key if len(hits) == 1 else "ambiguous"), hits
    return "none", []


def test_a_plain_matcher_finds_the_planted_links_and_findings(made: dict[str, Tables]) -> None:
    items = made["cmdb"]["items"]
    links = {x["client_id"]: x for x in made["truth"]["links"]}
    found: set[tuple[Any, ...]] = set()
    linked: set[str] = set()
    for client in made["commcell"]["clients"]:
        key, hits = link(client, items)
        if key == "none":
            found.add(("client_without_ci", client["client_id"], None, None))
            continue
        true = links[client["client_id"]]
        assert key == true["key"]
        ci = next(i for i in hits if key != "ambiguous" or i["ip"] == client["ip"])
        assert ci["ci_id"] == true["ci_id"]
        linked |= {i["ci_id"] for i in hits}
        for name in ("os", "owner", "ip"):
            if ci[name] != client[name]:
                found.add(("attribute_differs", client["client_id"], ci["ci_id"], name))
    for ci in items:
        if ci["ci_id"] not in linked and ci["status"] == "active" and ci["backup_required"]:
            found.add(("ci_without_backup", None, ci["ci_id"], None))
    findings = made["truth"]["findings"]
    fields = ("kind", "client_id", "ci_id", "attribute")
    assert found == {tuple(f.get(k) for k in fields) for f in findings}
    assert min(Counter(f["kind"] for f in findings).values()) >= 10  # ADR 138, E-REC
    assert {x["key"] for x in links.values()} == {"fqdn", "short_name", "ip", "ambiguous"}


def test_the_command_writes_the_tables(tmp_path: Path) -> None:
    command = [sys.executable, "-m", "spike.synth", "--out", str(tmp_path), "--clients", "40"]
    subprocess.run(command, cwd=ROOT, check=True, capture_output=True)  # noqa: S603
    files = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*.jsonl"))
    assert files == [
        "cmdb/application_items.jsonl",
        "cmdb/applications.jsonl",
        "cmdb/items.jsonl",
        "commcell/clients.jsonl",
        "commcell/jobs.jsonl",
        "commcell/plans.jsonl",
        "commcell/storage.jsonl",
        "truth/applications.jsonl",
        "truth/faults.jsonl",
        "truth/findings.jsonl",
        "truth/links.jsonl",
    ]
    lines = (tmp_path / "commcell/clients.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 40
    assert re.fullmatch(r"[a-z]+-00001\.example\.org", json.loads(lines[0])["host_name"])


def test_no_address_repeats_with_as_many_clients_as_a_large_site() -> None:
    """Only a client and its own CI share one, or a match by address would be wrong."""
    clients = [
        {
            "client_id": n,
            "display_name": f"app-{n:05d}",
            "host_name": f"app-{n:05d}.example.org",
            "ip": address(n),
            "os": "Linux A 9",
            "owner": "team-01@example.org",
        }
        for n in range(1, 15001)
    ]
    items = make_cmdb(Shape(clients=15000), clients)[0]["items"]
    known = {address(n) for n in range(15001)}
    foreign = [i["ip"] for i in items if i["ip"] not in known]
    assert len(foreign) == len(set(foreign))
    own = [i["ip"] for i in items if i["ip"] in known]
    assert len(own) == len(set(own))
    with pytest.raises(ValueError, match="fewer than a million"):
        Shape(clients=1_000_000)
