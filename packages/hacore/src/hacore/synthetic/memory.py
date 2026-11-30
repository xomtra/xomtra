"""Memory of the correlation run against the table of ADR 078 (point 10).

    python -m hacore.synthetic.memory --points 100x365,1000x90 --check

Builds a synthetic household (``power_user``, 366 days) per number of series into a
DuckDB file shaped like the silver layer, runs ``correlations.run`` for every point in
a fresh process (DuckDB ``memory_limit=512MB``, 2 threads, as the table was measured)
and prints one JSON line per point with its peak resident memory. With ``--check`` it
fails when a peak is more than 10 % above the upper envelope of
``CORRELATION_PEAK_MIB`` that the window choice uses. It is a regression guard of the
table: the choice keeps 10 % of the budget in reserve, which a peak within the
tolerance may use up, but not exceed: a point the 1 GiB budget reaches has at most
922 MiB in the table, so a passing peak stays below 1014 MiB.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import resource
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import numpy as np

from hacore import analysis_window
from hacore import correlations as corr
from hacore.synthetic.generator import HouseholdSpec, generate

DAYS = 366
TOLERANCE = 0.10  # a peak more than 10 % above the table fails the check
DUCKDB_MEMORY_LIMIT = "512MB"
REPEAT = 3
# Points of the nightly check (about 5 min with 3 runs each): one per row of the table
# that a 1 GiB budget can reach, at the window the table gives it. The 2 GiB column is
# re-measured with --points all (the whole table, 3 runs each: about 35 min).
DEFAULT_POINTS = ((100, 365), (300, 365), (500, 180), (700, 120), (1000, 60), (1000, 30))


def build_lake(path: Path, series: int, days: int = DAYS, seed: int = 0) -> dict[str, Any]:
    """Write the household into ``path`` (schema silver: statistics, states,
    entities); returns what a measurement needs (end of the data, drivers)."""
    h = generate(HouseholdSpec(archetype="power_user", n_series=series, days=days, seed=seed))
    g = h.grid
    hours = g.hours.astype("datetime64[us]")
    con = duckdb.connect(str(path))
    try:
        con.execute("SET TimeZone = 'UTC'")
        con.execute("CREATE SCHEMA silver")
        con.execute(
            "CREATE TABLE silver.statistics (statistic_id VARCHAR, period VARCHAR, "
            "period_start TIMESTAMPTZ, mean DOUBLE, min DOUBLE, max DOUBLE, state DOUBLE, "
            "sum DOUBLE, last_reset TIMESTAMPTZ, source VARCHAR)"
        )
        con.execute(
            "CREATE TABLE silver.states (entity_id VARCHAR, domain VARCHAR, state VARCHAR, "
            "state_value DOUBLE, is_missing BOOLEAN, attributes JSON, "
            "last_changed TIMESTAMPTZ, last_updated TIMESTAMPTZ, context_id VARCHAR, "
            "source VARCHAR)"
        )
        con.execute(
            "CREATE TABLE silver.entities (entity_id VARCHAR, device_id VARCHAR, "
            "label_ids VARCHAR[])"
        )
        for j, s in enumerate(g.series):
            v = g.values[:, j]
            ok = ~np.isnan(v)
            if s.metric in ("mean", "delta"):
                value = v if s.metric == "mean" else np.cumsum(np.clip(np.nan_to_num(v), 0, None))
                rows = {"period_start": hours[ok], "value": value[ok]}
                con.execute(
                    "INSERT INTO silver.statistics (statistic_id, period, period_start, mean, "
                    "sum) SELECT $id, 'hour', period_start::TIMESTAMPTZ, "
                    "CASE WHEN $mean THEN value END, CASE WHEN NOT $mean THEN value END "
                    "FROM rows",
                    {"id": s.entity_id, "mean": s.metric == "mean"},
                )
            else:  # share of the hour in state "on": an "on" row and an "off" row
                frac = np.clip(np.nan_to_num(v), 0, 1)
                off = hours + (np.round(frac * 3599) * 1_000_000).astype("timedelta64[us]")
                n = int(ok.sum())
                missing = int((~ok).sum())
                rows = {  # noqa: F841 - scanned by DuckDB
                    "last_updated": np.concatenate([hours[ok], off[ok], hours[~ok]]),
                    "state": np.array(["on"] * n + ["off"] * n + ["unavailable"] * missing),
                    "is_missing": np.array([False] * (2 * n) + [True] * missing),
                }
                con.execute(
                    "INSERT INTO silver.states (entity_id, domain, state, is_missing, "
                    "last_updated) SELECT $id, $domain, state, is_missing, "
                    "last_updated::TIMESTAMPTZ FROM rows",
                    {"id": s.entity_id, "domain": s.entity_id.split(".")[0]},
                )
            con.execute("INSERT INTO silver.entities (entity_id) VALUES (?)", [s.entity_id])
    finally:
        con.close()
    end = datetime.fromisoformat(str(hours[-1])).replace(tzinfo=None)
    return {
        "series": len(g.series),
        "days": days,
        "now": (end + timedelta(hours=1, minutes=30)).isoformat() + "+00:00",
        "outside_temp": h.outside_temp,
        "timezone": h.spec.timezone,
    }


def _peak_mib() -> int:
    """Peak resident memory of this process. ``VmHWM`` on Linux: ``ru_maxrss`` keeps the
    peak of the parent across fork and exec, so a child of the builder would report
    the builder's memory."""
    try:
        for line in Path("/proc/self/status").read_text(encoding="ascii").splitlines():
            if line.startswith("VmHWM:"):
                return round(int(line.split()[1]) / 1024)
    except OSError:
        pass
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / (1 << 20 if sys.platform == "darwin" else 1 << 10))


