"""Negative tests of get_brief (ADR 126 point H, RM-045), written by another session than
the author of the tool (ADR 103/104).

- H1: a Reader's briefing never mentions a person, a location, a lock or an entity the
  role hides, neither by name nor by counting it (own lake with such findings).
- H2: a real role without get_brief (policy file) neither lists nor calls the tool.
- H3: a role without the view catalog_finding gets no finding and no time of the last
  run; the role's row limit caps the named findings.
- Pin: which code reads the lake with the trusted cursor (no view filter), and that
  get_brief reads there only ``max(run_at)`` of ``catalog.analysis_run``.

The tests over a lake need the DuckDB extensions (CI); the H2 and pin tests do not.
"""

from __future__ import annotations

import ast
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from hacore import catalog, correlations
from hacore.lake import connect_local, install_extensions
from xomtra_mcp import brief
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.data import DataAccess
from xomtra_mcp.policy import Access
from xomtra_mcp.reader_filter import CachedReaderFilter, ReaderFilter
from xomtra_mcp.server import create_server

EXT = os.environ.get("XOMTRA_DUCKDB_EXTENSION_DIR") or None
ADMIN = ["xomtra.Admin"]
READER = ["xomtra.Reader"]
SRC = Path(__file__).resolve().parents[1] / "src" / "xomtra_mcp"
NOW = datetime.now(UTC).replace(microsecond=0)

# The Reader's default patterns of policy.yaml, as the admin page stores them.
READER_DENY = [
    "person.*",
    "device_tracker.*",
    "zone.*",
    "camera.*",
    "image.*",
    "lock.*",
    "alarm_control_panel.*",
    "*_location",
    "*_geocoded_location",
]

# entity_id, name, area, unit
VOICE_ENTITIES = [
    ("sensor.power", "Power", "Kitchen", "W"),
    ("person.petr", "Petr", None, None),
    ("device_tracker.petr_phone", "Petr phone", None, None),
    ("zone.home", "Home zone", None, None),
    ("sensor.petr_phone_geocoded_location", "Street address", None, None),
    ("sensor.car_location", "Car parking spot", None, None),
    ("lock.front_door", "Front door lock", "Hall", None),
    ("camera.garden", "Garden camera", "Garden", None),
    ("image.doorbell", "Doorbell snapshot", "Hall", None),
    ("alarm_control_panel.house", "House alarm", "Hall", None),
]
HIDDEN = [e for e in VOICE_ENTITIES if e[0] != "sensor.power"]
# Words that must never be spoken to a Reader: names and areas of hidden entities
# (only theirs: Kitchen is the area of the visible sensor) and every entity id.
FORBIDDEN = sorted(
    {name for _, name, _, _ in HIDDEN}
    | {"Garden", "Hall", "unlocked", "not_home"}
    | {eid for eid, *_ in VOICE_ENTITIES}
    | {eid.split(".")[0] + "." for eid, *_ in VOICE_ENTITIES}
)
POWER = "Power in Kitchen was higher than usual, about 900 W instead of 300 W."


# ---- an own lake with a person, locations, a lock and security devices --------------


