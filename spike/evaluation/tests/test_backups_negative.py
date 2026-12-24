"""Independent negative tests of the instance for E-CV and E-CMDB (#424): by another session.

A fake model asks the real server of the spike over synthetic data. Nothing is paid.
"""

import asyncio
import json
import tempfile
import threading
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import duckdb
import pytest
from fastmcp import Client, FastMCP

from spike.common import store
from spike.evaluation import backups
from spike.evaluation.budget import Ledger
from spike.evaluation.criteria import load
from spike.evaluation.development import ROLE
from spike.evaluation.harness import Branch, FakeModel, Request, Response, RunInvalid, ask
from spike.evaluation.home import Place
from spike.evaluation.runner import SOURCES, Setup, run
from spike.evaluation.tests.test_harness import ledger, say, use  # noqa: F401
from spike.evaluation.tests.test_runner import Oracle
from spike.server.data import Sources
from spike.server.server import build
from spike.synth import Shape, make
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.identity import Identity

YES = [say('{"yes": true}')]
MADE = make(backups.SHAPE)
ROWS = MADE["commcell"] | MADE["cmdb"] | {"ci": MADE["cmdb"]["items"]}
# Personal, or never confirmed: in the lake, for nobody to read.
HIDDEN = {("cmdb_ci", "description")} | {
    (view, "owner") for view in ("commvault_clients", "cmdb_ci", "cmdb_applications")
}
SECRETS = {
    str(row[column])
    for view, column in HIDDEN
    for row in ROWS[view.partition("_")[2]]
    if row.get(column)
}


@pytest.fixture(scope="module")
def place() -> Iterator[Place]:
    with SOURCES["E-CV"].place(["A3"]) as made:
        yield made


@asynccontextmanager
async def opened(place: Place) -> AsyncIterator[Branch]:
    async with Client(place.servers["A3"]) as client:
        yield await Branch.open(client, place.grants["A3"], place.views, ROLE)


async def answers(branch: Branch, ledger: Ledger, *calls: dict[str, Any]) -> list[dict[str, Any]]:  # noqa: F811
    """What a model is given for its calls."""
    given = []
    for call in calls:
        done = await ask("?", branch, FakeModel([[call], YES]), limits=load().limits, ledger=ledger)
        given += done.messages[2]["content"]
    return given


# What was planted, and the owner


async def test_no_answer_holds_an_owner_or_a_text_nobody_confirmed(
    place: Place,
    ledger: Ledger,  # noqa: F811
) -> None:
    """Every value of every view, and the answer of every other tool."""
    calls = [use("describe_source"), use("get_reconciliation"), use("get_application_backup")]
    async with opened(place) as branch:
        assert SECRETS
        for view in sorted(place.views):
            shown = await branch.client.call_tool("describe_dataset", {"view": view})
            assert shown.structured_content is not None
            names = [c["name"] for c in shown.structured_content["columns"]]
            assert not {(view, name) for name in names} & HIDDEN
            calls.append(use("describe_dataset", view=view))
            calls += [use("describe_column", view=view, column=name) for name in names]
            calls += [
                use("query_sql", sql=f"SELECT * FROM {view} ORDER BY ALL LIMIT 1000 OFFSET {n}")
                for n in range(0, len(ROWS[view.partition("_")[2]]), 1000)
            ]
        given = await answers(branch, ledger, *calls)
    assert [g for g in given if g["is_error"]] == []
    text = "\n".join(g["content"] for g in given)
    assert [secret for secret in SECRETS if secret in text] == []


@pytest.mark.parametrize(
    "call",
    [
        *(
            use("query_sql", sql=sql)
            for sql in (
                "SELECT owner FROM cmdb_ci",
                'SELECT "OWNER" FROM CMDB_CI',
                "SELECT c.owner FROM commvault_clients AS c",
                "SELECT description FROM cmdb_ci",
                "SELECT * FROM cmdb_applications WHERE owner LIKE 'team%'",
                "SELECT count(*) FROM cmdb_ci JOIN commvault_clients USING (owner)",
                "SELECT * FROM cmdb_ci ORDER BY owner",
                "SELECT * FROM items",
                "SELECT * FROM truth",
                "SELECT * FROM lake.silver.cmdb__ci",
                "SELECT * FROM lake.bronze.commvault__clients",
                'SELECT * FROM "lake.silver.cmdb__ci"',
                "SELECT * FROM cmdb__ci",
                "SELECT * FROM duckdb_columns()",
                "SELECT * FROM duckdb_views",
                "SELECT * FROM information_schema.tables",
                "SELECT * FROM read_text('lake.db')",
                "SELECT * FROM 'lake.db'",
                "FROM _pull",
            )
        ),
        use("describe_column", view="cmdb_ci", column="owner"),
        use("describe_column", view="cmdb_ci", column="description"),
        use("describe_dataset", view="lake.silver.cmdb__ci"),
        use("list_views"),
        use("whoami"),
        use("ha_overview"),
    ],
    ids=lambda call: " ".join(map(str, call["input"].values())) or call["name"],
)
async def test_a_way_to_what_is_hidden_is_an_error(
    place: Place,
    ledger: Ledger,  # noqa: F811
    call: dict[str, Any],
) -> None:
    async with opened(place) as branch:
        (given,) = await answers(branch, ledger, call)
    assert given["is_error"] is True
    assert [secret for secret in SECRETS if secret in given["content"]] == []


