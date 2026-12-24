"""The synthetic backup server and CMDB, asked through the real server of the spike."""

import tempfile
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client, FastMCP

from spike.evaluation import backups
from spike.evaluation.budget import Ledger
from spike.evaluation.criteria import load
from spike.evaluation.development import ROLE
from spike.evaluation.harness import Branch, FakeModel, RunInvalid, ask
from spike.evaluation.home import Place, fingerprint
from spike.evaluation.questions import Reply, grade
from spike.evaluation.runner import SOURCES, Setup, run
from spike.evaluation.tests.test_harness import ledger, say, use  # noqa: F401
from spike.evaluation.tests.test_pilot import Command, Fake, start  # noqa: F401
from spike.evaluation.tests.test_runner import Oracle
from spike.server.server import POLICY
from xomtra_mcp.policy import Policy

END = int(backups.SHAPE.end.timestamp())
WEEK = 7 * 86400
VIEWS = {
    *("commvault_clients", "commvault_plans", "commvault_jobs", "commvault_storage"),
    *("cmdb_ci", "cmdb_applications", "cmdb_application_items"),
}
YES = [say('{"yes": true}')]
FAILED = f"status = 'failed' AND start_utc >= {END - WEEK}"
JOBS = "FROM commvault_jobs JOIN commvault_clients USING (client_id)"
RANKED = "SELECT display_name FROM (SELECT display_name, rank() OVER (ORDER BY {} DESC) AS r"
GIB = 1024**3
# One question, the field of its answer and a query of our own, not the code of the generator.
SOLVED = {
    "E-CV-dev-1-1": ("number", f"SELECT count(*) FROM commvault_jobs WHERE {FAILED}"),
    "E-CV-dev-1-2": (
        "number",
        f"SELECT sum(written_bytes) / {GIB} FROM commvault_jobs WHERE start_utc >= {END - WEEK}",
    ),
    "E-CV-dev-4-1": (
        "ids",
        f"{RANKED.format('count(*)')} {JOBS} WHERE status = 'failed' GROUP BY ALL) WHERE r = 1",
    ),
    "E-CV-dev-4-2": (
        "ids",
        f"{RANKED.format('coalesce(sum(written_bytes), 0)')} {JOBS} GROUP BY ALL) WHERE r = 1",
    ),
    "E-CV-dev-5-2": (
        "ids",
        f"SELECT display_name {JOBS} GROUP BY ALL HAVING "
        f"max(start_utc) FILTER (WHERE status = 'completed') < {END - 5 * 86400}",
    ),
    "E-CMDB-dev-1-1": (
        "number",
        "SELECT count(*) FROM cmdb_ci WHERE status = 'active' AND backup_required",
    ),
    "E-CMDB-dev-1-2": (
        "number",
        "SELECT count(*) FROM cmdb_applications WHERE status = 'active'",
    ),
    "E-CMDB-dev-4-1": (
        "ids",
        "SELECT name FROM (SELECT name, rank() OVER (ORDER BY count(*) DESC) AS r "
        "FROM cmdb_applications JOIN cmdb_application_items USING (app_id) "
        "WHERE status = 'active' GROUP BY app_id, name) WHERE r = 1",
    ),
}


@pytest.fixture(scope="module")
def place() -> Iterator[Place]:
    with SOURCES["E-CMDB"].place(["A3"]) as made:
        yield made


@asynccontextmanager
async def opened(place: Place) -> AsyncIterator[Branch]:
    async with Client(place.servers["A3"]) as client:
        yield await Branch.open(client, place.grants["A3"], place.views, place.roles["A3"])


async def query(branch: Branch, sql: str) -> list[list[Any]]:
    answer = (await branch.client.call_tool("query_sql", {"sql": sql})).structured_content
    assert answer is not None
    assert not answer["truncated"]
    return [list(row.values()) if isinstance(row, dict) else row for row in answer["rows"]]


async def test_the_branch_is_what_a_reader_of_both_gets(place: Place) -> None:
    assert place.grants == {"A3": Policy.load(POLICY).roles[ROLE]}
    assert place.views == VIEWS
    async with opened(place) as branch:
        assert {t["name"] for t in branch.tools} == place.grants["A3"].tools
        assert {"get_application_backup", "get_reconciliation"} <= place.grants["A3"].tools


@pytest.mark.parametrize("source", ["E-CV", "E-CMDB"])
async def test_a_run_over_the_instance(source: str, ledger: Ledger) -> None:  # noqa: F811
    questions = SOURCES[source].generated().questions
    setup = Setup(source, ("A3",), "abc", seed=7)
    record = await run(setup, Oracle(questions), load(), ledger, 0.001)
    assert (record["valid"], record["problem"], record["source"]) == (True, None, source)
    assert record["results"]["A3"]["accuracy"]["cluster_posterior"]["estimate"] == 1
    assert record["fingerprints"]["instance"]["data"] == SOURCES[source].generated().data


@pytest.mark.parametrize("name", sorted(SOLVED))
async def test_the_instance_holds_the_answer(place: Place, name: str) -> None:
    field, sql = SOLVED[name]
    questions = SOURCES[name.partition("-dev")[0]].generated().questions
    question = next(q for q in questions if q.id == name)
    async with opened(place) as branch:
        found = [row[0] for row in await query(branch, sql)]
    unit = {"unit": question.expected.reply.unit} if field == "number" else {}
    reply = Reply(**({field: found} if field == "ids" else {field: float(found[0])} | unit))
    assert grade(question, reply)


