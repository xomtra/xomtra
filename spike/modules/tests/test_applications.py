"""The state of applications against the planted one, and against hard cases."""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import pytest

from spike.modules.applications import application_reasons, application_states
from spike.modules.links import link
from spike.synth import Shape, make

HOUR = 3600
NOW = 1000 * HOUR
BAD = ("broken", "no_backup", "no_link")  # named first: a cut list must not hide them


@pytest.fixture
def db() -> Iterator[duckdb.DuckDBPyConnection]:
    with duckdb.connect() as connection:
        yield connection


@pytest.mark.parametrize("seed", range(1, 9))
def test_planted_states(db: duckdb.DuckDBPyConnection, tmp_path: Path, seed: int) -> None:
    shape = Shape(seed=seed)
    data = make(shape)
    for name, table in (data["commcell"] | data["cmdb"]).items():
        file = tmp_path / f"{name}.json"
        file.write_text("\n".join(map(json.dumps, table)))
        db.execute(f"CREATE TABLE {name} AS SELECT * FROM read_json('{file}', sample_size=-1)")
    link(db)
    states = application_states(db, int(shape.end.timestamp()))
    assert {r["app_id"]: r["state"] for r in states} == {
        r["app_id"]: r["state"] for r in data["truth"]["applications"]
    }
    explained = {r["app_id"] for r in application_reasons(db)}
    assert explained == {r["app_id"] for r in states if r["state"] in ("invalid", "unknown")}
    assert all((r["servers"] == r["servers_met"] > 0) == (r["state"] == "valid") for r in states)


def small(db: duckdb.DuckDBPyConnection) -> None:
    """Servers of the CMDB, each with a client of the same number, if it has one."""
    db.execute(
        """
        CREATE TABLE plans AS SELECT * FROM (VALUES (1, 24)) t(plan_id, rpo_hours);
        CREATE TABLE clients AS SELECT * FROM (VALUES
            (1, 1), (2, 1), (3, 1), (4, NULL), (5, 1)) t(client_id, plan_id);
        CREATE TABLE jobs (job_id BIGINT, client_id BIGINT, status VARCHAR,
            start_utc BIGINT, end_utc BIGINT);
        CREATE TABLE items AS SELECT * FROM (VALUES
            ('good', 'active', true), ('old', 'active', true), ('never', 'active', true),
            ('no plan', 'active', true), ('perhaps', 'active', true), ('alone', 'active', true),
            ('exempt', 'active', false), ('retired', 'retired', true),
            ('word', 'Active', true), ('no word', NULL, true), ('not said', 'active', NULL),
            ('word exempt', 'Active', false), ('retired, not said', 'retired', NULL)
        ) t(ci_id, status, backup_required);
        CREATE TABLE links AS SELECT * FROM (VALUES
            (1, 'good', 'linked'), (2, 'old', 'linked'), (3, 'never', 'linked'),
            (4, 'no plan', 'linked'), (5, 'perhaps', 'proposed'), (1, 'perhaps', 'proposed')
        ) t(client_id, ci_id, state);
        CREATE TABLE applications (app_id VARCHAR, status VARCHAR);
        CREATE TABLE application_items (app_id VARCHAR, ci_id VARCHAR);
        """
    )
    for job, (client, status, hours) in enumerate(
        [(1, "completed", 36), (2, "completed", 37), (3, "failed", 1), (4, "completed", 1)]
    ):
        start = NOW - hours * HOUR
        db.execute("INSERT INTO jobs VALUES (?, ?, ?, ?, ?)", [job, client, status, start, start])


@pytest.mark.parametrize(
    ("servers", "state", "reasons"),
    [
        (["good"], "valid", {}),
        (["good", "exempt", "retired"], "valid", {}),
        (["old"], "invalid", {"old": "broken"}),
        (["never"], "invalid", {"never": "no_backup"}),
        (["alone"], "invalid", {"alone": "no_link"}),
        (["no plan"], "unknown", {"no plan": "no_rpo"}),
        (["perhaps"], "unknown", {"perhaps": "link_to_confirm"}),
        (["good", "gone"], "unknown", {"gone": "no_ci"}),
        (
            ["good", "perhaps", "alone"],
            "invalid",
            {"perhaps": "link_to_confirm", "alone": "no_link"},
        ),
        (["exempt", "retired"], "not_concerned", {}),
        (["word exempt", "retired, not said"], "not_concerned", {}),
        (["good", "word"], "unknown", {"word": "unclear"}),
        (["good", "no word"], "unknown", {"no word": "unclear"}),
        (["good", "not said"], "unknown", {"not said": "unclear"}),
        (["old", "word"], "invalid", {"old": "broken", "word": "unclear"}),
        (["never", "gone"], "invalid", {"gone": "no_ci", "never": "no_backup"}),
        ([], "unknown", {}),
    ],
)
def test_one_server_decides(
    db: duckdb.DuckDBPyConnection, servers: list[str], state: str, reasons: dict[str, str]
) -> None:
    small(db)
    for app, status in (("a", "active"), ("b", "retired"), ("c", None), ("d", "Active")):
        db.execute("INSERT INTO applications VALUES (?, ?)", [app, status])
        for ci in servers:
            db.execute("INSERT INTO application_items VALUES (?, ?)", [app, ci])
    found: dict[str, Any] = {r["app_id"]: r["state"] for r in application_states(db, NOW)}
    assert found == {"a": state, "b": "not_concerned", "c": "unknown", "d": "unknown"}
    assert [(r["app_id"], r["ci_id"], r["state"]) for r in application_reasons(db)] == [
        ("a", ci, why) for ci, why in sorted(reasons.items(), key=lambda r: (r[1] not in BAD, r[0]))
    ]


def test_what_the_tables_do_not_have_is_unknown(db: duckdb.DuckDBPyConnection) -> None:
    small(db)
    db.execute("INSERT INTO links VALUES (99, 'no client', 'linked')")
    db.execute("INSERT INTO items VALUES ('no client', 'active', true)")
    db.execute("INSERT INTO applications VALUES ('a', 'active')")
    db.execute(
        "INSERT INTO application_items VALUES ('a', 'no client'), ('b', 'good'), ('b', 'old')"
    )
    states = application_states(db, NOW)
    assert [(r["app_id"], r["state"]) for r in states] == [("a", "unknown"), ("b", "unknown")]
    assert [(r["ci_id"], r["state"]) for r in application_reasons(db)] == [("no client", "unclear")]


def test_an_old_moment_does_not_know_what_came_later(db: duckdb.DuckDBPyConnection) -> None:
    small(db)
    db.execute("INSERT INTO applications VALUES ('a', 'active')")
    db.execute("INSERT INTO application_items VALUES ('a', 'good')")
    assert application_states(db, NOW - 40 * HOUR)[0]["state"] == "invalid"
    assert application_states(db, NOW)[0]["state"] == "valid"
    assert application_states(db, NOW, since=NOW - HOUR)[0]["state"] == "invalid"
