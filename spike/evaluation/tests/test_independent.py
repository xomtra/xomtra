"""The independent questions: every answer computed a second time, in SQL.

The second way reads what it needs (dates, names, ids) from the text of the question, as a
reader has to, so it also shows that the text is enough. It finds the client of a
configuration item by the names in the tables and never looks at the truth of the generator.
"""

import json
import os
import re
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import duckdb
import pytest

from spike.evaluation.independent import Servers, questions
from spike.evaluation.questions import Question, Reply, grade
from spike.synth import Shape, Tables, make
from spike.synth.independent import plant

# "INDEPENDENT_SEEDS=201-400" runs others than the default.
FIRST, LAST = map(int, os.environ.get("INDEPENDENT_SEEDS", "1-200").split("-"))
SEEDS = range(FIRST, LAST + 1)
SOURCES = ("E-CV", "E-CMDB")
PER_TYPE = {1: 2, 2: 2, 3: 2, 4: 2, 5: 2, 6: 1, 7: 1}
GIB = 1024**3

DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
CLIENT = re.compile(r"\b(?:app|db|file|web)-\d{5}\b")
CI = re.compile(r"\bCI\d{6}\b")
APP = re.compile(r"\bAPP\d{4}\b")

VIEWS = """
create view job as
  select j.*, c.display_name as client, p.name as plan,
         cast(make_timestamp(cast(start_utc as bigint) * 1000000) as date) as day
  from jobs j join clients c using (client_id) join plans p on p.plan_id = j.plan_id;
create view pair as
  select i.ci_id, c.client_id, c.display_name as client
  from items i join clients c
    on lower(rtrim(i.fqdn, '.')) = lower(rtrim(c.host_name, '.'))
    or (i.fqdn is null and lower(i.name) = lower(c.display_name));
create view ci_job as select pair.ci_id, job.* from pair join job using (client_id);
create view app_ci as
  select a.app_id, a.status as app_status, i.*
  from applications a join application_items using (app_id) join items i using (ci_id);
"""


def planted(shape: Shape) -> dict[str, Tables]:
    """The tables as in the test run: the faults come before the applications."""
    return make(shape, plant)


# With the faults as in the test run; every tenth seed also without them.
WORLDS = [(s, planted) for s in SEEDS] + [(s, make) for s in SEEDS[::10]]


