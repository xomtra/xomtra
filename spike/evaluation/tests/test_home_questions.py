"""Every answer a second way: with SQL through the server, as the branch with raw data sees it."""

import re
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any

import duckdb
import pytest
from fastmcp import Client

from spike.evaluation.budget import Ledger
from spike.evaluation.criteria import load
from spike.evaluation.harness import Branch, RunInvalid, branches
from spike.evaluation.home import fingerprint, household, lake
from spike.evaluation.home_questions import home_questions
from spike.evaluation.questions import Question, Reply, check_set, grade
from spike.evaluation.runner import Setup, run
from spike.evaluation.tests.test_harness import ledger, server  # noqa: F401
from spike.evaluation.tests.test_runner import Oracle
from xomtra_mcp.data import KNOWN_VIEWS, DataAccess

HOME = household()
SET = home_questions(HOME)
QUESTIONS = {q.id.removeprefix("E-HA-dev-"): q for q in SET}
OF = "FROM statistics WHERE statistic_id = '{name}' AND period_start"
COUNTED = """(SELECT max(sum) FROM statistics WHERE statistic_id = '{name}'
    AND period_start < TIMESTAMPTZ '{%s}')"""
LEVELS = """WITH days AS (
    SELECT statistic_id, date_trunc('day', period_start) AS day, avg(mean) AS level
    FROM statistics WHERE statistic_id LIKE '%{like}' GROUP BY ALL
), jumps AS (
    SELECT statistic_id, day,
        avg(level) OVER (PARTITION BY statistic_id ORDER BY day
            ROWS BETWEEN CURRENT ROW AND 6 FOLLOWING)
        - avg(level) OVER (PARTITION BY statistic_id ORDER BY day
            ROWS BETWEEN 7 PRECEDING AND 1 PRECEDING) AS jump
    FROM days
)"""
SQL = {
    "1-1": f"SELECT count(*) {OF}::DATE = DATE '{{day}}' AND mean > {{limit}}",
    "1-2": f"SELECT {COUNTED % 'second'} - {COUNTED % 'first'}",
    "2-1": f"SELECT mean {OF} = TIMESTAMPTZ '{{first}}'",
    "2-2": "SELECT state FROM states WHERE entity_id = '{name}' "
    "AND last_changed <= TIMESTAMPTZ '{first}' ORDER BY last_changed DESC LIMIT 1",
    "3-1": "SELECT if(avg(mean) FILTER (WHERE period_start >= TIMESTAMPTZ '{first}') > "
    "avg(mean) FILTER (WHERE period_start < TIMESTAMPTZ '{first}'), 'higher', 'lower') "
    f"{OF} >= TIMESTAMPTZ '{{first}}' - INTERVAL 7 DAY AND period_start < TIMESTAMPTZ '{{second}}'",
    "3-2": f"SELECT if(2 * {COUNTED % 'second'} > {COUNTED % 'first'} + {COUNTED % 'after'}, "
    "'higher', 'lower')",
    "4-1": f"SELECT strftime(period_start::DATE, '%Y-%m-%d') {OF} >= TIMESTAMPTZ '2025-02-01' "
    "AND period_start < TIMESTAMPTZ '2025-03-01' GROUP BY 1 ORDER BY avg(mean) DESC LIMIT 1",
    "4-2": "SELECT statistic_id FROM statistics WHERE statistic_id LIKE '%_temperature' "
    "AND statistic_id <> 'sensor.outdoor_temperature' AND period_start >= TIMESTAMPTZ '{first}' "
    "AND period_start < TIMESTAMPTZ '{second}' GROUP BY 1 ORDER BY avg(mean) DESC LIMIT 1",
    "5-1": f"SELECT min(mean) < {{limit}} {OF} >= TIMESTAMPTZ '2025-02-01' "
    "AND period_start < TIMESTAMPTZ '2025-03-01'",
    "5-2": "SELECT avg(mean) FILTER (WHERE period_start >= TIMESTAMPTZ '2025-03-01') > "
    "1.2 * avg(mean) FILTER (WHERE period_start < TIMESTAMPTZ '2025-02-01') "
    "FROM statistics WHERE statistic_id = '{name}'",
    "6-1": LEVELS + "SELECT statistic_id, if(jump > 0, 'rise', 'fall'), epoch(day)::BIGINT "
    "FROM jumps WHERE month(day) = 2 ORDER BY abs(jump) DESC LIMIT 1",
    "6-2": "SELECT statistic_id, 'zero', epoch(min(period_start))::BIGINT FROM statistics "
    "WHERE statistic_id LIKE '%_humidity' AND mean = 0 "
    "AND period_start >= TIMESTAMPTZ '{first}' GROUP BY 1",
}


@pytest.fixture(scope="module")
def con() -> Iterator[duckdb.DuckDBPyConnection]:
    con = lake(HOME)
    yield con
    con.close()


