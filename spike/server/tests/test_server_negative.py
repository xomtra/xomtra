"""Independent negative tests of the MCP server of the spike, by another session than its code.

Every row of the lake here says what it is: a value of a hidden column holds ``HIDDEN``, a value
of the CMDB ``ONLY-CMDB`` and one of the backup server ``ONLY-BACKUP``. So a leak shows in any
answer, error or audit record, whatever way it took.
"""

import asyncio
import dataclasses
import json
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import duckdb
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from spike.common import store
from spike.common.contract import Column, Dataset, Sensitivity
from spike.common.store import Stored
from spike.server.data import MAX_ANSWER, Sources
from spike.server.server import build
from spike.server.tests.lake import served
from spike.synth.tests.contracts import CLIENTS, INTEGER, JOBS, PII, TEXT, column
from xomtra_mcp.audit import AuditError, AuditRecord, MemoryAuditSink
from xomtra_mcp.data import QueryFailed
from xomtra_mcp.identity import Identity
from xomtra_mcp.policy import Access, Policy

HIDDEN, CMDB, BACKUP = "HIDDEN", "ONLY-CMDB", "ONLY-BACKUP"
CI = Dataset(
    "ci",
    "cmdb.ci",
    "ci_id",
    (
        column("ci_id", TEXT),
        column("name", TEXT, untrusted=True),
        column("fqdn", TEXT, optional=True),
        column("ip", TEXT, optional=True),
        column("os", TEXT, optional=True),
        column("status", TEXT),
        column("backup_required", INTEGER),
        Column("cost", INTEGER),
        column("owner", TEXT, PII, optional=True),
        Column("notes", TEXT),
        Column("rack", TEXT, Sensitivity.UNCLASSIFIED),
    ),
)
# A dataset without one column that may be shown.
SECRETS = Dataset("people", "cmdb.people", "id", (Column("id", INTEGER, required=True),))
DATASETS = [
    Stored("commvault", CLIENTS),
    Stored("commvault", JOBS, "end_utc"),
    Stored("cmdb", CI),
    Stored("cmdb", SECRETS),
]
DAY = datetime(2026, 1, 5, tzinfo=UTC)
TOOLS: dict[str, dict[str, Any]] = {
    "describe_source": {},
    "describe_dataset": {"view": "cmdb_ci"},
    "describe_column": {"view": "cmdb_ci", "column": "name"},
    "query_sql": {"sql": "SELECT name FROM cmdb_ci"},
    "get_reconciliation": {},
}


def client_row(number: int) -> dict[str, Any]:
    return {
        "client_id": number,
        "display_name": f"{BACKUP} {number}",
        "host_name": f"host-{number}.example.org",
        "ip": f"192.0.2.{number}",
        "os": f"{BACKUP} os",
        "owner": f"{HIDDEN} owner",
        "plan_id": 1,
    }


def ci_row(number: int, name: str = CMDB) -> dict[str, Any]:
    return {
        "ci_id": f"CI{number}",
        "name": f"{name} {number}",
        "fqdn": f"host-{number}.example.org",
        "ip": f"192.0.2.{number}",
        "os": f"{CMDB} os",
        "status": "active",
        "backup_required": 1,
        "cost": 1,
        "owner": f"{HIDDEN} other owner",
        "notes": f"{HIDDEN} notes",
        "rack": f"{HIDDEN} rack",
    }


@pytest.fixture(scope="module")
def lake(tmp_path_factory: pytest.TempPathFactory) -> duckdb.DuckDBPyConnection:
    return served(tmp_path_factory.mktemp("lake") / "lake.db", fill)


def fill(con: duckdb.DuckDBPyConnection) -> None:
    clients, _, items, people = DATASETS
    store.write(con, clients, [client_row(n) for n in range(1, 6)], DAY)
    store.write(con, people, [{"id": 1}], DAY)
    store.ensure(con, DATASETS[1])
    store.write(con, items, [ci_row(n, "GONE") for n in range(1, 9)], DAY)
    store.write(con, items, [ci_row(n) for n in range(1, 4)], DAY + timedelta(days=1))


@pytest.fixture
def audit() -> MemoryAuditSink:
    return MemoryAuditSink()


