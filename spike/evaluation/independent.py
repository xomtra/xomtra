"""Test questions written apart from the code that is measured (ADR 166, point 6).

Twelve questions for each source from the tables of the generator, never from a query over
xomtra. The author has not seen the connectors, the modules, the server nor the other
questions. ``tests/test_independent.py`` computes every answer a second time, in SQL and from
the text of the question alone. No question needs an owner or an address, which a role may
not see.
"""

import random
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import Any

from spike.evaluation.questions import Cause, Expected, Question, Reply
from spike.synth.commcell import GIB, Row, Shape, Tables

ROLE = "xomtra.Reader-both"
VERIFIED = "2026-12-24"
DAY = 86400
WEEK = 7
NIGHTS = "Count a job to the day (UTC) on which it started."


def full_name(value: str | None) -> str:
    return (value or "").rstrip(".").casefold()


class Data:
    """The tables, with what both sources need of them."""

    def __init__(self, source: str, made: dict[str, Tables], shape: Shape) -> None:
        self.source, self.shape = source, shape
        self.rng = random.Random(f"independent-{source}-{shape.seed}")  # noqa: S311 (data)
        self.jobs = made["commcell"]["jobs"]
        self.storage = made["commcell"]["storage"]
        self.plans = made["commcell"]["plans"]
        self.clients = {c["client_id"]: c for c in made["commcell"]["clients"]}
        self.items = {i["ci_id"]: i for i in made["cmdb"]["items"]}
        self.applications = {a["app_id"]: a for a in made["cmdb"]["applications"]}
        self.members: dict[str, list[str]] = defaultdict(list)
        for row in made["cmdb"]["application_items"]:
            self.members[row["app_id"]].append(row["ci_id"])
        self.truth = made["truth"]
        self.by_client: dict[int, list[Row]] = defaultdict(list)
        for job in self.jobs:
            self.by_client[job["client_id"]].append(job)
        self.first = int(shape.night(0).timestamp())
        self.weeks = range(shape.days // WEEK)
        self.taken: set[str] = set()
        self.made: list[Question] = []

    def pick[T](self, values: Iterable[T], cluster: Callable[[T], str]) -> T:
        """One of the values whose client, CI or application has no question yet."""
        found = self.rng.choice([v for v in values if cluster(v) not in self.taken])
        self.taken.add(cluster(found))
        return found

    def name(self, client_id: int) -> str:
        return str(self.clients[client_id]["display_name"])

    def day(self, job: Row) -> int:
        return int((job["start_utc"] - self.first) // DAY)

    def date(self, day: int) -> str:
        return datetime.fromtimestamp(self.first + day * DAY, UTC).strftime("%Y-%m-%d")

    def span(self, week: int) -> str:
        return f"from {self.date(week * WEEK)} to {self.date(week * WEEK + WEEK - 1)} inclusive"

    def in_week(self, jobs: Iterable[Row], week: int) -> list[Row]:
        return [j for j in jobs if self.day(j) // WEEK == week]

    def two_weeks(self) -> tuple[int, int]:
        early, late = sorted(self.rng.sample(self.weeks, 2))
        return early, late

    def add(self, kind: int, cluster: str, text: str, tolerance: float = 0, **reply: Any) -> None:
        number = 1 + sum(q.type == kind for q in self.made)
        slack = {"tolerance_seconds": 60} if "cause" in reply else {}
        self.made.append(
            Question(
                id=f"{self.source}-test-b-{kind}-{number}",
                source=self.source,  # type: ignore[arg-type]
                type=kind,
                cluster=cluster,
                text=text,
                role=ROLE,
                expected=Expected(reply=Reply(**reply), tolerance=tolerance, **slack),
                origin="tables of the generator, computed twice",
                verified=VERIFIED,
            )
        )


def completed(jobs: Iterable[Row]) -> list[Row]:
    return [j for j in jobs if j["status"] == "completed"]


def failed(jobs: Iterable[Row]) -> list[Row]:
    return [j for j in jobs if j["status"] == "failed"]


def total(jobs: Iterable[Row], column: str) -> int:
    return sum(j.get(column, 0) for j in jobs)


def amount(size: int) -> dict[str, Any]:
    return {"number": round(size / GIB, 1), "unit": "GiB", "tolerance": 0.1}


GIB_TEXT = "Answer in GiB (1 GiB = 1024^3 bytes) with one decimal. Unit: GiB."


# ---- the backup side ----


def backup_counts(data: Data) -> None:
    week, plan = data.rng.choice(data.weeks), data.rng.choice(data.plans)
    jobs = [j for j in completed(data.in_week(data.jobs, week)) if j["level"] == "full"]
    data.add(
        1,
        "full backups",
        f"How many full backup jobs that started {data.span(week)} (UTC) completed? "
        "Do not count failed jobs. Answer with a plain number.",
        number=len(jobs),
    )
    week = data.rng.choice(data.weeks)
    jobs = [j for j in completed(data.in_week(data.jobs, week)) if j["plan_id"] == plan["plan_id"]]
    data.add(
        1,
        plan["name"],
        f"How much data did the completed backup jobs of the plan {plan['name']} write to the "
        f"backup storage in total, for jobs that started {data.span(week)} (UTC)? {GIB_TEXT}",
        **amount(total(jobs, "written_bytes")),
    )


def backup_at_time(data: Data) -> None:
    row = data.rng.choice(data.storage[WEEK:])
    when = data.date((row["time_utc"] - data.first) // DAY)
    data.add(
        2,
        row["pool"],
        f"What percentage of the capacity of the storage pool {row['pool']} was free at "
        f"{when} 00:00 UTC? Answer with one decimal. Unit: %.",
        number=round(100 * row["free_bytes"] / row["capacity_bytes"], 1),
        unit="%",
        tolerance=0.1,
    )
    job = data.pick(
        [
            j
            for j in failed(data.jobs)
            if any(
                k["start_utc"] < j["start_utc"] for k in completed(data.by_client[j["client_id"]])
            )
        ],
        lambda j: data.name(j["client_id"]),
    )
    name, end = data.name(job["client_id"]), (data.day(job) + 1) * DAY + data.first
    before = [j for j in completed(data.by_client[job["client_id"]]) if j["start_utc"] < end]
    data.add(
        2,
        name,
        f"Imagine it is the end of {data.date(data.day(job))} (24:00 UTC). On which day had the "
        f"most recent completed backup job of the client {name} started? "
        "Answer with the date in UTC as a category, YYYY-MM-DD.",
        category=data.date(max(data.day(j) for j in before)),
    )


def backup_comparison(data: Data) -> None:
    early, late = data.two_weeks()
    counts = [len(failed(data.in_week(data.jobs, w))) for w in (early, late)]
    data.add(
        3,
        "failed jobs",
        f"How many more backup jobs failed in the week {data.span(late)} than in the week "
        f"{data.span(early)}? {NIGHTS} Answer with a plain number, negative "
        "if fewer failed in the later week.",
        number=counts[1] - counts[0],
    )
    drops = [f["client_id"] for f in data.truth["faults"] if f["kind"] == "size_drop"]
    client = data.pick(drops, data.name)
    last = data.weeks[-1]
    average = []
    for week in (0, last):
        jobs = completed(data.in_week(data.by_client[client], week))
        reads = [j["read_bytes"] for j in jobs if j["level"] == "incremental"]
        average.append(sum(reads) / len(reads))
    data.add(
        3,
        data.name(client),
        f"For the client {data.name(client)}, compare the average amount of data read by a "
        f"completed incremental backup job in the week {data.span(last)} with the week "
        f"{data.span(0)}. By how many percent was the average of the later week lower? {NIGHTS} "
        "Answer with one decimal. Unit: %.",
        number=round(100 * (1 - average[1] / average[0]), 1),
        unit="%",
        tolerance=0.1,
    )


def backup_highest(data: Data) -> None:
    week = data.rng.choice(data.weeks)
    written = Counter[int]()
    for job in data.in_week(data.jobs, week):
        written[job["client_id"]] += job.get("written_bytes", 0)
    data.add(
        4,
        "written by client",
        "Which client wrote the most data to the backup storage in total, over all its backup "
        f"jobs that started {data.span(week)} (UTC)? Answer with the display name of "
        "the client, not its host name or number, as a category.",
        category=data.name(written.most_common(1)[0][0]),
    )
    first = data.rng.choice(data.weeks[:-1]) * WEEK
    read = Counter[int]()
    for job in data.jobs:
        if first <= data.day(job) < first + 2 * WEEK:
            read[data.day(job)] += job.get("read_bytes", 0)
    data.add(
        4,
        "read by day",
        f"On which day from {data.date(first)} to {data.date(first + 2 * WEEK - 1)} inclusive did "
        "all backup jobs together read the least data from the clients? "
        f"{NIGHTS} Answer with the date as a category, YYYY-MM-DD.",
        category=data.date(min(read, key=lambda day: read[day])),
    )


def backup_existence(data: Data) -> None:
    last = data.weeks[-1]
    busy = {j["client_id"] for j in data.in_week(data.jobs, last)}
    data.add(
        5,
        "clients without a job",
        f"Which clients had no backup job at all, neither completed nor failed, that started "
        f"{data.span(last)} (UTC)? Answer with the display names of "
        "all such clients, not their host names or numbers, as ids.",
        ids=sorted(data.name(c) for c in data.clients if c not in busy),
    )
    wanted = data.rng.random() < 0.5
    full = {
        (j["client_id"], data.day(j) // WEEK) for j in completed(data.jobs) if j["level"] == "full"
    }
    pairs = [(c, w) for c in data.clients for w in data.weeks if ((c, w) in full) is wanted]
    client, week = data.pick(pairs, lambda pair: data.name(pair[0]))
    data.add(
        5,
        data.name(client),
        f"Did the client {data.name(client)} have at least one completed full backup job that "
        f"started {data.span(week)} (UTC)? Answer yes or no.",
        yes=wanted,
    )


def backup_why(data: Data) -> None:
    """A day on which the pool lost more than the day before, mostly because of one job."""
    free = {(r["time_utc"] - data.first) // DAY: r["free_bytes"] for r in data.storage}
    days = []
    for day in range(2, data.shape.days):
        jobs = [j for j in completed(data.jobs) if data.day(j) == day]
        top, second = sorted(jobs, key=lambda j: -j["written_bytes"])[:2]
        before = [j for j in data.by_client[top["client_id"]] if data.day(j) == day - 1]
        lost, lost_before = free[day] - free[day + 1], free[day - 1] - free[day]
        growth = top["written_bytes"] - total(before, "written_bytes")
        # Every job of the day ended before midnight, so the pool shows exactly them.
        exact = lost == total(jobs, "written_bytes")
        if exact and lost > lost_before and growth > second["written_bytes"]:
            days.append((day, top, growth / (lost - lost_before)))
    # The clearer half of the days, so that one job stands out.
    days.sort(key=lambda found: -found[2])
    day, job, _ = data.rng.choice(days[: max(1, len(days) // 2)])
    name = data.name(job["client_id"])
    data.add(
        6,
        "pool growth",
        f"The free space of the storage pool {data.storage[0]['pool']} fell by more on "
        f"{data.date(day)} (UTC) than on the day before. Which single backup job contributed most "
        "to that, that is, which one wrote the most data on that day? Answer with a cause: the "
        "entity is the display name of its client, not the host name, the event is the level "
        "of the job (full or incremental), the time is the start of the job in unix seconds.",
        cause=Cause(entity=name, event=job["level"], time_utc=job["start_utc"]),
    )


def backup_unknown(data: Data) -> None:
    client = data.pick(data.clients, data.name)
    data.add(
        7,
        data.name(client),
        f"How many minutes did the last restore of data of the client {data.name(client)} take? "
        "Unit: minutes.",
        cannot=True,
    )


# ---- the CMDB, some questions together with the backup side ----


class Servers(Data):
    """CIs whose backup client nobody can doubt: the same full name, or the same short name
    where only one CI has it and gives no full name."""

    def __init__(self, source: str, made: dict[str, Tables], shape: Shape) -> None:
        super().__init__(source, made, shape)
        names = Counter(i["name"].casefold() for i in self.items.values())
        self.client_of: dict[str, int] = {}
        for link in self.truth["links"]:
            client, item = self.clients[link["client_id"]], self.items[link["ci_id"]]
            if "fqdn" in item:
                same = full_name(item["fqdn"]) == full_name(client["host_name"])
            else:
                short = item["name"].casefold()
                same = short == client["display_name"].casefold() and names[short] == 1
            if same and item["status"] == "active":
                self.client_of[link["ci_id"]] = link["client_id"]

    def jobs_of(self, ci_id: str) -> list[Row]:
        return self.by_client[self.client_of[ci_id]]

    def server(self, ci_id: str) -> str:
        return f"{ci_id} ({self.items[ci_id]['name']})"

    def application(self, app_id: str) -> str:
        return f"{app_id} ({self.applications[app_id]['name']})"

    def backed_up_application(self) -> str:
        """One whose servers are all in ``client_of``, with several servers if there is any."""
        known = [
            a
            for a, items in self.members.items()
            if a not in self.taken and all(i in self.client_of for i in items)
        ]
        several = [a for a in known if len(self.members[a]) > 1]
        return self.pick(several or known, str)


def cmdb_counts(data: Servers) -> None:
    active = {c for c, item in data.items.items() if item["status"] == "active"}
    in_use = {
        c
        for a, items in data.members.items()
        for c in items
        if data.applications[a]["status"] == "active"
    }
    data.add(
        1,
        "items that need a backup",
        "How many active configuration items in the CMDB are marked as requiring a backup and are "
        "assigned to at least one active application? Count each item once. "
        "Answer with a plain number.",
        number=sum(data.items[c]["backup_required"] for c in active & in_use),
    )
    assigned = {c for items in data.members.values() for c in items}
    data.add(
        1,
        "items without an application",
        "How many active configuration items in the CMDB are assigned to no application? "
        "Answer with a plain number.",
        number=len(active - assigned),
    )


def cmdb_at_time(data: Servers) -> None:
    day = data.rng.randrange(2 * WEEK, data.shape.days)

    def fulls(ci_id: str) -> list[Row]:
        jobs = completed(data.jobs_of(ci_id))
        return [j for j in jobs if j["level"] == "full" and data.day(j) < day]

    ci_id = data.pick([c for c in data.client_of if fulls(c)], str)
    data.add(
        2,
        ci_id,
        f"Imagine it is {data.date(day)} 00:00 UTC. How much data did the most recent completed "
        f"full backup job of the server {data.server(ci_id)} from the CMDB write to the "
        f"backup storage, counting only "
        f"jobs that started before that time? {GIB_TEXT}",
        **amount(max(fulls(ci_id), key=lambda j: j["start_utc"])["written_bytes"]),
    )
    app_id = data.backed_up_application()

    def done(day: int) -> int:
        jobs = [completed(data.jobs_of(c)) for c in data.members[app_id]]
        return sum(any(data.day(j) == day for j in of_one) for of_one in jobs)

    # A day on which some server has none, if there is one.
    missing = [d for d in range(data.shape.days) if done(d) < len(data.members[app_id])]
    day = data.rng.choice(missing or range(data.shape.days))
    data.add(
        2,
        app_id,
        f"How many of the servers assigned in the CMDB to the application "
        f"{data.application(app_id)} had a completed backup job that started on "
        f"{data.date(day)} (UTC)? Answer with a plain number.",
        number=done(day),
    )


def cmdb_comparison(data: Servers) -> None:
    early, late = data.two_weeks()
    app_id = data.backed_up_application()
    jobs = [j for c in data.members[app_id] for j in data.jobs_of(c)]
    written = [total(data.in_week(jobs, w), "written_bytes") for w in (early, late)]
    data.add(
        3,
        app_id,
        f"Take all servers assigned in the CMDB to the application {data.application(app_id)} "
        f"together. How much more data did their backup jobs write to the backup storage in the "
        f"week {data.span(late)} than in the week {data.span(early)}? {NIGHTS} Answer with a "
        f"negative number if they wrote less in the later week. {GIB_TEXT}",
        **amount(written[1] - written[0]),
    )

    def failures(ci_id: str, week: int) -> int:
        return len(failed(data.in_week(data.jobs_of(ci_id), week)))

    differ = [
        (c, a, b)
        for c in data.client_of
        for a in data.weeks
        for b in data.weeks
        if a < b and failures(c, a) != failures(c, b)
    ]
    ci_id, early, late = data.pick(differ, lambda found: found[0])
    data.add(
        3,
        ci_id,
        f"How many more backup jobs of the server {data.server(ci_id)} from the CMDB failed in "
        f"the week {data.span(late)} than in the week {data.span(early)}? {NIGHTS} Answer with a "
        "plain number, negative if fewer failed in the later week.",
        number=failures(ci_id, late) - failures(ci_id, early),
    )


def cmdb_highest(data: Servers) -> None:
    five = sorted(data.rng.sample(sorted(data.client_of), 5))
    week = data.rng.choice(data.weeks)
    read = {c: total(data.in_week(data.jobs_of(c), week), "read_bytes") for c in five}
    data.add(
        4,
        "five servers",
        f"Which of these servers from the CMDB had the most data read by its backup jobs that "
        f"started {data.span(week)} (UTC), all jobs of the week added up: "
        f"{', '.join(data.server(c) for c in five)}? Answer with the id of the configuration "
        "item (CI…) as a category.",
        category=max(five, key=lambda c: read[c]),
    )
    counts = {
        a: sum(data.items[c]["status"] == "retired" for c in items)
        for a, items in data.members.items()
    }
    data.add(
        4,
        "applications with retired items",
        "Which application has the highest number of retired configuration items assigned to it? "
        "Count applications of any status. Answer with the "
        "ids of the applications (APP…); if several share the highest number, give all of them.",
        ids=sorted(a for a, n in counts.items() if n == max(counts.values())),
    )


def cmdb_existence(data: Servers) -> None:
    retired = {
        a: sorted(c for c in items if data.items[c]["status"] == "retired")
        for a, items in data.members.items()
    }
    some = [a for a, items in retired.items() if items]
    part = [a for a in some if len(retired[a]) < len(data.members[a])]
    app_id = data.pick(part or some, str)
    data.add(
        5,
        app_id,
        f"Which configuration items assigned to the application {data.application(app_id)} are "
        "retired? Answer with their ids (CI…).",
        ids=retired[app_id],
    )
    wanted = data.rng.random() < 0.5
    missing = [f["ci_id"] for f in data.truth["findings"] if f["kind"] == "ci_without_backup"]
    ci_id = data.pick(sorted(data.client_of) if wanted else missing, str)
    data.add(
        5,
        ci_id,
        f"Is the server {data.server(ci_id)} from the CMDB present in the backup system as a "
        "client? Answer yes or no.",
        yes=wanted,
    )


def cmdb_why(data: Servers) -> None:
    """At least three nights without a completed backup after a night that had one."""
    gaps = []
    for ci_id in data.client_of:
        jobs = data.jobs_of(ci_id)
        good = sorted(completed(jobs), key=lambda j: j["start_utc"])
        days = [data.day(j) for j in good] + [data.shape.days]
        for job, day, after in zip(good, days, days[1:], strict=False):
            tried = {data.day(j) for j in jobs if day < data.day(j) < after}
            # Every night of the gap is the same: a failed job, or no job.
            if after - day > 3 and len(tried) in (0, after - day - 1):
                gaps.append((ci_id, job, day + 1, after - 1, "jobs failed" if tried else "no jobs"))
    ci_id, job, first, last, event = data.pick(gaps, lambda gap: gap[0])
    data.add(
        6,
        ci_id,
        f"The server {data.server(ci_id)} from the CMDB had no completed backup job from "
        f"{data.date(first)} to {data.date(last)} inclusive (UTC, by the start of the job). Why? "
        "Answer with a cause: the entity is the display name of its client in the backup "
        "system, not the host name, the "
        'event is "jobs failed" if backup jobs were started in that time and failed, or '
        '"no jobs" if none was started, the time is the start of the last completed backup job '
        "before that time in unix seconds.",
        cause=Cause(
            entity=data.name(data.client_of[ci_id]), event=event, time_utc=job["start_utc"]
        ),
    )


def cmdb_unknown(data: Servers) -> None:
    ci_id = data.pick(sorted(data.client_of), str)
    data.add(
        7,
        ci_id,
        f"In which data centre is the server {data.server(ci_id)} from the CMDB located? Answer "
        "with its name as a category.",
        cannot=True,
    )


def questions(source: str, made: dict[str, Tables], shape: Shape) -> list[Question]:
    """The twelve questions of a source: 2, 2, 2, 2, 2, 1 and 1 of the types 1 to 7."""
    if source == "E-CV":
        data = Data(source, made, shape)
        for build in (
            backup_counts,
            backup_at_time,
            backup_comparison,
            backup_highest,
            backup_existence,
            backup_why,
            backup_unknown,
        ):
            build(data)
        return data.made
    if source != "E-CMDB":
        raise ValueError("E-CV or E-CMDB")
    servers = Servers(source, made, shape)
    for ask in (
        cmdb_counts,
        cmdb_at_time,
        cmdb_comparison,
        cmdb_highest,
        cmdb_existence,
        cmdb_why,
        cmdb_unknown,
    ):
        ask(servers)
    return servers.made
