"""Verdict and summary of a Gate β point 3 measurement (scripts/ci/gate-beta-memory.sh).

The point (ADR 125 point 6) passes for an edition when every nightly analysis of the
measurement succeeded without running out of memory: no failed or retried run, no analysis
process stopped for memory, no kill by the kernel's OOM killer anywhere on the emulated
host, no restarted container; since ADR 164 point 8 also every step done with a fresh
entity profile and the outside temperature, and a peak of at most 90 % of the process's
limit. Load ``growth`` is recorded without a verdict. The memory outside the analysis (ADR
125 point 7c) is reported with the reserve it implies (peak + 25 %) next to the default
one.

    python3 scripts/ci/gate_beta_memory_report.py <out dir>

Writes result.json and summary.md into the directory; exits 1 when the point fails.
"""

from __future__ import annotations

import csv
import json
import math
import sys
from pathlib import Path
from typing import Any

RESERVE_MARGIN = 1.25  # ADR 125 point 7c: reserve = measured peak + 25 %
# Default reserves of ADR 125 point 7c, measured (hacore.memory.DEFAULT_RESERVE_MIB and the
# child process reserve of the Dagster job).
ANALYSIS_RESERVE_MIB = {"compose": 1536, "addon": 832}
JOB_RESERVE_MIB = 1344
RETRY_TRIGGER = "retry-out-of-memory"
# Runs that follow a failed one in the same night (xomtra_ingest.worker.SAME_NIGHT_TRIGGERS).
SAME_NIGHT_TRIGGERS = frozenset({RETRY_TRIGGER, "stored-catalog"})
# The loads of ADR 164 point 8; another size or fewer nights is no evidence.
GATE_POINTS = {
    "a": {"series": 870, "days": 90, "runs": 8},
    "b": {"series": 1000, "days": 365, "runs": 3},
    "growth": {"series": 870, "days": 90, "runs": 1},
}
RECORD_ONLY = "growth"
MAX_PEAK_SHARE = 0.90  # of the limit the analysis process is stopped at
# Emulated hosts (docs/analysis-evaluation.md): (host, cgroup limit, MemTotal) in MiB.
GATE_HOST_MIB = {"compose": (8192, 7680, 7800), "addon": (4096, 3072, 3800)}


def read_steps(path: Path) -> list[dict[str, Any]]:
    """The steps the script ran; a malformed row fails the report (a step lost from the
    evidence must not pass the gate)."""
    out = []
    for n, row in enumerate(csv.reader(path.read_text().splitlines(), delimiter="\t"), 1):
        if not row:
            continue
        if len(row) != 5:
            raise ValueError(f"{path.name} line {n}: expected 5 fields, got {len(row)}")
        out.append(
            {
                "step": row[0],
                "job": row[1],
                "seconds": int(row[2]),
                "rc": int(row[3]),
                "oom_kills": int(row[4]),
            }
        )
    return out


def phase_peaks(path: Path) -> dict[str, dict[str, int]]:
    """Per phase of the script, the highest sampled: host and job container usage (with
    page cache), the container's anonymous memory, and that memory less the largest
    anonymous memory of one process (``rest_mib``: what is not the analysis while it
    runs)."""
    peaks: dict[str, dict[str, int]] = {}
    keys = ("host_mib", "job_container_mib", "job_anon_mib", "rest_mib")
    with path.open() as f:
        for row in csv.DictReader(f, delimiter="\t"):
            p = peaks.setdefault(row["phase"], dict.fromkeys(keys, 0))
            anon, largest = int(row["job_anon_mib"] or 0), int(row["largest_anon_mib"] or 0)
            sample = {
                "host_mib": int(row["host_mib"]),
                "job_container_mib": int(row["job_container_mib"]),
                "job_anon_mib": anon,
                "rest_mib": max(anon - largest, 0),
            }
            for k in keys:
                p[k] = max(p[k], sample[k])
    return peaks


def nightly_runs(runs: list[dict[str, Any]], count: int) -> list[dict[str, Any]]:
    """The runs of the measurement, oldest first: the newest ``count`` first attempts
    and the retries after them."""
    picked: list[dict[str, Any]] = []
    firsts = 0
    for r in runs:  # newest first
        picked.append(r)
        if r["trigger"] not in SAME_NIGHT_TRIGGERS:
            firsts += 1
            if firsts == count:
                break
    return list(reversed(picked))


def reserve(peak_mib: float) -> int:
    return math.ceil(peak_mib * RESERVE_MARGIN)


def process_limit_mib(host: dict[str, Any], result: dict[str, Any]) -> int | None:
    """What the analysis process is stopped at: in compose the container's limit less the
    reserve of the job, in the add-on the memory budget of the run."""
    if host["edition"] == "compose":
        return int(host["job_container_limit"]) // 2**20 - JOB_RESERVE_MIB
    window = (result.get("correlations") or [{}])[0].get("window") or {}
    return window.get("budget_mib")