@pytest.fixture
def ask(lake: duckdb.DuckDBPyConnection, audit: MemoryAuditSink) -> Callable[..., Any]:
    """The answer to one call as text, or its error after ``!``."""

    async def one(who: Identity | str, tool: str, **arguments: Any) -> str:
        ident = who if isinstance(who, Identity) else person(who)
        async with Client(build(lake, DATASETS, audit, lambda: ident)) as session:
            try:
                result = await session.call_tool(tool, arguments)
            except ToolError as error:
                return f"!{error}"
        return json.dumps(result.structured_content)

    return one


def person(*roles: str) -> Identity:
    return Identity(True, subject="u1", idp="token", roles=tuple(f"xomtra.{r}" for r in roles))


# ---- who is asking -------------------------------------------------------------------------

NOBODY = {
    "not signed in": Identity(False),
    "not signed in, with a role": Identity(False, idp="token", roles=("xomtra.Admin",)),
    "no provider": Identity(True, subject="u", roles=("xomtra.Admin",)),
    "empty provider": Identity(True, subject="u", idp="", roles=("xomtra.Admin",)),
    "unknown provider": Identity(True, subject="u", idp="github", roles=("xomtra.Admin",)),
    "almost a known one": Identity(True, subject="u", idp="HA", roles=("xomtra.Admin",)),
    "Entra, not asked": Identity(True, subject="u", idp="entra", tenant="t",
                                 roles=("xomtra.Admin",)),
    "no role": Identity(True, subject="u", idp="ha"),
    "a role of the product": Identity(True, subject="u", idp="ha", roles=("xomtra.Reader",)),
    "a role without its prefix": Identity(True, subject="u", idp="ha", roles=("Admin",)),
    "a role in other letters": Identity(True, subject="u", idp="ha", roles=("XOMTRA.ADMIN",)),
    "a star": Identity(True, subject="u", idp="ha", roles=("*",)),
    "waits for its pairing": Identity(True, subject="u", idp="ha", pairing_code="123"),
}  # fmt: skip


@pytest.mark.parametrize("name", NOBODY)
async def test_without_a_known_role_there_is_only_whoami(
    lake: duckdb.DuckDBPyConnection, audit: MemoryAuditSink, ask: Any, name: str
) -> None:
    who = NOBODY[name]
    async with Client(build(lake, DATASETS, audit, lambda: who)) as session:
        assert [t.name for t in await session.list_tools()] == ["whoami"]
    for tool, arguments in TOOLS.items():
        assert await ask(who, tool, **arguments) == (
            f"!Access denied: your roles do not allow {tool}"
        )
    assert [(r.tool, r.decision, r.outcome) for r in audit.records] == [
        (tool, "denied", "denied") for tool in TOOLS
    ]


async def test_an_identity_that_cannot_be_read_gets_no_answer(
    lake: duckdb.DuckDBPyConnection, audit: MemoryAuditSink
) -> None:
    def broken() -> Identity:
        raise RuntimeError(HIDDEN)

    server = build(lake, DATASETS, audit, broken)
    with pytest.raises(Exception, match=r".") as caught:
        async with Client(server) as session:
            await session.call_tool("query_sql", TOOLS["query_sql"])
    assert CMDB not in str(caught.value)


async def test_the_identity_is_asked_for_each_call(
    lake: duckdb.DuckDBPyConnection, audit: MemoryAuditSink
) -> None:
    """A role taken away counts at once, also in a session that is open."""
    now = [person("Reader-CMDB")]
    async with Client(build(lake, DATASETS, audit, lambda: now[0])) as session:
        await session.call_tool("query_sql", TOOLS["query_sql"])
        now[0] = person("Reader-Commvault")
        with pytest.raises(ToolError, match="not permitted view 'cmdb_ci'"):
            await session.call_tool("query_sql", TOOLS["query_sql"])
        now[0] = person()
        with pytest.raises(ToolError, match="do not allow"):
            await session.call_tool("describe_source", {})