def _seed_voice(catalog_path: str, data_path: str) -> None:
    con = connect_local(catalog_path, data_path, extension_dir=EXT)
    try:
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
        con.executemany(
            "INSERT INTO lake.silver.entities (entity_id, domain, name, area_name, "
            "unit_of_measurement, in_registry, disabled) "
            "VALUES (?, split_part(?, '.', 1), ?, ?, ?, TRUE, FALSE)",
            [(eid, eid, name, area, unit) for eid, name, area, unit in VOICE_ENTITIES],
        )
        con.execute(
            """CREATE TABLE lake.silver.states (
            entity_id VARCHAR, domain VARCHAR, state VARCHAR, state_value DOUBLE,
            is_missing BOOLEAN, attributes JSON, last_changed TIMESTAMPTZ,
            last_updated TIMESTAMPTZ, context_id VARCHAR, source VARCHAR)"""
        )
        con.executemany(
            "INSERT INTO lake.silver.states (entity_id, domain, state, is_missing, "
            "last_updated, last_changed) VALUES (?, split_part(?, '.', 1), 'on', FALSE, ?, ?)",
            [(eid, eid, NOW, NOW) for eid, *_ in VOICE_ENTITIES],
        )
        con.execute(
            """CREATE TABLE lake.silver.statistics (
            statistic_id VARCHAR, period VARCHAR, period_start TIMESTAMPTZ, mean DOUBLE,
            min DOUBLE, max DOUBLE, state DOUBLE, sum DOUBLE, last_reset TIMESTAMPTZ,
            source VARCHAR)"""
        )
        con.execute(
            """CREATE TABLE lake.silver.statistics_meta (
            statistic_id VARCHAR, source VARCHAR, name VARCHAR, unit_of_measurement VARCHAR,
            unit_class VARCHAR, has_mean BOOLEAN, has_sum BOOLEAN, mean_type INTEGER)"""
        )
        catalog.profile(con, now=NOW)
        when = {"period_start": NOW - timedelta(hours=3), "period_end": NOW - timedelta(hours=2)}
        # The hidden findings score higher, so an unfiltered briefing names them first.
        anomalies = [
            {
                **when,
                "finding_id": "v-power",
                "entity_id": "sensor.power",
                "metric": "mean",
                "score": 3.0,
                "observed": 900.0,
                "expected": 300.0,
                "n_eff": 20,
                "rank": 9,
                "flags": [],
            }
        ] + [
            {
                **when,
                "finding_id": f"v-{eid}",
                "entity_id": eid,
                "metric": "share",
                "state": "unlocked" if eid.startswith("lock.") else "not_home",
                "score": 9.0 - i,
                "n_eff": 20,
                "rank": i + 1,
                "flags": [],
            }
            for i, (eid, *_) in enumerate(h for h in HIDDEN if not h[0].startswith("device_"))
        ]
        correlations.write_findings(
            con,
            anomalies,
            window_days=7,
            period_start=None,
            period_end=None,
            method="voice test",
            now=NOW,
            finding_type="anomaly",
        )
        changes = [
            {
                **when,
                "finding_id": "v-cp-person",
                "entity_id": "person.petr",
                "metric": "share",
                "state": "home",
                "score": 5.0,
                "observed": 0.9,
                "expected": 0.2,
                "rank": 1,
                "flags": [],
            },
            {
                **when,
                "finding_id": "v-cp-tracker",
                "entity_id": "device_tracker.petr_phone",
                "metric": "share",
                "state": "not_home",
                "score": -5.0,
                "rank": 2,
                "flags": [],
            },
        ]
        correlations.write_findings(
            con,
            changes,
            window_days=30,
            period_start=None,
            period_end=None,
            method="voice test",
            now=NOW,
            finding_type="change_point",
        )
        # Correlations of the visible sensor with hidden partners, on either side.
        base = {"metric": "mean", "related_metric": "share", "lag_hours": 0, "flags": []}
        pairs = [
            ("sensor.power", "lock.front_door"),
            ("device_tracker.petr_phone", "sensor.power"),
            ("sensor.power", "zone.home"),
            ("sensor.car_location", "sensor.power"),
        ]
        correlations.write_findings(
            con,
            [
                {
                    **base,
                    "finding_id": f"v-c{i}",
                    "entity_id": a,
                    "related_entity_id": b,
                    "score": 0.8,
                    "q_value": 1e-6,
                    "n_eff": 500,
                    "rank": i + 1,
                }
                for i, (a, b) in enumerate(pairs)
            ],
            window_days=30,
            period_start=NOW - timedelta(days=30),
            period_end=NOW,
            method="voice test",
            now=NOW,
        )
    finally:
        con.close()


@pytest.fixture(scope="session")
def voice_lake(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, str]:
    install_extensions(EXT)
    base: Path = tmp_path_factory.mktemp("voice-lake")
    paths = str(base / "c.ducklake"), str(base / "data") + "/"
    _seed_voice(*paths)
    return paths


@pytest.fixture
def voice(voice_lake: tuple[str, str]) -> Iterator[DataAccess]:
    access = DataAccess.local(*voice_lake, extension_dir=EXT, timezone="Europe/Prague")
    try:
        yield access
    finally:
        access.close()


def server(
    data: DataAccess,
    roles: list[str],
    *,
    reader: ReaderFilter | None = None,
    policy_file: Path | None = None,
    audit: MemoryAuditSink | None = None,
) -> Any:
    settings = Settings(
        auth_mode="none", host="127.0.0.1", dev_roles=roles, policy_file=policy_file
    )
    grants = CachedReaderFilter((lambda: {READER[0]: reader}) if reader else None)
    return create_server(
        settings, data=data, audit=audit or MemoryAuditSink(), reader_filter=grants
    )