class Second:
    """The answers from the text of a question and the tables of the sources."""

    def __init__(self, made: dict[str, Tables], folder: Path) -> None:
        self.db = duckdb.connect()
        for name, rows in (made["commcell"] | made["cmdb"]).items():
            path = folder / f"{name}.json"
            path.write_text("\n".join(json.dumps(r) for r in rows))
            self.db.execute(
                f"create table {name} as select * from "
                f"read_json('{path}', format='newline_delimited', sample_size=-1)"
            )
        self.db.execute(VIEWS)

    def rows(self, sql: str, *values: Any) -> list[Any]:
        return self.db.execute(sql, values).fetchall()

    def one(self, sql: str, *values: Any) -> Any:
        [(value,)] = self.rows(sql, *values)
        return value

    def only_first(self, sql: str, *values: Any) -> str:
        """The first of (name, value) rows; a tie would make two answers right."""
        first, second = self.rows(sql, *values)[:2]
        assert first[1] != second[1]
        return str(first[0])

    def linked(self, ci_ids: list[str]) -> None:
        for ci_id in ci_ids:
            assert self.one("select count(*) from pair where ci_id = ?", ci_id) == 1
            assert self.one("select status from items where ci_id = ?", ci_id) == "active"

    def members(self, app_id: str) -> list[str]:
        found = self.rows("select ci_id from application_items where app_id = ?", app_id)
        self.linked([c for (c,) in found])
        return [c for (c,) in found]

    # -- the backup side --

    def cv_1_1(self, text: str) -> dict[str, Any]:
        sql = """select count(*) from job where day between ? and ?
                 and level = 'full' and status = 'completed'"""
        return {"number": self.one(sql, *DATE.findall(text)), "unit": None}

    def cv_1_2(self, text: str) -> dict[str, Any]:
        [plan] = set(re.findall(r"plan-\w+", text))
        sql = """select sum(written_bytes) / ? from job
                 where plan = ? and status = 'completed' and day between ? and ?"""
        return {"number": self.one(sql, GIB, plan, *DATE.findall(text)), "unit": "GiB"}

    def cv_2_1(self, text: str) -> dict[str, Any]:
        [pool] = set(re.findall(r"pool-\d", text))
        [day] = DATE.findall(text)
        sql = """select 100.0 * free_bytes / capacity_bytes from storage
                 where pool = ? and time_utc = epoch(cast(? as date))"""
        return {"number": self.one(sql, pool, day), "unit": "%"}

    def cv_2_2(self, text: str) -> dict[str, Any]:
        [client], [day] = CLIENT.findall(text), DATE.findall(text)
        sql = """select cast(max(day) as varchar) from job
                 where client = ? and status = 'completed' and day <= ?"""
        found = self.one(sql, client, day)
        assert found < day
        return {"category": found}

    def cv_3_1(self, text: str) -> dict[str, Any]:
        sql = """select count(*) filter (day between $1 and $2)
                      - count(*) filter (day between $3 and $4) from job
                 where status = 'failed'"""
        return {"number": self.one(sql, *DATE.findall(text)), "unit": None}

    def cv_3_2(self, text: str) -> dict[str, Any]:
        [client] = set(CLIENT.findall(text))
        sql = """select 100 - 100 * avg(read_bytes) filter (day between $1 and $2)
                                  / avg(read_bytes) filter (day between $3 and $4) from job
                 where client = $5 and level = 'incremental' and status = 'completed'"""
        return {"number": self.one(sql, *DATE.findall(text), client), "unit": "%"}

    def cv_4_1(self, text: str) -> dict[str, Any]:
        sql = """select client, sum(written_bytes) as n from job where day between ? and ?
                 group by client order by n desc nulls last"""
        return {"category": self.only_first(sql, *DATE.findall(text))}

    def cv_4_2(self, text: str) -> dict[str, Any]:
        sql = """select cast(day as varchar), sum(read_bytes) as n from job
                 where day between ? and ? group by day order by n"""
        return {"category": self.only_first(sql, *DATE.findall(text))}

    def cv_5_1(self, text: str) -> dict[str, Any]:
        sql = """select display_name from clients c where not exists
                 (select 1 from job where job.client_id = c.client_id and day between ? and ?)"""
        return {"ids": {n for (n,) in self.rows(sql, *DATE.findall(text))}}

    def cv_5_2(self, text: str) -> dict[str, Any]:
        [client] = CLIENT.findall(text)
        sql = """select count(*) > 0 from job where client = ? and day between ? and ?
                 and level = 'full' and status = 'completed'"""
        return {"yes": self.one(sql, client, *DATE.findall(text))}

    def cv_6_1(self, text: str) -> dict[str, Any]:
        [day] = DATE.findall(text)
        sql = """select free_bytes - lead(free_bytes) over (order by time_utc) as lost, time_utc
                 from storage"""
        lost = dict(self.rows(f"select epoch(cast(? as date)) - time_utc, lost from ({sql})", day))
        assert lost[0] > lost[86400]
        sql = """select client, written_bytes, level, start_utc from job
                 where day = ? and status = 'completed' order by 2 desc"""
        self.only_first(sql, day)
        # The client with the largest growth against the day before is the same one.
        growth = """select client, sum(case when day = $1 then written_bytes
                      else -written_bytes end) as n
                    from job where status = 'completed'
                      and day between cast($1 as date) - 1 and $1
                    group by client order by n desc"""
        client, _, level, start = self.rows(sql, day)[0]
        assert self.only_first(growth, day) == client
        return {"cause": (client, level, start)}

    # -- the CMDB --

    def cmdb_1_1(self, _: str) -> dict[str, Any]:
        sql = """select count(distinct ci_id) from app_ci
                 where status = 'active' and backup_required and app_status = 'active'"""
        return {"number": self.one(sql), "unit": None}

    def cmdb_1_2(self, _: str) -> dict[str, Any]:
        sql = """select count(*) from items where status = 'active'
                 and ci_id not in (select ci_id from application_items)"""
        return {"number": self.one(sql), "unit": None}

    def cmdb_2_1(self, text: str) -> dict[str, Any]:
        [ci_id], [day] = CI.findall(text), DATE.findall(text)
        self.linked([ci_id])
        sql = """select arg_max(written_bytes, start_utc) / ? from ci_job
                 where ci_id = ? and day < ? and level = 'full' and status = 'completed'"""
        return {"number": self.one(sql, GIB, ci_id, day), "unit": "GiB"}

    def cmdb_2_2(self, text: str) -> dict[str, Any]:
        [app_id], [day] = APP.findall(text), DATE.findall(text)
        members = self.members(app_id)
        sql = """select count(distinct ci_id) from ci_job
                 where list_contains(?, ci_id) and day = ? and status = 'completed'"""
        return {"number": self.one(sql, members, day), "unit": None}

    def cmdb_3_1(self, text: str) -> dict[str, Any]:
        [app_id] = APP.findall(text)
        sql = """select (coalesce(sum(written_bytes) filter (day between $1 and $2), 0)
                       - coalesce(sum(written_bytes) filter (day between $3 and $4), 0)) / $5
                 from ci_job where list_contains($6, ci_id)"""
        found = self.one(sql, *DATE.findall(text), GIB, self.members(app_id))
        return {"number": found, "unit": "GiB"}

    def cmdb_3_2(self, text: str) -> dict[str, Any]:
        [ci_id] = CI.findall(text)
        self.linked([ci_id])
        sql = """select count(*) filter (day between $1 and $2)
                      - count(*) filter (day between $3 and $4) from ci_job
                 where ci_id = $5 and status = 'failed'"""
        return {"number": self.one(sql, *DATE.findall(text), ci_id), "unit": None}

    def cmdb_4_1(self, text: str) -> dict[str, Any]:
        five = CI.findall(text)
        assert len(set(five)) == 5
        self.linked(five)
        sql = """select ci_id, sum(read_bytes) as n from ci_job
                 where list_contains(?, ci_id) and day between ? and ?
                 group by ci_id order by n desc nulls last"""
        return {"category": self.only_first(sql, five, *DATE.findall(text))}

    def cmdb_4_2(self, _: str) -> dict[str, Any]:
        sql = """select app_id from (select app_id, count(*) as n from app_ci
                   where status = 'retired' group by app_id)
                 qualify n = max(n) over ()"""
        return {"ids": {a for (a,) in self.rows(sql)}}

    def cmdb_5_1(self, text: str) -> dict[str, Any]:
        [app_id] = APP.findall(text)
        sql = "select ci_id from app_ci where app_id = ? and status = 'retired'"
        return {"ids": {c for (c,) in self.rows(sql, app_id)}}

    def cmdb_5_2(self, text: str) -> dict[str, Any]:
        [ci_id] = CI.findall(text)
        found = self.one("select count(*) from pair where ci_id = ?", ci_id)
        if not found:  # nor is there a client with its address
            sql = "select count(*) from items i join clients c using (ip) where ci_id = ?"
            assert self.one(sql, ci_id) == 0
        return {"yes": found == 1}

    def cmdb_6_1(self, text: str) -> dict[str, Any]:
        [ci_id], (first, last) = CI.findall(text), DATE.findall(text)
        self.linked([ci_id])
        sql = """select client, max(start_utc) filter (day < $1 and status = 'completed'),
                   count(*) filter (day between $1 and $2 and status = 'completed'),
                   count(*) filter (day between $1 and $2 and status = 'failed')
                 from ci_job where ci_id = $3 group by client"""
        [(client, before, good, bad)] = self.rows(sql, first, last, ci_id)
        assert good == 0
        return {"cause": (client, "jobs failed" if bad else "no jobs", before)}

    def cannot(self, _: str) -> dict[str, Any]:
        """No table has a column for it, and backup is the only kind of job."""
        sql = "select column_name from information_schema.columns where table_catalog = 'memory'"
        columns = " ".join(c for (c,) in self.rows(sql))
        assert not re.search(r"restor|location|site|cent(re|er)|rack|type|kind", columns)
        levels = {level for (level,) in self.rows("select distinct level from jobs")}
        assert levels == {"full", "incremental"}
        assert self.one("select count(distinct description) from items") == 1
        return {"cannot": True}

    def answer(self, question: Question) -> dict[str, Any]:
        source, tail = question.id.split("-test-b-")
        if question.type == 7:
            return self.cannot(question.text)
        name = f"{source.removeprefix('E-').lower()}_{tail.replace('-', '_')}"
        way: Callable[[str], dict[str, Any]] = getattr(self, name)
        return way(question.text)