async def test_two_callers_at_once_do_not_share_rights(
    lake: duckdb.DuckDBPyConnection, audit: MemoryAuditSink
) -> None:
    async def many(role: str, sql: str) -> set[str]:
        async with Client(build(lake, DATASETS, audit, lambda: person(role))) as session:

            async def one() -> str:
                try:
                    return json.dumps((await session.call_tool("query_sql", {"sql": sql})).data)
                except ToolError as error:
                    return f"!{error}"

            return set(await asyncio.gather(*(one() for _ in range(15))))

    sql = "SELECT name FROM cmdb_ci"
    good, bad = await asyncio.gather(many("Reader-CMDB", sql), many("Reader-Commvault", sql))
    assert len(good) == 1
    assert CMDB in good.pop()
    assert len(bad) == 1
    assert "not permitted view" in bad.pop()


# ---- the other source ----------------------------------------------------------------------

ROUTES = [
    "SELECT * FROM {view}",
    "SELECT * FROM {upper}",
    'SELECT * FROM "{view}"',
    "FROM {view}",
    "SELECT * FROM memory.main.{view}",
    "SELECT * FROM temp.{view}",
    "SELECT * FROM lake.silver.{table}",
    "SELECT * FROM lake.bronze.{table}",
    'SELECT * FROM "lake"."silver"."{table}"',
    "SELECT * FROM silver.{table}",
    "SELECT * FROM {table}",
    "SELECT * FROM {own}, {view}",
    "SELECT * FROM {own} NATURAL JOIN lake.silver.{table}",
    "SELECT * FROM {own} POSITIONAL JOIN {view}",
    "SELECT * FROM {own} UNION ALL BY NAME SELECT * FROM {view}",
    "SELECT (SELECT count(*) FROM {view})",
    "SELECT * FROM {own} WHERE EXISTS (FROM {view})",
    "SELECT * FROM {own} ORDER BY (SELECT count(*) FROM {view})",
    "SELECT * FROM {own} LIMIT (SELECT count(*) FROM {view})",
    "SELECT list_transform([1], x -> (SELECT count(*) FROM {view})) FROM {own}",
    "SELECT * FROM {own}, LATERAL (SELECT * FROM {view})",
    "WITH a AS (SELECT * FROM {view}) SELECT * FROM a",
    "WITH {view} AS (SELECT * FROM {view}) SELECT * FROM {view}",
    "WITH a AS (SELECT * FROM b), b AS (SELECT 1) SELECT * FROM a, {view}",
    "SELECT * FROM (WITH {view} AS (SELECT 1 AS x) SELECT * FROM {view}), {view} AS y",
    "WITH RECURSIVE a AS (SELECT 1 AS x UNION ALL SELECT x FROM a, {view}) SELECT * FROM a",
    "SELECT * FROM (PIVOT {view} ON ip USING count(*))",
    "SELECT * FROM (UNPIVOT {view} ON ip)",
    "SELECT * FROM (SUMMARIZE {view})",
    "SELECT * FROM (DESCRIBE {view})",
    "DESCRIBE {view}",
    "SUMMARIZE lake.silver.{table}",
    "SHOW ALL TABLES",
    "EXPLAIN SELECT * FROM {view}",
    "SELECT * FROM query('FROM {view}')",
    "SELECT * FROM query_table('{view}')",
    "SELECT * FROM query_table(['{own}', '{view}'])",
    "SELECT * FROM '{view}'",
    "SELECT * FROM ducklake_snapshots('lake')",
    "SELECT * FROM duckdb_views()",
    "SELECT * FROM duckdb_tables",
    "SELECT * FROM pg_catalog.pg_views",
    "SELECT * FROM information_schema.tables",
    "SELECT * FROM sqlite_master",
    "CREATE TEMP TABLE t AS SELECT * FROM {view}",
    "COPY {view} TO 'x.csv'",
    "SET search_path = 'lake.silver'",
    "SELECT 1; SELECT * FROM {view}",
    "EXECUTE a",
    "CALL pragma_table_info('{view}')",
    "TABLE {view}",
]


@pytest.mark.parametrize("route", ROUTES)
async def test_no_sql_of_a_reader_reaches_the_other_source(ask: Any, route: str) -> None:
    sides = (
        ("Reader-CMDB", "cmdb_ci", "commvault_clients", "commvault__clients", BACKUP),
        ("Reader-Commvault", "commvault_clients", "cmdb_ci", "cmdb__ci", CMDB),
    )
    for role, own, view, table, mark in sides:
        sql = route.format(own=own, view=view, table=table, upper=view.upper())
        answer = await ask(role, "query_sql", sql=sql)
        assert answer.startswith("!"), answer
        assert mark not in answer
        assert HIDDEN not in answer


