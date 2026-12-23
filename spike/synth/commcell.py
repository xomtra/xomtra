"""The backup side: clients, plans, nightly jobs and storage, with planted faults.

As from the API of a backup server: times are unix seconds in UTC, sizes are bytes and a
field without a value is missing from the row, not ``null``.
"""

import ipaddress
import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

Row = dict[str, Any]
Tables = dict[str, list[Row]]

PLANS: list[Row] = [
    {"plan_id": 1, "name": "plan-gold", "rpo_hours": 24, "retention_days": 90},
    {"plan_id": 2, "name": "plan-silver", "rpo_hours": 24, "retention_days": 30},
    {"plan_id": 3, "name": "plan-bronze", "rpo_hours": 48, "retention_days": 14},
]
SYSTEMS = ["Linux A 9", "Linux B 12", "Windows Server A", "Windows Server B"]
ROLES = ["app", "db", "file", "web"]
GIB = 1024**3
STREAK = 3  # failed nights in a row that make an episode


@dataclass(frozen=True)
class Shape:
    seed: int = 1
    clients: int = 200
    days: int = 35
    end: datetime = datetime(2026, 1, 5, tzinfo=UTC)  # the day after the last night

    def __post_init__(self) -> None:
        if self.clients < 40 or self.days < 21:
            raise ValueError("at least 40 clients and 21 days, or the faults do not fit")
        if self.clients >= 1_000_000:
            raise ValueError("fewer than a million clients, or addresses repeat")

    def night(self, day: int) -> datetime:
        return self.end - timedelta(days=self.days - day)


def address(number: int) -> str:
    """A different documentation address for each number (RFC 5737, then RFC 3849)."""
    block, host = divmod(number, 254)
    nets = ("192.0.2", "198.51.100", "203.0.113")
    if block < len(nets):
        return f"{nets[block]}.{host + 1}"
    return str(ipaddress.IPv6Address("2001:db8::") + number)


def make_client(rng: random.Random, number: int) -> Row:
    host = f"{rng.choice(ROLES)}-{number:05d}"
    return {
        "client_id": number,
        "display_name": host,
        "host_name": f"{host}.example.org",
        "ip": address(number),
        "os": rng.choice(SYSTEMS),
        "owner": f"team-{rng.randint(1, 12):02d}@example.org",
        "plan_id": rng.choice(PLANS)["plan_id"],
    }


def plant(rng: random.Random, shape: Shape) -> list[Row]:
    """One fault for each of 15 % of the clients, a third of each kind."""
    chosen = rng.sample(range(1, shape.clients + 1), max(6, shape.clients * 15 // 100))
    faults = []
    for index, client in enumerate(chosen):
        first = rng.randint(8, shape.days - 9)
        last = shape.days - 1
        kind = ("failure_streak", "backup_stopped", "size_drop")[index % 3]
        if kind == "failure_streak":
            length = rng.randint(STREAK, 7)
            # Every other streak still goes on at the end.
            first = shape.days - length if index % 2 else first
            last = first + length - 1
        faults.append(
            {
                "kind": kind,
                "client_id": client,
                "first_night_utc": int(shape.night(first).timestamp()),
                "last_night_utc": int(shape.night(last).timestamp()),
                "open": last == shape.days - 1,
            }
        )
    return faults


def client_jobs(rng: random.Random, shape: Shape, client: Row, fault: Row | None) -> list[Row]:
    start_hour, full_day = rng.randint(0, 5), rng.randrange(7)
    size = int(rng.lognormvariate(4, 1) * GIB)
    noise = rng.randrange(3)
    jobs = []
    for day in range(shape.days):
        night = shape.night(day)
        begins = int(fault["first_night_utc"]) if fault else 0
        ends = int(fault["last_night_utc"]) if fault else -1
        kind = fault["kind"] if fault and begins <= night.timestamp() <= ends else None
        if kind == "backup_stopped":
            continue
        full = night.weekday() == full_day
        # A single failure is normal. Never next to another one, so only planted ones add up,
        # and never a full backup of a client with a fault, so that a drop stays visible.
        near = begins - 86400 <= night.timestamp() <= ends + 86400
        alone = day % 3 == noise and not near and not (fault and full)
        failed = kind == "failure_streak" or (alone and rng.random() < 0.05)
        read = int(size * (1 if full else rng.uniform(0.01, 0.06)))
        if kind == "size_drop":
            read //= 20
        start = night + timedelta(hours=start_hour, seconds=rng.randrange(1800))
        seconds = rng.randint(20, 300) if failed else 60 + read // (200 * 1024**2)
        job: Row = {
            "client_id": client["client_id"],
            "plan_id": client["plan_id"],
            "level": "full" if full else "incremental",
            "status": "failed" if failed else "completed",
            "start_utc": int(start.timestamp()),
            "end_utc": int(start.timestamp()) + seconds,
        }
        if failed:
            job["failure_code"] = rng.choice([13, 19, 82])
        else:
            job["read_bytes"] = read
            job["written_bytes"] = int(read * rng.uniform(0.2, 0.4))
        jobs.append(job)
    return jobs


def make_storage(shape: Shape, jobs: list[Row]) -> list[Row]:
    """One pool, one row a day, full to what the jobs wrote until then."""
    capacity = 4 * sum(j.get("written_bytes", 0) for j in jobs) + GIB
    rows = []
    for day in range(1, shape.days + 1):
        until = shape.night(day).timestamp()
        written = sum(j.get("written_bytes", 0) for j in jobs if j["end_utc"] < until)
        rows.append(
            {
                "pool": "pool-1",
                "time_utc": int(until),
                "capacity_bytes": capacity,
                "free_bytes": capacity - written,
            }
        )
    return rows


def make_commcell(shape: Shape) -> tuple[Tables, Tables]:
    """(the tables of the source, the planted faults)"""
    rng = random.Random(f"commcell-{shape.seed}")  # noqa: S311 (data, not a secret)
    clients = [make_client(rng, n) for n in range(1, shape.clients + 1)]
    faults = plant(rng, shape)
    by_client = {f["client_id"]: f for f in faults}
    jobs = [
        job
        for client in clients
        for job in client_jobs(rng, shape, client, by_client.get(client["client_id"]))
    ]
    jobs.sort(key=lambda j: (j["start_utc"], j["client_id"]))
    jobs = [{"job_id": number} | job for number, job in enumerate(jobs, 1001)]
    tables = {
        "clients": clients,
        "plans": [dict(p) for p in PLANS],
        "jobs": jobs,
        "storage": make_storage(shape, jobs),
    }
    return tables, {"faults": faults}