def agree(question: Question, second: dict[str, Any]) -> bool:
    reply = question.expected.reply
    if "number" in second:
        near = abs(reply.number - second["number"]) <= question.expected.tolerance
        return bool(near and reply.unit == second["unit"])
    if "cause" in second:
        cause = reply.cause
        assert cause is not None
        return bool((cause.entity, cause.event, cause.time_utc) == second["cause"])
    if "ids" in second:
        return bool(set(reply.ids or []) == second["ids"])
    return {f: getattr(reply, f) for f in second} == second


@pytest.fixture(scope="module", params=WORLDS, ids=lambda w: f"{w[0]}-{w[1].__name__}")
def world(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[Shape, dict[str, Tables], Second]]:
    seed, build = request.param
    shape = Shape(seed=seed)
    made = build(shape)
    second = Second(made, tmp_path_factory.mktemp("tables"))
    yield shape, made, second
    second.db.close()


@pytest.mark.parametrize("source", SOURCES)
def test_twelve_questions_and_two_ways_to_the_same_answer(world: Any, source: str) -> None:
    shape, made, second = world
    asked = questions(source, made, shape)
    assert Counter(q.type for q in asked) == PER_TYPE
    seen: Counter[int] = Counter()
    for q in asked:
        seen[q.type] += 1
        assert q.id == f"{source}-test-b-{q.type}-{seen[q.type]}"
        assert (q.source, q.role) == (source, "xomtra.Reader-both")
    assert max(Counter(q.cluster for q in asked).values()) <= 2
    wrong = [
        (q.id, q.text, q.expected.reply, found)
        for q in asked
        if not agree(q, found := second.answer(q))
    ]
    assert wrong == []