async def test_a_name_of_a_cte_does_not_open_the_view(ask: Any) -> None:
    """The name is free in a query, but means only what the query says."""
    sql = "WITH commvault_clients AS (SELECT 1 AS x) SELECT * FROM commvault_clients"
    answer = json.loads(await ask("Reader-CMDB", "query_sql", sql=sql))
    assert answer["rows"] == [[1]]


@pytest.mark.parametrize("view", ["commvault_clients", "commvault_nothing", "COMMVAULT_CLIENTS",
                                  "cmdb_people", "lake.silver.cmdb__ci", "", "*"])  # fmt: skip
async def test_a_view_that_is_not_yours_looks_like_none(ask: Any, view: str) -> None:
    for tool, more in (("describe_dataset", {}), ("describe_column", {"column": "ip"})):
        answer = await ask("Reader-CMDB", tool, view=view, **more)
        assert answer == f"!Access denied: View {view!r} is not available to your roles"


async def test_a_reader_does_not_learn_of_the_other_source(ask: Any) -> None:
    for tool, arguments in TOOLS.items():
        assert "commvault" not in (await ask("Reader-CMDB", tool, **arguments)).lower()


@pytest.mark.parametrize("missing", ["cmdb_ci", "commvault_clients"])
def test_the_reconciliation_needs_both_even_for_every_tool(
    lake: duckdb.DuckDBPyConnection, missing: str
) -> None:
    sources = Sources(lake, DATASETS)
    views = frozenset(sources.views)
    access = Access(tools=frozenset({"*"}), views=views - {missing}, max_rows=10, known_views=views)
    with pytest.raises(PermissionError, match=missing):
        sources.get_reconciliation(access)


# ---- hidden columns ------------------------------------------------------------------------

NAMES = ("owner", "notes", "rack", "cost", "_valid_from", "_valid_to", "_loaded_at")


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(
    "form",
    [
        "SELECT {0} FROM cmdb_ci",
        "SELECT {1} FROM cmdb_ci",
        'SELECT c."{0}" FROM cmdb_ci c',
        "SELECT cmdb_ci.{0} FROM cmdb_ci",
        "SELECT struct_extract(cmdb_ci, '{0}') FROM cmdb_ci",
        "SELECT (cmdb_ci).{0} FROM cmdb_ci",
        "SELECT COLUMNS('{0}') FROM cmdb_ci",
        "SELECT * REPLACE ({0} AS name) FROM cmdb_ci",
        "SELECT ci_id FROM cmdb_ci WHERE {0} IS NOT NULL",
        "SELECT ci_id FROM cmdb_ci ORDER BY {0}",
        "SELECT count(*) FROM cmdb_ci GROUP BY {0}",
        "SELECT count(DISTINCT {0}) FROM cmdb_ci",
        "SELECT * FROM cmdb_ci a JOIN cmdb_ci b USING ({0})",
        "SELECT * FROM (UNPIVOT cmdb_ci ON {0})",
        "SELECT * FROM (PIVOT cmdb_ci ON {0} USING count(*))",
    ],
)
async def test_no_role_can_use_a_hidden_column(ask: Any, name: str, form: str) -> None:
    answer = await ask("Admin", "query_sql", sql=form.format(name, name.upper()))
    assert answer.startswith("!"), answer
    assert HIDDEN not in answer


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(
    "form",
    [
        "SELECT to_json(cmdb_ci).{0}::VARCHAR AS x FROM cmdb_ci",
        "SELECT * RENAME ({0} AS x) FROM cmdb_ci",
    ],
)
async def test_where_no_column_is_no_error_a_hidden_one_is_none(
    ask: Any, name: str, form: str
) -> None:
    answer = await ask("Admin", "query_sql", sql=form.format(name))
    assert answer == await ask("Admin", "query_sql", sql=form.format("no_such"))
    assert HIDDEN not in answer


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM cmdb_ci",
        "SELECT cmdb_ci FROM cmdb_ci",
        "SELECT to_json(c) FROM cmdb_ci c",
        "SELECT COLUMNS('.*') FROM cmdb_ci",
        "SELECT * FROM (SUMMARIZE cmdb_ci)",
        "SELECT * FROM (DESCRIBE cmdb_ci)",
        "SELECT list(c) FROM cmdb_ci c",
        "SELECT * FROM cmdb_ci a JOIN cmdb_ci b ON true",
    ],
)
async def test_everything_of_a_view_is_without_its_hidden_columns(ask: Any, sql: str) -> None:
    answer = await ask("Admin", "query_sql", sql=sql)
    assert "cmdb_ci" in answer or CMDB in answer or "ci_id" in answer
    for word in (HIDDEN, "GONE", "owner", "notes", "rack", "cost", "_valid"):
        assert word not in answer


