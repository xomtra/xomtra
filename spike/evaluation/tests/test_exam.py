"""The author's part of the test questions: every answer a second way, and any seed."""

import re
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

import duckdb
import pytest

from spike.evaluation import exam
from spike.evaluation.criteria import load
from spike.evaluation.development import development
from spike.evaluation.questions import COUNTED, Question, grade
from spike.evaluation.tests.test_development import (
    MOST,
    OF_APPLICATION,
    WHY,
    names,
    replied,
    tables,
)
from spike.synth import Shape, make

# The seed of a test run is chosen after the freeze, so any has to do. Ten here; the pull
# request says how the first 200 went.
SEEDS = range(1, 11)
TREND = """
SELECT CASE WHEN a > b THEN 'higher' WHEN a < b THEN 'lower' ELSE 'equal' END FROM (
    SELECT count(*) FILTER (WHERE start_utc >= {fortnight}) AS a,
        count(*) FILTER (WHERE start_utc < {fortnight}) AS b
    FROM jobs WHERE status = 'failed' AND start_utc >= {month} {only})
"""
FAILED_JOBS = "FROM jobs JOIN clients USING (client_id) WHERE status = 'failed'"
AT = (
    "WHERE display_name = '{name}' "
    "AND time_bucket(INTERVAL 1 minute, make_timestamp(start_utc * 1000000)) = TIMESTAMP '{time}'"
)
NEEDED = "FROM applications JOIN application_items USING (app_id) JOIN ci USING (ci_id)"
SQL = {
    "E-CV-test-a-1-1": f"SELECT count(*) {FAILED_JOBS} AND start_utc >= {{fortnight}} "
    "AND clients.plan_id = (SELECT plan_id FROM plans WHERE name = '{plan}')",
    "E-CV-test-a-1-2": "SELECT count(*) FROM clients WHERE os = '{os}'",
    "E-CV-test-a-1-3": "SELECT sum(read_bytes) / 1024 ** 3 FROM jobs WHERE start_utc >= {week}",
    "E-CV-test-a-2-1": "SELECT (capacity_bytes - free_bytes) / 1024 ** 3 FROM storage "
    "WHERE time_utc = epoch(TIMESTAMP '{time}')",
    "E-CV-test-a-2-2": f"SELECT written_bytes / 1024 ** 3 FROM jobs JOIN clients "
    f"USING (client_id) {AT} AND level = 'full'",
    "E-CV-test-a-2-3": f"SELECT status FROM jobs JOIN clients USING (client_id) {AT}",
    "E-CV-test-a-3-1": "SELECT CASE WHEN a > b THEN 'higher' WHEN a < b THEN 'lower' "
    "ELSE 'equal' END FROM (SELECT sum(read_bytes) FILTER (WHERE start_utc >= {week}) AS a, "
    "sum(read_bytes) FILTER (WHERE start_utc < {week} AND start_utc >= {fortnight}) AS b "
    "FROM jobs)",
    "E-CV-test-a-3-2": TREND.replace(
        "{only}", "AND plan_id = (SELECT plan_id FROM plans WHERE name = '{plan}')"
    ),
    "E-CV-test-a-3-3": TREND.replace(
        "{only}", "AND client_id = (SELECT client_id FROM clients WHERE display_name = '{name}')"
    ),
    "E-CV-test-a-4-1": MOST.format(
        what="display_name FROM jobs JOIN clients USING (client_id) WHERE start_utc >= {week}",
        by="sum(read_bytes)",
    ),
    "E-CV-test-a-4-2": MOST.format(
        what="strftime(make_timestamp(start_utc * 1000000), '%Y-%m-%d') " + FAILED_JOBS,
        by="count(*)",
    ),
    "E-CV-test-a-4-3": MOST.format(
        what="name FROM clients JOIN plans USING (plan_id)", by="count(*)"
    ),
    "E-CV-test-a-5-1": f"SELECT count(*) > 0 {FAILED_JOBS} AND start_utc >= {{fortnight}} "
    "AND display_name = '{name}'",
    "E-CV-test-a-5-2": f"SELECT display_name {FAILED_JOBS} AND start_utc >= {{week}} "
    "GROUP BY 1 HAVING count(*) >= 3",
    "E-CV-test-a-5-3": "SELECT display_name FROM clients WHERE client_id NOT IN (SELECT client_id "
    "FROM jobs WHERE level = 'full' AND status = 'completed' AND start_utc >= {end} - 8 * 86400)",
    "E-CV-test-a-6-1": WHY.format(who="display_name", source="last WHERE display_name = '{name}'"),
    "E-CMDB-test-a-1-1": "SELECT count(*) FROM ci WHERE status = 'active' AND NOT backup_required",
    "E-CMDB-test-a-1-2": "SELECT count(*) FROM applications WHERE status = 'retired'",
    "E-CMDB-test-a-1-3": "SELECT count(*) FROM ci WHERE status = 'active' AND os = '{os}'",
    "E-CMDB-test-a-2-1": "SELECT status FROM ci WHERE fqdn = '{name}.example.org'",
    "E-CMDB-test-a-2-2": "SELECT os FROM ci WHERE ci_id = '{name}'",
    "E-CMDB-test-a-2-3": "SELECT status FROM applications WHERE name = '{name}'",
    "E-CMDB-test-a-3-1": TREND.replace("{only}", OF_APPLICATION),
    "E-CMDB-test-a-3-3": TREND.replace(
        "{only}",
        "AND client_id IN (SELECT client_id FROM pairs JOIN ci USING (ci_id) "
        "WHERE sure AND os = '{os}')",
    ),
    "E-CMDB-test-a-4-1": MOST.format(
        what="ci_id FROM applications JOIN application_items USING (app_id) "
        "WHERE status = 'active'",
        by="count(*)",
    ),
    "E-CMDB-test-a-4-2": MOST.format(
        what="applications.name FROM applications JOIN application_items USING (app_id) "
        "LEFT JOIN (SELECT * FROM pairs WHERE sure) USING (ci_id) "
        "LEFT JOIN (SELECT * FROM jobs WHERE status = 'failed') USING (client_id) "
        "WHERE applications.status = 'active'",
        by="count(job_id)",
    ),
    "E-CMDB-test-a-4-3": MOST.format(what="os FROM ci WHERE status = 'retired'", by="count(*)"),
    "E-CMDB-test-a-5-1": f"SELECT DISTINCT applications.name {NEEDED} "
    "WHERE applications.status = 'active' AND ci.status = 'retired'",
    "E-CMDB-test-a-5-2": "SELECT bool_and(state = 'good') FROM needs WHERE name = '{name}'",
    "E-CMDB-test-a-5-3": "SELECT ci_id FROM servers WHERE state = 'none'",
    # About an application or a server.
    "E-CMDB-test-a-6-1": WHY.format(
        who="ci_id",
        source="(SELECT DISTINCT ci_id, client_id FROM needs WHERE name = '{name}' "
        "AND state <> 'good' UNION SELECT ci_id, client_id FROM servers WHERE ci_id = '{name}') "
        "JOIN last USING (client_id)",
    ),
}
SQL["E-CMDB-test-a-3-2"] = SQL["E-CMDB-test-a-3-1"]
for number in (2, 3, 4):
    for source in ("E-CV", "E-CMDB"):
        SQL[f"{source}-test-a-6-{number}"] = SQL[f"{source}-test-a-6-1"]


