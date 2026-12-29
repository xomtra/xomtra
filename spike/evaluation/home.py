"""A synthetic home with the nightly analyses done, as the lake of an instance (ADR 138).

The home comes from the generator the analyses of xomtra are tested with. The branches
differ by the findings, so those are not planted: the real analyses make them.
"""

import hashlib
import json
import os
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from importlib.metadata import version

import duckdb
import numpy as np
import yaml
from fastmcp import FastMCP

from hacore import anomalies, catalog, correlations, findings
from hacore.synthetic.generator import Household, HouseholdSpec, generate
from spike.evaluation.harness import BRANCHES, RunInvalid, branches, sha
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.data import KNOWN_VIEWS, VIEWS, DataAccess, lockdown
from xomtra_mcp.guidelines import Guidelines
from xomtra_mcp.policy import Policy, RoleGrant
from xomtra_mcp.reader_filter import CachedReaderFilter
from xomtra_mcp.server import create_server

START = datetime(2025, 1, 6, tzinfo=UTC)
DAYS = 60
# This home has what the questions need: a level that changes for good and a sensor that drops
# to zero, both found by the analyses.
SEED = 29
UNITS = {
    "temperature": "°C",
    "humidity": "%",
    "co2": "ppm",
    "power": "W",
    "energy": "kWh",
}
TABLES = """
CREATE SCHEMA lake.silver;
CREATE TABLE lake.silver.statistics (statistic_id VARCHAR, period VARCHAR,
    period_start TIMESTAMPTZ, mean DOUBLE, min DOUBLE, max DOUBLE, state DOUBLE, sum DOUBLE,
    last_reset TIMESTAMPTZ, source VARCHAR);
CREATE TABLE lake.silver.states (entity_id VARCHAR, domain VARCHAR, state VARCHAR,
    state_value DOUBLE, is_missing BOOLEAN, attributes JSON, last_changed TIMESTAMPTZ,
    last_updated TIMESTAMPTZ, context_id VARCHAR, source VARCHAR);
CREATE TABLE lake.silver.entities (entity_id VARCHAR, domain VARCHAR, name VARCHAR,
    platform VARCHAR, device_id VARCHAR, device_name VARCHAR, manufacturer VARCHAR,
    model VARCHAR, area_id VARCHAR, area_name VARCHAR, floor_id VARCHAR, floor_name VARCHAR,
    label_ids VARCHAR[], unit_of_measurement VARCHAR, device_class VARCHAR,
    state_class VARCHAR, entity_category VARCHAR, disabled BOOLEAN, hidden BOOLEAN,
    in_registry BOOLEAN, has_statistics BOOLEAN);
CREATE TABLE lake.silver.statistics_meta (statistic_id VARCHAR, source VARCHAR, name VARCHAR,
    unit_of_measurement VARCHAR, unit_class VARCHAR, has_mean BOOLEAN, has_sum BOOLEAN,
    mean_type INTEGER);
CREATE TABLE lake.silver.registry_current (registry VARCHAR, item_id VARCHAR, payload JSON,
    valid_from TIMESTAMPTZ);
"""


def household(seed: int = SEED) -> Household:
    spec = HouseholdSpec(
        archetype="house_heat_pump",
        n_series=60,
        days=DAYS,
        start=START,
        seed=seed,
        climate="europe_central",
        events=True,
        presence=1.0,
    )
    return generate(spec)


def unit(entity_id: str) -> str | None:
    return UNITS.get(entity_id.rpartition("_")[2])


def write(con: duckdb.DuckDBPyConnection, home: Household) -> None:
    """The silver tables. A share of an hour becomes an "on" and an "off" row."""
    con.execute(TABLES)
    names = {area.area_id: area.names[0] for area in home.areas}
    for area_id, name in names.items():
        con.execute(
            "INSERT INTO lake.silver.registry_current VALUES ('areas', ?, ?, NULL)",
            [area_id, json.dumps({"name": name})],
        )
    hours = home.grid.hours.astype("datetime64[us]")
    for column, series in enumerate(home.grid.series):
        value = home.grid.values[:, column]
        there = ~np.isnan(value)
        entity, area = series.entity_id, home.ha_area.get(series.entity_id)
        domain, _, name = entity.partition(".")
        kind = name.rpartition("_")[2]
        state_class = {"mean": "measurement", "delta": "total_increasing"}.get(series.metric)
        device_class = kind if kind in UNITS else None
        con.execute(
            "INSERT INTO lake.silver.entities (entity_id, domain, name, area_id, area_name, "
            "label_ids, unit_of_measurement, device_class, state_class, in_registry, "
            "has_statistics) VALUES (?, ?, ?, ?, ?, [], ?, ?, ?, TRUE, ?)",
            [
                *(entity, domain, name.replace("_", " "), area, names.get(area or "")),
                *(unit(entity), device_class, state_class, state_class is not None),
            ],
        )
        if state_class is None:
            began = hours[there]
            share = np.clip(value[there], 0, 1)
            ended = began + (np.round(share * 3599) * 1_000_000 + 1).astype("timedelta64[us]")
            rows = {
                "hour": np.concatenate([began, ended, hours[~there]]),
                "state": np.repeat(
                    ["on", "off", "unavailable"], [len(began)] * 2 + [(~there).sum()]
                ),
            }
            con.execute(
                "INSERT INTO lake.silver.states (entity_id, domain, state, is_missing, "
                "last_changed, last_updated) SELECT $id, $domain, state, "
                "state = 'unavailable', hour::TIMESTAMPTZ, hour::TIMESTAMPTZ FROM rows",
                {"id": entity, "domain": domain},
            )
            continue
        measured = series.metric == "mean"
        con.execute(
            "INSERT INTO lake.silver.statistics_meta "
            "VALUES (?, 'recorder', NULL, ?, NULL, ?, ?, ?)",
            [entity, unit(entity), measured, not measured, int(measured)],
        )
        total = np.cumsum(np.clip(np.nan_to_num(value), 0, None))
        rows = {"hour": hours[there], "value": (value if measured else total)[there]}  # noqa: F841
        con.execute(
            "INSERT INTO lake.silver.statistics (statistic_id, period, period_start, mean, sum) "
            "SELECT $id, 'hour', hour::TIMESTAMPTZ, if($mean, value, NULL), "
            "if($mean, NULL, value) FROM rows",
            {"id": entity, "mean": measured},
        )


