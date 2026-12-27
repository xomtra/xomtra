"""The CMDB for a small test backup server: every case is there, and is found."""

import json
import random
from pathlib import Path

import duckdb
import pytest

from spike.modules import links
from spike.synth.commcell import Row, make_client
from spike.synth.testbed import TABLES, literal, make_testbed, to_sql, write


def clients(count: int = 10) -> list[Row]:
    rng = random.Random(7)  # noqa: S311
    return [make_client(rng, number) for number in range(1, count + 1)]


@pytest.mark.parametrize("count", [10, 11, 60])
@pytest.mark.parametrize("seed", [1, 2, 3])
@pytest.mark.parametrize("ip", [True, False])
def test_the_reconciliation_finds_what_was_planted(count: int, seed: int, ip: bool) -> None:
    known = clients(count)
    if not ip:
        for client in known:
            client["ip"] = None
    tables, truth = make_testbed(known, seed)
    db = duckdb.connect()
    # The test server knows no owner, so it cannot differ.
    db.execute(
        "CREATE TABLE clients (client_id BIGINT, display_name VARCHAR, host_name VARCHAR, "
        "ip VARCHAR, os VARCHAR, owner VARCHAR)"
    )
    for c in known:
        db.execute(
            "INSERT INTO clients VALUES (?, ?, ?, ?, ?, NULL)",
            [c[k] for k in ("client_id", "display_name", "host_name", "ip", "os")],
        )
    db.execute(
        "CREATE TABLE items (ci_id VARCHAR, name VARCHAR, fqdn VARCHAR, ip VARCHAR, os VARCHAR, "
        "owner VARCHAR, status VARCHAR, backup_required BOOLEAN)"
    )
    names = ["ci_id", "name", "fqdn", "ip", "os", "owner", "status", "backup_required"]
    for item in tables["items"]:
        db.execute(
            "INSERT INTO items VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [item.get(n) for n in names]
        )
    linked = links.link(db)
    assert {(r["client_id"], r["ci_id"]) for r in linked if r["state"] == "linked"} == {
        (r["client_id"], r["ci_id"]) for r in truth["links"]
    }
    found = [{k: v for k, v in r.items() if v is not None} for r in links.reconcile(db)]
    assert sorted(map(str, found)) == sorted(
        str({k: r[k] for k in ("kind", "client_id", "ci_id", "attribute") if k in r})
        for r in truth["findings"]
    )
    for kind in ("client_without_ci", "attribute_differs", "ci_without_backup"):
        assert sum(r["kind"] == kind for r in found) >= 3


def test_applications_name_only_servers_that_exist() -> None:
    tables, _ = make_testbed(clients())
    there = {item["ci_id"] for item in tables["items"]}
    pairs = [(m["app_id"], m["ci_id"]) for m in tables["application_items"]]
    assert {ci_id for _, ci_id in pairs} <= there
    assert len(set(pairs)) == len(pairs)
    # One without any server is a case too.
    assert {a["app_id"] for a in tables["applications"]} > {app_id for app_id, _ in pairs}


@pytest.mark.parametrize(
    "bad",
    [
        clients(9),
        clients(9) + clients(1),
        [c | {"host_name": c["display_name"]} for c in clients()],
        [c | {"os": None} for c in clients()],
    ],
    ids=["few", "twice", "no full names", "no systems"],
)
def test_too_little_for_every_case_is_refused(bad: list[Row]) -> None:
    with pytest.raises(ValueError, match="at least"):
        make_testbed(bad)


def test_a_name_cannot_leave_its_literal() -> None:
    assert literal("x'); DROP SCHEMA cmdb; --") == "'x''); DROP SCHEMA cmdb; --'"
    assert literal("a\u00a0b\tc") == "'a\u00a0b\tc'"
    for text in ("a\nb", "a\0b", "a\u2028b", "a\u200bb", "a\u202eb"):
        with pytest.raises(ValueError, match="printed"):
            literal(text)
    evil = clients()
    for client in evil:
        client["display_name"] = "o'brien\\"
    sql = to_sql(make_testbed(evil)[0])
    assert sql.count("'o''brien\\'") == 7
    # psql runs the file statement by statement: a fault in the middle must leave nothing.
    assert sql.startswith("BEGIN;\n")
    assert sql.endswith("\nCOMMIT;\n")


def test_the_files_are_private_and_never_in_a_repository(tmp_path: Path) -> None:
    write(tmp_path / "out", clients())
    for name in ("cmdb.sql", "truth.json"):
        assert (tmp_path / "out" / name).stat().st_mode & 0o777 == 0o600
    assert set(json.loads((tmp_path / "out" / "truth.json").read_text())) == {"links", "findings"}
    with pytest.raises(FileExistsError):
        write(tmp_path / "out", clients())
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    with pytest.raises(ValueError, match="git"):
        write(tmp_path / "repo" / "deep" / "out", clients())
    assert not (tmp_path / "repo" / "deep").exists()
    (tmp_path / "repo" / "data").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "repo" / "data")
    with pytest.raises(ValueError, match="git"):
        write(tmp_path / "link" / "out", clients())
    assert set(TABLES) == set(make_testbed(clients())[0])
