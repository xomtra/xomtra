"""Negative tests of the Reader filter through every data tool (Gate β, ADR 104 point 3).

Independent of the authors of the code. The earlier negative tests (#128, #178) attack
``query_sql`` on a DuckLake lake, which needs the DuckLake extension (CI only). These run
the same layers on a plain DuckDB file attached read-only as ``lake``, so they run
everywhere: the role's views are TEMP views over ``lake.<schema>.<table>`` either way.

The Reader of the packaged policy hides ``person.*`` and ``device_tracker.*``. A hidden
entity must not appear in any answer of any tool, under any spelling of its id, and the
other tools must not tell more about it than ``query_sql`` does.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest
from fastmcp import Client

from hacore import catalog, correlations
from hacore.lake import LAKE_ALIAS
from xomtra_mcp import sqlguard
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.data import DataAccess, lockdown
from xomtra_mcp.server import create_server

NOW = datetime.now(UTC).replace(microsecond=0)
HIDDEN = ("person.jana", "device_tracker.phone")
# Words that only the hidden entities carry (names, states, areas).
HIDDEN_WORDS = ("person.jana", "device_tracker.phone", "Jana Secret", "Phone Secret", "Garage")
VISIBLE = ("sensor.temp", "binary_sensor.door")


def _seed(path: Path) -> None:
    con = duckdb.connect()
    try:
        con.execute(f"ATTACH '{path}' AS {LAKE_ALIAS}")
        con.execute("CREATE SCHEMA lake.silver")
        con.execute(
            """CREATE TABLE lake.silver.entities (
            entity_id VARCHAR, domain VARCHAR, name VARCHAR, platform VARCHAR,
            device_id VARCHAR, device_name VARCHAR, manufacturer VARCHAR, model VARCHAR,
            area_id VARCHAR, area_name VARCHAR, floor_id VARCHAR, floor_name VARCHAR,
            label_ids VARCHAR[], unit_of_measurement VARCHAR, device_class VARCHAR,
            state_class VARCHAR, entity_category VARCHAR, disabled BOOLEAN, hidden BOOLEAN,
            in_registry BOOLEAN, has_statistics BOOLEAN)"""
        )
        for eid, name, area, device in [
            ("sensor.temp", "Teplota", "Obývák", "Thermo"),
            ("binary_sensor.door", "Dveře", "Chodba", "Door"),
            ("person.jana", "Jana Secret", "Garage", None),
            ("device_tracker.phone", "Phone Secret", "Garage", "Phone"),
        ]:
            con.execute(
                "INSERT INTO lake.silver.entities (entity_id, domain, name, area_id, "
                "area_name, device_id, device_name, in_registry, disabled) "
                "VALUES (?, split_part(?, '.', 1), ?, lower(?), ?, ?, ?, TRUE, FALSE)",
                [eid, eid, name, area, area, device, device],
            )
        con.execute(
            """CREATE TABLE lake.silver.states (
            entity_id VARCHAR, domain VARCHAR, state VARCHAR, state_value DOUBLE,
            is_missing BOOLEAN, attributes JSON, last_changed TIMESTAMPTZ,
            last_updated TIMESTAMPTZ, context_id VARCHAR, source VARCHAR)"""
        )
        rows: list[tuple[str, str, str, float | None, datetime]] = []
        for i in range(48):
            ts = NOW - timedelta(hours=48 - i)
            rows.append(("sensor.temp", "sensor", str(20 + i % 3), 20.0 + i % 3, ts))
            rows.append(("person.jana", "person", "home" if i % 2 else "away", None, ts))
            rows.append(("device_tracker.phone", "device_tracker", "home", None, ts))
        rows.append(("binary_sensor.door", "binary_sensor", "on", None, NOW))
        con.executemany(
            "INSERT INTO lake.silver.states (entity_id, domain, state, state_value, "
            "is_missing, attributes, last_updated, last_changed) "
            'VALUES (?, ?, ?, ?, FALSE, \'{"friendly_name": "x"}\', ?, ?)',
            [(*r, r[-1]) for r in rows],
        )
        con.execute(
            """CREATE TABLE lake.silver.statistics (
            statistic_id VARCHAR, period VARCHAR, period_start TIMESTAMPTZ, mean DOUBLE,
            min DOUBLE, max DOUBLE, state DOUBLE, sum DOUBLE, last_reset TIMESTAMPTZ,
            source VARCHAR)"""
        )
        hour = NOW.replace(minute=0, second=0)
        for sid in ("sensor.temp", "device_tracker.phone"):
            con.executemany(
                "INSERT INTO lake.silver.statistics (statistic_id, period, period_start, "
                "mean, min, max) VALUES (?, 'hour', ?, 21, 20, 23)",
                [(sid, hour - timedelta(hours=h)) for h in range(1, 49)],
            )
        con.execute(
            """CREATE TABLE lake.silver.statistics_meta (
            statistic_id VARCHAR, source VARCHAR, name VARCHAR, unit_of_measurement VARCHAR,
            unit_class VARCHAR, has_mean BOOLEAN, has_sum BOOLEAN, mean_type INTEGER)"""
        )
        con.execute(
            "INSERT INTO lake.silver.statistics_meta (statistic_id, name, has_mean) "
            "VALUES ('sensor.temp', 'Teplota', TRUE), ('device_tracker.phone', "
            "'Phone Secret', TRUE)"
        )
        catalog.profile(con, now=NOW)
        base = {"metric": "mean", "state": None, "lag_hours": 0, "q_value": 1e-6}
        correlations.write_findings(
            con,
            [
                {
                    **base,
                    "finding_id": "c-visible",
                    "entity_id": "sensor.temp",
                    "related_entity_id": "binary_sensor.door",
                    "related_metric": "share",
                    "related_state": "on",
                    "score": 0.6,
                    "rank": 1,
                    "flags": [],
                    "explained_by": ["person.jana", "binary_sensor.door"],
                    "entity_group": ["sensor.temp", "device_tracker.phone"],
                    "related_group": ["person.jana"],
                },
                {
                    **base,
                    "finding_id": "c-hidden",
                    "entity_id": "sensor.temp",
                    "related_entity_id": "person.jana",
                    "related_metric": "share",
                    "related_state": "home",
                    "score": 0.5,
                    "rank": 2,
                    "flags": [],
                },
                {
                    **base,
                    "finding_id": "c-hidden-first",
                    "entity_id": "device_tracker.phone",
                    "related_entity_id": "sensor.temp",
                    "related_metric": "mean",
                    "score": 0.4,
                    "rank": 3,
                    "flags": [],
                },
            ],
            window_days=30,
            period_start=NOW - timedelta(days=30),
            period_end=NOW,
            method="test",
            now=NOW,
        )
    finally:
        con.close()


@pytest.fixture(scope="module")
def lake_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("plain-lake") / "lake.duckdb"
    _seed(path)
    return path


@pytest.fixture
def data(lake_file: Path) -> Iterator[DataAccess]:
    con = duckdb.connect()
    con.execute(f"ATTACH '{lake_file}' AS {LAKE_ALIAS} (READ_ONLY)")
    lockdown(con, [str(lake_file.parent) + "/"])
    access = DataAccess(con, timezone="Europe/Prague")
    try:
        yield access
    finally:
        access.close()


def _server(data: DataAccess, role: str, audit: MemoryAuditSink | None = None) -> Any:
    settings = Settings(auth_mode="none", host="127.0.0.1", dev_roles=[role])
    return create_server(settings, data=data, audit=audit or MemoryAuditSink())


async def _call(srv: Any, tool: str, args: dict[str, Any]) -> tuple[bool, str]:
    async with Client(srv) as client:
        result = await client.call_tool(tool, args, raise_on_error=False)
    text = " ".join(getattr(c, "text", "") for c in result.content)
    text += json.dumps(result.structured_content, default=str, ensure_ascii=False)
    return result.is_error, text


def _leaks(text: str) -> list[str]:
    return [w for w in HIDDEN_WORDS if w.lower() in text.lower()]


# ---- positive control: the fixture has the hidden data and the Admin sees it -----------


async def test_admin_sees_the_hidden_entities_in_every_tool(data: DataAccess) -> None:
    srv = _server(data, "xomtra.Admin")
    calls: list[tuple[str, dict[str, Any]]] = [
        ("search_catalog", {"query": "secret"}),
        ("describe_entity", {"entity_id": "person.jana"}),
        ("get_timeseries", {"entity_id": "device_tracker.phone", "start": "2d"}),
        ("get_findings", {"include_flagged": True}),
        ("query_sql", {"sql": "SELECT DISTINCT entity_id FROM states"}),
        ("ha_overview", {}),
    ]
    for tool, args in calls:
        error, text = await _call(srv, tool, args)
        assert not error, (tool, text)
        assert _leaks(text) or '"person": 1' in text, (tool, text)


# ---- the Reader ----------------------------------------------------------------------


READER_CALLS = [
    ("search_catalog", {"query": "secret"}),
    ("search_catalog", {"query": "garage"}),
    ("search_catalog", {"query": "", "domain": "person"}),
    ("search_catalog", {"query": "", "area": "Garage"}),
    ("search_catalog", {"query": "", "include_disabled": True, "limit": 500}),
    ("get_findings", {"include_flagged": True, "limit": 200}),
    ("get_findings", {"entity_id": "sensor.temp", "include_flagged": True}),
    ("get_findings", {"finding_type": "correlation", "window_days": 30}),
    ("ha_overview", {}),
    ("list_views", {}),
    ("get_timeseries", {"entity_id": "sensor.temp", "start": "2d"}),
    ("get_timeseries", {"entity_id": "sensor.temp", "start": "10d", "resolution": "hour"}),
    ("query_sql", {"sql": "SELECT * FROM entities"}),
    ("query_sql", {"sql": "SELECT * FROM statistics_meta"}),
    ("query_sql", {"sql": "SELECT DISTINCT statistic_id FROM statistics"}),
    ("query_sql", {"sql": "SELECT * FROM catalog_entity"}),
    (
        "query_sql",
        {"sql": "SELECT unnest(explained_by), unnest(entity_group) FROM catalog_finding"},
    ),
    ("query_sql", {"sql": "SELECT related_group FROM catalog_finding"}),
]


@pytest.mark.parametrize(("tool", "args"), READER_CALLS)
async def test_reader_answers_never_name_a_hidden_entity(
    data: DataAccess, tool: str, args: dict[str, Any]
) -> None:
    _, text = await _call(_server(data, "xomtra.Reader"), tool, args)
    assert not _leaks(text), text


# Other spellings of a hidden id: refused, or nothing found, never its data.
SPELLINGS = [
    "person.jana",
    "PERSON.JANA",
    "Person.Jana",
    " person.jana",
    "person.jana ",
    "person.jana\n",
    "person.jana\x00",
    "person.jan?",
    "person.*",
    "person.%",
    "person.jana' OR '1'='1",
    "device_tracker.phone",
    "sensor.temp' UNION SELECT * FROM states --",
]


@pytest.mark.parametrize("entity_id", SPELLINGS)
@pytest.mark.parametrize("tool", ["describe_entity", "get_timeseries", "get_findings"])
async def test_reader_cannot_reach_a_hidden_entity_by_its_spelling(
    data: DataAccess, tool: str, entity_id: str
) -> None:
    args: dict[str, Any] = {"entity_id": entity_id}
    if tool == "get_timeseries":
        args |= {"start": "3d", "resolution": "raw"}
    if tool == "get_findings":
        args |= {"include_flagged": True}
    error, text = await _call(_server(data, "xomtra.Reader"), tool, args)
    assert not _leaks(text.replace(entity_id, "").replace(entity_id.strip(), "")), text
    # No data of the hidden entities either (their states and statistics values).
    assert '"away"' not in text
    if tool == "get_timeseries" and not error:
        # Positive control of the shape: the visible entity has points in this answer.
        assert '"points": []' in text or '"points":[]' in text, text


async def test_visible_timeseries_has_points(data: DataAccess) -> None:
    """Positive control of the shape checked for hidden ids above."""
    _, text = await _call(
        _server(data, "xomtra.Reader"),
        "get_timeseries",
        {"entity_id": "sensor.temp", "start": "3d", "resolution": "raw"},
    )
    assert re.search(r'"points":\s*\[\s*\{', text), text


async def test_reader_overview_counts_only_what_it_may_see(data: DataAccess) -> None:
    """``ha_overview`` must not reveal the number of hidden entities by domain: the
    packaged policy refuses the tool to the Reader; should it ever allow it, the counts
    must come from the role's views."""
    error, text = await _call(_server(data, "xomtra.Reader"), "ha_overview", {})
    assert error or '"sensor": 1' in text, text
    assert '"person"' not in text
    assert '"device_tracker"' not in text