def made_for(seed: int) -> dict[str, Question]:
    shape = Shape(seed)
    made = make(shape)
    return {q.id: q for author in exam.AUTHORS.values() for q in author(made, shape)}


ALL = {seed: made_for(seed) for seed in SEEDS}


@pytest.fixture(scope="module", params=SEEDS)
def seeded(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> tuple[int, duckdb.DuckDBPyConnection]:
    folder: Path = tmp_path_factory.mktemp("tables")
    return request.param, tables(Shape(request.param), folder)


def values(question: Question) -> dict[str, Any]:
    """What the text of the question itself gives to a reader."""
    end = int(Shape().end.timestamp())
    plan = re.search(r"plan-\w+", question.text)
    system = re.search(r"operating system ((?:Linux|Windows Server) [AB](?: \d+)?)", question.text)
    days = {"end": end, "week": end - 7 * 86400, "fortnight": end - 14 * 86400}
    return {
        **names(question),
        **days,
        "month": end - 28 * 86400,
        "plan": plan and plan[0],
        "os": system and system[1],
    }


def test_sql_gives_the_same_answers(seeded: tuple[int, duckdb.DuckDBPyConnection]) -> None:
    seed, con = seeded
    questions = ALL[seed]
    assert {i for i, q in questions.items() if not q.expected.reply.cannot} == set(SQL)
    wrong = {}
    for name, sql in SQL.items():
        asked = questions[name]
        rows = con.execute(sql.format(**values(asked))).fetchall()
        if not grade(asked, replied(asked, rows)):
            wrong[name] = (asked.text, asked.expected.reply, rows)
    assert wrong == {}


@pytest.mark.parametrize("seed", SEEDS)
def test_any_seed_gives_a_whole_part(seed: int) -> None:
    for source in exam.AUTHORS:
        questions = [q for q in ALL[seed].values() if q.source == source]
        assert exam.wrong_part(questions, exam.AUTHOR) == []
        assert len({q.text for q in questions}) == len(questions) == 24
        assert [q.type for q in questions].count(8) == 1


def test_both_parts_are_the_set_of_the_decision() -> None:
    criteria = load()
    for source in exam.AUTHORS:
        rule = criteria.sets[source]
        assert sum(exam.AUTHOR.values()) + sum(exam.INDEPENDENT.values()) == rule.questions
    assert sum(exam.INDEPENDENT.values()) == 12
    assert set(exam.AUTHOR) == set(exam.INDEPENDENT) == set(COUNTED)
    for kind in COUNTED:
        whole = exam.AUTHOR[kind] + exam.INDEPENDENT[kind]
        assert whole >= criteria.question_types.test_minimum
    assert criteria.questions_per_client == 2 * exam.PER_CLUSTER


def test_another_seed_gives_other_answers() -> None:
    """Or a model that guesses would look good. By question, over the seeds."""
    for name in SQL:
        if name in {"E-CMDB-test-a-1-1", "E-CMDB-test-a-1-2"}:  # the shape alone says these
            continue
        assert len({ALL[s][name].expected.model_dump_json() for s in SEEDS}) > 1, name
    for source in exam.AUTHORS:
        for seed in SEEDS:
            events = Counter(
                q.expected.reply.cause.event
                for q in ALL[seed].values()
                if q.source == source and q.expected.reply.cause
            )
            assert events == {"failing": 2, "stopped": 2}


def test_the_same_seed_gives_the_same_questions() -> None:
    assert made_for(1) == ALL[1]


def other_part(source: str) -> list[Question]:
    """Stands for the 12 questions of the other session: what matters is their form."""
    left = Counter(exam.INDEPENDENT)
    found = []
    for q in ALL[2].values():
        if q.source == source and left[q.type]:
            left[q.type] -= 1
            new = {
                "id": q.id.replace("-test-a-", "-test-b-"),
                "cluster": f"b-{q.cluster}",
                "text": f"Please say: {q.text}",
            }
            found.append(q.model_copy(update=new))
    return found


@pytest.mark.parametrize("source", exam.AUTHORS)
def test_the_whole_set(source: str) -> None:
    own, other = [q for q in ALL[1].values() if q.source == source], other_part(source)
    assert exam.assemble(own, other, load()) == own + other


def test_both_parts_may_ask_about_the_same() -> None:
    own, other = [q for q in ALL[1].values() if q.source == "E-CV"], other_part("E-CV")
    twice = next(c for c, n in Counter(q.cluster for q in own).items() if n == 2)
    other[0:2] = [q.model_copy(update={"cluster": twice}) for q in other[0:2]]
    assert len(exam.assemble(own, other, load())) == 36


@pytest.mark.parametrize(
    ("change", "says"),
    [
        (lambda own, other: (own, []), "independent: type 1: 0, not 2"),
        (lambda own, other: (own, other[1:]), "independent: type 1: 1, not 2"),
        (lambda own, other: (own, [*other, other[0]]), "used 2 times"),
        (lambda own, other: (own[1:], other), "author: type 1: 2, not 3"),
        (lambda own, other: (own, own[:12]), "is not E-CV-test-b-"),
        (lambda own, other: (other, own), "is not E-CV-test-a-"),
        (
            lambda own, other: (
                own,
                [q.model_copy(update={"id": f"E-CV-test-b-8-{n}"}) for n, q in enumerate(other, 1)],
            ),
            "the id E-CV-test-b-8-1 is not E-CV-test-b-1-",
        ),
        (
            lambda own, other: (
                own,
                [
                    q.model_copy(update={"text": f" {own[0].text.upper()}"}) if q == other[0] else q
                    for q in other
                ],
            ),
            "asked 2 times",
        ),
        (
            lambda own, other: (own, [q.model_copy(update={"cluster": "x"}) for q in other]),
            "independent: x: 12 questions, at most 2",
        ),
        (
            lambda own, other: (own, [q.model_copy(update={"source": "E-CMDB"}) for q in other]),
            "one source for a set",
        ),
    ],
)
def test_a_part_that_breaks_the_rules(change: Any, says: str) -> None:
    own = [q for q in ALL[1].values() if q.source == "E-CV"]
    own, other = change(own, other_part("E-CV"))
    with pytest.raises(ValueError, match=says):
        exam.assemble(own, other, load())


def test_the_composition_follows_the_criteria() -> None:
    criteria = load()
    more = criteria.sets | {"E-CV": criteria.sets["E-CV"].model_copy(update={"questions": 40})}
    own = [q for q in ALL[1].values() if q.source == "E-CV"]
    with pytest.raises(ValueError, match="35 questions of types 1 to 7, not 40"):
        exam.assemble(own, other_part("E-CV"), criteria.model_copy(update={"sets": more}))


def test_a_smaller_shape_is_not_promised() -> None:
    """It may have too few faults to ask about; then there is an error, never a smaller set."""
    shape = replace(Shape(), clients=40)
    with pytest.raises((IndexError, ValueError)):
        exam.cmdb_questions(make(shape), shape)


# What a set of an answer holds, and the words of the question that say so.
SAYS = {
    r"(app|db|file|web|new|renamed)-\d{5}": "display_name",
    r"application-\d{4}": "not with the app_id",
    r"plan-\w+": "not with the plan_id",
    r"CI\d{6}": "(ci_id)",
    r"\d{4}-\d{2}-\d{2}": "YYYY-MM-DD",
    r"(Linux|Windows Server) .+": "Which operating system",
}


@pytest.mark.parametrize("seed", SEEDS)
def test_a_question_says_what_to_answer_with(seed: int) -> None:
    """N428-1 and 2: a right answer under another name of the same thing would count as wrong."""
    known = [q for questions in development().values() for q in questions]
    for question in (*known, *ALL[seed].values()):
        reply = question.expected.reply
        for one in reply.ids or ():
            said = [words for name, words in SAYS.items() if re.fullmatch(name, one)]
            assert len(said) == 1, one
            assert said[0] in question.text, question.text
        if reply.category is not None:
            assert reply.category in question.text, question.text