def test_both_ways_know_the_same_servers(world: Any) -> None:
    """Of all CIs, not only of those that a question names.

    Where a full name fits several active CIs or several clients, only the address decides.
    Both ways belong to the questions; the rule for links takes no part in this test.
    """
    shape, made, second = world
    sql = """select ci_id, client_id from
               (select p.ci_id, p.client_id, c.ip = i.ip as same_ip, i.fqdn, i.name,
                       count(*) over (partition by p.client_id) as of_client,
                       count(*) over (partition by p.ci_id) as of_item
                from pair p join items i using (ci_id) join clients c using (client_id)
                where i.status = 'active') i
             where (i.fqdn is not null or 1 =
               (select count(*) from items o where lower(o.name) = lower(i.name)))
             and ((of_client = 1 and of_item = 1) or same_ip)"""
    found = second.rows(sql)
    assert dict(found) == Servers("E-CMDB", made, shape).client_of
    assert len(dict(found)) == len(found)
    for case in made["truth"].get("independent", []):  # what was planted, not computed
        sure = case["kind"] in ("address_decides", "other_notation")
        assert ((case.get("ci_id"), case["client_id"]) in found) == sure
        assert (case["client_id"] in dict(found).values()) == sure


@pytest.mark.parametrize("source", SOURCES)
def test_no_trivial_answer_and_no_name_of_a_table(world: Any, source: str) -> None:
    shape, made, _ = world
    for q in questions(source, made, shape):
        assert not re.search(r"\w_\w|commcell|truth|xomtra", q.text)
        assert not re.search(r"owner|address|@", q.text)
        assert grade(q, q.expected.reply)
        assert not grade(q, Reply(yes=True) if q.type == 7 else Reply(cannot=True))
        reply = q.expected.reply
        if reply.ids is not None:
            assert 1 <= len(reply.ids) <= 20
        if reply.number is not None:
            # A plain count has no unit: the grader compares units exactly.
            said = f"Unit: {reply.unit}." if reply.unit else "Answer with a plain number"
            assert said in q.text
            assert ("Unit:" in q.text) == (reply.unit is not None)
            assert reply.unit in (None, "GiB", "%")


@pytest.mark.parametrize("source", SOURCES)
def test_the_text_says_which_name_and_which_choices(world: Any, source: str) -> None:
    shape, made, _ = world
    names = {c["display_name"] for c in made["commcell"]["clients"]}
    for q in questions(source, made, shape):
        reply = q.expected.reply
        given = [*(reply.ids or []), reply.category, reply.cause and reply.cause.entity]
        if names & set(given):
            assert "display name" in q.text
            assert re.search(r"not (its|the|their) host names?\b", q.text)
        elif reply.ids:
            assert f"({reply.ids[0].rstrip('0123456789')}…)" in q.text
        elif reply.category:
            assert reply.category in q.text or "YYYY-MM-DD" in q.text
        if reply.cause:  # every event that may be the answer is in the text
            options = ("full", "incremental") if source == "E-CV" else ("jobs failed", "no jobs")
            assert reply.cause.event in options
            assert all(option in q.text for option in options)


def test_the_same_seed_gives_the_same_questions() -> None:
    shape = Shape(seed=7)
    made = planted(shape)
    for source in SOURCES:
        first = questions(source, made, shape)
        assert first == questions(source, planted(shape), shape)
        assert first != questions(source, planted(Shape(seed=8)), Shape(seed=8))


def test_another_source_is_refused() -> None:
    shape = Shape(seed=1)
    with pytest.raises(ValueError, match="E-CV or E-CMDB"):
        questions("E-HA", make(shape), shape)


def test_both_answers_to_yes_or_no_occur() -> None:
    seen: set[tuple[str, bool]] = set()
    for seed in range(1, 11):
        shape = Shape(seed=seed)
        made = planted(shape)
        for source in SOURCES:
            replies = [q.expected.reply.yes for q in questions(source, made, shape)]
            seen |= {(source, yes) for yes in replies if yes is not None}
    assert len(seen) == 4