def step_problems(result: dict[str, Any], limit: int | None) -> list[str]:
    """Every step finished in this run, below 90 % of the limit (ADR 164 point 8)."""
    problems = []
    if not (result.get("catalog") or {}).get("entities"):
        problems.append("nightly analysis without a fresh entity profile")
    outside = result.get("outside_temperature") or {}
    if not outside.get("hours"):
        problems.append(f"outside temperature not measured: {outside}")
    if "anomalies" not in (result.get("anomalies") or {}):  # also {"skipped": ...}
        problems.append("nightly analysis without anomalies")
    peak = result.get("peak_rss_mib")
    if limit is None:
        problems.append("the limit of the analysis process is unknown")
    elif peak is not None and peak > MAX_PEAK_SHARE * limit:
        problems.append(f"analysis peak {peak} MiB over 90 % of its limit of {limit} MiB")
    return problems


def night_problems(host: dict[str, Any], runs: list[dict[str, Any]]) -> list[str]:
    """A failed or retried night, an analysis stopped for memory, a step not done, or a
    night without the keys the worker records (worker.py), which would leave it
    unmeasured."""
    problems = []
    for r in runs:
        result = r["result"] if isinstance(r["result"], dict) else {}
        if r["status"] != "success" or r["trigger"] in SAME_NIGHT_TRIGGERS:
            problems.append(f"nightly analysis {r['trigger']} {r['status']}: {result}")
        elif result.get("out_of_memory"):
            problems.append(f"nightly analysis out of memory: {result}")
        else:  # the keys the worker records (worker.py); missing means unmeasured
            window = (result.get("correlations") or [{}])[0].get("window") or {}
            missing = [k for k in ("peak_rss_mib", "phase_peak_rss_mib") if not result.get(k)]
            missing += [f"window.{k}" for k in ("window_days", "budget_mib") if k not in window]
            if missing:
                problems.append(f"nightly analysis without {', '.join(missing)}: unmeasured")
            problems += step_problems(result, process_limit_mib(host, result))

    return problems


def find_problems(
    host: dict[str, Any],
    steps: list[dict[str, Any]],
    nightly: list[dict[str, Any]],
    runs: list[dict[str, Any]],
    peaks: dict[str, dict[str, int]],
) -> list[str]:
    """Everything that makes the point fail: a failed step, an OOM kill anywhere, a
    restart, a failed or retried night, an analysis process stopped for memory."""
    problems = []
    expected = GATE_POINTS.get(host["load_name"], {})
    point = {k: host[k] for k in ("series", "days", "runs")}
    emulated = (host["host_mib"], host["limit_mib"], host["memtotal_mib"])
    if point != expected or emulated != GATE_HOST_MIB.get(host["edition"]):
        problems.append(f"not the point of the gate: {point}, host/limit/MemTotal {emulated} MiB")
    firsts = [r for r in runs if r["trigger"] not in SAME_NIGHT_TRIGGERS]
    if len(firsts) != host["runs"]:
        problems.append(
            f"{len(firsts)} nightly analyses in the run history instead of {host['runs']}"
        )
    problems += [
        f"no memory samples during {s['step']}: the reserve is unmeasured"
        for s in nightly
        if s["step"] not in peaks
    ]
    if len(nightly) != host["runs"]:
        problems.append(f"{len(nightly)} nightly runs instead of {host['runs']}")
    for s in steps:
        if s["rc"] != 0:
            problems.append(f"{s['step']} ({s['job']}) failed (exit {s['rc']})")
        if s["oom_kills"]:
            problems.append(f"{s['step']}: {s['oom_kills']} OOM kills on the host")
    for key, where in (
        ("host_oom_events", "on the emulated host"),
        ("job_container_oom_events", "in the job container"),
    ):
        if host.get(key, 1):  # missing counts as failed: the counter must be read
            problems.append(f"{host.get(key, 'unread')} OOM events (memory.max reached) {where}")
    if host["host_oom_kills"]:
        problems.append(f"{host['host_oom_kills']} OOM kills on the emulated host in total")
    if host["job_container_oom_kills"]:
        problems.append(f"{host['job_container_oom_kills']} OOM kills in the job container")
    if host["restarts"]:
        problems.append(f"containers of the edition restarted {host['restarts']} times")
    problems += night_problems(host, runs)
    return problems