def test_the_lake_has_the_columns_of_the_contracts_and_nothing_planted() -> None:
    planted = {str(row["kind"]) for name in ("faults", "findings") for row in MADE["truth"][name]}
    assert "failure_streak" in planted
    wanted = {f"{d.source}__{d.dataset.name}": set(d.columns) for d in backups.DATASETS}
    with backups.lake(backups.SHAPE) as con:
        tables = con.execute(
            "SELECT schema_name, table_name FROM duckdb_tables() WHERE database_name = 'lake'"
        ).fetchall()
        both = {(layer, name) for layer in store.LAYERS for name in wanted}
        assert set(tables) == both | {("bronze", store.PULLS)}
        for layer, name in both:
            found = con.execute(f'SELECT * FROM lake.{layer}."{name}"')
            assert found.description is not None
            columns = {d[0] for d in found.description}
            assert columns - {store.LOADED, store.FROM, store.TO} == wanted[name]
            assert not planted & {str(value) for row in found.fetchall() for value in row}


async def test_every_row_of_the_generator_is_there_once(place: Place) -> None:
    async with opened(place) as branch:
        listed = await branch.client.call_tool("describe_source", {})
    assert listed.structured_content is not None
    found = {d["view"]: d["rows"] for d in listed.structured_content["datasets"]}
    assert found == {view: len(ROWS[view.partition("_")[2]]) for view in place.views}
    events = {d["view"] for d in listed.structured_content["datasets"] if d["kind"] == "events"}
    assert events == {"commvault_jobs", "commvault_storage"}


# The tools and the views of the second server


def imitation(place: Place, changed: dict[str, Callable[..., Any]]) -> FastMCP:
    """A server with the tools of the branch and answers of our own."""
    views = sorted(place.grants["A3"].views)

    def query_sql(sql: str) -> dict[str, Any]:
        return {"rows": [], "views": [view for view in views if view in sql]}

    tools: dict[str, Callable[..., Any]] = {
        name: lambda: {"said": True} for name in place.grants["A3"].tools
    }
    tools["describe_source"] = lambda: {"datasets": [{"view": view} for view in views]}
    tools["query_sql"] = query_sql
    tools["whoami"] = lambda: {"roles": [ROLE]}
    made: FastMCP = FastMCP("imitation")
    for name, function in (tools | changed).items():
        made.tool(name=name)(function)
    return made


def views_of(*names: str) -> dict[str, Callable[..., Any]]:
    return {"describe_source": lambda: {"datasets": [{"view": name} for name in names]}}


async def test_the_imitation_is_accepted(place: Place) -> None:
    """So that what the next tests change is the only thing that is refused."""
    async with Client(imitation(place, {})) as client:
        await Branch.open(client, place.grants["A3"], place.views, ROLE)


@pytest.mark.parametrize(
    "change",
    [
        lambda views: views_of(),
        lambda views: views_of(*views[1:]),
        lambda views: views_of(*views, "truth"),
        lambda views: views_of(*views[1:], views[0].upper()),
        lambda _: {"list_views": lambda: {"views": []}},
        lambda _: {"get_findings": lambda: {}},
        lambda _: {"query_sql": lambda: {"rows": []}},
    ],
    ids=["none", "one less", "one more", "case", "both lists", "a tool more", "another query"],
)
async def test_a_server_that_differs_is_refused(
    place: Place, change: Callable[[list[str]], dict[str, Callable[..., Any]]]
) -> None:
    changed = change(sorted(place.views))
    async with Client(imitation(place, changed)) as client:
        with pytest.raises(RunInvalid):
            await Branch.open(client, place.grants["A3"], place.views, ROLE)


async def test_a_tool_that_names_one_of_another_branch(place: Place) -> None:
    def describe_column(view: str) -> dict[str, Any]:
        """Like get_findings."""
        return {"view": view}

    async with Client(imitation(place, {"describe_column": describe_column})) as client:
        with pytest.raises(RunInvalid, match="get_findings"):
            await Branch.open(client, place.grants["A3"], place.views, ROLE)