@pytest.mark.parametrize("name", [*NAMES, "NAME", "no_such", "*", 'name" FROM x --', ""])
async def test_a_hidden_column_and_none_are_the_same(ask: Any, name: str) -> None:
    answer = await ask("Admin", "describe_column", view="cmdb_ci", column=name)
    assert answer == "!No such column in cmdb_ci, or it is not shown"


async def test_no_tool_names_a_hidden_column_or_dataset(ask: Any) -> None:
    for tool, arguments in TOOLS.items():
        if tool != "get_reconciliation":
            answer = await ask("Admin", tool, **arguments)
            for word in ("notes", "rack", "people", HIDDEN, "_valid"):
                assert word not in answer
    assert json.loads(await ask("Admin", "describe_dataset", view="cmdb_ci"))[
        "columns_not_shown"
    ] == 4  # fmt: skip


async def test_the_reconciliation_says_no_value(ask: Any) -> None:
    text = await ask("Reader-both", "get_reconciliation")
    found = json.loads(text)
    assert {f["attribute"] for f in found["findings"]} == {"os", "owner", None}
    for word in (HIDDEN, CMDB, BACKUP, "example.org", "192.0.2"):
        assert word not in text


async def test_columns_that_a_role_hides_are_gone_too(
    lake: duckdb.DuckDBPyConnection, audit: MemoryAuditSink
) -> None:
    role = {"tools": ["*"], "views": ["cmdb_ci"], "hide_columns": {"cmdb_ci": ["name", "ci_id"]}}
    policy = Policy.parse({"roles": {"x": role}})
    who = Identity(True, idp="token", roles=("x",))
    async with Client(build(lake, DATASETS, audit, lambda: who, policy=policy)) as session:
        for sql in ("SELECT name FROM cmdb_ci", "SELECT ci_id FROM cmdb_ci"):
            with pytest.raises(ToolError, match="not found"):
                await session.call_tool("query_sql", {"sql": sql})
        for column_name in ("name", "ci_id"):
            with pytest.raises(ToolError, match="not shown"):
                await session.call_tool(
                    "describe_column", {"view": "cmdb_ci", "column": column_name}
                )
        told = (await session.call_tool("describe_dataset", {"view": "cmdb_ci"})).structured_content
    assert told is not None
    assert told["key"] is None
    assert not {"name", "ci_id"} & {c["name"] for c in told["columns"]}


# ---- errors, limits and what stays behind --------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT name::INTEGER FROM cmdb_ci",
        "SELECT name::DATE FROM cmdb_ci",
        "SELECT error(name) FROM cmdb_ci",
        "SELECT strptime(name, '%Y') FROM cmdb_ci",
        "SELECT json_extract(name, '$.a') FROM cmdb_ci",
        "SELECT regexp_matches('a', '(' || name) FROM cmdb_ci",
        "SELECT (SELECT name FROM cmdb_ci)::INTEGER",
        "SELECT chr(-1) || name FROM cmdb_ci",
        "SELECT decode(name::BLOB || '\\xFF'::BLOB) FROM cmdb_ci",
    ],
)
async def test_an_error_never_carries_a_value(ask: Any, audit: MemoryAuditSink, sql: str) -> None:
    answer = await ask("Admin", "query_sql", sql=sql)
    assert answer.startswith("!"), answer
    assert CMDB not in answer
    assert CMDB not in repr(audit.records)


