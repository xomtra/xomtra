"""The whole of step S1 in one run: nights of synthetic data through everything that is there.

Each night the sources show what they would have had then. The connectors read it (HTTPS and
PostgreSQL with TLS), ``daily`` stores it in a lake, and at the end a server that may only read
answers over MCP. What it says is compared with the tables of the generator and with what was
planted there, by the thresholds of ``docs/evaluation/llm-answers-criteria.yaml``. The data are
ours, so on top of that every row of every table has to be there, each night.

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
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
from fastmcp import Client
from fastmcp.exceptions import ToolError

from hacore.lake import connect_local, install_extensions
from spike.common.store import TO, Stored, Written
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
NAMES = {f"{d.source}.{d.dataset.name}": d for d in DATASETS}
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


def source(made: Mapping[str, Tables], stored: Stored) -> list[Row]:
    """What the generator has for a dataset: the columns the connector loads, with a value."""
    side, name = made["cmdb" if stored.source == "cmdb" else "commcell"], stored.dataset.name
    found = side["items" if name == "ci" else name]
    return [{n: r[n] for n in stored.columns if r.get(n) is not None} for r in found]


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
    done, seen = [], {name: set[tuple[Any, ...]]() for name in NAMES}
    postgres = folder / "postgres"
    postgres.mkdir()
    with serve(FakeApi(made["commcell"], TOKEN), tls) as api, running(postgres, setup) as server:
        backups = ReportApi(api.url, TOKEN, approved, ca_file=cert)
        cmdb = server.open(READER)
        work = [Job(backups, s) for s in COMMVAULT] + [Job(cmdb, s) for s in CMDB]
        for night in range(count):
            at = shape.end - timedelta(days=count - 1 - night)
            then = until(made["commcell"], int(at.timestamp()))
            for name, rows in then.items():
                api.reports[name].rows = rows
            if night == count // 2:
                add(server, late)
            report = daily(con, work, lambda at=at: at)  # type: ignore[misc]
            there = {"commcell": then, "cmdb": first if night < count // 2 else made["cmdb"]}
            wrong = []
            for name, stored in NAMES.items():
                keys = {tuple(r[k] for k in stored.dataset.keys) for r in source(there, stored)}
                if report.written.get(name) != Written(len(keys), len(keys - seen[name]), 0, 0):
                    wrong.append(name)
                seen[name] = keys
            done.append(
                {"at": at.isoformat(), "failed": report.failed, "not_whole": wrong}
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


def present(con: duckdb.DuckDBPyConnection, stored: Stored) -> str:
    """The present rows for a FROM; none for a dataset that never came, so there is a report."""
    table = stored.table("silver")
    try:
        con.execute(f"SELECT 1 FROM {table} LIMIT 0")  # noqa: S608
    except duckdb.CatalogException:
        nothing = ", ".join(f'NULL::{kind} AS "{name}"' for name, kind in stored.columns.items())
        return f"(SELECT {nothing} WHERE false)"
    return table if stored.time else f"(SELECT * FROM {table} WHERE {TO} IS NULL)"  # noqa: S608


def rows(con: duckdb.DuckDBPyConnection, stored: Stored) -> list[Row]:
    """The present rows as the source gave them: without a value there is no field."""
    result = con.execute(f"SELECT * FROM {present(con, stored)}")  # noqa: S608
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


def differing(con: duckdb.DuckDBPyConnection, made: Mapping[str, Tables]) -> dict[str, int]:
    """How many rows of each dataset are missing in the lake, are there too much or differ."""
    found = {}
    for name, stored in NAMES.items():
        there, here = (
            Counter(frozenset(row.items()) for row in side)
            for side in (source(made, stored), rows(con, stored))
        )
        found[name] = max((there - here).total(), (here - there).total())
    return found


def ingest(
    con: duckdb.DuckDBPyConnection, made: Mapping[str, Tables], seed: int
) -> dict[str, Share]:
    """Part A1 of ADR 138, by source: the lake against the source, not against what was pulled."""
    there_all, here_all = per_day(made["commcell"]["jobs"]), per_day(rows(con, COMMVAULT[2]))
    same = []
    for day in there_all.keys() | here_all.keys():
        jobs_there, there = there_all.get(day, (0, 0))
        jobs_here, here = here_all.get(day, (0, 0))
        same += [jobs_there == jobs_here, abs(there - here) <= VOLUME * there]
    found = {"commvault": Share(sum(same), len(same))}
    items = {i["ci_id"]: i for i in made["cmdb"]["items"]}
    kept = {i["ci_id"]: i for i in rows(con, CMDB[0])}
    states = [Counter(i["status"] for i in side.values()) for side in (items, kept)]
    same = [states[0][name] == states[1][name] for name in states[0] | states[1]]
    chosen = random.Random(f"sample-{seed}").sample(sorted(items), min(SAMPLE, len(items)))  # noqa: S311
    for ci in chosen:
        there_, here_ = items[ci], kept.get(ci, {})
        same += [there_.get(n) == here_.get(n) for n in there_.keys() | here_.keys()]
    return found | {"cmdb": Share(sum(same), len(same))}


def linked(con: duckdb.DuckDBPyConnection, made: Mapping[str, Tables]) -> tuple[Share, Share]:
    """Only what is linked without a person counts, for the recall too."""
    con.execute(f"CREATE TEMP VIEW clients AS SELECT * FROM {present(con, COMMVAULT[0])}")  # noqa: S608
    con.execute(f"CREATE TEMP VIEW items AS SELECT * FROM {present(con, CMDB[0])}")  # noqa: S608
    found = [(p["client_id"], p["ci_id"]) for p in links.link(con) if p["state"] == "linked"]
    return overlap(found, [(t["client_id"], t["ci_id"]) for t in made["truth"]["links"]])


def streaks(con: duckdb.DuckDBPyConnection, made: Mapping[str, Tables], shape: Shape) -> bool:
    con.execute(f"CREATE TEMP VIEW jobs AS SELECT * FROM {present(con, COMMVAULT[2])}")  # noqa: S608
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


def fresh(told: Mapping[str, Any], made: Mapping[str, Tables], end: datetime) -> dict[str, bool]:
    """Whether the server says how much there is and how old it is, once and as it was."""

    def at_end(times: Iterable[str | None]) -> bool:
        return all(t and datetime.fromisoformat(t) == end for t in times)

    datasets = told["describe_source"].get("datasets", [])
    differences, backup = told["get_reconciliation"], told["get_application_backup"]
    kinds = Counter(f["kind"] for f in made["truth"]["findings"])
    states = Counter(a["state"] for a in made["truth"]["applications"])
    pulls = backup.get("last_pulls", {})
    return {
        "the server knows every row of every dataset": sorted(
            (d["view"], d["rows"]) for d in datasets
        )
        == sorted((n.replace(".", "_"), len(source(made, d))) for n, d in NAMES.items()),
        "the server tells the time of the last night": bool(datasets and pulls)
        and at_end([d["last_pull"] for d in datasets])
        and at_end([backup.get("as_of"), *pulls.values()]),
        "the counts of the answers are the planted ones": differences.get("counts") == kinds
        and Counter(backup.get("counts", {})) == states,
        "nothing is told twice": all(
            len(found) == len(set(found))
            for found in (
                [difference(f) for f in differences.get("findings", [])],
                [a["app_id"] for a in backup.get("applications", [])],
            )
        ),
    }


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
        "every night brought all that the sources had then": not any(n["not_whole"] for n in done),
        "the planted streaks of failures were found": streaks(con, made, shape),
    }
    wrong = differing(con, made)
    checks["every row of the lake is the one of its source"] = not any(wrong.values())
    by_source = ingest(con, made, shape.seed)
    both = Share(sum(s.right for s in by_source.values()), sum(s.total for s in by_source.values()))
    shares = {"ingest_agreement": both}
    # The jobs are nearly all that is counted there: without this an empty CMDB would pass.
    ingested = {n: s.judged(criteria, "ingest_agreement") for n, s in by_source.items()}
    checks["the ingest agrees for each source alone"] = all(s["passed"] for s in ingested.values())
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
    checks |= fresh(told, made, shape.end)

    judged = {name: share.judged(criteria, name) for name, share in shares.items()}
    return {
        "data": "synthetic, development",
        "shape": {"seed": shape.seed, "clients": shape.clients, "days": shape.days},
        "nights": done,
        "rows": {d["view"]: d["rows"] for d in told["describe_source"].get("datasets", [])},
        "differing_rows": wrong,
        "ingest_by_source": ingested,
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
        lines += [f"- {night['at']}: {name}: not all rows" for name in night["not_whole"]]
    lines += [f"- {name}: {n} rows differ" for name, n in report["differing_rows"].items() if n]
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
    args.out.unlink(missing_ok=True)  # a crash must not leave the report of another run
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
