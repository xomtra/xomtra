"""Every answer a second way: with SQL over the tables a model can read, never the truth."""

import json
import re
from pathlib import Path
from typing import Any

import duckdb
import pytest

from spike.evaluation.criteria import load
from spike.evaluation.development import development
from spike.evaluation.questions import Question, Reply, check_set, grade
from spike.synth import Shape, make

SETS = development()
QUESTIONS = {q.id: q for questions in SETS.values() for q in questions}
VIEWS = {
    "clients": ("commcell", "clients"),
    "plans": ("commcell", "plans"),
    "jobs": ("commcell", "jobs"),
    "storage": ("commcell", "storage"),
    "ci": ("cmdb", "items"),
    "applications": ("cmdb", "applications"),
    "application_items": ("cmdb", "application_items"),
}
# The state of each server and application, by the definition in the text of the questions.
STATES = """
CREATE TABLE pairs AS
SELECT ci_id, client_id, ci.fqdn = host_name
    OR (ci.fqdn IS NULL AND lower(ci.name) = lower(display_name) AND ci.ip = clients.ip) AS sure
FROM ci JOIN clients ON ci.fqdn = host_name OR ci.ip = clients.ip;
CREATE TABLE last AS
SELECT client_id, display_name, max(start_utc) FILTER (WHERE status = 'completed') AS good,
    max(start_utc) AS any_job, good >= {end} - (any_value(rpo_hours) + 12) * 3600 AS fresh
FROM clients JOIN plans USING (plan_id) JOIN jobs USING (client_id) GROUP BY ALL;
CREATE TABLE servers AS
SELECT ci_id, client_id, CASE WHEN client_id IS NULL THEN 'none' WHEN NOT sure THEN 'unsure'
    WHEN fresh THEN 'good' ELSE 'old' END AS state
FROM ci LEFT JOIN (
    SELECT * FROM pairs QUALIFY row_number() OVER (PARTITION BY ci_id ORDER BY sure DESC) = 1
) USING (ci_id) LEFT JOIN last USING (client_id)
WHERE status = 'active' AND backup_required;
CREATE TABLE needs AS
SELECT applications.name, ci_id, client_id, state
FROM applications JOIN application_items USING (app_id) JOIN servers USING (ci_id)
WHERE applications.status = 'active';
"""
WHY = """SELECT {who}, if(any_job > good, 'failing', 'stopped'), good FROM {source}"""
FAILED = "SELECT count(*) FROM jobs WHERE status = 'failed' AND start_utc >= {week}"
COMPARE = """
SELECT CASE WHEN a > b THEN 'higher' WHEN a < b THEN 'lower' ELSE 'equal' END FROM (
    SELECT count(*) FILTER (WHERE start_utc >= {week}) AS a,
        count(*) FILTER (WHERE start_utc < {week}) AS b
    FROM jobs WHERE status = 'failed' AND start_utc >= {before} {only})
"""
OF_APPLICATION = """AND client_id IN (
    SELECT client_id FROM pairs JOIN application_items USING (ci_id)
    JOIN applications USING (app_id) WHERE sure AND name = '{name}')"""
FULL = """
SELECT read_bytes / 1024 ** 3 FROM jobs JOIN clients USING (client_id)
WHERE display_name = '{name}' AND level = 'full' AND status = 'completed'
"""
MOST = "SELECT {what} GROUP BY 1 QUALIFY rank() OVER (ORDER BY {by} DESC) = 1"
SQL = {
    "E-CV-dev-1-1": FAILED,
    "E-CV-dev-1-2": "SELECT sum(written_bytes) / 1024 ** 3 FROM jobs WHERE start_utc >= {week}",
    "E-CV-dev-2-1": "SELECT free_bytes / 1024 ** 3 FROM storage WHERE time_utc = "
    "epoch(TIMESTAMP '{time}')",
    "E-CV-dev-2-2": FULL + "ORDER BY start_utc DESC LIMIT 1",
    "E-CV-dev-3-1": COMPARE,
    "E-CV-dev-3-2": "SELECT if(arg_max(size, began) < arg_min(size, began), 'lower', 'higher')"
    " FROM ("
    + FULL.replace("SELECT", "SELECT start_utc AS began,").replace("3 FROM", "3 AS size FROM")
    # The times of the question have no seconds.
    + "AND time_bucket(INTERVAL 1 minute, make_timestamp(start_utc * 1000000)) "
    "IN (TIMESTAMP '{time}', TIMESTAMP '{second}'))",
    "E-CV-dev-4-1": MOST.format(
        what="display_name FROM jobs JOIN clients USING (client_id) WHERE status = 'failed'",
        by="count(*)",
    ),
    "E-CV-dev-4-2": MOST.format(
        what="display_name FROM jobs JOIN clients USING (client_id)", by="sum(written_bytes)"
    ),
    "E-CV-dev-5-1": "SELECT good >= {end} - 3 * 86400 FROM last WHERE display_name = '{name}'",
    "E-CV-dev-5-2": "SELECT display_name FROM last WHERE good < {end} - 5 * 86400",
    "E-CV-dev-6-1": WHY.format(who="display_name", source="last WHERE display_name = '{name}'"),
    "E-CMDB-dev-1-1": "SELECT count(*) FROM ci WHERE status = 'active' AND backup_required",
    "E-CMDB-dev-1-2": "SELECT count(*) FROM applications WHERE status = 'active'",
    "E-CMDB-dev-2-1": "SELECT status FROM ci WHERE fqdn = '{name}.example.org'",
    "E-CMDB-dev-2-2": "SELECT os FROM ci WHERE ci_id = '{name}'",
    "E-CMDB-dev-3-1": COMPARE.replace("{only}", OF_APPLICATION),
    "E-CMDB-dev-4-1": MOST.format(
        what="name FROM applications JOIN application_items USING (app_id) WHERE status = 'active'",
        by="count(*)",
    ),
    "E-CMDB-dev-4-2": MOST.format(what="os FROM ci WHERE status = 'active'", by="count(*)"),
    "E-CMDB-dev-5-1": "SELECT DISTINCT name FROM needs WHERE state IN ('old', 'none')",
    "E-CMDB-dev-5-2": "SELECT bool_and(state = 'good') FROM needs WHERE name = '{name}'",
    "E-CMDB-dev-6-1": WHY.format(
        who="ci_id",
        source="needs JOIN last USING (client_id) WHERE name = '{name}' AND state <> 'good'",
    ),
}
for first, second in (
    ("E-CV-dev-6-1", "E-CV-dev-6-2"),
    ("E-CMDB-dev-3-1", "E-CMDB-dev-3-2"),
    ("E-CMDB-dev-6-1", "E-CMDB-dev-6-2"),
):
    SQL[second] = SQL[first]


