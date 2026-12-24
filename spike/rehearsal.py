"""The whole of step S1 in one run: nights of synthetic data through everything that is there.

Each night the sources show what they would have had then. The connectors read it (HTTPS and
PostgreSQL with TLS), ``daily`` stores it in a lake, and at the end a server that may only read
answers over MCP. What it says is compared with the tables of the generator and with what was
planted there, by the thresholds of ``docs/evaluation/llm-answers-criteria.yaml``.

It does not decide the gate of the spike. No model is asked, and what only a real installation
can show stays open; the report names both.

    uv run python -m spike.rehearsal --out rehearsal.json
"""

import argparse
import asyncio
import json
import random
import ssl
import tempfile
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import duckdb
from fastmcp import Client
from fastmcp.exceptions import ToolError

from hacore.lake import connect_local, install_extensions
from spike.common.store import Stored
from spike.commvault.client import ReportApi
from spike.daily import Job, daily
from spike.evaluation.criteria import Criteria, load
from spike.evaluation.intervals import exact_share
from spike.modules import jobs, links
from spike.rdbms.tests.postgres import PASSWORD, Server, certificate, running
from spike.server.server import build
from spike.synth import Row, Shape, Tables, make
from spike.synth.api import FakeApi, made_up_sql, serve
from spike.synth.testbed import READER, to_sql
from spike.synth.tests import contracts
from spike.synth.tests.signing import approve
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.data import lockdown
from xomtra_mcp.identity import Identity

COMMVAULT = [
    Stored("commvault", contracts.CLIENTS),
    Stored("commvault", contracts.PLANS),
    Stored("commvault", contracts.JOBS, "end_utc"),
    Stored("commvault", contracts.STORAGE, "time_utc"),
]
CMDB = [
    Stored("cmdb", contracts.CI),
    Stored("cmdb", contracts.APPLICATIONS),
    Stored("cmdb", contracts.APPLICATION_ITEMS),
]
DATASETS = COMMVAULT + CMDB
TOKEN = "synthetic-token"  # noqa: S105 (of the fake)
VOLUME = 0.01  # how far the volume of a day may be off (ADR 138, annex P)
SAMPLE = 20  # CI whose attributes are compared
LATE = 5  # CI that come to the CMDB in the middle of the nights
OPEN = {
    "no model was asked": ["e_cv_accuracy_a3", "e_cmdb_accuracy_a3"],
    "there is no mapping of a vendor to compare with": ["e_map_columns"],
    "needs a real installation": [
        "e_link_real_precision",
        "e_rec_real_completeness",
        "e_rec_real_precision",
    ],
}


@dataclass(frozen=True)
class Share:
    """How many of ``total`` are right. Nothing to count is never a success."""

    right: int
    total: int

    def judged(self, criteria: Criteria, threshold: str) -> dict[str, Any]:
        rule = criteria.thresholds[threshold]
        found = exact_share(self.right, self.total) if self.total else None
        estimate, low = (found.estimate, found.low) if found else (float("nan"), None)
        return asdict(self) | {
            "estimate": found and estimate,
            "low95": low,
            "statistic": rule.statistic,
            "minimum": rule.minimum,
            "passed": criteria.passes(threshold, estimate=estimate, low95=low),
        }


def overlap(found: Iterable[Any], planted: Iterable[Any]) -> tuple[Share, Share]:
    """(precision, recall)"""
    mine, truth = set(found), set(planted)
    return Share(len(mine & truth), len(mine)), Share(len(mine & truth), len(truth))


def until(tables: Tables, moment: int) -> Tables:
    """What the backup server knew then: a job that still runs is not in the report."""
    return tables | {
        "jobs": [j for j in tables["jobs"] if j["end_utc"] <= moment],
        "storage": [s for s in tables["storage"] if s["time_utc"] <= moment],
    }


def lake(
    folder: Path, extensions: str | None = None, *, read_only: bool = False
) -> duckdb.DuckDBPyConnection:
    catalog, files = str(folder / "lake.ducklake"), f"{folder}/data/"
    return connect_local(catalog, files, extension_dir=extensions, read_only=read_only)


def nights(
    con: duckdb.DuckDBPyConnection,
    made: Mapping[str, Tables],
    shape: Shape,
    count: int,
    folder: Path,
) -> list[dict[str, Any]]:
    """One daily run after each of the last ``count`` nights, the last one at ``shape.end``."""
    approved = approve({d.dataset.report: made_up_sql(d.dataset.name) for d in COMMVAULT})
    cert, key = certificate(folder, "api")
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(cert, key)
    needed = {m["ci_id"] for m in made["cmdb"]["application_items"]}
    late = [i for i in made["cmdb"]["items"] if i["ci_id"] not in needed][:LATE]
    first = made["cmdb"] | {"items": [i for i in made["cmdb"]["items"] if i not in late]}
    setup = f"CREATE ROLE {READER} LOGIN PASSWORD '{PASSWORD}';\n" + to_sql(first)
    done = []
    postgres = folder / "postgres"
    postgres.mkdir()
    with serve(FakeApi(made["commcell"], TOKEN), tls) as api, running(postgres, setup) as server:
        backups = ReportApi(api.url, TOKEN, approved, ca_file=cert)
        cmdb = server.open(READER)
        work = [Job(backups, s) for s in COMMVAULT] + [Job(cmdb, s) for s in CMDB]
        for night in range(count):
            at = shape.end - timedelta(days=count - 1 - night)
            for name, rows in until(made["commcell"], int(at.timestamp())).items():
                api.reports[name].rows = rows
            if night == count // 2:
                add(server, late)
            report = daily(con, work, lambda at=at: at)  # type: ignore[misc]
            done.append(
                {"at": at.isoformat(), "failed": report.failed}
                | {"new": {n: w.new for n, w in report.written.items()}}
            )
    return done