async def brief_of(srv: Any, period: str = "week") -> dict[str, Any]:
    async with Client(srv) as client:
        result: dict[str, Any] = (await client.call_tool("get_brief", {"period": period})).data
        return result


def spoken(result: dict[str, Any]) -> str:
    """Everything the tool returns that may be read out."""
    return " ".join([result["speech"], *result["sentences"]])


def leaks(text: str) -> list[str]:
    return [w for w in FORBIDDEN if w.casefold() in text.casefold()]


# ---- H1 ------------------------------------------------------------------------------


async def test_h1_the_lake_is_not_empty_for_admin(voice: DataAccess) -> None:
    """Control: without the Reader's filter the briefing does name the hidden entities,
    so the H1 tests below are not passing on an empty lake."""
    admin = await brief_of(server(voice, ADMIN))
    assert leaks(spoken(admin))
    assert admin["sentences"][0].startswith("In the last week the analysis found 9 unusual")


@pytest.mark.parametrize("period", ["day", "week"])
async def test_h1_reader_hears_no_person_location_lock_or_camera(
    voice: DataAccess, period: str
) -> None:
    result = await brief_of(server(voice, READER), period)
    assert leaks(spoken(result)) == []
    label = "day" if period == "day" else "week"
    # Neither named nor counted: one visible finding, so "1 unusual reading" and no
    # change or pattern (all of them involve a hidden entity).
    assert result["sentences"] == [
        f"In the last {label} the analysis found 1 unusual reading.",
        POWER,
    ]


async def test_h1_admin_page_setting_hides_more_from_reader(voice: DataAccess) -> None:
    """An entity hidden on the admin page (ADR 097) is hidden from the briefing too."""
    reader = ReaderFilter.build([*READER_DENY, "sensor.power"])
    result = await brief_of(server(voice, READER, reader=reader))
    assert result["sentences"] == ["Nothing new or unusual in the last week."]
    assert "Power" not in spoken(result)


async def test_h1_without_catalog_names_no_entity_id_is_spoken(voice: DataAccess) -> None:
    """A Reader without the view catalog_entity gets no names; the tool must not fall
    back on entity ids."""
    views = ["entities", "states", "statistics", "statistics_meta", "catalog_finding"]
    result = await brief_of(
        server(voice, READER, reader=ReaderFilter.build(READER_DENY, views=views))
    )
    assert leaks(spoken(result)) == []
    assert "Power" not in spoken(result)
    assert result["sentences"] == [
        "In the last week the analysis found 1 unusual reading.",
        "One sensor was higher than usual, about 900 instead of 300.",
    ]


async def test_h1_policy_file_role_hiding_the_sensor(voice: DataAccess, tmp_path: Path) -> None:
    """A role of a policy file hides by its own patterns, independent of the Reader."""
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "roles:\n  household.Voice:\n    tools: [get_brief]\n"
        "    views: [catalog_finding, catalog_entity]\n"
        "    deny_entities: ['sensor.*', 'lock.*']\n    max_rows: 50\n",
        "utf-8",
    )
    result = await brief_of(server(voice, ["household.Voice"], policy_file=policy))
    text = spoken(result)
    for word in ("Power", "Kitchen", "Front door lock", "Car parking spot", "Street address"):
        assert word not in text
    # Its own denials apply (what it does not hide is its owner's call): the five
    # anomalies outside sensor.* and lock.* (person, zone, camera, image, alarm), two
    # changes, no correlation (all pair the hidden sensor.power).
    assert result["sentences"][0] == (
        "In the last week the analysis found 5 unusual readings and 2 lasting changes."
    )


# ---- H2 ------------------------------------------------------------------------------


def _offline_data() -> DataAccess:
    """A data access that fails when it is read: H2 must refuse before any read."""
    con = MagicMock()
    con.cursor.side_effect = AssertionError("the lake was read")
    return DataAccess(con)