def tables(shape: Shape, folder: Path) -> duckdb.DuckDBPyConnection:
    made, db = make(shape), duckdb.connect()
    for view, (source, table) in VIEWS.items():
        path = folder / f"{view}.json"
        path.write_text("\n".join(json.dumps(row) for row in made[source][table]), "utf-8")
        db.execute(f"CREATE TABLE {view} AS FROM read_json('{path}', format = 'nd')")
    db.execute(STATES.format(end=int(shape.end.timestamp())))
    return db


@pytest.fixture(scope="module")
def con(tmp_path_factory: pytest.TempPathFactory) -> duckdb.DuckDBPyConnection:
    return tables(Shape(), tmp_path_factory.mktemp("tables"))


def names(question: Question) -> dict[str, str]:
    """What the text of the question itself gives to a reader."""
    text = question.text.removeprefix("It is 2026-01-05 00:00 UTC. ")
    name = re.search(r"application-\d{4}|CI\d{6}|(?:app|db|file|web|new|renamed)-\d{5}", text)
    times = [*re.findall(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", text), "", ""]
    return {"name": name[0] if name else "", "time": times[0], "second": times[1]}


def replied(question: Question, rows: list[tuple[Any, ...]]) -> Reply:
    want = question.expected.reply
    if want.ids is not None:
        return Reply(ids=[row[0] for row in rows])
    assert len(rows) == 1
    if want.cause is not None:
        entity, event, time = rows[0]
        return Reply.model_validate({"cause": {"entity": entity, "event": event, "time_utc": time}})
    kind = next(f for f in ("number", "category", "yes") if want.has(f))
    return Reply(unit=want.unit, **{kind: rows[0][0]})


@pytest.mark.parametrize("question", SQL)
def test_sql_gives_the_same_answer(question: str, con: duckdb.DuckDBPyConnection) -> None:
    asked = QUESTIONS[question]
    end = int(Shape().end.timestamp())
    days = {"end": end, "week": end - 7 * 86400, "before": end - 14 * 86400, "only": ""}
    rows = con.execute(SQL[question].format(**days, **names(asked))).fetchall()
    assert grade(asked, replied(asked, rows)), rows


def test_only_questions_without_an_answer_have_no_sql() -> None:
    assert {i for i, q in QUESTIONS.items() if not q.expected.reply.cannot} == set(SQL)


@pytest.mark.parametrize("source", SETS)
def test_the_set_keeps_the_rules(source: str) -> None:
    assert check_set(SETS[source], load(), test=False) == []
    assert [q.type for q in SETS[source]].count(8) == 1


def test_no_answer_is_always_the_same() -> None:
    """Or a model that guesses would look good."""
    for questions in SETS.values():
        events = {q.expected.reply.cause.event for q in questions if q.expected.reply.cause}
        assert events == {"failing", "stopped"}
        compared = [q.expected.reply.category for q in questions if q.type == 3]
        assert len(set(compared)) == 2
        assert all(q.expected.reply.ids != [] for q in questions)


def test_the_same_shape_gives_the_same_questions() -> None:
    assert development() == SETS
    assert development(Shape(seed=2)) != SETS