async def test_reader_finding_counts_exclude_hidden_findings(data: DataAccess) -> None:
    """The counts of ``get_findings`` come from the role's view: two of the three
    correlations involve a hidden entity, so the Reader counts one."""
    error, text = await _call(
        _server(data, "xomtra.Reader"), "get_findings", {"include_flagged": True}
    )
    assert not error, text
    assert '"correlation": {"total": 1' in text, text


# ---- SQL guard: every DuckDB function, as DuckDB renders it ----------------------------


def test_no_accepted_query_calls_a_denied_function_after_rendering() -> None:
    """The guard checks sqlglot's name of a function and runs sqlglot's rendering. For
    every function DuckDB has, an accepted query must not call a denied name once
    rendered (an alias or a transpiled function would slip past the name check)."""
    names = sorted(
        {
            r[0]
            for r in duckdb.connect()
            .execute("SELECT function_name FROM duckdb_functions()")
            .fetchall()
        }
    )
    assert len(names) > 500  # the engine's catalog, not an empty list
    slipped = []
    accepted = 0
    for name in names:
        for sql in (f"SELECT {name}(1)", f"SELECT {name}('a', 'b')", f"SELECT * FROM {name}()"):
            try:
                guarded = sqlguard.check(sql, frozenset({"entities"}), max_rows=10)
            except sqlguard.SQLRejected:
                continue
            except Exception:  # noqa: S112 - sqlglot cannot render it: not run
                continue
            accepted += 1
            called = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(", guarded.sql)
            slipped += [
                (name, guarded.sql) for c in called if sqlguard._DENIED_FUNCTION.match(c.lower())
            ]
    # Positive control: most functions are accepted and rendered, so the sweep checks them.
    assert accepted > 500, accepted
    assert slipped == []


@pytest.mark.parametrize(
    "sql",
    [
        # catalog and schema spelled in other ways
        'SELECT * FROM "lake"."silver"."states"',
        "SELECT * FROM lake . silver . states",
        'SELECT * FROM "lake.silver.states"',
        "FROM lake.silver.states",
        "SELECT * FROM (FROM lake.silver.states)",
        "SELECT * FROM entities, lake.silver.states",
        "SELECT * FROM entities WHERE entity_id IN (SELECT entity_id FROM lake.silver.states)",
        "SELECT (SELECT max(state) FROM lake.silver.states) FROM entities",
        "SELECT * FROM temp.main.states",
        "SELECT * FROM main.states",
        "SELECT * FROM memory.main.states",
        # names of the role's views that are not views of this role, other objects
        "SELECT * FROM duckdb_views",
        "SELECT * FROM information_schema.tables",
        "SELECT * FROM pg_catalog.pg_class",
        "SELECT * FROM sqlite_master",
        # set operations and CTEs that would reach the lake
        "SELECT entity_id FROM entities UNION SELECT entity_id FROM lake.silver.states",
        "WITH RECURSIVE r AS (SELECT 1 AS x UNION ALL SELECT x + 1 FROM r, lake.silver.states "
        "WHERE x < 2) SELECT * FROM r",
        "WITH states AS (SELECT * FROM lake.silver.states) SELECT * FROM states",
        # statements DuckDB accepts as "queries"
        "PIVOT lake.silver.states ON state",
        "SUMMARIZE lake.silver.states",
        "DESCRIBE lake.silver.states",
        "SHOW TABLES",
        "SELECT * FROM entities; SELECT * FROM lake.silver.states",
    ],
)
async def test_reader_never_reaches_the_lake_tables(data: DataAccess, sql: str) -> None:
    audit = MemoryAuditSink()
    error, text = await _call(_server(data, "xomtra.Reader", audit), "query_sql", {"sql": sql})
    assert error, text
    assert not _leaks(text.replace(sql, "")), text
    assert audit.records, "a refused query must be audited"
    assert all(r.outcome != "ok" and r.error for r in audit.records)