OLD_READER = """roles:
  xomtra.Reader:
    tools: [whoami, server_info, search_catalog, describe_entity, list_views,
            get_timeseries, query_sql, get_findings, get_weekly_summary]
    views: [entities, states, catalog_entity, catalog_finding, catalog_finding_weekly]
    deny_entities: ['person.*']
    max_rows: 1000
  household.Findings:
    tools: [get_findings, GET_BRIEF, 'get_brief ', get-brief, get_brief*, brief]
    views: ['*']
    max_rows: 1000
"""


@pytest.mark.parametrize("role", ["xomtra.Reader", "household.Findings"])
async def test_h2_role_without_get_brief_does_not_list_or_call_it(
    tmp_path: Path, role: str
) -> None:
    """A Reader of a policy file written before get_brief (XOMTRA_POLICY_FILE), and a
    role listing only look-alike names, neither list the tool nor may call it; the
    refusal is audited and nothing is read."""
    policy = tmp_path / "policy.yaml"
    policy.write_text(OLD_READER, "utf-8")
    audit = MemoryAuditSink()
    srv = server(_offline_data(), [role], policy_file=policy, audit=audit)
    async with Client(srv) as client:
        names = {t.name for t in await client.list_tools()}
        assert "get_findings" in names
        assert "get_brief" not in names
        with pytest.raises(ToolError, match="Access denied"):
            await client.call_tool("get_brief", {"period": "day"})
    denied = [r for r in audit.records if r.tool == "get_brief"]
    assert [(r.decision, r.outcome) for r in denied] == [("denied", "denied")]


async def test_h2_role_without_get_brief_unknown_and_no_role(tmp_path: Path) -> None:
    """A role missing from the policy and a caller with no role at all: whoami only."""
    for roles in (["household.Unknown"], []):
        srv = server(_offline_data(), roles)
        async with Client(srv) as client:
            assert "get_brief" not in {t.name for t in await client.list_tools()}
            with pytest.raises(ToolError, match="Access denied"):
                await client.call_tool("get_brief", {})


# ---- H3 ------------------------------------------------------------------------------

READER_VIEWS_WITHOUT_FINDINGS = [
    "entities",
    "states",
    "statistics",
    "statistics_meta",
    "catalog_entity",
    "catalog_finding_weekly",
]