async def test_a_view_that_comes_during_a_run_stops_it(
    place: Place,
    ledger: Ledger,  # noqa: F811
) -> None:
    views = sorted(place.views)

    def describe_source() -> dict[str, Any]:
        return {"datasets": [{"view": view} for view in views]}

    async with Client(imitation(place, {"describe_source": describe_source})) as client:
        branch = await Branch.open(client, place.grants["A3"], place.views, ROLE)
        assert not (await answers(branch, ledger, use("describe_source")))[0]["is_error"]
        views.append("truth")
        with pytest.raises(RunInvalid, match="view the branch does not have"):
            await answers(branch, ledger, use("describe_source"))


@pytest.mark.parametrize("read", [["cmdb_ci", "truth"], ["CMDB_CI"], [None], None])
async def test_a_query_that_read_something_else_stops_the_run(
    place: Place,
    ledger: Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    read: list[Any] | None,
) -> None:
    real = Sources.query_sql

    def query_sql(self: Sources, *given: Any) -> dict[str, Any]:
        answer = real(self, *given)
        del answer["views"]
        return answer if read is None else answer | {"views": read}

    async with opened(place) as branch:
        monkeypatch.setattr(Sources, "query_sql", query_sql)
        with pytest.raises(RunInvalid, match="view the branch does not have"):
            await answers(branch, ledger, use("query_sql", sql="SELECT ci_id FROM cmdb_ci"))


@pytest.mark.parametrize(
    ("sql", "views"),
    [
        ("SELECT count(*) FROM CMDB_CI", ["cmdb_ci"]),
        ("WITH x AS (SELECT ip FROM cmdb_ci) SELECT * FROM x", ["cmdb_ci"]),
        ("WITH cmdb_ci AS (SELECT 1 AS a) SELECT * FROM cmdb_ci", []),
        (
            "SELECT (SELECT count(*) FROM commvault_jobs) FROM cmdb_ci",
            ["cmdb_ci", "commvault_jobs"],
        ),
        (
            "SELECT ip FROM cmdb_ci UNION SELECT ip FROM commvault_clients",
            ["cmdb_ci", "commvault_clients"],
        ),
        (
            "SELECT 1 FROM cmdb_ci WHERE EXISTS (SELECT 1 FROM commvault_plans)",
            ["cmdb_ci", "commvault_plans"],
        ),
    ],
)
async def test_every_view_of_a_query_is_named(
    place: Place,
    ledger: Ledger,  # noqa: F811
    sql: str,
    views: list[str],
) -> None:
    async with opened(place) as branch:
        (given,) = await answers(branch, ledger, use("query_sql", sql=sql))
    assert json.loads(given["content"])["views"] == views


# The role


@pytest.mark.parametrize(
    "changed",
    [
        {"roles": ()},
        {"roles": ("xomtra.Reader-Commvault",)},
        {"roles": ("xomtra.Reader-CMDB",)},
        {"roles": ("evaluation.A3",)},
        {"roles": (ROLE.lower(),)},
        {"idp": "elsewhere"},
        {"idp": None},
        {"authenticated": False},
    ],
    ids=str,
)
async def test_a_caller_without_the_role_is_not_the_branch(
    place: Place, changed: dict[str, Any]
) -> None:
    who = replace(Identity(True, subject="evaluation", idp="dev", roles=(ROLE,)), **changed)
    with backups.lake(backups.SHAPE) as con:
        server = build(con, backups.DATASETS, MemoryAuditSink(), lambda: who)
        async with Client(server) as client:
            with pytest.raises(RunInvalid):
                await Branch.open(client, place.grants["A3"], place.views, ROLE)


