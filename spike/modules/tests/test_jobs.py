"""D08 and M06 against planted faults and against cases worked out by hand."""

import json
import random
from collections.abc import Iterator
from itertools import pairwise
from pathlib import Path
from typing import Any

import duckdb
import pytest

from spike.modules.episodes import episodes
from spike.modules.jobs import client_summary, failure_streaks, rpo_breaks
from spike.synth import Shape, make_commcell

HOUR, DAY = 3600, 86400
JOB = "job_id BIGINT, client_id BIGINT, status VARCHAR, start_utc BIGINT, end_utc BIGINT"


def load(db: duckdb.DuckDBPyConnection, folder: Path, name: str, rows: list[Any]) -> None:
    file = folder / f"{name}.json"
    file.write_text("\n".join(map(json.dumps, rows)))
    db.execute(f"CREATE TABLE {name} AS SELECT * FROM read_json('{file}', sample_size=-1)")


@pytest.fixture
def db() -> Iterator[duckdb.DuckDBPyConnection]:
    with duckdb.connect() as connection:
        yield connection


def small(db: duckdb.DuckDBPyConnection, *jobs: tuple[int, str | None, float, float]) -> None:
    """Client 1 has an RPO of 24 hours, 2 has no plan, 3 has no job; times are in hours."""
    db.execute(f"CREATE TABLE jobs ({JOB})")
    db.execute("CREATE TABLE plans AS SELECT 1 AS plan_id, 24 AS rpo_hours")
    db.execute(
        "CREATE TABLE clients AS FROM (VALUES (1, 1), (2, NULL), (3, 1)) t(client_id, plan_id)"
    )
    for number, (client, status, start, end) in enumerate(jobs):
        times = [int(start * HOUR), int(end * HOUR)]
        db.execute("INSERT INTO jobs VALUES (?, ?, ?, ?, ?)", [number, client, status, *times])


@pytest.mark.parametrize("seed", range(1, 9))
def test_every_planted_fault_is_found_and_nothing_else(
    db: duckdb.DuckDBPyConnection, tmp_path: Path, seed: int
) -> None:
    shape = Shape(seed=seed)
    tables, truth = make_commcell(shape)
    for name in ("jobs", "clients", "plans"):
        load(db, tmp_path, name, tables[name])
    since, until = int(shape.night(0).timestamp()), int(shape.end.timestamp())
    faults = {f["client_id"]: f for f in truth["faults"]}

    def night(at: int) -> int:
        return at - at % DAY

    found = {
        (e["entity"], night(e["first_at"]), night(e["last_at"]), e["open"])
        for e in failure_streaks(db, since, until)
    }
    assert found == {
        (c, f["first_night_utc"], f["last_night_utc"], f["open"])
        for c, f in faults.items()
        if f["kind"] == "failure_streak"
    }

    # More than three days without a backup: only a streak or backups that stopped.
    long = {(b["client_id"], b["open"]) for b in rpo_breaks(db, since, until) if b["hours"] > 36}
    strict = {(c, f["open"]) for c, f in faults.items() if f["kind"] != "size_drop"}
    assert long <= strict
    assert {(c, o) for c, o in strict if faults[c]["kind"] == "backup_stopped"} <= long

    # Broken at the end: the open faults, and with a plan of 24 hours one failed last night.
    last = {j["client_id"]: j["status"] for j in tables["jobs"]}  # in order of time
    # Plan 3 is the one with an RPO of 48 hours: it survives one failed night.
    plan = {c["client_id"]: c["plan_id"] for c in tables["clients"]}
    one_night = {c for c, status in last.items() if status == "failed" and plan[c] != 3}
    summary = client_summary(db, since, until)
    assert len(summary) == shape.clients
    broken = {s["client_id"] for s in summary if s["rpo"] == "broken"}
    lasting = {c for c, f in faults.items() if f["open"] and f["kind"] != "size_drop"}
    assert broken == lasting | one_night
    assert broken == {b["client_id"] for b in rpo_breaks(db, since, until) if b["open"]}
    assert sum(s["completed"] + s["failed"] for s in summary) == len(tables["jobs"])


def test_summary_of_a_few_jobs(db: duckdb.DuckDBPyConnection) -> None:
    small(
        db,
        (1, "completed", 1, 2),
        (1, "failed", 25, 26),
        (1, "completed", 49, 50),
        (1, "killed", 60, 61),
        (1, None, 61, 62),
        (1, "completed", 90, 200),  # ends after the window: not in it
        (2, "completed", 1, 2),
    )
    one, two, three = client_summary(db, 0, 100 * HOUR)
    assert (one["completed"], one["failed"], one["other"]) == (2, 1, 2)
    assert one["success_rate"] == pytest.approx(2 / 3)
    assert (one["recovery_point_utc"], one["age_hours"], one["rpo"]) == (49 * HOUR, 51, "broken")
    assert (two["rpo"], two["success_rate"]) == ("no_rpo", 1)
    assert (three["rpo"], three["success_rate"], three["age_hours"]) == ("no_backup", None, None)