async def test_h3_reader_without_catalog_finding_hears_no_finding_and_no_run_time(
    data: DataAccess, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The admin page takes catalog_finding from the Reader: no finding, no count and no
    time of the last run, not even through the weekly snapshot it still reads."""
    monkeypatch.setattr(brief, "STALE_AFTER", timedelta(0))  # any run is "old"
    control = await brief_of(server(data, READER))
    assert control["sentences"][-1].startswith("The last analysis ran")
    reader = ReaderFilter.build(READER_DENY, views=READER_VIEWS_WITHOUT_FINDINGS)
    result = await brief_of(server(data, READER, reader=reader))
    assert result["sentences"] == ["There are no analysis results to report yet."]
    assert "analysis ran" not in spoken(result)


async def test_h3_policy_role_without_catalog_finding(
    data: DataAccess, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(brief, "STALE_AFTER", timedelta(0))
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "roles:\n  household.Voice:\n    tools: [get_brief]\n"
        "    views: [catalog_entity, catalog_finding_weekly, entities]\n    max_rows: 1000\n",
        "utf-8",
    )
    result = await brief_of(server(data, ["household.Voice"], policy_file=policy))
    assert result["sentences"] == ["There are no analysis results to report yet."]


async def test_h3_row_limit_of_a_policy_role(data: DataAccess, tmp_path: Path) -> None:
    """max_rows 1 of a role: at most one finding is named, however many are new."""
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "roles:\n  household.Voice:\n    tools: [get_brief]\n"
        "    views: [catalog_finding, catalog_entity]\n    max_rows: 1\n",
        "utf-8",
    )
    wide = await brief_of(server(data, ADMIN))
    result = await brief_of(server(data, ["household.Voice"], policy_file=policy))
    assert len(_named(result)) == 1
    assert len(_named(wide)) > 1


def _named(result: dict[str, Any]) -> list[str]:
    """Sentences that name one finding."""
    marks = ("than usual", "lastingly", "move together")
    return [s for s in result["sentences"][1:] if any(m in s for m in marks)]


# ---- pin of the trusted reads (request of the AI review of #316) ----------------------

# Every function that opens the trusted cursor (whole lake, no view filter of the role).
# A new entry needs a review: what it reads is not filtered by the caller's role.
TRUSTED_READERS = {
    ("data.py", "DataAccess._last_run_at"),
    ("data.py", "DataAccess._last_runs"),
    # Admin GUI (separate service behind the admin sign-in, not reachable through MCP).
    ("admin/analysis.py", "current_findings"),
    ("admin/analysis.py", "run_confidence"),
    ("admin/analysis.py", "run_limits"),
    ("admin/diagnostics.py", "_lake"),
    ("admin/reader.py", "domain_counts"),
    ("admin/reader.py", "pattern_counts"),
    ("admin/reader.py", "search"),
    ("admin/status.py", "catalog_kinds"),
    ("admin/status.py", "catalog_profiled"),
    ("admin/status.py", "catalog_rows"),
    ("admin/status.py", "drift_counts"),
    ("admin/status.py", "drift_rows"),
    ("admin/status.py", "lake_overview"),
    ("admin/status.py", "table_sizes"),
}
# MCP tool code may read catalog.analysis_run only through these statements.
ANALYSIS_RUN_SQL = {
    "DataAccess._last_runs": "SELECT {columns} FROM lake.catalog.analysis_run "
    "WHERE finding_type = 'correlation' ORDER BY window_days DESC",
    # ADR 135: the name of the run record, used only by freshness.oldest_run (the
    # oldest of the last runs per required part, an aggregate) for get_brief and for a
    # role that may read catalog_finding.
    "run_record": "{columns}.catalog.analysis_run",
}


def _functions(tree: ast.Module) -> Iterator[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    """Every function at any depth (also under if/try, nested or in a class), with
    its dotted path; a nested function is listed on its own and inside its parent."""

    def walk(node: ast.AST, prefix: str) -> Iterator[tuple[str, Any]]:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield f"{prefix}{child.name}", child
                yield from walk(child, f"{prefix}{child.name}.")
            elif isinstance(child, ast.ClassDef):
                yield from walk(child, f"{prefix}{child.name}.")
            else:
                yield from walk(child, prefix)

    yield from walk(tree, "")


def _opens_trusted(fn: ast.AST) -> bool:
    """Any reference: an attribute or a bare name, also one handed on without a call,
    and a string naming it (getattr). Nested functions are counted in their parent."""
    for n in ast.walk(fn):
        if isinstance(n, ast.Attribute) and n.attr == "trusted_cursor":
            return True
        if isinstance(n, ast.Name) and n.id == "trusted_cursor":
            return True
        text = n.value if isinstance(n, ast.Constant) and isinstance(n.value, str) else ""
        if "trusted_cursor" in text or text.endswith("trusted_"):
            return True
    return False


def _innermost(found: set[tuple[str, str]]) -> set[tuple[str, str]]:
    """Drop a function whose reference is only inside a nested function it holds."""
    return {
        (mod, name)
        for mod, name in found
        if not any(m == mod and other.startswith(name + ".") for m, other in found)
    }


def _trusted_readers() -> set[tuple[str, str]]:
    found = set()
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        for name, fn in _functions(ast.parse(path.read_text("utf-8"))):
            if _opens_trusted(fn):
                found.add((rel, name))
    return _innermost(found)


def test_pin_who_opens_the_trusted_cursor() -> None:
    """Every function that reads the lake past the caller's views is listed above; MCP
    tool code may do it only for the aggregate run records."""
    assert _trusted_readers() == TRUSTED_READERS


def _sql_text(node: ast.AST) -> str:
    """A string constant or f-string, with each placeholder written as {columns}."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            str(v.value) if isinstance(v, ast.Constant) else "{columns}" for v in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _sql_text(node.left) + _sql_text(node.right)
    return ""


def test_pin_analysis_run_reads_of_mcp_code() -> None:
    """Outside the admin GUI only the two pinned statements name catalog.analysis_run
    (any case, any string, not only in a FROM), and get_brief's is the aggregate
    max(run_at), nothing per run. Every statement of a function is compared."""
    seen: dict[str, set[str]] = {}
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel.startswith("admin/"):
            continue
        tree = ast.parse(path.read_text("utf-8"))
        for name, fn in _functions(tree):
            texts = {t for node in ast.walk(fn) if "analysis_run" in (t := _sql_text(node)).lower()}
            # Parts of one concatenated statement are inside the whole one.
            whole = {t for t in texts if not any(t != o and t in o for o in texts)}
            if whole:
                seen[name] = whole
        # Anywhere in the module (class body, if block, expression, constant): no
        # statement on the run table besides the pinned ones.
        everywhere = {t for n in ast.walk(tree) if "analysis_run" in (t := _sql_text(n)).lower()}
        outer = {t for t in everywhere if not any(t != o and t in o for o in everywhere)}
        assert outer <= set(ANALYSIS_RUN_SQL.values()), (rel, outer)
    # A nested function's statements also appear under its parent; keep the innermost.
    inner = {n: t for n, t in seen.items() if not any(o.startswith(n + ".") for o in seen)}
    assert inner == {name: {sql} for name, sql in ANALYSIS_RUN_SQL.items()}


class _FakeCursor:
    def __init__(self, log: list[str]) -> None:
        self.log = log
        self.description: list[Any] = []

    def execute(self, sql: str, *_: Any) -> _FakeCursor:
        self.log.append(" ".join(sql.split()))
        return self

    def fetchone(self) -> tuple[Any, ...]:
        return (1,)

    def fetchall(self) -> list[Any]:
        return []

    def interrupt(self) -> None:
        pass


def _spied(monkeypatch: pytest.MonkeyPatch) -> tuple[DataAccess, list[str], list[str]]:
    filtered: list[str] = []
    trusted: list[str] = []
    data = DataAccess(MagicMock())

    @contextmanager
    def view_cursor(_access: Access) -> Iterator[_FakeCursor]:
        yield _FakeCursor(filtered)

    @contextmanager
    def trusted_cursor() -> Iterator[_FakeCursor]:
        yield _FakeCursor(trusted)

    monkeypatch.setattr(data, "_cursor", view_cursor)
    monkeypatch.setattr(data, "trusted_cursor", trusted_cursor)
    return data, filtered, trusted


def _access(views: set[str], max_rows: int = 100) -> Access:
    return Access(
        roles=("custom",),
        tools=frozenset({"get_brief"}),
        views=frozenset(views),
        max_rows=max_rows,
        known_views=frozenset({"catalog_entity", "catalog_finding", "catalog_finding_weekly"}),
    )


def test_pin_get_brief_trusted_read_is_only_the_last_run_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data, filtered, trusted = _spied(monkeypatch)
    data.get_brief(_access({"catalog_finding", "catalog_entity"}), period="week")
    assert trusted == [
        "SELECT run_at FROM (SELECT CASE WHEN count(*) = 2 THEN min(last_run) END AS run_at "
        "FROM (SELECT max(run_at) AS last_run FROM lake.catalog.analysis_run WHERE "
        "finding_type IN ('correlation', 'anomaly') GROUP BY finding_type) HAVING count(*) > 0)"
    ]
    # Findings only through the filtered view, never the lake table itself.
    assert not any("lake." in sql for sql in filtered)
    assert any("FROM catalog_finding AS f" in sql for sql in filtered)


@pytest.mark.parametrize(
    "views", [set(), {"catalog_entity"}, {"catalog_finding_weekly", "catalog_entity"}]
)
def test_pin_no_trusted_read_without_catalog_finding(
    monkeypatch: pytest.MonkeyPatch, views: set[str]
) -> None:
    data, filtered, trusted = _spied(monkeypatch)
    result = data.get_brief(_access(views), period="day")
    assert trusted == []
    assert not any("catalog_finding" in sql for sql in filtered)
    assert result["sentences"] == ["There are no analysis results to report yet."]


def test_pin_no_trusted_read_with_zero_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    data, filtered, trusted = _spied(monkeypatch)
    data.get_brief(_access({"catalog_finding", "catalog_entity"}, max_rows=0))
    assert trusted == []
    assert not any("catalog_finding" in sql for sql in filtered)


def test_pin_row_cap_is_the_smaller_of_role_and_brief(monkeypatch: pytest.MonkeyPatch) -> None:
    for max_rows, cap in ((3, 3), (100_000, 50)):
        data, filtered, _ = _spied(monkeypatch)
        data.get_brief(_access({"catalog_finding"}, max_rows=max_rows))
        rows = [sql for sql in filtered if "ORDER BY" in sql]
        assert len(rows) == 1
        assert rows[0].endswith(f"LIMIT {cap}")