def fingerprint(con: duckdb.DuckDBPyConnection) -> str:
    """Of every row of every table and view of the lake, in any order: also of the findings."""
    if con.execute("SELECT current_setting('TimeZone')").fetchone() != ("UTC",):
        con.execute("SET TimeZone = 'UTC'")  # refused by a locked connection, which has UTC
    tables = con.execute(
        "SELECT schema_name || '.' || table_name FROM duckdb_tables() "
        "WHERE database_name = 'lake' UNION ALL "
        "SELECT schema_name || '.' || view_name FROM duckdb_views() "
        "WHERE database_name = 'lake' AND NOT internal ORDER BY 1"
    ).fetchall()
    count = "SELECT count(*), sum(md5_number_lower(r::VARCHAR)::HUGEINT)::VARCHAR FROM lake."
    found = [(name, con.execute(f"{count}{name} AS r").fetchall()) for (name,) in tables]
    return hashlib.sha256(repr(found).encode()).hexdigest()


def analyse(con: duckdb.DuckDBPyConnection, home: Household) -> None:
    """The nightly analyses with their own defaults, an hour after the last value."""
    now = START + timedelta(days=DAYS, hours=1)
    zone, outside = home.spec.timezone, home.outside_temp
    catalog.profile(con, now=now)
    found = correlations.CorrelationParams(outside_temp=outside, timezone=zone)
    correlations.run(con, found, now=now)
    single = anomalies.AnomalyParams(outside_temp=outside, timezone=zone)
    anomalies.run(con, single, now=now)
    findings.snapshot_week(con, timezone=zone, now=now)


def scratch() -> tempfile.TemporaryDirectory[str]:
    """For the files of a lake. DuckDB would put what does not fit into the memory into the
    current folder, which is the public repository."""
    return tempfile.TemporaryDirectory(prefix="xomtra-evaluation-")


def lake(home: Household, spill: str = "") -> duckdb.DuckDBPyConnection:
    """In memory; every view of the server is there. Without ``spill`` it writes no file."""
    con = duckdb.connect(config={"temp_directory": spill})
    con.execute("SET TimeZone = 'UTC'")
    con.execute("ATTACH ':memory:' AS lake")
    write(con, home)
    analyse(con, home)
    for view in VIEWS.values():
        con.execute(f"SELECT 1 FROM lake.{view.source} LIMIT 0")  # noqa: S608 (fixed names)
    return con


@dataclass(frozen=True)
class Place:
    """An instance in this process: the server of every branch, and what it runs on."""

    servers: dict[str, FastMCP]
    instance: Callable[[], dict[str, str]]
    grants: Mapping[str, RoleGrant] = field(default_factory=branches)
    views: frozenset[str] = KNOWN_VIEWS  # all that the server knows
    roles: Mapping[str, str] = field(
        default_factory=lambda: {name: f"evaluation.{name}" for name in branches()}
    )


def not_installed() -> None:
    """Refused in the environment of an installation: the server would read its settings, and
    with them the texts and filters in its database."""
    if found := sorted(name for name in os.environ if name.upper().startswith("XOMTRA_")):
        raise RunInvalid(f"the environment has settings of an installation: {found}")


@contextmanager
def place(names: Sequence[str]) -> Iterator[Place]:
    """The home, made anew in memory. Nobody else has the connection to write to it."""
    not_installed()
    with scratch() as folder, lake(household(), folder) as con:
        lockdown(con, [])
        yield served(con, names)


def served(
    con: duckdb.DuckDBPyConnection,
    names: Sequence[str],
    data: Callable[[], str] | None = None,
) -> Place:
    """``data`` says which data they are, when they are too many to look at every row."""
    policy = Policy.parse(yaml.safe_load(BRANCHES))
    access = DataAccess(con)
    servers = {
        name: create_server(
            Settings(auth_mode="none", host="127.0.0.1", dev_roles=[f"evaluation.{name}"]),
            data=access,
            audit=MemoryAuditSink(),
            policy=policy,
            guidelines=Guidelines(None),
            reader_filter=CachedReaderFilter(None),
        )
        for name in names
    }
    about = {"version": version("xomtra-mcp"), "policy": sha(BRANCHES)}
    return Place(servers, lambda: {**about, "data": data() if data else fingerprint(con)})