def add(server: Server, items: Sequence[Row]) -> None:
    con = server.admin()
    with con.cursor() as cursor:
        for row in items:
            names, places = ", ".join(row), ", ".join(["%s"] * len(row))
            sql = f"INSERT INTO cmdb.items ({names}) VALUES ({places})"  # noqa: S608 (our names)
            cursor.execute(sql, list(row.values()))
    con.close()


def rows(con: duckdb.DuckDBPyConnection, stored: Stored) -> list[Row]:
    """The present rows as the source gave them: without a value there is no field."""
    present = "" if stored.time else " WHERE _valid_to IS NULL"
    result = con.execute(f"SELECT * FROM {stored.table('silver')}{present}")  # noqa: S608
    names = [d[0] for d in result.description or []]
    return [
        {n: v for n, v in zip(names, row, strict=True) if v is not None and n[0] != "_"}
        for row in result.fetchall()
    ]


def per_day(found: Sequence[Row]) -> dict[tuple[int, int], tuple[int, int]]:
    """(client, day) -> (jobs, bytes they read)"""
    count: Counter[tuple[int, int]] = Counter()
    volume: Counter[tuple[int, int]] = Counter()
    for job in found:
        day = (job["client_id"], job["start_utc"] // 86400)
        count[day] += 1
        volume[day] += job.get("read_bytes", 0)
    return {day: (count[day], volume[day]) for day in count}


def ingest(con: duckdb.DuckDBPyConnection, made: Mapping[str, Tables], seed: int) -> Share:
    """Part A1 of ADR 138: the lake against the source, not against what was pulled."""
    source, stored = per_day(made["commcell"]["jobs"]), per_day(rows(con, COMMVAULT[2]))
    same = []
    for day in source.keys() | stored.keys():
        (jobs_there, there), (jobs_here, here) = source.get(day, (0, 0)), stored.get(day, (0, 0))
        same += [jobs_there == jobs_here, abs(there - here) <= VOLUME * there]
    items = {i["ci_id"]: i for i in made["cmdb"]["items"]}
    kept = {i["ci_id"]: i for i in rows(con, CMDB[0])}
    states = [Counter(i["status"] for i in side.values()) for side in (items, kept)]
    same += [states[0][name] == states[1][name] for name in states[0] | states[1]]
    chosen = random.Random(f"sample-{seed}").sample(sorted(items), min(SAMPLE, len(items)))  # noqa: S311
    for ci in chosen:
        there_, here_ = items[ci], kept.get(ci, {})
        same += [there_.get(n) == here_.get(n) for n in there_.keys() | here_.keys()]
    return Share(sum(same), len(same))


def linked(con: duckdb.DuckDBPyConnection, made: Mapping[str, Tables]) -> tuple[Share, Share]:
    """Only what is linked without a person counts, for the recall too."""
    con.execute(f"CREATE TEMP VIEW clients AS SELECT * FROM {COMMVAULT[0].table('silver')} "  # noqa: S608
                "WHERE _valid_to IS NULL")  # fmt: skip
    con.execute(f"CREATE TEMP VIEW items AS SELECT * FROM {CMDB[0].table('silver')} "  # noqa: S608
                "WHERE _valid_to IS NULL")  # fmt: skip
    found = [(p["client_id"], p["ci_id"]) for p in links.link(con) if p["state"] == "linked"]
    return overlap(found, [(t["client_id"], t["ci_id"]) for t in made["truth"]["links"]])


def streaks(con: duckdb.DuckDBPyConnection, made: Mapping[str, Tables], shape: Shape) -> bool:
    con.execute(f"CREATE TEMP VIEW jobs AS SELECT * FROM {COMMVAULT[2].table('silver')}")  # noqa: S608
    end = int(shape.end.timestamp())
    found = {r["entity"] for r in jobs.failure_streaks(con, 0, end)}
    planted = {f["client_id"] for f in made["truth"]["faults"] if f["kind"] == "failure_streak"}
    return found == planted


def served(folder: Path, extensions: str | None = None) -> duckdb.DuckDBPyConnection:
    """The lake of ``nights`` as a server wants it: read only and locked."""
    con = lake(folder, extensions, read_only=True)
    lockdown(con, [f"{folder}/data/"])
    return con


async def answers(con: duckdb.DuckDBPyConnection, audit: MemoryAuditSink) -> dict[str, Any]:
    """What a reader of both sources is told by the tools that join them; nothing for an error."""
    who = Identity(True, subject="rehearsal", idp="dev", roles=("xomtra.Reader-both",))
    found: dict[str, Any] = {}
    async with Client(build(con, DATASETS, audit, lambda: who)) as client:
        for tool in ("describe_source", "get_reconciliation", "get_application_backup"):
            try:
                found[tool] = (await client.call_tool(tool, {})).structured_content or {}
            except ToolError:
                found[tool] = {}
            if found[tool].get("truncated"):
                raise ValueError(f"{tool}: the answer is not whole, choose fewer clients")
    return found


def difference(row: Row) -> tuple[Any, ...]:
    return tuple(row.get(n) for n in ("kind", "client_id", "ci_id", "attribute"))


def rehearse(
    shape: Shape, count: int, folder: Path, extensions: str | None = None
) -> dict[str, Any]:
    """The report. ``folder`` must be empty; everything of the run lies in it."""
    if not 1 <= count <= shape.days:
        raise ValueError("between one night and all days of the shape")
    criteria, made = load(), make(shape)
    con = lake(folder, extensions)
    done = nights(con, made, shape, count, folder)
    checks = {
        "every night was stored": not any(n["failed"] for n in done),
        "the planted streaks of failures were found": streaks(con, made, shape),
    }
    shares = {"ingest_agreement": ingest(con, made, shape.seed)}
    precision, recall = linked(con, made)
    shares |= {"e_link_synthetic_precision": precision, "e_link_synthetic_recall": recall}
    con.close()

    con = served(folder, extensions)
    audit = MemoryAuditSink()
    told = asyncio.run(answers(con, audit))
    con.close()
    precision, recall = overlap(
        map(difference, told["get_reconciliation"].get("findings", [])),
        map(difference, made["truth"]["findings"]),
    )
    shares |= {"e_rec_synthetic_precision": precision, "e_rec_synthetic_completeness": recall}
    applications = told["get_application_backup"].get("applications", [])
    states = {a["app_id"]: a["state"] for a in applications}
    planted = {a["app_id"]: a["state"] for a in made["truth"]["applications"]}
    checks["the state of every application is the planted one"] = states == planted
    checks["every tool answered"] = all(told.values())
    checks["every call of a tool was audited"] = len(audit.records) == len(told)

    judged = {name: share.judged(criteria, name) for name, share in shares.items()}
    return {
        "data": "synthetic, development",
        "shape": {"seed": shape.seed, "clients": shape.clients, "days": shape.days},
        "nights": done,
        "rows": {d["view"]: d["rows"] for d in told["describe_source"].get("datasets", [])},
        "checks": checks,
        "thresholds": judged,
        "not_measured": OPEN,
        "ok": all(checks.values()) and all(j["passed"] for j in judged.values()),
    }


def summary(report: Mapping[str, Any]) -> str:
    """For a person, in Markdown."""
    shape = report["shape"]
    lines = [
        "## Rehearsal of the spike on synthetic data",
        "",
        f"{'Passed' if report['ok'] else '**Failed**'}: {len(report['nights'])} nights, "
        f"{shape['clients']} clients, seed {shape['seed']}. "
        "This is not the gate of the spike (ADR 138).",
        "",
        "| Threshold | Right | Estimate | Lower bound | Needed | Passed |",
        "|---|---|---|---|---|---|",
    ]
    for name, found in report["thresholds"].items():
        numbers = [
            f"{v:.1%}" if v is not None else "-" for v in (found["estimate"], found["low95"])
        ]
        needed = f"{found['statistic']} ≥ {found['minimum']:.0%}"
        lines.append(
            f"| `{name}` | {found['right']} of {found['total']} | {' | '.join(numbers)} "
            f"| {needed} | {'yes' if found['passed'] else '**no**'} |"
        )
    lines += [
        "",
        *(f"- {'yes' if ok else '**no**'}: {name}" for name, ok in report["checks"].items()),
    ]
    for night in report["nights"]:
        lines += [f"- {night['at']}: {name}: {why}" for name, why in night["failed"].items()]
    for reason, names in report["not_measured"].items():
        lines.append(f"- not measured, {reason}: {', '.join(f'`{n}`' for n in names)}")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--summary", type=Path, help="a file to add the summary to")
    parser.add_argument("--seed", type=int, default=Shape.seed)
    parser.add_argument("--clients", type=int, default=Shape.clients)
    parser.add_argument("--nights", type=int, default=14)
    args = parser.parse_args()
    install_extensions()
    with tempfile.TemporaryDirectory(prefix="xomtra-rehearsal-") as folder:
        report = rehearse(Shape(args.seed, args.clients), args.nights, Path(folder))
    args.out.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    text = summary(report)
    print(text)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as file:
            file.write(text)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