async def test_a_role_that_changes_during_a_run_makes_it_invalid(
    ledger: Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    who = [Identity(True, subject="evaluation", idp="dev", roles=(ROLE,))]

    @contextmanager
    def place(names: Sequence[str]) -> Iterator[Place]:
        with backups.place(names) as made, backups.lake(backups.SHAPE) as con:
            server = build(con, backups.DATASETS, MemoryAuditSink(), lambda: who[0])
            yield replace(made, servers={"A3": server})

    class Changes(Oracle):
        async def respond(self, request: Request) -> Response:
            if len(self.asked) == 14:  # the last question: no later one meets the new role
                who[0] = replace(who[0], roles=("xomtra.Reader-CMDB",))
            return await super().respond(request)

    monkeypatch.setitem(SOURCES, "E-CMDB", replace(SOURCES["E-CMDB"], place=place))
    model = Changes(SOURCES["E-CMDB"].generated().questions)
    record = await run(Setup("E-CMDB", ("A3",), "c", seed=1), model, load(), ledger, 0.001)
    assert len(record["answers"]) == 15
    assert record["valid"] is False
    assert "tools of the server" in record["problem"]


@pytest.mark.parametrize("source", ["E-CV", "E-CMDB"])
@pytest.mark.parametrize("names", [("A0",), ("A2",), ("A3", "A0"), ("A3", "A3"), ()])
async def test_only_the_branch_of_the_source(
    ledger: Ledger,  # noqa: F811
    source: str,
    names: tuple[str, ...],
) -> None:
    model = Oracle(SOURCES[source].generated().questions)
    with pytest.raises(RunInvalid, match="branches of"):
        await run(Setup(source, names, "c", seed=1), model, load(), ledger, 0.001)
    assert model.asked == []


# The data


@pytest.mark.parametrize("what", ["seed", "one owner", "one row less"])
async def test_other_data_than_the_generator_makes_are_refused(
    ledger: Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    what: str,
) -> None:
    """Also in what no branch can read, and before a question is asked."""
    known = SOURCES["E-CMDB"].generated()
    monkeypatch.setitem(SOURCES, "E-CMDB", replace(SOURCES["E-CMDB"], generated=lambda: known))

    def other(shape: Shape) -> Any:
        made = make(replace(shape, seed=2) if what == "seed" else shape)
        if what == "one owner":
            made["cmdb"]["items"][0]["owner"] = "somebody@example.org"
        if what == "one row less":
            made["commcell"]["jobs"].pop()
        return made

    monkeypatch.setattr(backups, "make", other)
    model = Oracle(known.questions)
    with pytest.raises(RunInvalid, match="data of the instance"):
        await run(Setup("E-CMDB", ("A3",), "c", seed=1), model, load(), ledger, 0.001)
    assert (model.asked, ledger.spent()) == ([], 0)


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO lake.silver.commvault__plans (plan_id) VALUES (1)",
        "DROP TABLE lake.silver.cmdb__ci",
        "ATTACH 'other.db' AS other",
        "COPY lake.silver.cmdb__ci TO 'copy.csv'",
        "SET enable_external_access = true",
        "SELECT * FROM read_text('/etc/hostname')",
    ],
)
def test_the_instance_is_read_only_and_locked(sql: str) -> None:
    with backups.lake(backups.SHAPE) as con:
        for session in (con, con.cursor()):
            with pytest.raises(duckdb.Error):
                session.execute(sql)


# The file of the lake


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path


def test_only_the_owner_gets_to_the_file(folder: Path) -> None:
    with backups.lake(backups.SHAPE):
        (made,) = folder.iterdir()
        assert made.stat().st_mode & 0o777 == 0o700
    assert list(folder.iterdir()) == []


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt, asyncio.CancelledError])
@pytest.mark.parametrize("where", ["while it is filled", "while it is used"])
def test_no_file_is_left_after_an_error(
    folder: Path, monkeypatch: pytest.MonkeyPatch, error: type[BaseException], where: str
) -> None:
    real, done = store.write, list[Any]()

    def write(*given: Any) -> Any:
        if len(done) == 3 and where == "while it is filled":
            raise error
        done.append(real(*given))
        return done[-1]

    monkeypatch.setattr(store, "write", write)

    def use_it() -> None:
        with backups.place(["A3"]):
            assert where == "while it is used"
            raise error

    with pytest.raises(error):
        use_it()
    assert len(done) >= 3
    assert list(folder.iterdir()) == []


async def test_a_run_stopped_in_the_middle_of_a_query_leaves_no_file(
    folder: Path,
    ledger: Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real, started = Sources.query_sql, threading.Event()

    def query_sql(self: Sources, access: Any, sql: str) -> dict[str, Any]:
        if "commvault_storage AS b" in sql:
            started.set()
        return real(self, access, sql)

    monkeypatch.setattr(Sources, "query_sql", query_sql)
    long = "SELECT count(*) FROM commvault_jobs AS a, commvault_jobs AS c, commvault_storage AS b"

    class Slow(Oracle):
        async def respond(self, request: Request) -> Response:
            self._script = [
                [use("query_sql", sql=f"{long} WHERE a.job_id + c.job_id = b.time_utc")]
            ]
            return await FakeModel.respond(self, request)

    model = Slow(SOURCES["E-CV"].generated().questions)
    setup = Setup("E-CV", ("A3",), "c", seed=1)
    task = asyncio.create_task(run(setup, model, load(), ledger, 0.001))
    assert await asyncio.to_thread(started.wait, 60)
    task.cancel()
    record = await task
    assert record["problem"].startswith("CancelledError")
    left = await asyncio.to_thread(lambda: [p.name for p in folder.iterdir() if p.is_dir()])
    assert left == []
