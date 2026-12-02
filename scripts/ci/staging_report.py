"""Metrics and verdict of a staging run (scripts/ci/staging.sh, ADR 103 point 4).

The metrics are those of the weekly dogfooding report: ingest lag, lake size, memory
peak per service, findings, errors in the logs, job durations. The run fails when a job
failed, a service restarted or is unhealthy, the stream fell behind, no finding came out
of the synthetic household, or a service logged a traceback. Writes staging.json and a
Markdown summary (for $GITHUB_STEP_SUMMARY) into --out.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

_UNITS = {
    "B": 1,
    "KiB": 1024,
    "MiB": 1024**2,
    "GiB": 1024**3,
    "kB": 1000,
    "MB": 1000**2,
    "GB": 1000**3,
}


def mib(usage: str) -> float:
    """``123.4MiB / 7.7GiB`` (docker stats) -> 123.4."""
    m = re.match(r"\s*([\d.]+)\s*([A-Za-z]+)", usage)
    if not m or m.group(2) not in _UNITS:
        return 0.0
    return float(m.group(1)) * _UNITS[m.group(2)] / 1024**2


def service_of(container: str) -> str:
    """``xomtra-staging-dagster-daemon-1`` -> ``dagster-daemon``."""
    name = container.removeprefix("xomtra-staging-")
    return re.sub(r"-\d+$", "", name)


def read_jobs(text: str) -> list[dict[str, Any]]:
    jobs = []
    for line in text.splitlines():
        if line.strip():
            name, seconds, rc = line.split("\t")
            jobs.append({"job": name, "seconds": int(seconds), "exit": int(rc)})
    return jobs


def read_samples(text: str) -> dict[str, float]:
    """Memory peak per service from ``<lag>\t<container>\t<docker stats MemUsage>``."""
    peak: dict[str, float] = {}
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        service = service_of(parts[1])
        peak[service] = max(peak.get(service, 0.0), mib(parts[2]))
    return {k: round(v, 1) for k, v in sorted(peak.items())}


def read_lags(text: str) -> list[int]:
    """One ingest lag per minute of the soak; -1 = not measured."""
    return [int(line) for line in text.split()]


def read_restarts(text: str) -> dict[str, int]:
    """``docker inspect`` ``/<container>\t<RestartCount>`` -> service: restarts."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        name, _, count = line.strip().partition("\t")
        if count:
            service = service_of(name.lstrip("/"))
            out[service] = out.get(service, 0) + int(count)
    return out


def read_ps(text: str) -> list[dict[str, Any]]:
    """``docker compose ps --format json`` (one JSON array or one object per line), plus
    the line of the replay Home Assistant that staging.sh appends."""
    out: list[dict[str, Any]] = []
    for line in text.splitlines():
        if line.strip():
            item = json.loads(line)
            out.extend(item if isinstance(item, list) else [item])
    return out


def errors_in(logs: str) -> dict[str, int]:
    return {
        "tracebacks": len(re.findall(r"Traceback \(most recent call last\)", logs)),
        "error_lines": len(re.findall(r"\bERROR\b", logs)),
    }


# Services of deploy/compose/compose.yaml that run once and exit; all others must run.
ONE_SHOT = frozenset(
    {"secrets-init", "postgres-init", "migrate", "seaweedfs-init", "ducklake-init"}
)


# Services that must be listed and running at the end (the four staging.sh starts, their
# dependencies and the replay Home Assistant).
REQUIRED = frozenset(
    {"postgres", "seaweedfs", "mcp", "admin", "ingest-stream", "dagster-daemon", "replay-ha"}
)