async def test_the_applications_without_a_backup(place: Place) -> None:
    """As of the time that the questions call now, not of the clock."""
    questions = {q.id: q for q in SOURCES["E-CMDB"].generated().questions}
    async with opened(place) as branch:
        names = dict(await query(branch, "SELECT app_id, name FROM cmdb_applications"))
        done = await branch.client.call_tool("get_application_backup", {"state": "invalid"})
    answer = done.structured_content
    assert answer is not None
    assert answer["as_of"] == backups.SHAPE.end.isoformat()
    found = [names[a["app_id"]] for a in answer["applications"]]
    assert grade(questions["E-CMDB-dev-5-1"], Reply(ids=found))


async def test_nothing_planted_and_no_owner_is_in_reach(place: Place) -> None:
    async with opened(place) as branch:
        tables = [d["view"] for d in await listed(branch)]
        assert set(tables) == VIEWS
        for view in ("commvault_clients", "cmdb_ci", "cmdb_applications"):
            shown = await branch.client.call_tool("describe_dataset", {"view": view})
            assert shown.structured_content is not None
            columns = {c["name"] for c in shown.structured_content["columns"]}
            assert not columns & {"owner", "state"}  # the second is planted in the truth


async def listed(branch: Branch) -> list[dict[str, Any]]:
    answer = (await branch.client.call_tool("describe_source", {})).structured_content
    assert answer is not None
    return list(answer["datasets"])


async def test_a_role_of_one_source_is_not_the_branch(
    place: Place, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The instance opened with another role than the one the branch names."""
    monkeypatch.setattr(backups, "ROLE", "xomtra.Reader-CMDB")
    with SOURCES["E-CMDB"].place(["A3"]) as narrow:
        async with Client(narrow.servers["A3"]) as client:
            with pytest.raises(RunInvalid, match="tools of the server"):
                await Branch.open(client, place.grants["A3"], place.views, place.roles["A3"])


async def test_a_branch_has_one_tool_that_names_its_views(place: Place) -> None:
    grant = place.grants["A3"]
    async with Client(place.servers["A3"]) as client:
        less = replace(grant, views=grant.views - {"cmdb_ci"})
        with pytest.raises(RunInvalid, match="views of the server"):
            await Branch.open(client, less, place.views - {"cmdb_ci"}, place.roles["A3"])
    for tools in ({"query_sql"}, {"query_sql", "list_views", "describe_source"}):
        server: FastMCP = FastMCP("other")
        for name in tools:
            server.tool(name=name)(lambda: {})
        server.tool(name="whoami")(lambda: {"roles": ["x"]})
        async with Client(server) as client:
            with pytest.raises(RunInvalid, match="one tool that names"):
                await Branch.open(client, replace(grant, tools=frozenset(tools)), place.views, "x")


@pytest.mark.parametrize(
    "call",
    [
        use("describe_source"),
        use("query_sql", sql="SELECT count(*) FROM cmdb_ci JOIN commvault_clients USING (ip)"),
    ],
)
async def test_what_a_tool_read_is_checked_again(
    place: Place,
    ledger: Ledger,  # noqa: F811
    call: dict[str, Any],
) -> None:
    async with opened(place) as branch:
        done = await ask("?", branch, FakeModel([[call], YES]), limits=load().limits, ledger=ledger)
        assert done.end == "answered"
        assert done.messages[2]["content"][0]["is_error"] is False
        # The same call by a branch without one of the views it read.
        less = replace(branch, grant=replace(branch.grant, views=frozenset({"cmdb_ci"})))
        with pytest.raises(RunInvalid, match="view the branch does not have"):
            await ask("?", less, FakeModel([[call], YES]), limits=load().limits, ledger=ledger)


async def test_a_query_says_which_views_it_read(place: Place) -> None:
    async with opened(place) as branch:
        sql = "SELECT 1 FROM cmdb_ci, commvault_plans LIMIT 1"
        answer = (await branch.client.call_tool("query_sql", {"sql": sql})).structured_content
    assert answer is not None
    assert answer["views"] == ["cmdb_ci", "commvault_plans"]


def test_the_same_data_each_time_and_no_file_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    assert backups.generated("E-CV").data == backups.generated("E-CMDB").data
    with backups.lake(replace(backups.SHAPE, seed=2)) as con:
        assert fingerprint(con) != backups.generated("E-CV").data
        assert list(tmp_path.iterdir())
    assert list(tmp_path.iterdir()) == []


def test_settings_of_an_installation_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XOMTRA_AUTH_MODE", "none")
    with (
        pytest.raises(RunInvalid, match="settings of an installation"),
        SOURCES["E-CV"].place(["A3"]),
    ):
        pass


def test_the_pilot_can_be_shown_for_both_sources(
    start: Command,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert start("create") == 0
    for source in ("E-CV", "E-CMDB"):
        assert start("run", "--branch=A3", source=source) == 0
        said = capsys.readouterr().out
        assert "15 answers" in said
        assert "nothing was sent" in said
    assert Fake.sent == []
    assert start("run", "--branch=A0", source="E-CV") == 2