def evaluate(out: Path) -> dict[str, Any]:
    host = json.loads((out / "host.json").read_text())
    steps = read_steps(out / "steps.tsv")
    peaks = phase_peaks(out / "samples.tsv")
    runs = nightly_runs(json.loads((out / "runs.json").read_text()), host["runs"])
    edition = host["edition"]

    nightly = [s for s in steps if s["job"] == "catalog_daily"]
    problems = find_problems(host, steps, nightly, runs, peaks)
    rows = []
    rest = []
    for n, (s, r) in enumerate(zip(nightly, runs, strict=False), start=1):
        result = r["result"] if isinstance(r["result"], dict) else {}
        child = result.get("peak_rss_mib")
        window = (result.get("correlations") or [{}])[0].get("window", {})
        sampled = peaks.get(s["step"], {})
        container = sampled.get("job_container_mib")
        if "rest_mib" in sampled:
            rest.append(sampled["rest_mib"])
        rows.append(
            {
                "run": n,
                "seconds": s["seconds"],
                "status": r["status"],
                "window_days": window.get("window_days"),
                "window_mode": window.get("mode"),
                "budget_mib": window.get("budget_mib"),
                "analysis_peak_mib": child,
                "process_limit_mib": process_limit_mib(host, result),
                "phase_peak_rss_mib": result.get("phase_peak_rss_mib"),
                "job_container_peak_mib": container,
                "host_peak_mib": sampled.get("host_mib"),
            }
        )
    # Anonymous memory: the page cache of the lake is reclaimed before an OOM kill.
    idle = peaks.get("idle", {}).get("job_anon_mib")
    hourly = max(
        (v["job_anon_mib"] for k, v in peaks.items() if k.startswith("hourly-")), default=None
    )
    outside = {
        "idle_mib": idle,
        "ingest_hourly_peak_mib": hourly,
        "rest_during_nightly_mib": max(rest) if rest else None,
    }
    measured = max((v for v in outside.values() if v is not None), default=None)
    reserves = {
        "outside_analysis_peak_mib": measured,
        "implied_reserve_mib": reserve(measured) if measured is not None else None,
        "default_analysis_reserve_mib": ANALYSIS_RESERVE_MIB[edition],
    }
    if edition == "compose":
        reserves["default_job_reserve_mib"] = JOB_RESERVE_MIB
        nightly_rest = outside["rest_during_nightly_mib"]
        reserves["implied_job_reserve_mib"] = (
            reserve(nightly_rest) if nightly_rest is not None else None
        )
    return {
        **host,
        "passed": not problems,
        "record_only": host["load_name"] == RECORD_ONLY,
        "problems": problems,
        "nightly": rows,
        "outside_analysis": outside,
        "reserves": reserves,
        "steps": steps,
        "load": json.loads((out / "load.json").read_text()),
    }


def markdown(r: dict[str, Any]) -> str:
    verdict = "passed" if r["passed"] else "FAILED"
    if r["record_only"]:
        verdict = "recorded, no verdict"
    lines = [
        f"## Gate β point 3, {r['edition']}, load {r['load_name']}: {verdict}",
        "",
        f"Emulated host {r['host_mib']} MiB (cgroup {r['limit_mib']} MiB without swap, "
        f"MemTotal {r['memtotal_mib']} MiB), `power_user` {r['series']} series x "
        f"{r['days']} days, {r['runs']} nights; host peak {r['host_peak_mib']} MiB, "
        f"OOM kills {r['host_oom_kills']}; loading took {r['load']['load_s']} s.",
        "",
        "| Night | Status | Window (days, mode) | Budget MiB | Analysis peak / limit MiB | "
        "Its steps | Job container MiB | Host MiB | Duration s |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for n in r["nightly"]:
        by_step = ", ".join(f"{k} {v}" for k, v in (n["phase_peak_rss_mib"] or {}).items())
        lines.append(
            f"| {n['run']} | {n['status']} | {n['window_days']} {n['window_mode']} | "
            f"{n['budget_mib']} | {n['analysis_peak_mib']} / {n['process_limit_mib']} | "
            f"{by_step} | {n['job_container_peak_mib']} | "
            f"{n['host_peak_mib']} | {n['seconds']} |"
        )
    o, res = r["outside_analysis"], r["reserves"]
    lines += [
        "",
        f"Outside the analysis (ADR 125 point 7c): idle {o['idle_mib']} MiB, "
        f"`ingest_hourly` {o['ingest_hourly_peak_mib']} MiB, rest of the container during "
        f"the nightly job {o['rest_during_nightly_mib']} MiB → reserve "
        f"{res['implied_reserve_mib']} MiB (default "
        f"{res['default_analysis_reserve_mib']} MiB).",
    ]
    if "default_job_reserve_mib" in res:
        lines.append(
            f"Child process reserve of the Dagster job: {res['implied_job_reserve_mib']} MiB "
            f"(default {res['default_job_reserve_mib']} MiB)."
        )
    if r["problems"]:
        lines += ["", "Problems:", *[f"- {p}" for p in r["problems"]]]
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    out = Path(argv[1])
    result = evaluate(out)
    (out / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    text = markdown(result)
    (out / "summary.md").write_text(text)
    print(text)
    if result["record_only"] and result["problems"]:
        print("::warning::Gate β point 3, load growth: the night did not succeed (no verdict)")
    return 0 if result["passed"] or result["record_only"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