def test_a_job_that_ended_before_it_started_is_no_backup(db: duckdb.DuckDBPyConnection) -> None:
    small(db, (1, "completed", 1, 2), (1, "completed", 999, 50), (3, "completed", 999, 50))
    one, _, three = client_summary(db, 0, 100 * HOUR)
    assert (one["recovery_point_utc"], one["rpo"], three["rpo"]) == (HOUR, "broken", "no_backup")
    assert [(b["client_id"], b["open"]) for b in rpo_breaks(db, 0, 100 * HOUR)] == [(1, True)]


def test_the_limit_itself_is_not_a_break(db: duckdb.DuckDBPyConnection) -> None:
    small(db, (1, "completed", 0, 1))
    assert client_summary(db, 0, 36 * HOUR)[0]["rpo"] == "met"
    assert rpo_breaks(db, 0, 36 * HOUR) == []
    assert client_summary(db, 0, 36 * HOUR + 1)[0]["rpo"] == "broken"
    assert client_summary(db, 0, 25 * HOUR, grace_hours=0.5)[0]["rpo"] == "broken"
    assert len(rpo_breaks(db, 0, 36 * HOUR + 1)) == 1


def test_a_break_lasts_until_a_newer_backup_is_usable(db: duckdb.DuckDBPyConnection) -> None:
    small(
        db,
        (1, "completed", 40, 45),
        (1, "completed", 0, 50),  # older data that arrived later help nothing
        (1, "completed", 80, 90),
    )
    first, second = rpo_breaks(db, 0, 130 * HOUR)
    assert (first["broken_from_utc"], first["broken_to_utc"]) == (76 * HOUR, 90 * HOUR)
    assert (first["hours"], first["open"]) == (14, False)
    assert (second["broken_from_utc"], second["hours"], second["open"]) == (116 * HOUR, 14, True)


def test_a_job_longer_than_the_rpo_does_not_end_a_break(db: duckdb.DuckDBPyConnection) -> None:
    small(db, (1, "completed", 0, 1), (1, "completed", 40, 100), (1, "completed", 110, 111))
    [only] = rpo_breaks(db, 0, 120 * HOUR)
    assert (only["broken_from_utc"], only["broken_to_utc"]) == (36 * HOUR, 111 * HOUR)
    assert (only["hours"], only["open"]) == (75, False)
    [still] = rpo_breaks(db, 0, 105 * HOUR)
    assert (still["hours"], still["open"]) == (69, True)
    [alone] = rpo_breaks(db, 30 * HOUR, 105 * HOUR)
    assert (alone["broken_from_utc"], alone["open"]) == (100 * HOUR, True)


@pytest.mark.parametrize("seed", range(40))
def test_breaks_are_what_a_look_at_every_hour_says(
    db: duckdb.DuckDBPyConnection, seed: int
) -> None:
    rng = random.Random(seed)  # noqa: S311
    starts = [rng.randrange(400) for _ in range(rng.randint(1, 9))]
    jobs = [(1, rng.choice(["completed", "failed"]), s, s + rng.randint(1, 90)) for s in starts]
    small(db, *jobs)
    good = [(start, end) for _, status, start, end in jobs if status == "completed" and end <= 400]
    slow = set()
    for hour in range(min((end for _, end in good), default=400), 400):
        newest = max(start for start, end in good if end <= hour)
        if hour >= newest + 36:
            slow.add(hour)
    breaks = rpo_breaks(db, 0, 400 * HOUR)
    spans = [(b["broken_from_utc"] // HOUR, b["broken_to_utc"] // HOUR) for b in breaks]
    assert [h for a, b in spans for h in range(int(a), int(b))] == sorted(slow)
    assert all(a[1] < b[0] for a, b in pairwise(spans))


def test_episodes_split_at_a_good_one_and_skip_what_says_nothing(
    db: duckdb.DuckDBPyConnection,
) -> None:
    source = """SELECT * FROM (VALUES
        ('a', 1, 1, true), ('a', 2, 2, NULL), ('a', 3, 3, true), ('a', 4, 4, false),
        ('a', 5, 5, true), ('b', 1, 2, false), ('b', 1, 1, true), ('c', 1, 1, NULL)
    ) t(entity, at_utc, seq, bad)"""
    found = [tuple(e.values()) for e in episodes(db, source, 1)]
    assert found == [("a", 1, 3, 2, False), ("a", 5, 5, 1, True), ("b", 1, 1, 1, False)]
    assert [e["length"] for e in episodes(db, source, 2)] == [2]
    with pytest.raises(ValueError, match="at least one"):
        episodes(db, source, 0)