def verdict(metrics: dict[str, Any], max_lag: int) -> list[str]:
    problems = [f"job {j['job']} exited {j['exit']}" for j in metrics["jobs"] if j["exit"]]
    listed = {s["Service"] for s in metrics["services"]}
    problems += [f"service {name} is missing" for name in sorted(REQUIRED - listed)]
    if not metrics["log_bytes"]:
        problems.append("no logs collected")
    for s in metrics["services"]:
        name, state = s["Service"], s.get("State")
        if s.get("Health") == "unhealthy" or state not in ("running", "exited"):
            problems.append(f"service {name} is {state} {s.get('Health', '')}")
        elif state == "exited" and (name not in ONE_SHOT or s.get("ExitCode", 0) != 0):
            problems.append(f"service {name} exited {s.get('ExitCode')}")
    for name, count in sorted(metrics["restarts"].items()):
        if count:
            problems.append(f"service {name} restarted {count} times")
    lags = metrics["ingest_lag_s"]
    if not lags or min(lags) < 0:
        problems.append("ingest lag could not be measured")
    elif max(lags[len(lags) // 4 :]) > max_lag:
        # The first quarter of the soak may still catch up after the backfill.
        problems.append(f"ingest lag {max(lags)} s over {max_lag} s")
    if not sum(metrics["lake"]["findings"].values()):
        problems.append("no finding from the synthetic household")
    if metrics["errors"]["tracebacks"]:
        problems.append(f"{metrics['errors']['tracebacks']} tracebacks in the logs")
    return problems


def summary(m: dict[str, Any], problems: list[str]) -> str:
    lags = m["ingest_lag_s"]
    rows = [
        f"## Staging {m['tag']}: {'FAILED' if problems else 'passed'}",
        "",
        *[f"- {p}" for p in problems],
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| start until healthy | {m['startup_s']} s |",
        f"| ingest lag (median / max) | {sorted(lags)[len(lags) // 2] if lags else '-'} / "
        f"{max(lags) if lags else '-'} s |",
        f"| lake size | {m['lake_bytes'] / 1024**2:.1f} MiB |",
        f"| states, entities | {m['lake']['states']}, {m['lake']['entities']} |",
        f"| findings | {', '.join(f'{k} {v}' for k, v in m['lake']['findings'].items()) or 0} |",
        f"| errors (tracebacks / ERROR lines) | {m['errors']['tracebacks']} / "
        f"{m['errors']['error_lines']} |",
        "",
        "| Job | Seconds | Exit |",
        "| --- | --- | --- |",
        *[f"| {j['job']} | {j['seconds']} | {j['exit']} |" for j in m["jobs"]],
        "",
        "| Service | Memory peak (MiB) |",
        "| --- | --- |",
        *[f"| {k} | {v} |" for k, v in m["memory_peak_mib"].items()],
    ]
    return "\n".join(rows) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    for name in (
        "tag",
        "jobs",
        "samples",
        "lags",
        "restarts",
        "ps",
        "lake",
        "startup",
        "logs",
        "out",
    ):
        p.add_argument(f"--{name}", required=True)
    p.add_argument("--lake-bytes", type=int, required=True)
    p.add_argument("--max-lag", type=int, default=900)
    a = p.parse_args(argv)
    lags = read_lags(Path(a.lags).read_text())
    logs = Path(a.logs).read_text(errors="replace")
    peak = read_samples(Path(a.samples).read_text())
    metrics = {
        "tag": a.tag,
        "startup_s": json.loads(Path(a.startup).read_text())["startup_s"],
        "jobs": read_jobs(Path(a.jobs).read_text()),
        "ingest_lag_s": lags,
        "memory_peak_mib": peak,
        "lake": json.loads(Path(a.lake).read_text()),
        "lake_bytes": a.lake_bytes,
        "services": read_ps(Path(a.ps).read_text()),
        "restarts": read_restarts(Path(a.restarts).read_text()),
        "errors": errors_in(logs),
        "log_bytes": len(logs),
    }
    problems = verdict(metrics, a.max_lag)
    metrics["problems"] = problems
    out = Path(a.out)
    (out / "staging.json").write_text(json.dumps(metrics, indent=2, default=str))
    (out / "summary.md").write_text(summary(metrics, problems))
    print(summary(metrics, problems))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