def measure_one(lake: Path, meta: dict[str, Any], window: int) -> dict[str, Any]:
    """One correlation run on a copy of ``lake``; call it in a fresh process."""
    work = Path(tempfile.mkdtemp(dir=lake.parent))
    try:
        db = work / "lake.duckdb"
        shutil.copy(lake, db)
        con = duckdb.connect(
            config={
                "memory_limit": DUCKDB_MEMORY_LIMIT,
                "threads": 2,
                "preserve_insertion_order": False,
                "temp_directory": str(work / "spill"),
            }
        )
        con.execute("SET TimeZone = 'UTC'")
        con.execute("ATTACH ? AS lake", [str(db)])
        params = corr.CorrelationParams(
            window_days=window, outside_temp=meta["outside_temp"], timezone=meta["timezone"]
        )
        result = corr.run(con, params, now=datetime.fromisoformat(meta["now"]))
        con.close()
        return {
            "series": meta["series"],
            "window": window,
            "series_used": result.series_used,
            "peak_rss_mib": _peak_mib(),
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def expected(series: int, window: int) -> int | None:
    """What the window choice expects for the point: the upper envelope of the table
    (the maximum over the window and every shorter one, series rounded up to a measured
    row). A single cell can be lower than a shorter window (the curve is not monotonic),
    but the choice never relies on it."""
    return analysis_window.envelope(series, window)


def verdict(point: dict[str, Any], tolerance: float = TOLERANCE) -> str | None:
    """Why ``point`` fails the check, None when it passes. ``requested`` is the row of
    the table (the household may have a series more or less)."""
    want = expected(point["requested"], point["window"])
    if want is None:  # fail closed: a point the table cannot judge proves nothing
        return f"{point['requested']} x {point['window']} d: not in the table"
    peak = point.get("peak_rss_mib")
    if peak is None:
        return f"{point['requested']} x {point['window']} d: the measurement failed"
    if peak > want * (1 + tolerance):
        return (
            f"{point['requested']} x {point['window']} d: peak {peak} MiB is more than "
            f"{tolerance:.0%} above the table ({want} MiB)"
        )
    return None


def parse_points(text: str) -> list[tuple[int, int]]:
    """``100x365,1000x90`` -> [(100, 365), (1000, 90)]; ``all`` = the whole table."""
    if text.strip() == "all":
        table = analysis_window.CORRELATION_PEAK_MIB
        return [(s, w) for s in sorted(table) for w in sorted(table[s])]
    out = []
    for item in text.split(","):
        series, _, window = item.strip().partition("x")
        out.append((int(series), int(window)))
    return out


def _measure(lake: Path, meta: dict[str, Any], series: int, window: int) -> dict[str, Any]:
    run = subprocess.run(  # noqa: S603 - this module, in a fresh process
        [
            sys.executable,
            "-m",
            "hacore.synthetic.memory",
            "--measure-one",
            str(lake),
            json.dumps(meta),
            str(window),
        ],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONHASHSEED": "0"},
    )
    if run.returncode == 0:
        return dict(json.loads(run.stdout.strip().splitlines()[-1]))
    return {"series": series, "window": window, "error": run.stderr.strip()[-500:]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m hacore.synthetic.memory")
    parser.add_argument("--points", type=parse_points, default=list(DEFAULT_POINTS))
    parser.add_argument(
        "--repeat",
        type=lambda v: max(1, int(v)),
        default=REPEAT,
        help="runs per point; the highest peak counts (one run varies by about 10 %%)",
    )
    parser.add_argument("--check", action="store_true", help="fail above the table + 10 %%")
    parser.add_argument("--measure-one", nargs=3, metavar=("LAKE", "META", "WINDOW"))
    args = parser.parse_args(argv)
    if args.measure_one:
        lake, meta, window = args.measure_one
        print(json.dumps(measure_one(Path(lake), json.loads(meta), int(window))))
        return 0
    failures = []
    with tempfile.TemporaryDirectory() as tmp:
        for series in sorted({s for s, _ in args.points}):
            lake = Path(tmp) / f"lake-{series}.duckdb"
            meta = build_lake(lake, series, DAYS)
            for window in [w for s, w in args.points if s == series]:
                runs = [_measure(lake, meta, series, window) for _ in range(args.repeat)]
                peaks = [r["peak_rss_mib"] for r in runs if "peak_rss_mib" in r]
                point: dict[str, Any] = {
                    **runs[-1],
                    "requested": series,
                    "peaks_mib": peaks,
                    "peak_rss_mib": max(peaks) if len(peaks) == len(runs) else None,
                    "table_mib": expected(series, window),
                    "machine": platform.machine(),
                }
                print(json.dumps(point), flush=True)
                why = verdict(point)
                if why:
                    failures.append(why)
            lake.unlink()
    for why in failures:
        print(f"FAIL {why}", file=sys.stderr)
    return 1 if args.check and failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