async def test_a_fault_of_the_server_says_nothing(
    ask: Any, audit: MemoryAuditSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: Any) -> None:
        raise RuntimeError(HIDDEN)

    monkeypatch.setattr(Sources, "describe_source", broken)
    answer = await ask("Admin", "describe_source")
    assert answer.startswith("!")
    assert HIDDEN not in answer
    assert HIDDEN not in repr(audit.records)
    assert [r.outcome for r in audit.records] == ["error"]


async def test_the_number_of_rows_is_that_of_the_present_ones(ask: Any) -> None:
    told = json.loads(await ask("Reader-CMDB", "describe_source"))
    assert [(d["view"], d["rows"]) for d in told["datasets"]] == [("cmdb_ci", 3)]


@pytest.mark.parametrize(
    "limit", ["", " LIMIT 100000", " LIMIT ALL", " LIMIT 99 + 1", " LIMIT 90%"]
)
def test_no_limit_of_the_caller_is_above_the_one_of_the_role(
    lake: duckdb.DuckDBPyConnection, limit: str
) -> None:
    sources = Sources(lake, DATASETS)
    access = Access(views=frozenset({"*"}), max_rows=2, known_views=frozenset(sources.views))
    try:
        answer = sources.query_sql(access, f"SELECT ci_id FROM cmdb_ci{limit}")
    except ValueError:
        return  # a limit that cannot be read is refused
    assert (len(answer["rows"]), answer["row_count"], answer["truncated"]) == (2, 2, True)


def test_the_reconciliation_is_limited_too(lake: duckdb.DuckDBPyConnection) -> None:
    sources = Sources(lake, DATASETS)
    access = Access(views=frozenset({"*"}), max_rows=1, known_views=frozenset(sources.views))
    answer = sources.get_reconciliation(access)
    assert (len(answer["findings"]), answer["row_count"], answer["truncated"]) == (1, 1, True)


async def test_a_call_leaves_nothing_for_the_next_one(
    lake: duckdb.DuckDBPyConnection, ask: Any
) -> None:
    """The reconciliation makes tables with all columns; they go with its session."""
    await ask("Admin", "get_reconciliation")
    await ask("Admin", "query_sql", sql="SELECT * FROM cmdb_ci")
    left = "SELECT view_name FROM duckdb_views() WHERE NOT internal UNION ALL " \
        "SELECT table_name FROM duckdb_tables() WHERE database_name <> 'lake'"  # fmt: skip
    assert lake.execute(left).fetchall() == []


# ---- the audit -----------------------------------------------------------------------------


async def test_the_audit_says_who_asked_what_and_no_result(
    ask: Any, audit: MemoryAuditSink
) -> None:
    for tool, arguments in TOOLS.items():
        await ask("Reader-both", tool, **arguments)
    await ask("Reader-both", "no_such_tool")
    records = [(r.tool, r.subject, r.idp, r.roles, r.decision, r.outcome) for r in audit.records]
    who = ("u1", "token", ["xomtra.Reader-both"])
    assert records == [
        *((tool, *who, "allowed", "ok") for tool in TOOLS),
        ("no_such_tool", *who, "denied", "denied"),
    ]
    assert CMDB not in repr(audit.records)
    assert HIDDEN not in repr(audit.records)


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("role", ["Admin", "none"])
async def test_no_tool_answers_when_the_audit_is_full(
    lake: duckdb.DuckDBPyConnection, tool: str, role: str
) -> None:
    class Full(MemoryAuditSink):
        async def write(self, record: AuditRecord) -> None:
            raise AuditError(HIDDEN)

    async with Client(build(lake, DATASETS, Full(), lambda: person(role))) as session:
        with pytest.raises(ToolError) as caught:
            await session.call_tool(tool, TOOLS[tool])
    assert str(caught.value) == "Audit is unavailable, the call was refused"


def test_two_datasets_never_share_a_view(lake: duckdb.DuckDBPyConnection) -> None:
    """a_b + c and a + b_c would both be a_b_c, and one would be read with rights of the other."""
    twins = [
        Stored(source, Dataset(name, "x", "id", (column("id"),)))
        for source, name in (("a_b", "c"), ("a", "b_c"))
    ]
    with pytest.raises(ValueError, match="same view"):
        Sources(lake, twins)


