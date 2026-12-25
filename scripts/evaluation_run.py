#!/usr/bin/env python3
"""The nightly analyses on a fixed synthetic set, for the check ``evaluation`` (ADR 134).

    python scripts/evaluation_run.py build --out inputs
    python scripts/evaluation_run.py run --inputs inputs --out outputs.json

``build`` writes the households as DuckDB files shaped like the silver layer. ``run``
starts the nightly job on each of them through its own entry points
(``xomtra_ingest.tasks``: catalog profile, correlations of every window, anomalies and
change points, weekly snapshot) with the default settings, so a changed default counts as
a changed calculation, and writes every row of the result tables.

Both commands always come from the base branch. ``run`` executes with the packages of the
base branch or of the pull request; it uses nothing of them but the four task functions,
the lake they open and the clock.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import numpy as np

WINTER, SUMMER = datetime(2025, 1, 6, tzinfo=UTC), datetime(2025, 7, 7, tzinfo=UTC)
# archetype, series, days, start, seed, outside temperature and presence entity known.
# Chosen for the paths they take, not for a rate: anomalies held by the weather rule and
# merged into change points, the longest window (366 days), a short history, no outside
# temperature. No gate uses these seeds.
HOUSEHOLDS: dict[str, tuple[str, int, int, datetime, int, bool]] = {
    "heating_starts": ("house_heat_pump", 100, 91, SUMMER, 305, True),
    "heating_starts_2": ("house_heat_pump", 100, 91, SUMMER, 307, True),
    "heating_ends": ("house_pv_battery", 100, 91, WINTER, 307, True),
    "apartment": ("apartment", 100, 91, WINTER, 301, True),
    "whole_year": ("house_heat_pump", 100, 366, WINTER, 302, True),
    "power_user": ("power_user", 200, 120, WINTER, 304, True),
    "short_history": ("minimalist", 30, 45, WINTER, 305, False),
}
TABLES = ("finding", "analysis_run", "finding_weekly", "entity", "drift")
# The window depends on the memory of the host (ADR 078): a fixed host size keeps the
# result the same on every machine; the budget stays at its default, which is under test.
HOST_MIB = 16384
PARALLEL = 3  # households at a time
# These run on the same database three times: a week before with another window, an hour
# before and now. What a run does with stored results (findings replaced or of a window no
# longer used, the next weekly snapshot and the same one again, drift) counts too.
MORE_RUNS = ("apartment", "heating_starts_2")
# Limits no household comes near and the defaults of the analysis settings, compared by
# their value (module of the analysis, name; prefix of the setting).
LIMITS = (
    ("correlations", "MAX_SERIES"),
    ("correlations", "CLOCK_SHARE"),
    ("correlations", "DUPLICATE_R"),
    ("correlations", "MAX_GROUP_MEMBERS"),
    ("significance", "UNSTABLE_MIN_R"),
    ("usefulness", "DUPLICATE_R"),
    ("usefulness", "MISSING_OVERLAP"),
)
SETTINGS = ("analysis_", "anomal", "catalog_", "changepoint_", "correlation", "findings_")


def _edge_cases(con: duckdb.DuckDBPyConnection) -> None:
    """Entities the generator has none of, at the limits of the cleaning: a state with five
    values, a sensor whose data end 66 hours before the run (the limit is 72; silent for the
    catalog after 48), one with 24
    of every 40 hours, 27 with the filled ones (the limit is 70 %), and a number known from
    its states only."""
    con.execute(
        """CREATE TEMP TABLE source AS SELECT statistic_id AS id, period_start AS h, mean AS v,
          ntile(5) OVER (ORDER BY mean, period_start) AS fifth,
          max(period_start) OVER () AS last
        FROM silver.statistics WHERE statistic_id = (
          SELECT min(statistic_id) FROM silver.statistics
          WHERE mean IS NOT NULL AND contains(statistic_id, 'temperature')
            AND statistic_id <> 'sensor.outdoor_temperature');
        INSERT INTO silver.states (entity_id, domain, state, is_missing, last_updated)
          SELECT 'sensor.heating_mode', 'sensor', 'mode_' || fifth, FALSE, h FROM source;
        INSERT INTO silver.states
            (entity_id, domain, state, state_value, is_missing, last_updated)
          SELECT 'sensor.number', 'sensor', round(v, 2)::VARCHAR, round(v, 2), FALSE, h
          FROM source;
        INSERT INTO silver.statistics (statistic_id, period, period_start, mean)
          SELECT 'sensor.stopped', 'hour', h, v * 2 + hour(h) % 3 FROM source
          WHERE h <= last - INTERVAL 66 HOUR;
        INSERT INTO silver.states
            (entity_id, domain, state, state_value, is_missing, last_updated)
          SELECT 'sensor.stopped', 'sensor', (v * 2)::VARCHAR, v * 2, FALSE, h FROM source
          WHERE h <= last - INTERVAL 66 HOUR;
        INSERT INTO silver.statistics (statistic_id, period, period_start, mean)
          SELECT 'sensor.patchy', 'hour', h, v * 3 + hour(h) % 5 FROM source
          WHERE date_diff('hour', h, last) % 40 < 24;
        INSERT INTO silver.entities (entity_id, domain, name, state_class, label_ids, in_registry)
          VALUES ('sensor.heating_mode', 'sensor', 'heating mode', NULL, [], TRUE),
                 ('sensor.number', 'sensor', 'number', 'measurement', [], TRUE),
                 ('sensor.stopped', 'sensor', 'stopped', 'measurement', [], TRUE),
                 ('sensor.patchy', 'sensor', 'patchy', 'measurement', [], TRUE);
        DROP TABLE source"""
    )


# Two sensors that follow each other, for each reason why such a relation is trivial
# (``usefulness.trivial_rule``; T2, one quantity measured twice, the generator makes
# itself): name, device class, platform, device, area of the two.
TRIVIAL_PAIRS: dict[str, tuple[tuple[str | None, ...], tuple[str | None, ...]]] = {
    "T1": (("pump_flow", None, None, "pump", None), ("pump_head", None, None, "pump", None)),
    "T3": (("soil", None, "mqtt", None, None), ("soil_smooth", None, "filter", None, None)),
    "T4": (
        ("cellar_air_1", "humidity", None, None, "cellar"),
        ("cellar_air_2", "humidity", None, None, "cellar"),
    ),
    "T5": (("solar_power", "power", None, None, None), ("grid_export", "power", None, None, None)),
    "T6": (("tank_level", None, "modbus", None, None), ("well_level", None, "modbus", None, None)),
}


def _trivial_pairs(con: duckdb.DuckDBPyConnection, hours: Any, seed: int) -> None:
    """The entities of ``TRIVIAL_PAIRS`` with a history that no other entity shares. The
    pair of T6 has no data every tenth day."""
    rng = np.random.default_rng(seed)
    con.execute(
        "INSERT INTO silver.registry_current VALUES ('areas', 'cellar', $payload, NULL)",
        {"payload": json.dumps({"name": "cellar"})},
    )
    for rule, pair in TRIVIAL_PAIRS.items():
        common = rng.normal(size=len(hours))
        kept = np.arange(len(hours)) // 24 % 10 != 0 if rule == "T6" else np.full(len(hours), True)
        for name, device_class, platform, device, area in pair:
            value = 20 + common + rng.normal(scale=0.4, size=len(hours))
            con.execute(
                "INSERT INTO silver.entities (entity_id, domain, name, platform, device_id, "
                "area_id, label_ids, device_class, state_class, in_registry, has_statistics) "
                "VALUES ($id, 'sensor', $name, $platform, $device, $area, [], $class, "
                "'measurement', TRUE, TRUE)",
                {
                    "id": f"sensor.{name}",
                    "name": str(name).replace("_", " "),
                    "platform": platform,
                    "device": device,
                    "area": area,
                    "class": device_class,
                },
            )
            rows = {"h": hours[kept], "v": value[kept]}  # noqa: F841 - scanned by DuckDB
            con.execute(
                "INSERT INTO silver.statistics (statistic_id, period, period_start, mean) "
                "SELECT $id, 'hour', h::TIMESTAMPTZ, v FROM rows",
                {"id": f"sensor.{name}"},
            )


def _write_household(path: Path, spec: tuple[str, int, int, datetime, int, bool]) -> dict[str, Any]:
    from hacore.synthetic.generator import HouseholdSpec, generate  # noqa: PLC0415

    archetype, series, days, start, seed, drivers = spec
    h = generate(
        HouseholdSpec(
            archetype=archetype,
            n_series=series,
            days=days,
            start=start,
            seed=seed,
            events=True,
            presence=float(drivers),
        )
    )
    return write_lake(path, h, drivers=drivers, cases=seed)


def write_lake(
    path: Path, h: Any, *, drivers: bool = True, cases: int | None = None
) -> dict[str, Any]:
    """The silver layer of the household ``h`` and what the nightly job is told about it.
    ``cases``: also the entities the generator has none of, with this seed."""
    hours = h.grid.hours.astype("datetime64[us]")
    con = duckdb.connect(str(path))
    try:
        con.execute("SET TimeZone = 'UTC'")
        con.execute(
            """CREATE SCHEMA silver;
            CREATE TABLE silver.statistics (statistic_id VARCHAR, period VARCHAR,
              period_start TIMESTAMPTZ, mean DOUBLE, min DOUBLE, max DOUBLE, state DOUBLE,
              sum DOUBLE, last_reset TIMESTAMPTZ, source VARCHAR);
            CREATE TABLE silver.states (entity_id VARCHAR, domain VARCHAR, state VARCHAR,
              state_value DOUBLE, is_missing BOOLEAN, attributes JSON,
              last_changed TIMESTAMPTZ, last_updated TIMESTAMPTZ, context_id VARCHAR,
              source VARCHAR);
            CREATE TABLE silver.entities (entity_id VARCHAR, domain VARCHAR, name VARCHAR,
              platform VARCHAR, device_id VARCHAR, device_name VARCHAR, manufacturer VARCHAR,
              model VARCHAR, area_id VARCHAR, area_name VARCHAR, floor_id VARCHAR,
              floor_name VARCHAR, label_ids VARCHAR[], unit_of_measurement VARCHAR,
              device_class VARCHAR, state_class VARCHAR, entity_category VARCHAR,
              disabled BOOLEAN, hidden BOOLEAN, in_registry BOOLEAN, has_statistics BOOLEAN);
            CREATE TABLE silver.statistics_meta (statistic_id VARCHAR, source VARCHAR,
              name VARCHAR, unit_of_measurement VARCHAR, unit_class VARCHAR,
              has_mean BOOLEAN, has_sum BOOLEAN, mean_type INTEGER);
            CREATE TABLE silver.registry_current (registry VARCHAR, item_id VARCHAR,
              payload JSON, valid_from TIMESTAMPTZ);"""
        )
        for area in h.areas:
            con.execute(
                "INSERT INTO silver.registry_current VALUES ('areas', $id, $payload, NULL)",
                {"id": area.area_id, "payload": json.dumps({"name": area.names[0]})},
            )
        left_out = len(h.grid.series) - 2
        for j, s in enumerate(h.grid.series):
            value = h.grid.values[:, j]
            ok = ~np.isnan(value)
            domain, _, name = s.entity_id.partition(".")
            area_id = h.ha_area.get(s.entity_id)
            con.execute(
                "INSERT INTO silver.entities (entity_id, domain, name, area_id, label_ids, "
                "device_class, state_class, in_registry, has_statistics) "
                "VALUES ($id, $domain, $name, $area, $labels, $class, $state, TRUE, $stats)",
                {
                    "id": s.entity_id,
                    "domain": domain,
                    "name": name.replace("_", " "),
                    "area": area_id,
                    # with ``cases``, one entity is left out by its label (ADR 044)
                    "labels": ["xomtra_no_analysis"] * (cases is not None and j == left_out),
                    "class": "temperature" if name.endswith("temperature") else None,
                    "state": {"mean": "measurement", "delta": "total_increasing"}.get(s.metric),
                    "stats": s.metric != "share",
                },
            )
            if s.metric != "share":
                mean = s.metric == "mean"
                rows = {
                    "h": hours[ok],
                    "v": value[ok]
                    if mean
                    else np.cumsum(np.clip(np.nan_to_num(value), 0, None))[ok],
                }
                con.execute(
                    "INSERT INTO silver.statistics (statistic_id, period, period_start, "
                    "mean, sum) SELECT $id, 'hour', h::TIMESTAMPTZ, CASE WHEN $mean THEN v END, "
                    "CASE WHEN NOT $mean THEN v END FROM rows",
                    {"id": s.entity_id, "mean": mean},
                )
                continue
            # the share of an hour in the state "on": an "on" row, then an "off" row
            share = np.clip(np.nan_to_num(value), 0, 1)
            off = hours + (np.round(share * 3599) * 1_000_000).astype("timedelta64[us]")
            n, gaps = int(ok.sum()), int((~ok).sum())
            rows = {  # noqa: F841 - scanned by DuckDB
                "t": np.concatenate([hours[ok], off[ok] + np.timedelta64(1, "us"), hours[~ok]]),
                "state": np.array(["on"] * n + ["off"] * n + ["unavailable"] * gaps),
            }
            con.execute(
                "INSERT INTO silver.states (entity_id, domain, state, is_missing, last_updated) "
                "SELECT $id, $domain, state, state = 'unavailable', t::TIMESTAMPTZ FROM rows",
                {"id": s.entity_id, "domain": domain},
            )
        if cases is not None:
            _edge_cases(con)
            _trivial_pairs(con, hours, cases)
    finally:
        con.close()
    end = hours[-1].astype(datetime).replace(tzinfo=UTC) + timedelta(hours=1, minutes=30)
    return {
        "now": end.isoformat(),
        "outside_temp": h.outside_temp if drivers else "",
        "timezone": h.spec.timezone,
    }


def build(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    index = {
        name: _write_household(out / f"{name}.duckdb", spec) for name, spec in HOUSEHOLDS.items()
    }
    (out / "index.json").write_text(json.dumps(index, indent=2), encoding="utf-8")


def _plain(value: Any) -> Any:
    """JSON value of a cell; a float keeps every digit. No result is NaN or infinite."""
    if isinstance(value, float) and not np.isfinite(value):
        raise ValueError(f"a result is {value}")
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    return value


def _leaves(path: str, value: Any) -> Iterator[tuple[str, Any]]:
    """``a.b.0.c`` -> value for every value of nested dicts and lists; an empty one is a
    value too, so filling or removing it is seen."""
    if isinstance(value, dict | list) and value:
        for key, item in value.items() if isinstance(value, dict) else enumerate(value):
            yield from _leaves(f"{path}.{key}" if path else str(key), item)
    else:
        yield path, value


@contextmanager
def _later_rows_held_back(con: duckdb.DuckDBPyConnection, end: datetime) -> Iterator[None]:
    """The silver tables as they were at ``end``, whole again afterwards; until then one
    entity is unknown and one has another unit, so the next run records a drift."""
    held = {
        "statistics": "period_start >= $end",
        "states": "(last_updated >= $end OR entity_id = 'sensor.number')",
    }
    for table, later in held.items():
        con.execute(
            f"CREATE TEMP TABLE held_{table} AS SELECT * FROM lake.silver.{table} "  # noqa: S608
            f"WHERE {later}",
            {"end": end},
        )
        con.execute(f"DELETE FROM lake.silver.{table} WHERE {later}", {"end": end})  # noqa: S608
    con.execute(
        """CREATE TEMP TABLE held_entities AS SELECT * FROM lake.silver.entities
          WHERE entity_id IN ('sensor.number', 'sensor.patchy');
        DELETE FROM lake.silver.entities WHERE entity_id IN ('sensor.number', 'sensor.patchy');
        INSERT INTO lake.silver.entities SELECT * REPLACE ('K' AS unit_of_measurement)
          FROM held_entities WHERE entity_id = 'sensor.patchy'"""
    )
    yield
    con.execute("DELETE FROM lake.silver.entities WHERE entity_id = 'sensor.patchy'")
    for table in (*held, "entities"):
        con.execute(f"INSERT INTO lake.silver.{table} SELECT * FROM held_{table}")  # noqa: S608
        con.execute(f"DROP TABLE held_{table}")


def _nightly(path: Path, meta: dict[str, str]) -> dict[str, list[dict[str, Any]]]:
    """The result tables after the nightly job of one household."""
    # Set before the settings are read; nothing of the environment reaches the analysis.
    for key in [k for k in os.environ if k.startswith("XOMTRA_")]:
        del os.environ[key]
    os.environ["XOMTRA_CORRELATION_OUTSIDE_TEMP"] = meta["outside_temp"]
    os.environ["XOMTRA_TIMEZONE"] = meta["timezone"]

    # Any: the module of the pull request, not of the base branch
    tasks: Any = importlib.import_module("xomtra_ingest.tasks")

    now = datetime.fromisoformat(meta["now"])
    clock = {"now": now}
    # One thread: with more, an average depends on their order in its last digit.
    con = duckdb.connect(config={"threads": 1})
    con.execute("SET TimeZone = 'UTC'")
    con.execute(f"ATTACH '{path}' AS lake")

    @contextmanager
    def open_lake() -> Iterator[duckdb.DuckDBPyConnection]:
        yield con

    def at(module: Any, name: str) -> None:
        original = getattr(module, name)
        setattr(module, name, lambda *a, **kw: original(*a, **{**kw, **clock}))

    tasks.open_lake = open_lake
    tasks.analysis_window.mem_total_mib = lambda: HOST_MIB
    tasks.memory.cgroup_limit_mib = lambda: None
    at(tasks.catalog, "profile")
    at(tasks.correlations, "count_series")
    at(tasks.correlations, "run")
    at(tasks.anomalies, "run")
    at(tasks.findings, "snapshot_week")

    settings = tasks.IngestSettings()

    def night(settings: Any = settings) -> dict[str, Any]:
        # What the tasks report too: the histograms of p and q and the counts of held and
        # merged findings change before a finding does.
        return {
            "profile": tasks.profile_catalog(settings),
            "correlations": tasks.find_correlations(settings),
            "anomalies": tasks.find_anomalies(settings),
            "snapshot": tasks.snapshot_findings(settings),
        }

    report: dict[str, Any] = {}
    known: list[Any] = []
    if path.stem in MORE_RUNS:
        clock["now"] = now - timedelta(days=7)
        with _later_rows_held_back(con, clock["now"]):
            other = settings.model_copy(update={"correlation_windows_days": [365, 60]})
            report["week_before"] = night(other)
        clock["now"] = now - timedelta(hours=1)
        report["hour_before"] = night()
        known = con.execute(
            "SELECT finding_type, window_days, finding_id, first_detected_at "
            "FROM lake.catalog.finding"
        ).fetchall()
        clock["now"] = now
    report |= night()
    modules = {
        "correlations": tasks.correlations,
        "significance": tasks.correlations.sig,
        "usefulness": tasks.correlations.usefulness,
    }
    report["limits"] = {f"{m}.{n}": getattr(modules[m], n, "missing") for m, n in LIMITS}
    # the container has no limit here, so the reserve taken from it shows by value only
    report["reserve_mib"] = {e: tasks.memory.reserve_mib(e) for e in ("full", "lite")}
    report["settings"] = {
        k: v for k, v in settings.model_dump(mode="json").items() if k.startswith(SETTINGS)
    }
    out: dict[str, list[dict[str, Any]]] = {
        "report": [{"path": k, "value": v} for k, v in _leaves("", _plain(report))],
        # what the last run found stored
        "known": [
            {"finding_type": t, "window_days": w, "finding_id": i, "first_detected_at": first}
            for t, w, i, first in _plain(known)
        ],
    }
    for table in TABLES:
        cur = con.execute(f"SELECT * FROM lake.catalog.{table}")  # noqa: S608 - fixed names
        names = [d[0] for d in cur.description or []]
        out[table] = [dict(zip(names, map(_plain, r), strict=True)) for r in cur.fetchall()]
    con.close()
    return out


def run(inputs: Path, out: Path, tables: list[str] | None = None, only: str = "") -> None:
    """``tables``: only these of each household (a measurement reads the findings).
    ``only``: the households whose name starts so."""
    index = json.loads((inputs / "index.json").read_text(encoding="utf-8"))
    index = {n: meta for n, meta in index.items() if n.startswith(only)}
    with tempfile.TemporaryDirectory() as tmp, ThreadPoolExecutor(max_workers=PARALLEL) as pool:

        def household(name: str) -> Any:
            copy = Path(tmp) / f"{name}.duckdb"
            shutil.copyfile(inputs / f"{name}.duckdb", copy)
            output = json.loads(_child(copy, index[name]))
            copy.unlink()
            return {k: v for k, v in output.items() if tables is None or k in tables}

        result = dict(zip(index, pool.map(household, index), strict=True))
    out.write_text(json.dumps(result, indent=1, sort_keys=True), encoding="utf-8")


def _child(path: Path, meta: dict[str, str]) -> str:
    """One household in a process of its own: settings and caches start fresh."""
    target = path.with_suffix(".json")
    subprocess.run(  # noqa: S603 - this script, with the interpreter that runs it
        [sys.executable, __file__, "one", str(path), json.dumps(meta), str(target)],
        check=True,
        # the households run side by side, each on one thread
        env={**os.environ, "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"},
    )
    return target.read_text(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("build")
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("run")
    p.add_argument("--inputs", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--table", action="append", help="keep only this one (default: all)")
    p.add_argument("--only", default="", help="households whose name starts so")
    p = sub.add_parser("one")  # used by ``run``
    p.add_argument("path", type=Path)
    p.add_argument("meta")
    p.add_argument("out", type=Path)
    args = parser.parse_args(argv)
    if args.command == "build":
        build(args.out)
    elif args.command == "run":
        run(args.inputs, args.out, args.table, args.only)
    else:
        args.out.write_text(
            json.dumps(_nightly(args.path, json.loads(args.meta))), encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
