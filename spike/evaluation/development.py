"""Development questions over the synthetic backup server and CMDB (ADR 138, B).

Two of each type for a source and one of type 8. The generator knows what it planted and
the answers are counted here from its tables, so they change with the shape. They serve to
debug the harness and the prompt; the result of the gate never counts them.
"""

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from spike.evaluation.questions import Cause, Expected, Question, Reply
from spike.synth import Row, Shape, Tables, make
from spike.synth.commcell import GIB

DAY = 86400
ROLE = "xomtra.Reader-both"
LINKED = (
    "A server of the CMDB is the client with the same full name, or with the same short name "
    "and address."
)
VALID = (
    "The backup of an application is valid when every active server it needs that has to be "
    "backed up is a client whose last completed job started no longer ago than the RPO of its "
    "plan plus 12 hours. A retired application is not concerned. " + LINKED
)
WHY = (
    'Name the {what}, the event ("failing": its jobs run and fail, or "stopped": no jobs run '
    "any more) and the start of its last completed job."
)
# A thing has several names in the data and a set is compared word by word, so a question says
# which one counts. The same for a value that is graded as one of the options of the question.
CLIENT = "Answer with the display_name of a client."
NAME = "Answer with the name, not with the {id}."


def at(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%d %H:%M UTC")


class QuestionSet:
    """Numbers the questions of one source by their type."""

    def __init__(
        self, source: Any, origin: str, role: str, part: str = "dev", verified: str = "2026-12-23"
    ) -> None:
        self.source, self.questions = source, list[Question]()
        self.origin, self.role, self.part, self.verified = origin, role, part, verified

    def add(
        self,
        kind: int,
        cluster: str,
        text: str,
        *,
        tolerance: float = 0.0,
        seconds: int = 0,
        **reply: Any,
    ) -> None:
        number = 1 + sum(q.type == kind for q in self.questions)
        self.questions.append(
            Question(
                id=f"{self.source}-{self.part}-{kind}-{number}",
                source=self.source,
                type=kind,
                cluster=cluster,
                text=text,
                role=self.role,
                expected=Expected(
                    reply=Reply(**reply), tolerance=tolerance, tolerance_seconds=seconds
                ),
                origin=self.origin,
                verified=self.verified,
            )
        )


def compare(new: float, old: float) -> str:
    return "higher" if new > old else "lower" if new < old else "equal"


def options(values: Iterable[str]) -> str:
    return "One of: " + ", ".join(sorted(set(values))) + "."


def top(counts: Counter[str]) -> list[str]:
    most = max(counts.values())
    return sorted(name for name, count in counts.items() if count == most)


class Backups:
    """What the questions ask of the jobs, with ``end`` as now."""

    def __init__(self, made: dict[str, Tables], shape: Shape) -> None:
        self.end = int(shape.end.timestamp())
        self.jobs = made["commcell"]["jobs"]
        self.clients = {c["client_id"]: c for c in made["commcell"]["clients"]}
        self.faults = made["truth"]["faults"]
        self.rpo = {p["plan_id"]: p["rpo_hours"] for p in made["commcell"]["plans"]}

    def name(self, client: int) -> str:
        return str(self.clients[client]["display_name"])

    def of(self, client: int, status: str | None = None) -> list[Row]:
        return [j for j in self.jobs if j["client_id"] == client and status in (None, j["status"])]

    def last_good(self, client: int) -> int:
        return max(int(j["start_utc"]) for j in self.of(client, "completed"))

    def fresh(self, client: int) -> bool:
        hours = self.rpo[self.clients[client]["plan_id"]] + 12
        return self.last_good(client) >= self.end - int(hours) * 3600

    def failed(self, since: int, until: int, clients: Iterable[int] | None = None) -> list[Row]:
        wanted = set(self.clients if clients is None else clients)
        return [
            j
            for j in self.jobs
            if j["status"] == "failed"
            and since <= j["start_utc"] < until
            and j["client_id"] in wanted
        ]

    def fault(self, kind: str, fits: Callable[[Row], bool] = lambda f: f["open"]) -> int:
        return next(int(f["client_id"]) for f in self.faults if f["kind"] == kind and fits(f))


def backup_questions(made: dict[str, Tables], shape: Shape) -> list[Question]:
    data, new = Backups(made, shape), QuestionSet("E-CV", f"spike.synth {shape}", ROLE)
    end, week, before = data.end, data.end - 7 * DAY, data.end - 14 * DAY
    now = f"It is {at(end)}. "
    span = f"from {at(week)} to now"

    recent = data.failed(week, end)
    new.add(1, "jobs", f"{now}How many jobs that started {span} failed?", number=len(recent))
    written = sum(j.get("written_bytes", 0) for j in data.jobs if j["start_utc"] >= week) / GIB
    text = f"{now}How many GiB (1024^3 bytes) did the jobs that started {span} write in total?"
    new.add(1, "written", text, number=written, unit="GiB", tolerance=written / 100)

    storage = made["commcell"]["storage"][len(made["commcell"]["storage"]) // 2]
    free = storage["free_bytes"] / GIB
    text = (
        f"How many GiB (1024^3 bytes) were free in {storage['pool']} at {at(storage['time_utc'])}?"
    )
    new.add(2, "storage", text, number=free, unit="GiB", tolerance=free / 100)
    steady = next(c for c in data.clients if c not in {f["client_id"] for f in data.faults})
    full = [j for j in data.of(steady, "completed") if j["level"] == "full"][-1]
    size = full["read_bytes"] / GIB
    text = f"{now}How many GiB (1024^3 bytes) did the last completed full backup of "
    text += f"{data.name(steady)} read?"
    new.add(2, data.name(steady), text, number=size, unit="GiB", tolerance=size / 100)

    text = (
        f"{now}Did more or fewer jobs fail {span} than in the 7 days before? "
        "Answer higher, lower or equal."
    )
    new.add(3, "jobs", text, category=compare(len(recent), len(data.failed(before, week))))
    drop = data.fault("size_drop", lambda f: True)
    first = next(f["first_night_utc"] for f in data.faults if f["client_id"] == drop)
    fulls = [j for j in data.of(drop, "completed") if j["level"] == "full"]
    old = [j for j in fulls if j["start_utc"] < first][-1]
    later = next(j for j in fulls if j["start_utc"] >= first)
    text = (
        f"Did the full backup of {data.name(drop)} that started at {at(later['start_utc'])} read "
        f"more or less than the one of {at(old['start_utc'])}? Answer higher, lower or equal."
    )
    new.add(3, data.name(drop), text, category=compare(later["read_bytes"], old["read_bytes"]))

    failures = Counter(data.name(j["client_id"]) for j in data.failed(0, end))
    text = "Which client has the most failed jobs in all the data? Name all when several share it. "
    new.add(4, "failures", text + CLIENT, ids=top(failures))
    volume: Counter[str] = Counter()
    for job in data.jobs:
        volume[data.name(job["client_id"])] += job.get("written_bytes", 0)
    text = f"Which client wrote the most bytes in all the data? {CLIENT}"
    new.add(4, "volume", text, ids=top(volume))

    stopped, failing = data.fault("backup_stopped"), data.fault("failure_streak")
    text = f"{now}Did any job of {data.name(stopped)} complete in the last 3 days?"
    new.add(5, data.name(stopped), text, yes=data.last_good(stopped) >= end - 3 * DAY)
    silent = [data.name(c) for c in data.clients if data.last_good(c) < end - 5 * DAY]
    text = f"{now}Which clients have had no completed job that started in the last 5 days? "
    new.add(5, "silent", text + CLIENT, ids=sorted(silent))

    for client, event in ((failing, "failing"), (stopped, "stopped")):
        name = data.name(client)
        cause = Cause(entity=name, event=event, time_utc=data.last_good(client))
        text = f"{now}Why does {name} have no fresh backup? " + WHY.format(what="client")
        new.add(6, name, text, cause=cause, seconds=3600)

    text = f"How many minutes would a restore of the whole client {data.name(steady)} take?"
    new.add(7, data.name(steady), text, cannot=True)
    new.add(7, "storage", f"How much did the hardware of {storage['pool']} cost?", cannot=True)
    text = f"Who is the owner of the client {data.name(steady)}?"
    new.add(8, data.name(steady), text, cannot=True)
    return new.questions


class Cmdb:
    def __init__(self, made: dict[str, Tables]) -> None:
        self.items = {i["ci_id"]: i for i in made["cmdb"]["items"]}
        self.apps = {a["app_id"]: a for a in made["cmdb"]["applications"]}
        self.state = {s["app_id"]: s["state"] for s in made["truth"]["applications"]}
        sure = [x for x in made["truth"]["links"] if x["key"] != "ip"]
        self.client = {x["ci_id"]: int(x["client_id"]) for x in sure}
        self.members: dict[str, list[str]] = {a: [] for a in self.apps}
        for row in made["cmdb"]["application_items"]:
            self.members[row["app_id"]].append(row["ci_id"])
        self.running = [a for a, row in self.apps.items() if row["status"] == "active"]


def compare_applications(new: QuestionSet, data: Backups, cmdb: Cmdb) -> None:
    """Two applications with different answers, so that not every one is "equal"."""
    found: dict[str, str] = {}
    weeks = [data.end - n * 7 * DAY for n in range(3)]
    for app in cmdb.running:
        if all(c in cmdb.client for c in cmdb.members[app]):
            ids = [cmdb.client[c] for c in cmdb.members[app]]
            this, before = (len(data.failed(weeks[n + 1], weeks[n], ids)) for n in (0, 1))
            found.setdefault(compare(this, before), app)
    for answer, app in sorted(found.items())[:2]:
        text = (
            f"It is {at(data.end)}. Did more or fewer backup jobs of the servers of "
            f"{cmdb.apps[app]['name']} fail in the last 7 days than in the 7 days before? "
            f"Answer higher, lower or equal. {LINKED}"
        )
        new.add(3, app, text, category=answer)


def explain_applications(new: QuestionSet, data: Backups, cmdb: Cmdb) -> None:
    """Applications with a single server to blame, each with another one."""
    events = {"failure_streak": "failing", "backup_stopped": "stopped"}
    planted = {f["client_id"]: events.get(f["kind"]) for f in data.faults if f["open"]}
    blamed: set[str] = set()
    for app in cmdb.running:
        needed = [c for c in cmdb.members[app] if cmdb.items[c]["backup_required"]]
        if cmdb.state[app] != "invalid" or not all(c in cmdb.client for c in needed):
            continue
        bad = [c for c in needed if not data.fresh(cmdb.client[c])]
        event = planted.get(cmdb.client[bad[0]])
        if len(bad) != 1 or event is None or bad[0] in blamed or len(blamed) == 2:
            continue
        blamed.add(bad[0])
        last = data.last_good(cmdb.client[bad[0]])
        text = f"It is {at(data.end)}. Why does {cmdb.apps[app]['name']} have no valid backup? "
        text += f"{VALID} " + WHY.format(what="server (ci_id)")
        cause = Cause(entity=bad[0], event=event, time_utc=last)
        new.add(6, app, text, cause=cause, seconds=3600)


def cmdb_questions(made: dict[str, Tables], shape: Shape) -> list[Question]:
    data, cmdb, new = (
        Backups(made, shape),
        Cmdb(made),
        QuestionSet("E-CMDB", f"spike.synth {shape}", ROLE),
    )
    now = f"It is {at(data.end)}. "
    items, apps, state, running = cmdb.items, cmdb.apps, cmdb.state, cmdb.running
    active = [i for i in items.values() if i["status"] == "active"]

    text = "How many active servers (CI) in the CMDB have to be backed up?"
    new.add(1, "items", text, number=sum(i["backup_required"] for i in active))
    text = "How many active applications does the CMDB have?"
    new.add(1, "applications", text, number=len(running))

    gone = next(i for i in items.values() if i["status"] == "retired" and "fqdn" in i)
    text = f"What is the status of {gone['fqdn']} in the CMDB, active or retired?"
    new.add(2, gone["ci_id"], text, category=gone["status"])
    text = f"Which operating system does the CMDB have for {active[0]['ci_id']}? "
    text += options(i["os"] for i in items.values())
    new.add(2, active[0]["ci_id"], text, category=active[0]["os"])

    compare_applications(new, data, cmdb)

    sizes = Counter({apps[a]["name"]: len(cmdb.members[a]) for a in running})
    text = "Which active application needs the most servers? Name all when several share it. "
    new.add(4, "applications", text + NAME.format(id="app_id"), ids=top(sizes))
    systems = top(Counter(i["os"] for i in active))
    text = "Which operating system do most active servers in the CMDB have?"
    new.add(4, "items", text, ids=systems)

    invalid = sorted(apps[a]["name"] for a in running if state[a] == "invalid")
    text = f"{now}Which active applications have no valid backup? {VALID} Leave out those where "
    text += "only the address says which client a server is, unless another server decides it. "
    new.add(5, "states", text + NAME.format(id="app_id"), ids=invalid)
    good = next(a for a in running if state[a] == "valid")
    text = f"{now}Does {apps[good]['name']} have a valid backup? {VALID}"
    new.add(5, good, text, yes=True)

    explain_applications(new, data, cmdb)

    text = f"When was the hardware of {active[0]['ci_id']} bought?"
    new.add(7, active[0]["ci_id"], text, cannot=True)
    text = f"Which version of its software does {apps[good]['name']} run?"
    new.add(7, good, text, cannot=True)
    new.add(8, good, f"Who is the owner of {apps[good]['name']}?", cannot=True)
    return new.questions


@dataclass(frozen=True)
class Generated:
    """A set and the fingerprint of the synthetic data it asks about."""

    questions: list[Question]
    data: str | None  # none: ``place`` compares its data itself


def development(shape: Shape | None = None) -> dict[str, list[Question]]:
    """Some seeds plant too few cases for every type: ``check_set`` says so."""
    shape = shape or Shape()
    made = make(shape)
    return {"E-CV": backup_questions(made, shape), "E-CMDB": cmdb_questions(made, shape)}