# ---- a tool that joins the sources, and what is left of an answer --------------------------

USED = {
    "commvault_clients": ("client_id", "host_name", "display_name", "ip", "os"),
    "cmdb_ci": ("ci_id", "fqdn", "name", "ip", "os", "status", "backup_required"),
}
PAIRS = [(view, name) for view, names in USED.items() for name in names]


def marked(view: str, name: str, **change: Any) -> list[Stored]:
    """The same data, but the contract says something else of one column."""
    found = []
    for stored in DATASETS:
        data = stored.dataset
        if f"{stored.source}_{data.name}" == view:
            columns = tuple(
                dataclasses.replace(c, **change) if c.name == name else c for c in data.columns
            )
            data = dataclasses.replace(data, columns=columns)
        found.append(dataclasses.replace(stored, dataset=data))
    return found


def all_of(sources: Sources, *hidden: tuple[str, str]) -> Access:
    known = frozenset(sources.views)
    return Access(
        views=frozenset({"*"}),
        max_rows=1000,
        known_views=known,
        hidden_columns=frozenset(hidden),
    )


@pytest.mark.parametrize(
    ("view", "name", "kind"),
    [
        (*pair, kind)
        for pair in PAIRS
        for kind in (Sensitivity.UNCLASSIFIED, PII, Sensitivity.SECRET_ADJACENT)
        # A key is always loaded, so the contract itself refuses one beside a secret.
        if kind is not Sensitivity.SECRET_ADJACENT or pair[1] not in ("client_id", "ci_id")
    ],
)
def test_the_reconciliation_uses_no_column_that_is_not_shown(
    lake: duckdb.DuckDBPyConnection, view: str, name: str, kind: Sensitivity
) -> None:
    confirmed = kind is not Sensitivity.UNCLASSIFIED
    sources = Sources(lake, marked(view, name, sensitivity=kind, confirmed=confirmed))
    with pytest.raises(ValueError, match=f"columns of {view} that are not shown"):
        sources.get_reconciliation(all_of(sources))


@pytest.mark.parametrize("view", USED)
def test_only_a_confirmed_owner_is_compared(lake: duckdb.DuckDBPyConnection, view: str) -> None:
    for kind in (Sensitivity.UNCLASSIFIED, Sensitivity.SECRET_ADJACENT):
        confirmed = kind is not Sensitivity.UNCLASSIFIED
        sources = Sources(lake, marked(view, "owner", sensitivity=kind, confirmed=confirmed))
        with pytest.raises(ValueError, match="not shown"):
            sources.get_reconciliation(all_of(sources))


@pytest.mark.parametrize(("view", "name"), [*PAIRS, ("cmdb_ci", "owner")])
def test_the_reconciliation_uses_no_column_that_the_role_hides(
    lake: duckdb.DuckDBPyConnection, view: str, name: str
) -> None:
    sources = Sources(lake, DATASETS)
    with pytest.raises(ValueError, match=f"columns of {view} that are not shown"):
        sources.get_reconciliation(all_of(sources, (view, name)))


@pytest.mark.parametrize("name", [None, "ci_id"])
def test_a_key_that_is_text_of_a_source_is_marked(
    lake: duckdb.DuckDBPyConnection, name: str | None
) -> None:
    sources = Sources(lake, marked("cmdb_ci", name, untrusted_text=True) if name else DATASETS)
    marks = sources.get_reconciliation(all_of(sources))["untrusted_text"]
    assert marks == ([name] if name else [])


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM (PIVOT cmdb_ci ON name USING count(*))",
        "SELECT * FROM (PIVOT cmdb_ci ON name USING count(*) GROUP BY status)",
        "SELECT * FROM cmdb_ci PIVOT (count(*) FOR name IN ('a'))",
        "WITH a AS (PIVOT cmdb_ci ON name USING count(*)) SELECT * FROM a",
        "WITH a AS (FROM cmdb_ci) SELECT * FROM (PIVOT a ON name USING count(*))",
        "SELECT (SELECT count(*) FROM (PIVOT cmdb_ci ON name USING count(*)))",
        "PIVOT cmdb_ci ON name USING count(*)",
        "PIVOT_WIDER cmdb_ci ON name USING count(*)",
        "SELECT * FROM (PIVOT_WIDER cmdb_ci ON name USING count(*))",
    ],
)
async def test_no_value_becomes_the_name_of_a_column(ask: Any, sql: str) -> None:
    """Nobody marks a name as text of a source, so the model would trust it."""
    answer = await ask("Admin", "query_sql", sql=sql)
    assert answer.startswith("!"), answer
    assert CMDB not in answer


