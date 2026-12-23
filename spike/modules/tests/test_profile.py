"""M01 and M03: the known tables, and names and values that try to break out."""

import json
from collections.abc import Iterator
from pathlib import Path

import duckdb
import pytest

from spike.modules.profile import profile, relations
from spike.synth import Shape, make_commcell

TABLES = ("clients", "plans", "jobs", "storage")


@pytest.fixture
def db() -> Iterator[duckdb.DuckDBPyConnection]:
    with duckdb.connect() as connection:
        yield connection


@pytest.fixture
def commcell(db: duckdb.DuckDBPyConnection, tmp_path: Path) -> duckdb.DuckDBPyConnection:
    for name, rows in make_commcell(Shape())[0].items():
        file = tmp_path / f"{name}.json"
        file.write_text("\n".join(map(json.dumps, rows)))
        db.execute(f"CREATE TABLE {name} AS SELECT * FROM read_json('{file}', sample_size=-1)")
    return db


def test_the_keys_and_relations_of_the_backup_side(commcell: duckdb.DuckDBPyConnection) -> None:
    columns = profile(commcell, TABLES)
    keys = {(c["table"], c["column"]) for c in columns if c["key"]}
    assert {("clients", "client_id"), ("plans", "plan_id"), ("jobs", "job_id")} <= keys
    strong = {(r.child, r.parent) for r in relations(commcell, columns) if r.strong}
    assert strong == {
        (("clients", "plan_id"), ("plans", "plan_id")),
        (("jobs", "client_id"), ("clients", "client_id")),
        (("jobs", "plan_id"), ("plans", "plan_id")),
    }


def test_a_relation_under_another_name_is_a_weak_one(commcell: duckdb.DuckDBPyConnection) -> None:
    commcell.execute("ALTER TABLE jobs RENAME client_id TO machine")
    found = relations(commcell, profile(commcell, TABLES))
    [machine] = [r for r in found if r.child == ("jobs", "machine")]
    assert machine.parent == ("clients", "client_id")
    assert (machine.strong, machine.found) == (False, 1)
    assert machine.used > 0.9
    # A plan is one of 1, 2, 3 and so are three clients: it fits, and it is wrong.
    wrong = [r for r in found if r.child[1] == "plan_id" and r.parent[1] == "client_id"]
    assert wrong
    assert not any(r.strong for r in wrong)


def test_a_profile_counts_and_shows_no_text(db: duckdb.DuckDBPyConnection) -> None:
    db.execute("CREATE TABLE t (id INTEGER, note VARCHAR, flag BOOLEAN, day DATE)")
    db.execute("INSERT INTO t VALUES (1, 'secret-word', true, '2026-01-02'), (2, NULL, true, NULL)")
    number, note, flag, day = profile(db, ["t"])
    assert (number["low"], number["high"], number["key"]) == (1, 2, True)
    assert (note["missing"], note["different"], note["key"]) == (1, 1, False)
    assert (note["low"], note["high"], note["shortest"], note["longest"]) == (None, None, 11, 11)
    assert (flag["low"], flag["different"]) == (None, 1)
    assert str(day["low"]) == "2026-01-02"
    assert "secret-word" not in str([number, note, flag, day])


def test_names_of_the_source_cannot_leave_their_quotes(db: duckdb.DuckDBPyConnection) -> None:
    db.execute("CREATE TABLE safe (id INTEGER)")
    db.execute(
        'CREATE TABLE "a""; DROP TABLE safe; --" ("x"") FROM safe; --" INTEGER, "{y}" INTEGER)'
    )
    db.execute('INSERT INTO "a""; DROP TABLE safe; --" VALUES (1, 1), (2, 1)')
    found = profile(db, ["safe", 'a"; DROP TABLE safe; --'])
    assert [c["rows"] for c in found] == [2, 2, 0]
    relations(db, found)
    assert db.execute("SELECT count(*) FROM safe").fetchone() == (0,)


def test_an_empty_table_has_no_key_and_no_relation(db: duckdb.DuckDBPyConnection) -> None:
    db.execute("CREATE TABLE a (id INTEGER)")
    db.execute("CREATE TABLE b (id INTEGER)")
    columns = profile(db, ["a", "b"])
    assert not any(c["key"] for c in columns)
    assert relations(db, columns) == []


def test_a_table_may_have_any_name(db: duckdb.DuckDBPyConnection) -> None:
    db.execute("CREATE TABLE child (id INTEGER, note INTEGER)")
    db.execute("INSERT INTO child VALUES (7, 1), (8, 1)")
    db.execute("CREATE TABLE parent (id INTEGER)")
    db.execute("INSERT INTO parent VALUES (7), (7), (9)")
    # 9 is not in the table: a query with a "child" of its own would find it there.
    assert relations(db, profile(db, ["child", "parent"])) == []
    db.execute("UPDATE parent SET id = 8 WHERE id = 9")
    [found] = relations(db, profile(db, ["child", "parent"]))
    assert (found.child, found.parent, found.used) == (("parent", "id"), ("child", "id"), 1)