@pytest.fixture(scope="module")
def access(con: duckdb.DuckDBPyConnection) -> DataAccess:
    return DataAccess(con)


@pytest.fixture
async def raw(access: DataAccess) -> AsyncIterator[Client[Any]]:
    async with Client(server(access, "evaluation.A0")) as client:
        yield client


def filled(question: Question) -> str:
    """The query with what the text of the question gives to a reader."""
    text = question.text
    names = re.findall(r"(?:sensor|light|person)\.\w+", text)
    times = [f"{t}+00" for t in re.findall(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", text)]
    values = {
        "name": names[0] if names else "",
        "like": "_co2",
        "day": (re.findall(r"of (\d{4}-\d{2}-\d{2}) ", text) or [""])[0],
        "limit": (re.findall(r"(?:above|below) (-?\d+)", text) or [""])[0],
        "first": times[0] if times else "",
        "second": times[1] if len(times) > 1 else "",
        "after": "2025-03-03 00:00+00",
    }
    query = SQL[question.id.removeprefix("E-HA-dev-")]
    for key, value in values.items():
        query = query.replace("{" + key + "}", value)
    return query


@pytest.mark.parametrize("name", SQL)
async def test_sql_gives_the_same_answer(name: str, raw: Client[Any]) -> None:
    question = QUESTIONS[name]
    want = question.expected.reply
    result = await raw.call_tool("query_sql", {"sql": filled(question)})
    assert result.structured_content is not None
    (row,) = (list(r.values()) for r in result.structured_content["rows"])
    if want.cause is not None:
        cause = {"entity": row[0], "event": row[1], "time_utc": row[2]}
        reply = Reply.model_validate({"cause": cause})
    elif want.ids is not None:
        reply = Reply(ids=row)
    else:
        kind = next(f for f in ("number", "category", "yes") if want.has(f))
        reply = Reply(unit=want.unit, **{kind: row[0]})
    assert grade(question, reply), row


def test_the_set_keeps_the_rules() -> None:
    assert check_set(SET, load(), test=False) == []
    assert [q.type for q in SET].count(8) == 1
    cannot = {n for n, q in QUESTIONS.items() if q.expected.reply.cannot}
    assert set(QUESTIONS) == cannot | set(SQL)
    answers = {n: q.expected.reply for n, q in QUESTIONS.items()}
    assert answers["3-1"].category != answers["3-2"].category
    assert answers["5-1"].yes != answers["5-2"].yes


async def test_the_findings_help_with_what_was_inserted(access: DataAccess) -> None:
    """Or the pilot could not see a difference between the branches."""
    async with Client(server(access, "evaluation.A2")) as client:
        for number, kind in (("6-1", "change_point"), ("6-2", "anomaly")):
            question = QUESTIONS[number]
            cause = question.expected.reply.cause
            assert cause is not None
            found = await client.call_tool("get_findings", {"finding_type": kind})
            assert found.structured_content is not None
            rows = [
                f for f in found.structured_content["findings"] if f["entity_id"] == cause.entity
            ]
            assert len(rows) == 1
            began = datetime.fromisoformat(rows[0]["period_start"]).astimezone(UTC).timestamp()
            assert abs(began - cause.time_utc) <= question.expected.tolerance_seconds


async def test_nobody_sees_the_person(raw: Client[Any]) -> None:
    sql = "SELECT count(*) AS n FROM states WHERE entity_id = 'person.resident'"
    result = await raw.call_tool("query_sql", {"sql": sql})
    assert result.structured_content is not None
    assert result.structured_content["rows"] == [{"n": 0}]


async def test_a_run_over_the_home(
    con: duckdb.DuckDBPyConnection,
    access: DataAccess,
    ledger: Ledger,  # noqa: F811
) -> None:
    """The three branches of the pilot, against the server with real findings."""
    names = ("A0", "A2", "A3")
    clients = {n: Client(server(access, f"evaluation.{n}")) for n in names}
    async with clients["A0"], clients["A2"], clients["A3"]:
        opened = {n: await Branch.open(c, branches()[n], KNOWN_VIEWS) for n, c in clients.items()}
        instance = {"version": "1", "data": fingerprint(con), "policy": "p"}
        setup = Setup(SET, opened, KNOWN_VIEWS, lambda: instance, "abc", seed=1)
        record = await run(setup, Oracle(SET), load(), ledger, 0.001)
        # One row that the generator did not make, and nothing is asked.
        con.execute("BEGIN")
        con.execute("INSERT INTO lake.silver.entities (entity_id) VALUES ('sensor.real')")
        instance["data"] = fingerprint(con)
        con.execute("ROLLBACK")
        model = Oracle(SET)
        with pytest.raises(RunInvalid, match="not those of the generator"):
            await run(setup, model, load(), ledger, 0.001)
        assert model.asked == []
    assert record["valid"] is True
    assert record["planned"] == 3 * len(SET)
    assert record["results"]["A2-A0"]["cluster_posterior"]["estimate"] == 0