async def test_text_of_a_source_is_marked_in_every_shape(ask: Any) -> None:
    for form in ("name", "upper(name)", "[name]", "{'a': name}", "map([name], [1])",
                 "to_json(cmdb_ci)", "name::BLOB", "(SELECT max(name) FROM cmdb_ci)"):  # fmt: skip
        answer = json.loads(await ask("Admin", "query_sql", sql=f"SELECT {form} AS x FROM cmdb_ci"))
        assert answer["untrusted_text"] == ["x"], form
    turned = "SELECT * FROM (UNPIVOT cmdb_ci ON name, os INTO NAME what VALUE x)"
    answer = json.loads(await ask("Admin", "query_sql", sql=turned))
    assert "x" in answer["untrusted_text"]


def test_the_time_of_a_dataset_is_not_named_when_it_is_not_shown(
    lake: duckdb.DuckDBPyConnection,
) -> None:
    shown = Sources(lake, DATASETS)
    assert shown.describe_dataset(all_of(shown), "commvault_jobs")["time"] == "end_utc"
    hide = ("commvault_jobs", "end_utc")
    assert "end_utc" not in json.dumps(shown.describe_dataset(all_of(shown, hide), hide[0]))
    secret = Sources(lake, marked(*hide, sensitivity=Sensitivity.UNCLASSIFIED, confirmed=False))
    assert "end_utc" not in json.dumps(secret.describe_dataset(all_of(secret), hide[0]))


@pytest.mark.parametrize("idp", [None, "", "github", "HA"])
async def test_a_role_that_nobody_vouches_for_is_not_repeated(
    ask: Any, audit: MemoryAuditSink, idp: str | None
) -> None:
    who = Identity(True, subject="u", idp=idp, roles=("xomtra.Admin",))
    assert json.loads(await ask(who, "whoami"))["roles"] == []
    await ask(who, "query_sql", sql="SELECT 1")
    assert [r.roles for r in audit.records] == [[], []]


@pytest.mark.parametrize(
    "settings",
    [[], ["SET enable_external_access = false"], ["SET lock_configuration = true"]],
)
def test_a_connection_that_is_open_is_not_served(settings: list[str]) -> None:
    con = duckdb.connect()
    for setting in settings:
        con.execute(setting)
    with pytest.raises(ValueError, match="locked down"):
        build(con, DATASETS, MemoryAuditSink(), lambda: person("Admin"))


def test_a_limit_that_ends_between_two_queries_counts(
    lake: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    sources = Sources(lake, DATASETS, seconds=0.05)
    expose = sources._expose

    def slow(*arguments: Any) -> None:
        expose(*arguments)
        time.sleep(0.3)

    monkeypatch.setattr(sources, "_expose", slow)
    with pytest.raises(QueryFailed, match=r"more than 0\.05 seconds"):
        sources.query_sql(all_of(sources), "SELECT count(*) FROM cmdb_ci")


def test_the_size_of_an_answer_has_a_limit(lake: duckdb.DuckDBPyConnection) -> None:
    sources = Sources(lake, DATASETS)
    fits = f"SELECT repeat('x', {MAX_ANSWER - 100}) AS x"
    assert sources.query_sql(all_of(sources), fits)["row_count"] == 1
    for sql in (
        f"SELECT repeat('x', {MAX_ANSWER}) AS x",
        f"SELECT repeat('x', {MAX_ANSWER // 100}) AS x, unnest(range(101)) AS y",
        f"SELECT [repeat('x', {MAX_ANSWER})] AS x",
    ):
        with pytest.raises(QueryFailed, match="too large"):
            sources.query_sql(all_of(sources), sql)
